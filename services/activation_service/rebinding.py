"""Device-owned account changes with a persistent, transaction-scoped quota."""

from __future__ import annotations

from wechatrebot_manager.licensing.protocol import ACCOUNT_PATTERN, LicenseError


PLAN_CREDITS = {"month": 1, "year": 10}
# Both ledgers receive the same successful purchases. Their debits are independent.
PURCHASES = """
SELECT c.id,c.redeemed_at,c.redeemed_license AS license_id,credits.amount AS delta
FROM codes c JOIN (
""" + " UNION ALL ".join(f"SELECT '{plan}' AS plan,{amount} AS amount" for plan, amount in PLAN_CREDITS.items()) + """
) credits ON credits.plan=c.plan
WHERE c.redeemed_at IS NOT NULL AND c.mode IN ('new','renewal','duration')
"""

REBINDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS service_credits (
    reference_hash TEXT PRIMARY KEY, license_id TEXT NOT NULL REFERENCES licenses(id),
    kind TEXT NOT NULL CHECK(kind IN ('rebind','migration')), amount INTEGER NOT NULL CHECK(amount BETWEEN 1 AND 100),
    reason TEXT NOT NULL, happened_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS service_credits_license ON service_credits(license_id,kind);
CREATE TABLE IF NOT EXISTS rebindings (
    id INTEGER PRIMARY KEY, license_id TEXT NOT NULL, device TEXT NOT NULL,
    old_account_hash TEXT NOT NULL, new_account_hash TEXT NOT NULL,
    previous_revision INTEGER NOT NULL, revision INTEGER NOT NULL,
    happened_at INTEGER NOT NULL, extra_used INTEGER NOT NULL DEFAULT 0,
    UNIQUE(license_id, revision), FOREIGN KEY(license_id) REFERENCES licenses(id)
);
CREATE INDEX IF NOT EXISTS rebindings_license ON rebindings(license_id);
"""


class RebindingMixin:
    @staticmethod
    def _preserve_plan_credits(db) -> None:
        # A paid license imported without redemption history still had a plan
        # allowance. Keep it across the first renewal, without inventing a sale.
        for plan, amount in PLAN_CREDITS.items():
            db.execute("""
                INSERT INTO service_credits(reference_hash,license_id,kind,amount,reason,happened_at)
                SELECT 'legacy:' || id,id,'rebind',?,'legacy',created_at FROM licenses
                WHERE plan=? AND id NOT IN (
                    SELECT license_id FROM (""" + PURCHASES + """) WHERE license_id IS NOT NULL
                ) ON CONFLICT(reference_hash) DO NOTHING
            """, (amount, plan))

    @staticmethod
    def _rebind_budget(db, record) -> dict:
        used, extra_used = db.execute(
            "SELECT COUNT(*),COALESCE(SUM(extra_used),0) FROM rebindings WHERE license_id=?", (record["id"],),
        ).fetchone()
        extra = db.execute(
            "SELECT COALESCE(SUM(rebind_credits),0) FROM codes "
            "WHERE mode='rebind_credit' AND redeemed_at IS NOT NULL AND redeemed_license=?", (record["id"],),
        ).fetchone()[0]
        legacy, support = db.execute(
            "SELECT COALESCE(SUM(amount) FILTER (WHERE reason='legacy'),0),"
            "COALESCE(SUM(amount) FILTER (WHERE reason<>'legacy'),0) "
            "FROM service_credits WHERE license_id=? AND kind='rebind'", (record["id"],),
        ).fetchone()
        extra += support
        base = legacy + db.execute("SELECT COALESCE(SUM(delta),0) FROM (" + PURCHASES + ") WHERE license_id=?",
                                   (record["id"],)).fetchone()[0]
        base_used = used - extra_used
        limit = (max(base, base_used) + extra) if extra else base
        return {"used": used, "limit": limit, "extra_next": base_used >= base}

    @classmethod
    def _binding_status(cls, db, record, now: int) -> dict:
        budget = cls._rebind_budget(db, record)
        used, limit = budget["used"], budget["limit"]
        remaining = max(0, limit - used)
        return {
            "license_id": record["id"], "account": record["account"],
            "plan": record["plan"], "revision": record["revision"],
            "rebind_limit": limit, "rebind_used": used, "rebind_remaining": remaining,
            "can_rebind": bool(record["status"] == "active" and record["valid_until"] > now
                               and record["account"] and remaining),
        }

    @classmethod
    def _require_rebind_budget(cls, db, record, now: int) -> dict:
        if record["valid_until"] <= now:
            raise LicenseError("subscription_expired", "订阅已到期，请续费后再换绑微信。")
        budget = cls._rebind_budget(db, record)
        if budget["used"] >= budget["limit"]:
            raise LicenseError("rebind_exhausted", "微信换绑次数已用完，可兑换次数码后再操作。")
        return budget

    @classmethod
    def _record_rebinding(cls, db, record, new_account_hash: str, device: str, now: int) -> None:
        budget = cls._require_rebind_budget(db, record, now)
        db.execute(
            "INSERT INTO rebindings(license_id,device,old_account_hash,new_account_hash,"
            "previous_revision,revision,happened_at,extra_used) VALUES(?,?,?,?,?,?,?,?)",
            (record["id"], device, record["account_hash"], new_account_hash,
             record["revision"], record["revision"] + 1, now, int(budget["extra_next"])),
        )

    def binding_status(self, device: str, body: dict, now: int) -> dict:
        from .store import _text, _validate_body

        _validate_body(body, {"license_id"})
        with self.connection() as db:
            # Keep account/revision and the history count in the same snapshot.
            db.execute("BEGIN")
            record = self._owned(db, _text(body["license_id"]), device)
            return {**self._binding_status(db, record, now), **self._migration_quota(db, record["id"])}

    def preview_credits(self, db, code, target, redeemed: bool, now: int) -> dict:
        wechat = self._binding_status(db, target, now)["rebind_remaining"] if target else 0
        computer = self._migration_quota(db, target["id"])["migration_remaining"] if target else 0
        after_wechat, after_computer = wechat, computer
        if not redeemed:
            if code["mode"] in {"new", "renewal"}:
                credit = PLAN_CREDITS.get(code["plan"], 0)
                after_wechat += credit
                after_computer += credit
            elif code["mode"] == "rebind_credit":
                after_wechat += code["rebind_credits"]
            elif code["mode"] == "migration" and target["plan"] in PLAN_CREDITS:
                after_computer -= 1
                if code["reset_account"] and target["account"]:
                    self._require_rebind_budget(db, target, now)
                    after_wechat -= 1
        return {"rebind_before": wechat, "rebind_after": after_wechat,
                "migration_before": computer, "migration_after": after_computer}

    def compensate(self, *, license_id: str, revision: int, reference: str, kind: str, amount: int,
                   reason: str, now: int) -> None:
        from .store import _hash, _text

        if (kind not in {"rebind", "migration"} or type(amount) is not int or not 1 <= amount <= 100
                or reason not in {"reinstall", "support"} or type(revision) is not int
                or (reason == "reinstall" and (kind != "migration" or amount != 1))):
            raise LicenseError("invalid_data", "请检查补偿类型、事由和次数。")
        with self.connection(write=True) as db:
            record = self._license(db, _text(license_id))
            self._active(record)
            if record["plan"] not in PLAN_CREDITS:
                raise LicenseError("paid_license_required", "仅可为付费授权补偿次数。")
            digest = _hash(_text(reference))
            if db.execute("SELECT 1 FROM service_credits WHERE reference_hash=?", (digest,)).fetchone():
                raise LicenseError("reference_used", "这次补偿已入账，请刷新查看。")
            if record["revision"] != revision:
                raise LicenseError("binding_changed", "授权已变化，请刷新后再确认补偿。")
            db.execute("INSERT INTO service_credits(reference_hash,license_id,kind,amount,reason,happened_at) "
                       "VALUES(?,?,?,?,?,?)", (digest, license_id, kind, amount, reason, now))
            db.execute("UPDATE licenses SET revision=revision+1 WHERE id=?", (license_id,))
            self._audit(db, now, "admin-web", "compensate", license_id, kind=kind, amount=amount, reason=reason)

    def rebind(self, device: str, body: dict, now: int) -> dict:
        from .store import _hash, _text, _validate_body

        _validate_body(body, {"license_id", "account", "expected_account", "expected_revision"})
        account, expected_account = _text(body["account"]), _text(body["expected_account"])
        if not ACCOUNT_PATTERN.fullmatch(account):
            raise LicenseError("invalid_account", "机器人账号格式无效。")
        expected_revision = body["expected_revision"]
        if type(expected_revision) is not int or expected_revision < 1:
            raise LicenseError("invalid_data", "授权版本无效，请重新读取换绑信息。")
        account_hash = _hash(account.casefold())
        with self.connection(write=True) as db:
            record = self._owned(db, _text(body["license_id"]), device)
            self._active(record)
            if record["valid_until"] <= now:
                raise LicenseError("subscription_expired", "订阅已到期，请续期后再换绑微信。")
            if not record["account"] or record["plan"] not in PLAN_CREDITS:
                raise LicenseError("rebind_unavailable", "当前授权不支持换绑微信。")
            # A delivered or retried request already at its desired account is
            # a no-op, including when the last successful change used the quota.
            if record["account"] == account:
                return dict(record)
            if record["account"] != expected_account or record["revision"] != expected_revision:
                raise LicenseError("binding_changed", "授权绑定已变更，请重新读取并确认换绑。")
            quota = self._binding_status(db, record, now)
            if not quota["rebind_remaining"]:
                raise LicenseError("rebind_exhausted", "当前套餐的微信换绑次数已用完。")
            self._account_available(db, account_hash, record["id"], now)
            revision = record["revision"] + 1
            db.execute(
                "UPDATE licenses SET account=?,account_hash=?,revision=? WHERE id=?",
                (account, account_hash, revision, record["id"]),
            )
            self._record_rebinding(db, record, account_hash, device, now)
            self._audit(db, now, device, "rebind", record["id"],
                        previous_revision=record["revision"], revision=revision,
                        rebind_used=quota["rebind_used"] + 1)
            return dict(self._license(db, record["id"]))
