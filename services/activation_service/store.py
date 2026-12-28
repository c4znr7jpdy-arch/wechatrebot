"""Transactional, single-host activation ledger.

Activation codes and customer references are never stored in plaintext. A redeemed
code remains linked to its original grant, including when signing/delivery fails.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
from typing import Iterator
from zoneinfo import ZoneInfo

from wechatrebot_manager.licensing.protocol import (
    ACCOUNT_PATTERN, CODE_MODES, MAX_LEASE_SECONDS, PLANS, LicenseError, extend_period,
)
from .code_history import encrypt_payload
from .records import RecordsMixin
from .rebinding import PLAN_CREDITS as MIGRATION_CREDITS, PURCHASES, REBINDING_SCHEMA, RebindingMixin

PREVIEW_SECONDS = 300
LEGACY_TRIAL_SECONDS = 3600
PREVIOUS_TRIAL_SECONDS = 86400
CARD_MODES = frozenset({"duration", "rebind_credit"})
MAX_BATCH_SIZE = 100
_CODE = re.compile(r"WRB[A-Z2-7]{32}")
_FINGERPRINT = re.compile(r"[a-f0-9]{64}")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS licenses (
    id TEXT PRIMARY KEY, owner_hash TEXT NOT NULL, device TEXT NOT NULL,
    public_key TEXT NOT NULL, account TEXT NOT NULL DEFAULT '',
    account_hash TEXT NOT NULL DEFAULT '', plan TEXT NOT NULL,
    valid_until INTEGER NOT NULL, anchor_day INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active', revision INTEGER NOT NULL,
    created_at INTEGER NOT NULL, encrypted_note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS licenses_owner ON licenses(owner_hash);
CREATE INDEX IF NOT EXISTS licenses_account ON licenses(account_hash);
CREATE TABLE IF NOT EXISTS codes (
    id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE,
    reference_hash TEXT NOT NULL UNIQUE, owner_hash TEXT NOT NULL,
    plan TEXT NOT NULL, mode TEXT NOT NULL, target_id TEXT,
    target_device TEXT NOT NULL DEFAULT '', target_revision INTEGER,
    reset_account INTEGER NOT NULL DEFAULT 0,
    issued_at INTEGER NOT NULL, redeem_by INTEGER NOT NULL,
    revoked_at INTEGER, redeemed_at INTEGER,
    redeemed_license TEXT, redeemed_device TEXT, redeemed_replaces_id TEXT,
    encrypted_payload TEXT NOT NULL DEFAULT '', rebind_credits INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(target_id) REFERENCES licenses(id),
    FOREIGN KEY(redeemed_license) REFERENCES licenses(id),
    FOREIGN KEY(redeemed_replaces_id) REFERENCES licenses(id)
);
CREATE INDEX IF NOT EXISTS codes_owner ON codes(owner_hash);
CREATE INDEX IF NOT EXISTS codes_redeemed_license ON codes(redeemed_license) WHERE redeemed_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS previews (
    id TEXT PRIMARY KEY, code_id TEXT NOT NULL, device TEXT NOT NULL,
    license_id TEXT NOT NULL, revision INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    replaces_license_id TEXT NOT NULL DEFAULT '',
    replaces_revision INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(code_id) REFERENCES codes(id)
);
CREATE INDEX IF NOT EXISTS previews_expiry ON previews(expires_at);
CREATE TABLE IF NOT EXISTS trials (
    kind TEXT NOT NULL, identity_hash TEXT NOT NULL, license_id TEXT NOT NULL,
    PRIMARY KEY(kind, identity_hash), FOREIGN KEY(license_id) REFERENCES licenses(id)
);
CREATE TABLE IF NOT EXISTS nonces (
    device TEXT NOT NULL, nonce TEXT NOT NULL, expires_at INTEGER NOT NULL,
    PRIMARY KEY(device, nonce)
);
CREATE INDEX IF NOT EXISTS nonces_expiry ON nonces(expires_at);
CREATE TABLE IF NOT EXISTS rate_limits (
    peer_hash TEXT PRIMARY KEY, tokens REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS service_faults (
    day INTEGER NOT NULL, category TEXT NOT NULL, total INTEGER NOT NULL,
    PRIMARY KEY(day,category)
);
CREATE TABLE IF NOT EXISTS free_image_usage (
    license_id TEXT NOT NULL, period TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL,
    PRIMARY KEY(license_id, period),
    FOREIGN KEY(license_id) REFERENCES licenses(id)
);
CREATE INDEX IF NOT EXISTS rate_limits_expiry ON rate_limits(updated_at);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, happened_at INTEGER NOT NULL,
    actor TEXT NOT NULL, event TEXT NOT NULL, object_id TEXT NOT NULL,
    details TEXT NOT NULL
);
"""

# Successful purchases and operator credits fund migrations. Trial operations never enter it.
# Historical overuse cannot become debt against a later purchase. Replay the
# balance with a zero floor; for same-second records, credits precede migrations.
_MIGRATION_LEDGER = """
WITH migration_events AS (
""" + PURCHASES + """
    UNION ALL SELECT reference_hash,happened_at,license_id,amount FROM service_credits WHERE kind='migration'
    UNION ALL SELECT id,redeemed_at,redeemed_license,-1 FROM codes
        WHERE redeemed_at IS NOT NULL AND mode='migration' AND plan<>'trial'
), migration_balances AS (
    SELECT license_id,delta,SUM(delta) OVER (
        PARTITION BY license_id ORDER BY redeemed_at,CASE WHEN delta>0 THEN 0 ELSE 1 END,id
        ROWS UNBOUNDED PRECEDING
    ) AS balance FROM migration_events
)
SELECT license_id,SUM(CASE WHEN delta>0 THEN delta ELSE 0 END) AS migration_total,
       SUM(CASE WHEN delta<0 THEN 1 ELSE 0 END) AS migration_used,
       SUM(delta)-MIN(0,MIN(balance)) AS migration_remaining
FROM migration_balances GROUP BY license_id
"""

_LICENSE_QUOTA_SELECT = """
SELECT l.*,COALESCE(q.migration_total,0) AS migration_total,
       COALESCE(q.migration_used,0) AS migration_used,
       COALESCE(q.migration_remaining,0) AS migration_remaining
FROM licenses l LEFT JOIN (
""" + _MIGRATION_LEDGER + ") q ON q.license_id=l.id"

_HISTORY_SELECT = """
SELECT c.id,c.digest,c.owner_hash,c.reference_hash,c.encrypted_payload,c.plan,c.mode,c.target_id,c.rebind_credits,
       c.target_device,c.reset_account,c.issued_at,c.redeem_by,c.revoked_at,c.redeemed_at,
       c.redeemed_license,c.redeemed_device,l.status AS linked_status,l.valid_until,l.account,l.device,l.plan AS license_plan,
       l.encrypted_note AS license_note,
       l.migration_total,l.migration_used,l.migration_remaining,
       CASE WHEN c.redeemed_at IS NOT NULL THEN 'redeemed'
            WHEN c.revoked_at IS NOT NULL THEN 'revoked'
            WHEN c.redeem_by<=? THEN 'expired' ELSE 'unredeemed' END AS status
FROM codes c LEFT JOIN (
""" + _LICENSE_QUOTA_SELECT + ") l ON l.id=COALESCE(c.redeemed_license,c.target_id)"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _text(value: object, *, limit: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise LicenseError("invalid_data", "请求参数无效。")
    return value.strip()


def code_digest(value: object) -> str:
    value = _text(value)
    normalized = re.sub(r"[-\s]", "", value).upper()
    if not _CODE.fullmatch(normalized):
        raise LicenseError("code_unavailable", "激活码无效或不适用于当前设备。")
    return _hash(normalized)


def _owner(value: str) -> str:
    return _hash(_text(value).casefold())


def _validate_body(body: dict, required: set[str], optional: set[str] | None = None) -> None:
    if not required <= body.keys() or body.keys() - required - (optional or set()):
        raise LicenseError("invalid_data", "请求参数无效。")


class LicenseStore(RecordsMixin, RebindingMixin):
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1, 2, 3, 4, 5}:
                raise ValueError("Unsupported activation database schema")
            if version == 1:
                db.execute("ALTER TABLE codes ADD COLUMN redeemed_replaces_id TEXT REFERENCES licenses(id)")
                db.execute("ALTER TABLE previews ADD COLUMN replaces_license_id TEXT NOT NULL DEFAULT ''")
                db.execute("ALTER TABLE previews ADD COLUMN replaces_revision INTEGER NOT NULL DEFAULT 0")
            # Execute individually: executescript would commit before the schema
            # and version change, exposing a half-upgraded database to workers.
            for statement in (_SCHEMA + REBINDING_SCHEMA).split(";"):
                if statement.strip():
                    db.execute(statement)
            if "encrypted_payload" not in {row[1] for row in db.execute("PRAGMA table_info(codes)")}:
                db.execute("ALTER TABLE codes ADD COLUMN encrypted_payload TEXT NOT NULL DEFAULT ''")
            for table, name, definition in (
                ("codes", "rebind_credits", "INTEGER NOT NULL DEFAULT 0"),
                ("licenses", "encrypted_note", "TEXT NOT NULL DEFAULT ''"),
                ("rebindings", "extra_used", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            if version < 5:
                self._preserve_plan_credits(db)
            db.execute("PRAGMA user_version=5")
            db.execute("COMMIT")

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    @staticmethod
    def _audit(db, now: int, actor: str, event: str, object_id: str, **details) -> None:
        db.execute(
            "INSERT INTO audit(happened_at,actor,event,object_id,details) VALUES(?,?,?,?,?)",
            (now, actor, event, object_id, json.dumps(details, ensure_ascii=False)),
        )

    @staticmethod
    def _license(db, license_id: str):
        record = db.execute("SELECT * FROM licenses WHERE id=?", (license_id,)).fetchone()
        if record is None:
            raise LicenseError("license_unavailable", "当前设备没有可用的该项授权。")
        return record

    @staticmethod
    def _migration_quota(db, license_id: str) -> dict[str, int]:
        row = db.execute("SELECT migration_total,migration_used,migration_remaining FROM ("
                         + _LICENSE_QUOTA_SELECT + ") WHERE id=?", (license_id,)).fetchone()
        if row is None:
            raise LicenseError("license_unavailable", "当前设备没有可用的该项授权。")
        return dict(row)

    @classmethod
    def _require_migration_quota(cls, db, target) -> None:
        if target["plan"] in MIGRATION_CREDITS and cls._migration_quota(db, target["id"])["migration_remaining"] <= 0:
            raise LicenseError("code_unavailable", "换电脑次数已用完，请续费增加换电脑次数后再办理迁移。")

    def migration_quota(self, license_id: str) -> dict[str, int]:
        with self.connection() as db:
            return self._migration_quota(db, _text(license_id))

    @classmethod
    def _owned(cls, db, license_id: str, device: str):
        record = cls._license(db, license_id)
        if record["device"] != device:
            raise LicenseError("license_unavailable", "当前设备没有可用的该项授权。")
        return record

    @staticmethod
    def _active(record) -> None:
        if record["status"] != "active":
            raise LicenseError("license_revoked", "授权已停用，请联系管理员处理。")

    @staticmethod
    def _account_available(db, account_hash: str, license_id: str, now: int) -> None:
        if account_hash and db.execute(
            "SELECT 1 FROM licenses WHERE account_hash=? AND id<>? AND status='active' AND valid_until>?",
            (account_hash, license_id, now),
        ).fetchone():
            raise LicenseError("account_unavailable", "该机器人账号已关联其他有效授权。")

    @staticmethod
    def _trial(db, kind: str, identity_hash: str, license_id: str = "") -> None:
        found = db.execute(
            "SELECT license_id FROM trials WHERE kind=? AND identity_hash=?",
            (kind, identity_hash),
        ).fetchone()
        if found and found["license_id"] != license_id:
            raise LicenseError("trial_used", "该客户、设备或机器人账号已经使用过试用。")

    @classmethod
    def _remember_trial(cls, db, kind: str, identity_hash: str, license_id: str) -> None:
        cls._trial(db, kind, identity_hash, license_id)
        db.execute("INSERT OR IGNORE INTO trials VALUES(?,?,?)", (kind, identity_hash, license_id))

    @staticmethod
    def _machine_hash(machine_id: object) -> str:
        if not isinstance(machine_id, str) or not _FINGERPRINT.fullmatch(machine_id):
            raise LicenseError("device_identity_required", "领取试用需要设备身份，请更新管理器后重试。")
        return _hash(machine_id)

    @classmethod
    def _trial_request(cls, body: dict) -> tuple[str, str, str]:
        _validate_body(body, {"account", "machine_id"})
        machine_hash = cls._machine_hash(body["machine_id"])
        account = _text(body["account"])
        if not ACCOUNT_PATTERN.fullmatch(account):
            raise LicenseError("invalid_account", "机器人账号格式无效。")
        return account, _hash(account.casefold()), machine_hash

    @classmethod
    def _trial_context(cls, db, device: str, machine_hash: str, account_hash: str, now: int):
        if db.execute(
            "SELECT 1 FROM licenses WHERE plan<>'trial' AND status='active' AND valid_until>? "
            "AND (device=? OR account_hash=?) LIMIT 1", (now, device, account_hash),
        ).fetchone():
            return "paid", None
        identities = (("machine", machine_hash), ("device", device),
                      ("account", account_hash), ("owner", account_hash))
        matches = {}
        for kind, identity in identities:
            row = db.execute("SELECT license_id FROM trials WHERE kind=? AND identity_hash=?",
                             (kind, identity)).fetchone()
            if row:
                matches[kind] = row["license_id"]
        # The original device may attach a stable-machine history to a legacy
        # trial already bound to this account, without extending its deadline.
        target = matches.get("machine")
        if not target and matches.get("device") and not db.execute(
            "SELECT 1 FROM trials WHERE kind='machine' AND license_id=? LIMIT 1", (matches["device"],),
        ).fetchone():
            target = matches["device"]
        if target and matches.get("account") == target and set(matches.values()) == {target}:
            record = cls._license(db, target)
            if record["plan"] == "trial" and record["account_hash"] == account_hash:
                if record["valid_until"] <= now:
                    return "ended", record
                # An administrator's explicit migration owns recovery from then
                # on. Old physical history cannot rotate the signed key back.
                migrated = db.execute(
                    "SELECT 1 FROM codes WHERE mode='migration' AND redeemed_license=? "
                    "AND redeemed_at IS NOT NULL LIMIT 1", (target,),
                ).fetchone()
                if record["status"] == "active" and not migrated:
                    return "active", record
        if matches.get("account"):
            record = cls._license(db, matches["account"])
            if record["plan"] == "trial" and record["valid_until"] <= now:
                return "ended", None
        return ("used", None) if matches else ("eligible", None)

    def trial_status(self, device: str, body: dict, now: int) -> dict:
        account, account_hash, machine_hash = self._trial_request(body)
        with self.connection() as db:
            status, record = self._trial_context(db, device, machine_hash, account_hash, now)
            deadline = record["valid_until"] if record else 0
            return {"state": status, "eligible": status == "eligible",
                    "recoverable": status == "active", "account": account,
                    "valid_until": deadline, "remaining_seconds": max(0, deadline - now)}

    def claim_trial(
        self, device: str, public_key: str, body: dict, now: int, *,
        legacy_client: bool = False, trial_seconds: int | None = None,
    ) -> dict:
        account, account_hash, machine_hash = self._trial_request(body)
        allowed_seconds = (
            trial_seconds
            if trial_seconds is not None
            else (LEGACY_TRIAL_SECONDS if legacy_client else PLANS["trial"]["seconds"])
        )
        with self.connection(write=True) as db:
            status, original = self._trial_context(db, device, machine_hash, account_hash, now)
            if status == "paid":
                raise LicenseError("active_license_conflict", "已有有效付费授权，不能领取试用。")
            if status not in {"eligible", "active"}:
                raise LicenseError("trial_used", "此设备或微信账号已使用过试用，请购买正式授权。")
            if original:
                if original["valid_until"] > now + allowed_seconds:
                    raise LicenseError("device_identity_required", "请更新管理器后恢复当前免费试用。")
                license_id = original["id"]
                # Reinstall recovery on the same machine/account rotates the
                # signing identity, never the grant or its original deadline.
                if original["device"] != device or original["public_key"] != public_key:
                    db.execute("UPDATE licenses SET device=?,public_key=?,revision=revision+1 WHERE id=?",
                               (device, public_key, license_id))
            else:
                license_id = self._apply_grant(db, {"mode": "new", "plan": "trial",
                                                   "owner_hash": account_hash}, None,
                                               device, public_key, now,
                                               legacy_trial=legacy_client,
                                               trial_seconds=allowed_seconds)
                self._bind_account(db, device, license_id, account, account_hash, now)
            self._remember_trial(db, "machine", machine_hash, license_id)
            self._remember_trial(db, "device", device, license_id)
            self._audit(db, now, device, "recover_trial" if original else "claim_trial", license_id)
            return dict(self._license(db, license_id))

    def accept_nonce(self, device: str, nonce: str, now: int) -> None:
        # Retain beyond the complete +/- 300 second request acceptance window.
        with self.connection(write=True) as db:
            db.execute("DELETE FROM nonces WHERE expires_at<?", (now,))
            try:
                db.execute("INSERT INTO nonces VALUES(?,?,?)", (device, nonce, now + 601))
            except sqlite3.IntegrityError as exc:
                raise LicenseError("request_replayed", "请求已经处理，请重新发起验证。") from exc

    def allow_peer(
        self, peer: str, now: float, *, requests: int = 120, period: int = 60,
        max_peers: int = 4096,
    ) -> bool:
        """A durable token bucket, including across service restarts/workers."""
        peer_hash = _hash(peer)
        with self.connection(write=True) as db:
            db.execute("DELETE FROM rate_limits WHERE updated_at<?", (now - period,))
            bucket = db.execute("SELECT * FROM rate_limits WHERE peer_hash=?", (peer_hash,)).fetchone()
            if bucket is None:
                if db.execute("SELECT COUNT(*) FROM rate_limits").fetchone()[0] >= max_peers:
                    return False
                tokens = float(requests)
            else:
                tokens = min(requests, bucket["tokens"] + max(0, now - bucket["updated_at"]) * requests / period)
            allowed = tokens >= 1
            db.execute(
                "INSERT INTO rate_limits VALUES(?,?,?) ON CONFLICT(peer_hash) DO UPDATE "
                "SET tokens=excluded.tokens,updated_at=excluded.updated_at",
                (peer_hash, tokens - 1 if allowed else tokens, now),
            )
            return allowed

    def issue_code(
        self, *, owner_ref: str = "", reference: str, now: int, plan: str | None = None,
        mode: str = "new", license_id: str = "", target_device: str = "",
        reset_account: bool = False, redeem_by: int | None = None, actor: str = "admin",
        rebind_credits: int = 0, note: str = "",
    ) -> dict:
        reference_hash = _hash(_text(reference))
        redeem_by = now + 30 * 86400 if redeem_by is None else redeem_by
        if mode not in CODE_MODES | CARD_MODES or type(redeem_by) is not int or redeem_by <= now:
            raise LicenseError("invalid_data", "激活码用途或兑换期限无效。")
        if (type(rebind_credits) is not int or (not 1 <= rebind_credits <= 1000 if mode == "rebind_credit" else rebind_credits != 0)
                or not isinstance(note, str) or len(note) > 256):
            raise LicenseError("invalid_data", "换绑次数须为 1 至 1000 的整数，备注最多 256 字。")
        if target_device and not _FINGERPRINT.fullmatch(target_device):
            raise LicenseError("invalid_data", "目标设备指纹无效。")
        with self.connection(write=True) as db:
            if not owner_ref and (mode in CARD_MODES or mode in {"migration", "recovery"}):
                existing = self._license(db, _text(license_id)) if mode not in CARD_MODES else None
                owner_ref = "auto:" + secrets.token_hex(16)
                owner_hash = existing["owner_hash"] if existing else _owner(owner_ref)
            else:
                owner_hash = _owner(owner_ref)
            target = self._issuance_target(
                db, mode, owner_hash, license_id, target_device, reset_account,
            )
            plan = "month" if mode == "rebind_credit" else plan or (target["plan"] if target else "")
            if plan not in PLANS or (mode in {"renewal", "duration"} and plan == "trial"):
                raise LicenseError("invalid_data", "请选择有效套餐，试用不能用于续期。")
            if mode in {"recovery", "migration"} and plan != target["plan"]:
                raise LicenseError("invalid_data", "补领或迁移不能修改原套餐。")
            if plan == "trial" and mode == "new":
                self._trial(db, "owner", owner_hash)
            if db.execute("SELECT 1 FROM codes WHERE reference_hash=?", (reference_hash,)).fetchone():
                raise LicenseError("reference_used", "该人工业务编号已经发过码，请查询原记录。")
            encoded = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
            code = "WRB-" + "-".join(encoded[i:i + 8] for i in range(0, len(encoded), 8))
            code_id = secrets.token_hex(16)
            key = self._history_key(db, create=True)
            encrypted = encrypt_payload(key, code_id, code=code, owner_ref=_text(owner_ref),
                                        reference=_text(reference), note=note.strip())
            db.execute(
                "INSERT INTO codes(id,digest,reference_hash,owner_hash,plan,mode,target_id,"
                "target_device,target_revision,reset_account,issued_at,redeem_by,encrypted_payload,rebind_credits) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (code_id, code_digest(code), reference_hash, owner_hash, plan, mode,
                 license_id or None, target_device,
                 target["revision"] if mode == "migration" else None,
                 int(reset_account), now, redeem_by, encrypted, rebind_credits),
            )
            self._audit(db, now, actor, "issue_code", code_id, mode=mode, plan=plan,
                        license_id=license_id, target_device=target_device)
        return {"code_id": code_id, "code": code, "plan": plan, "mode": mode,
                "license_id": license_id, "redeem_by": redeem_by}

    def issue_codes_batch(
        self, *, reference: str, quantity: int, now: int, plan: str | None = None,
        mode: str = "duration", redeem_by: int | None = None, actor: str = "admin",
        rebind_credits: int = 0, note: str = "",
    ) -> list[dict]:
        if type(quantity) is not int or not 1 <= quantity <= MAX_BATCH_SIZE:
            raise LicenseError("invalid_data", f"生成数量须为 1 至 {MAX_BATCH_SIZE} 的整数。")
        if mode not in CARD_MODES:
            raise LicenseError("invalid_data", "仅时长激活码和微信换绑次数码支持批量生成。")
        base_reference = _text(reference, limit=120)
        redeem_by = now + 30 * 86400 if redeem_by is None else redeem_by
        if type(redeem_by) is not int or redeem_by <= now:
            raise LicenseError("invalid_data", "激活码用途或兑换期限无效。")
        if (type(rebind_credits) is not int
                or (not 1 <= rebind_credits <= 1000 if mode == "rebind_credit" else rebind_credits != 0)
                or not isinstance(note, str) or len(note) > 256):
            raise LicenseError("invalid_data", "换绑次数须为 1 至 1000 的整数，备注最多 256 字。")
        resolved_plan = "month" if mode == "rebind_credit" else (plan or "")
        if resolved_plan not in PLANS or (mode == "duration" and resolved_plan == "trial"):
            raise LicenseError("invalid_data", "请选择有效套餐，试用不能用于续期。")
        item_references = [base_reference] if quantity == 1 else [
            f"{base_reference}-{index:03d}" for index in range(1, quantity + 1)
        ]
        check_hashes = [_hash(base_reference), *(_hash(item) for item in item_references)]
        cleaned_note = note.strip()
        results: list[dict] = []
        with self.connection(write=True) as db:
            placeholders = ",".join("?" for _ in check_hashes)
            if db.execute(f"SELECT 1 FROM codes WHERE reference_hash IN ({placeholders}) LIMIT 1", check_hashes).fetchone():
                raise LicenseError("reference_used", "该人工业务编号已经发过码，请查询原记录。")
            key = self._history_key(db, create=True)
            for item_reference in item_references:
                owner_ref = "auto:" + secrets.token_hex(16)
                owner_hash = _owner(owner_ref)
                encoded = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
                code = "WRB-" + "-".join(encoded[i:i + 8] for i in range(0, len(encoded), 8))
                code_id = secrets.token_hex(16)
                encrypted = encrypt_payload(
                    key, code_id, code=code, owner_ref=owner_ref,
                    reference=item_reference, note=cleaned_note,
                )
                db.execute(
                    "INSERT INTO codes(id,digest,reference_hash,owner_hash,plan,mode,target_id,"
                    "target_device,target_revision,reset_account,issued_at,redeem_by,encrypted_payload,rebind_credits) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (code_id, code_digest(code), _hash(item_reference), owner_hash, resolved_plan, mode,
                     None, "", None, 0, now, redeem_by, encrypted, rebind_credits),
                )
                results.append({
                    "code_id": code_id, "code": code, "plan": resolved_plan, "mode": mode,
                    "reference": item_reference, "license_id": "", "redeem_by": redeem_by,
                })
            self._audit(
                db, now, actor, "issue_code_batch" if quantity > 1 else "issue_code",
                base_reference if quantity > 1 else results[0]["code_id"],
                mode=mode, plan=resolved_plan, quantity=quantity, rebind_credits=rebind_credits,
            )
        return results

    @classmethod
    def _issuance_target(cls, db, mode, owner_hash, license_id, target_device, reset_account):
        if mode == "new" or mode in CARD_MODES:
            if license_id or target_device or reset_account:
                raise LicenseError("invalid_data", "新开通码不能指定已有授权或迁移参数。")
            return None
        target = cls._license(db, _text(license_id))
        cls._active(target)
        if target["owner_hash"] != owner_hash:
            raise LicenseError("owner_mismatch", "客户参考号与原授权不符。")
        if mode == "migration":
            if not target_device:
                raise LicenseError("invalid_data", "迁移必须提供已核实的新设备指纹。")
            cls._require_migration_quota(db, target)
        elif target_device or reset_account:
            raise LicenseError("invalid_data", "只有迁移码可以修改设备或机器人绑定。")
        return target

    @classmethod
    def _card_context(cls, db, code: dict, device: str, supplied_id: str, now: int):
        mode = code["mode"]
        if supplied_id:
            target = cls._owned(db, supplied_id, device)
            cls._active(target)
        else:
            candidates = db.execute("SELECT * FROM licenses WHERE device=? AND status='active'", (device,)).fetchall()
            if len(candidates) > 1:
                raise LicenseError("license_ambiguous", "本机有多份授权，请先恢复要充值的授权，或联系管理员核实。")
            target = candidates[0] if candidates else None
            # Revoked authorizations cannot receive rebind-credit top-ups, while
            # a new paid duration card opens an independent license from now.
            if (
                target is None
                and mode != "duration"
                and db.execute("SELECT 1 FROM licenses WHERE device=?", (device,)).fetchone()
            ):
                raise LicenseError("license_revoked", "本机原授权已停用，请联系管理员核实。")
        if mode == "rebind_credit" and (target is None or target["plan"] == "trial"):
            raise LicenseError("paid_license_required", "次数码需要已有付费授权，请先兑换月卡或年卡。")
        if mode == "duration" and target and target["account_hash"]:
            cls._account_available(db, target["account_hash"], target["id"], now)
        return {**code, "source_mode": mode,
                "mode": ("renewal" if target else "new") if mode == "duration" else mode,
                "plan": target["plan"] if mode == "rebind_credit" else code["plan"]}, target, False

    @classmethod
    def _code_context(cls, db, digest: str, device: str, now: int, supplied_id: str = ""):
        code = db.execute("SELECT * FROM codes WHERE digest=?", (digest,)).fetchone()
        unavailable = LicenseError("code_unavailable", "激活码无效或不适用于当前设备。")
        if code is None or code["revoked_at"] is not None:
            raise unavailable
        code = dict(code)
        if code["redeemed_at"] is not None:
            record = cls._license(db, code["redeemed_license"])
            if code["redeemed_device"] != device or record["device"] != device:
                raise unavailable
            cls._active(record)
            if code["mode"] == "duration":
                code = {**code, "source_mode": "duration", "mode": "renewal" if code["target_id"] else "new"}
            return code, record, True
        if code["redeem_by"] <= now:
            raise LicenseError("code_expired", "激活码已超过兑换期限，请联系管理员。")
        if code["mode"] in CARD_MODES:
            return cls._card_context(db, code, device, supplied_id, now)
        target = cls._license(db, code["target_id"]) if code["target_id"] else None
        if target:
            expected = code["target_device"] if code["mode"] == "migration" else target["device"]
            if device != expected or target["owner_hash"] != code["owner_hash"]:
                raise unavailable
            cls._active(target)
            if code["mode"] == "migration" and code["target_revision"] != target["revision"]:
                raise LicenseError("code_stale", "原授权已变更，请联系管理员重新核实迁移。")
            if code["mode"] == "migration":
                cls._require_migration_quota(db, target)
            if code["mode"] == "renewal":
                cls._account_available(db, target["account_hash"], target["id"], now)
        if code["plan"] == "trial":
            license_id = target["id"] if target else ""
            cls._trial(db, "owner", code["owner_hash"], license_id)
            cls._trial(db, "device", device, license_id)
        return code, target, False

    @classmethod
    def _replacement(cls, db, code, target, device, supplied_id, now, *, redeemed=False):
        if not supplied_id or (target is not None and supplied_id == target["id"]):
            return None
        unavailable = LicenseError("code_unavailable", "激活码无效或不适用于当前设备。")
        if code["mode"] != "migration" or code["target_device"] != device or target is None:
            raise unavailable
        # A lost response may leave the replaced, now revoked ID in the cache.
        # Only the exact replacement committed with this code may recover it.
        if redeemed and code["redeemed_replaces_id"] != supplied_id:
            raise unavailable
        record = db.execute("SELECT * FROM licenses WHERE id=?", (supplied_id,)).fetchone()
        if record is None or record["device"] != device or record["owner_hash"] != target["owner_hash"]:
            raise unavailable
        if not redeemed:
            cls._active(record)
            if record["plan"] != "trial" and record["valid_until"] > now:
                raise LicenseError("active_license_conflict", "本机已有有效付费授权，请联系管理员处理，不能直接替换。")
        return record

    @staticmethod
    def _effective_renewal_plan(target, code_plan: str, now: int) -> str:
        # Renewing an active yearly subscription with a monthly card extends its
        # duration and credits without downgrading the active yearly plan label.
        if target and target["valid_until"] > now and target["plan"] == "year" and code_plan == "month":
            return "year"
        return code_plan

    @staticmethod
    def _projected_until(code, target, already_redeemed: bool, now: int) -> int:
        if already_redeemed or code["mode"] in {"recovery", "migration", "rebind_credit"}:
            return target["valid_until"]
        if code["mode"] == "renewal" and target["valid_until"] > now:
            anchor = None if target["plan"] == "trial" else target["anchor_day"]
            return extend_period(target["valid_until"], code["plan"], anchor)
        return extend_period(now, code["plan"])

    def preview(self, device: str, body: dict, now: int) -> dict:
        _validate_body(body, {"code"}, {"license_id", "machine_id"})
        supplied_id = body.get("license_id", "")
        if not isinstance(supplied_id, str):
            raise LicenseError("invalid_data", "请求参数无效。")
        supplied_id = _text(supplied_id) if supplied_id else ""
        digest = code_digest(body["code"])
        with self.connection(write=True) as db:
            code, target, redeemed = self._code_context(db, digest, device, now, supplied_id)
            self._new_trial_machine(db, code, redeemed, body)
            replaced = self._replacement(db, code, target, device, supplied_id, now, redeemed=redeemed)
            preview_id = secrets.token_hex(16)
            # Keep completed previews for a day for lost-response recovery.
            db.execute("DELETE FROM previews WHERE expires_at<?", (now - 86400,))
            db.execute("INSERT INTO previews(id,code_id,device,license_id,revision,expires_at,"
                       "replaces_license_id,replaces_revision) VALUES(?,?,?,?,?,?,?,?)", (
                preview_id, code["id"], device, target["id"] if target else "",
                target["revision"] if target else 0, now + PREVIEW_SECONDS,
                replaced["id"] if replaced else "", replaced["revision"] if replaced else 0,
            ))
            message = "该码已兑换，将恢复原授权，不增加时长。" if redeemed else "确认后兑换激活码。"
            if replaced and not redeemed:
                message = "确认后将停用本机原试用或已到期授权，迁入原授权，到期时间不变。"
            if (
                not redeemed
                and code["mode"] == "renewal"
                and target
                and target["valid_until"] > now
                and target["plan"] == "year"
                and code["plan"] == "month"
            ):
                message += "当前年付未到期，兑换后保留年付套餐并顺延 1 个月有效期。"
            credits = self.preview_credits(db, code, target, redeemed, now)
            if not redeemed and code["mode"] == "migration" and target["plan"] in MIGRATION_CREDITS:
                remaining = credits["migration_before"]
                message += f"本次迁移成功后扣除 1 次换电脑次数，当前剩余 {remaining} 次；发码和预览不扣次数。"
            result = {
                **credits,
                "preview_id": preview_id, "expires_at": now + PREVIEW_SECONDS,
                "plan": target["plan"] if redeemed else code["plan"], "mode": code["mode"],
                "valid_until": self._projected_until(code, target, redeemed, now),
                "license_id": target["id"] if target else "", "already_redeemed": redeemed,
                "replaces_license_id": replaced["id"] if replaced else "", "message": message,
            }
            if target:
                result.update(account=target["account"], previous_valid_until=target["valid_until"])
            if code["mode"] == "rebind_credit":
                result["rebind_credits"] = code["rebind_credits"]
                result["message"] = ("该次数码已兑换，不重复增加次数。" if redeemed else
                    f'微信换绑次数增加 {code["rebind_credits"]} 次，套餐和到期时间不变。')
                if target["valid_until"] <= now:
                    result["message"] += "授权已到期，次数会保留，续费后才可换绑。"
            return result

    def redeem(self, device: str, public_key: str, body: dict, now: int) -> dict:
        _validate_body(body, {"code", "preview_id"}, {"machine_id"})
        preview_id = _text(body["preview_id"])
        digest = code_digest(body["code"])
        with self.connection(write=True) as db:
            preview = db.execute("SELECT * FROM previews WHERE id=?", (preview_id,)).fetchone()
            if not preview or preview["device"] != device:
                raise LicenseError("preview_required", "请先预览激活码并确认兑换内容。")
            code, target, redeemed = self._code_context(db, digest, device, now, preview["license_id"])
            machine_hash = self._new_trial_machine(db, code, redeemed, body)
            if not preview or preview["device"] != device or preview["code_id"] != code["id"]:
                raise LicenseError("preview_required", "请先预览激活码并确认兑换内容。")
            replaced = self._replacement(
                db, code, target, device, preview["replaces_license_id"], now, redeemed=redeemed,
            )
            if redeemed:
                return dict(target)
            revision = target["revision"] if target else 0
            target_id = target["id"] if target else ""
            if (preview["expires_at"] <= now or preview["revision"] != revision
                    or preview["license_id"] != target_id
                    or preview["replaces_revision"] != (replaced["revision"] if replaced else 0)):
                raise LicenseError("preview_stale", "预览已过期或授权已变更，请重新预览后确认。")
            if replaced:
                db.execute("UPDATE licenses SET status='revoked',revision=revision+1 WHERE id=?", (replaced["id"],))
                self._audit(db, now, device, "replace_license", replaced["id"],
                            migrated_license_id=target_id, code_id=code["id"])
            license_id = self._apply_grant(db, code, target, device, public_key, now)
            if code.get("source_mode") in CARD_MODES:
                owner_hash = self._license(db, license_id)["owner_hash"]
                db.execute("UPDATE codes SET owner_hash=?,target_id=? WHERE id=?",
                           (owner_hash, target["id"] if target else None, code["id"]))
            if machine_hash:
                self._remember_trial(db, "machine", machine_hash, license_id)
            db.execute(
                "UPDATE codes SET redeemed_at=?,redeemed_license=?,redeemed_device=?,redeemed_replaces_id=? WHERE id=?",
                (now, license_id, device, replaced["id"] if replaced else None, code["id"]),
            )
            self._audit(db, now, device, "redeem", license_id, code_id=code["id"], mode=code["mode"])
            return dict(self._license(db, license_id))

    @classmethod
    def _new_trial_machine(cls, db, code, redeemed: bool, body: dict) -> str:
        if code["plan"] != "trial" or code["mode"] != "new" or redeemed:
            return ""
        machine_hash = cls._machine_hash(body.get("machine_id"))
        cls._trial(db, "machine", machine_hash)
        return machine_hash

    @classmethod
    def _apply_grant(
        cls, db, code, target, device: str, public_key: str, now: int, *,
        legacy_trial: bool = False, trial_seconds: int | None = None,
    ) -> str:
        mode = code["mode"]
        if mode == "new" and code["plan"] == "trial" and trial_seconds is not None:
            until = now + trial_seconds
        elif legacy_trial:
            until = now + LEGACY_TRIAL_SECONDS
        else:
            until = cls._projected_until(code, target, False, now)
        anchor = datetime.fromtimestamp(now, ZoneInfo("Asia/Shanghai")).day
        if mode == "new":
            license_id = secrets.token_hex(16)
            db.execute(
                "INSERT INTO licenses(id,owner_hash,device,public_key,plan,valid_until,anchor_day,"
                "revision,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (license_id, code["owner_hash"], device, public_key, code["plan"], until, anchor, 1, now),
            )
        else:
            license_id = target["id"]
            if mode == "renewal":
                if target["valid_until"] > now:
                    anchor = (datetime.fromtimestamp(target["valid_until"], ZoneInfo("Asia/Shanghai")).day
                              if target["plan"] == "trial" else target["anchor_day"])
                effective_plan = cls._effective_renewal_plan(target, code["plan"], now)
                db.execute(
                    "UPDATE licenses SET plan=?,valid_until=?,anchor_day=?,revision=revision+1 WHERE id=?",
                    (effective_plan, until, anchor, license_id),
                )
            elif mode == "migration":
                if code["reset_account"] and target["account"] and target["plan"] != "trial":
                    cls._record_rebinding(db, target, "", device, now)
                account = "" if code["reset_account"] else target["account"]
                account_hash = "" if code["reset_account"] else target["account_hash"]
                db.execute(
                    "UPDATE licenses SET device=?,public_key=?,account=?,account_hash=?,revision=revision+1 WHERE id=?",
                    (device, public_key, account, account_hash, license_id),
                )
            elif mode == "rebind_credit":
                db.execute("UPDATE licenses SET revision=revision+1 WHERE id=?", (license_id,))
        if code["plan"] == "trial":
            cls._remember_trial(db, "owner", code["owner_hash"], license_id)
            cls._remember_trial(db, "device", device, license_id)
        return license_id

    def refresh(self, device: str, body: dict, now: int) -> dict:
        _validate_body(body, {"license_id"})
        with self.connection() as db:
            # Signed expired/revoked records let clients display the true reason.
            return dict(self._owned(db, _text(body["license_id"]), device))

    def free_image_usage(self, license_id: str, period: str) -> int:
        with self.connection() as db:
            row = db.execute(
                "SELECT used FROM free_image_usage WHERE license_id=? AND period=?",
                (license_id, period),
            ).fetchone()
            return int(row["used"]) if row else 0

    def reserve_free_image(self, license_id: str, period: str, limit: int, now: int) -> dict[str, int | str]:
        with self.connection(write=True) as db:
            row = db.execute(
                "SELECT used FROM free_image_usage WHERE license_id=? AND period=?",
                (license_id, period),
            ).fetchone()
            used = int(row["used"]) if row else 0
            if limit <= 0 or used >= limit:
                raise LicenseError(
                    "image_quota_exhausted",
                    f"本月免费生图额度已用完（{used}/{limit} 张），下月 1 日重置，或可配置自备生图模型。",
                )
            new_used = used + 1
            db.execute(
                "INSERT INTO free_image_usage(license_id,period,used,updated_at) VALUES(?,?,1,?) "
                "ON CONFLICT(license_id,period) DO UPDATE SET used=used+1,updated_at=excluded.updated_at",
                (license_id, period, now),
            )
            return {
                "period": period,
                "used": new_used,
                "limit": limit,
                "remaining": max(0, limit - new_used),
            }

    def refund_free_image(self, license_id: str, period: str, now: int) -> None:
        with self.connection(write=True) as db:
            db.execute(
                "UPDATE free_image_usage SET used=MAX(0,used-1),updated_at=? "
                "WHERE license_id=? AND period=? AND used>0",
                (now, license_id, period),
            )

    def bind(self, device: str, body: dict, now: int) -> dict:
        _validate_body(body, {"license_id", "account"})
        account = _text(body["account"])
        if not ACCOUNT_PATTERN.fullmatch(account):
            raise LicenseError("invalid_account", "机器人账号格式无效。")
        account_hash = _hash(account.casefold())
        with self.connection(write=True) as db:
            return self._bind_account(db, device, _text(body["license_id"]), account, account_hash, now)

    @classmethod
    def _bind_account(cls, db, device: str, license_id: str, account: str, account_hash: str, now: int) -> dict:
        record = cls._owned(db, license_id, device)
        cls._active(record)
        if record["account"] == account:
            return dict(record)
        if record["account"]:
            raise LicenseError("account_bound", "该授权已绑定机器人账号，换绑请联系管理员。")
        if record["valid_until"] <= now:
            raise LicenseError("subscription_expired", "订阅已到期，请续期后再绑定机器人账号。")
        cls._account_available(db, account_hash, record["id"], now)
        if record["plan"] == "trial":
            cls._remember_trial(db, "account", account_hash, record["id"])
        db.execute(
            "UPDATE licenses SET account=?,account_hash=?,revision=revision+1 WHERE id=?",
            (account, account_hash, record["id"]),
        )
        cls._audit(db, now, device, "bind", record["id"])
        return dict(cls._license(db, record["id"]))

    def revoke(self, *, now: int, license_id: str = "", code_id: str = "", actor: str = "admin") -> dict:
        if bool(license_id) == bool(code_id):
            raise LicenseError("invalid_data", "请选择一个授权编号或未兑换的码编号。")
        with self.connection(write=True) as db:
            if license_id:
                record = self._license(db, license_id)
                if record["status"] != "revoked":
                    db.execute("UPDATE licenses SET status='revoked',revision=revision+1 WHERE id=?", (license_id,))
                    self._audit(db, now, actor, "revoke_license", license_id)
            else:
                code = db.execute("SELECT * FROM codes WHERE id=?", (code_id,)).fetchone()
                if code is None or code["redeemed_at"] is not None:
                    raise LicenseError("code_unavailable", "码不存在或已兑换；已兑换权益请按授权编号停用。")
                if code["revoked_at"] is None:
                    db.execute("UPDATE codes SET revoked_at=? WHERE id=?", (now, code_id))
                    self._audit(db, now, actor, "revoke_code", code_id)
        return {"license_id": license_id, "code_id": code_id, "status": "revoked"}



def lease_payload(record: dict, request_nonce: str, now: int) -> dict:
    return {
        "schema_version": 1, "audience": "wechatrebot", "license_id": record["id"],
        "device": record["device"], "account": record["account"], "plan": record["plan"],
        "status": record["status"], "issued_at": now,
        "lease_until": min(now + MAX_LEASE_SECONDS, record["valid_until"]),
        "valid_until": record["valid_until"], "revision": record["revision"],
        "request_nonce": request_nonce,
    }
