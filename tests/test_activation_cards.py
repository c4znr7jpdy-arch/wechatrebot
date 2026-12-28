"""Customer-facing card behavior across renewals, recovery and purchased quotas."""
from concurrent.futures import ThreadPoolExecutor
import json
import secrets

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from services.activation_service.store import LicenseStore
from wechatrebot_manager.licensing.protocol import LicenseError, fingerprint, public_key
from test_activation_service import env, issue, redeem, assert_error, timestamp
from test_license_rebinding_store import bound, change, status


def card(env, *, mode="duration", **kwargs):
    return env.store.issue_code(reference=secrets.token_hex(8), now=env.now, mode=mode,
                                **({"plan": "month"} if mode == "duration" and "plan" not in kwargs else {}), **kwargs)


def preview(env, code, record=None):
    return env.store.preview(env.device, {"code": code["code"], **({"license_id": record["id"]} if record else {})}, env.now)


@pytest.mark.parametrize("credits", [0, -1, 1001, True, "5", 1.5])
def test_invalid_credit_amount_never_issues_a_code(env, credits):
    assert_error("invalid_data", lambda: card(env, mode="rebind_credit", rebind_credits=credits))
    assert env.store.inspect()["codes"] == 0


@pytest.mark.parametrize("note", [None, "x" * 257])
def test_invalid_customer_note_never_issues_a_code(env, note):
    assert_error("invalid_data", lambda: card(env, note=note))
    assert env.store.inspect()["codes"] == 0


def test_same_duration_product_opens_renews_and_resumes_expired_subscription(env):
    first = redeem(env, card(env))
    env.store.bind(env.device, {"license_id": first["id"], "account": "wxid_customer"}, env.now)
    second = card(env)
    projected = preview(env, second, first)
    assert projected["mode"] == "renewal" and projected["account"] == "wxid_customer"
    renewed = redeem(env, second)
    assert renewed["id"] == first["id"] and renewed["account"] == "wxid_customer"
    assert renewed["valid_until"] == timestamp("2026-03-31T10:20:30")
    assert env.store.migration_quota(first["id"])["migration_total"] == 2
    env.now = timestamp("2026-05-20T10:20:30")
    resumed = redeem(env, card(env))
    assert resumed["id"] == first["id"] and resumed["valid_until"] == timestamp("2026-06-20T10:20:30")
    assert env.store.inspect()["licenses"] == 1


@pytest.mark.parametrize("original_plan", ["month", "trial"])
def test_duration_adopts_existing_owner_without_manual_customer_reference(env, original_plan):
    original = redeem(env, issue(env, owner="stable-old-customer", plan=original_plan))
    code = card(env, note="老用户订单尾号 2024")
    projected = preview(env, code, original)
    assert projected["license_id"] == original["id"] and projected["mode"] == "renewal"
    updated = redeem(env, code)
    assert updated["id"] == original["id"] and updated["owner_hash"] == original["owner_hash"]
    assert updated["plan"] == "month"
    assert env.store.admin_code_history(now=env.now, owner_ref="stable-old-customer")["total"] == 2
    assert env.store.admin_license_detail(original["id"], now=env.now)["note"] == "老用户订单尾号 2024"


def test_cacheless_duration_recovers_unique_device_authorization_and_rejects_ambiguity(env):
    first = redeem(env, issue(env, owner="one"))
    code = card(env)
    assert preview(env, code)["license_id"] == first["id"]
    second = redeem(env, issue(env, owner="two"))
    assert_error("license_ambiguous", lambda: preview(env, code))
    selected = preview(env, code, second)
    result = env.store.redeem(env.device, env.pub, {"code": code["code"], "preview_id": selected["preview_id"]}, env.now)
    assert result["id"] == second["id"]


def test_duration_cannot_take_over_other_device_or_revive_revoked_authorization(env):
    original = redeem(env, issue(env, plan="year"))
    env.store.bind(env.device, {"license_id": original["id"], "account": "wxid_old"}, env.now)
    code = card(env)
    assert_error("license_unavailable", lambda: env.store.preview("a" * 64, {
        "code": code["code"], "license_id": original["id"]}, env.now))
    env.store.revoke(now=env.now, license_id=original["id"])
    # Explicitly targeting the revoked license ID still fails.
    assert_error("license_revoked", lambda: preview(env, code, original))
    assert env.store.admin_code_detail(code["code_id"], now=env.now)["status"] == "unredeemed"
    # Omitting the revoked license ID opens a brand-new independent license without reviving the old one.
    env.now += 60
    projected = preview(env, code)
    assert projected["mode"] == "new" and projected["license_id"] == "" and projected["plan"] == "month"
    reopened = redeem(env, code)
    assert reopened["id"] != original["id"]
    assert reopened["plan"] == "month" and reopened["account"] == ""
    assert reopened["valid_until"] < original["valid_until"]
    retired = env.store.inspect(license_id=original["id"])["licenses"][0]
    assert retired["status"] == "revoked" and retired["account"] == "wxid_old"


def test_concurrent_first_redemption_cannot_grant_a_card_to_two_devices(env):
    code = card(env)
    other_key = Ed25519PrivateKey.generate()
    other_pub = public_key(other_key)
    identities = [(env.device, env.pub), (fingerprint(other_pub), other_pub)]
    previews = [env.store.preview(device, {"code": code["code"]}, env.now) for device, _ in identities]

    def attempt(index):
        device, pub = identities[index]
        try:
            return env.store.redeem(device, pub, {"code": code["code"], "preview_id": previews[index]["preview_id"]}, env.now)
        except LicenseError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sum(isinstance(value, dict) for value in results) == 1
    assert "code_unavailable" in results and env.store.inspect()["licenses"] == 1


def test_concurrent_cards_require_fresh_preview_instead_of_losing_duration(env):
    original = redeem(env, card(env))
    first, second = card(env), card(env)
    first_preview, second_preview = preview(env, first), preview(env, second)
    args = {"code": first["code"], "preview_id": first_preview["preview_id"]}
    env.store.redeem(env.device, env.pub, args, env.now)
    assert_error("preview_stale", lambda: env.store.redeem(env.device, env.pub,
        {"code": second["code"], "preview_id": second_preview["preview_id"]}, env.now))
    result = redeem(env, second)
    assert result["id"] == original["id"] and result["valid_until"] == timestamp("2026-04-30T10:20:30")


def test_purchased_rebinding_credits_do_not_extend_time_or_repeat_on_retry(env):
    original = change(env, bound(env))
    assert status(env, original)["rebind_remaining"] == 0
    code = card(env, mode="rebind_credit", rebind_credits=5)
    projected = preview(env, code)
    assert (projected["mode"], projected["rebind_before"], projected["rebind_after"]) == ("rebind_credit", 0, 5)
    assert projected["valid_until"] == original["valid_until"]
    for _ in range(2):
        updated = redeem(env, code)
        env.store = LicenseStore(env.path)
        assert (updated["id"], updated["plan"], updated["valid_until"], updated["account"], updated["device"]) == (
            original["id"], original["plan"], original["valid_until"], original["account"], original["device"])
        assert status(env, updated)["rebind_remaining"] == 5
    assert preview(env, code)["rebind_before"] == preview(env, code)["rebind_after"] == 5
    changed = change(env, updated, "wxid_after_topup")
    assert status(env, changed)["rebind_remaining"] == 4


def test_purchased_credits_and_unused_annual_allowance_survive_monthly_renewal(env):
    record = bound(env, "year")
    for number in range(3):
        record = change(env, record, f"wxid_change_{number}")
    record = redeem(env, issue(env, owner="customer-1", mode="renewal", license_id=record["id"]))
    assert status(env, record)["rebind_remaining"] == 8
    record = redeem(env, card(env, mode="rebind_credit", rebind_credits=5))
    assert status(env, record)["rebind_remaining"] == 13
    record = change(env, record, "wxid_extra")
    assert status(env, record)["rebind_remaining"] == 12
    record = redeem(env, card(env))
    assert status(env, record)["rebind_remaining"] == 13


def test_expired_paid_authorization_can_store_credits_without_becoming_active(env):
    original = bound(env)
    env.now = original["valid_until"] + 100
    code = card(env, mode="rebind_credit", rebind_credits=2)
    assert "续费后" in preview(env, code)["message"]
    updated = redeem(env, code)
    assert updated["valid_until"] == original["valid_until"]
    assert status(env, updated)["rebind_remaining"] == 3 and not status(env, updated)["can_rebind"]
    assert_error("subscription_expired", lambda: change(env, updated))


def test_annual_to_month_preview_matches_both_balances_and_cannot_double_compensate(env):
    record = bound(env, "year")
    for number in range(3):
        record = change(env, record, f"wxid_change_{number}")
    monthly = card(env)
    before = preview(env, monthly)
    assert (before["rebind_before"], before["rebind_after"]) == (7, 8)
    assert (before["migration_before"], before["migration_after"]) == (10, 11)
    renewed = redeem(env, monthly)
    assert status(env, renewed)["rebind_remaining"] == 8
    assert status(env, renewed)["migration_remaining"] == 11
    args = dict(license_id=renewed["id"], revision=renewed["revision"], reference="support-1",
                kind="rebind", amount=3, reason="support", now=env.now)

    def credit(_):
        try:
            env.store.compensate(**args)
            return "success"
        except LicenseError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(credit, range(4)))
    assert results.count("success") == 1 and results.count("reference_used") == 3
    assert status(env, renewed)["rebind_remaining"] == 11
    assert status(env, renewed)["migration_remaining"] == 11
    assert_error("binding_changed", lambda: env.store.compensate(**{**args, "reference": "stale"}))
    replay = preview(env, monthly)
    assert replay["rebind_before"] == replay["rebind_after"] == 11


def test_metrics_count_distinct_trials_paid_conversions_and_successful_duration_codes_only(env):
    trial = redeem(env, issue(env, plan="trial"))
    initial = env.store.admin_metrics(now=env.now)
    assert initial["trials"] == initial["today"] == 1
    assert not initial["buyers"] and not initial["converted"]
    month = card(env)
    paid = redeem(env, month)
    redeem(env, month)
    redeem(env, card(env, mode="rebind_credit", rebind_credits=5))
    card(env)
    assert paid["id"] == trial["id"]
    metrics = env.store.admin_metrics(now=env.now)
    assert metrics["converted"] == metrics["buyers"] == metrics["monthly"] == 1
    assert metrics["gross_fen"] == 6900 and metrics["renewals"] == 0
    renewed = redeem(env, card(env))
    env.now = renewed["valid_until"] - 7 * 86400
    env.store.record_fault(env.now, "model")
    env.store.record_fault(env.now, "model")
    metrics = env.store.admin_metrics(now=env.now)
    assert metrics["faults"] == {"model": 2}
    assert metrics["gross_fen"] == 13800 and metrics["renewals"] == 1
    assert metrics["today"] == 0 and metrics["expiring"] == len(metrics["upcoming"]) == 1
    assert metrics["upcoming"][0]["id"] == paid["id"]
    assert env.store.admin_metrics(now=renewed["valid_until"])["monthly"] == 0


@pytest.mark.parametrize("existing,expected", [("none", "paid_license_required"), ("trial", "paid_license_required"), ("revoked", "license_revoked")])
def test_invalid_credit_target_keeps_code_unused(env, existing, expected):
    if existing != "none":
        original = redeem(env, issue(env, plan="trial" if existing == "trial" else "month"))
        if existing == "revoked":
            env.store.revoke(now=env.now, license_id=original["id"])
    code = card(env, mode="rebind_credit", rebind_credits=3)
    assert_error(expected, lambda: preview(env, code))
    assert env.store.admin_code_detail(code["code_id"], now=env.now)["status"] == "unredeemed"


def test_credit_and_consumption_roll_back_together_on_write_failure(env, monkeypatch):
    original = bound(env)
    code = card(env, mode="rebind_credit", rebind_credits=5)
    prepared = preview(env, code)

    def fail(*args, **kwargs):
        raise OSError("simulated write failure")

    monkeypatch.setattr(env.store, "_audit", fail)
    with pytest.raises(OSError):
        env.store.redeem(env.device, env.pub, {"code": code["code"], "preview_id": prepared["preview_id"]}, env.now)
    assert status(env, original)["rebind_remaining"] == 1
    assert status(env, original)["revision"] == original["revision"]
    assert env.store.admin_code_detail(code["code_id"], now=env.now)["status"] == "unredeemed"


def test_same_credit_code_concurrent_redemption_only_adds_once(env):
    original = bound(env)
    code = card(env, mode="rebind_credit", rebind_credits=5)
    prepared = preview(env, code)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: env.store.redeem(env.device, env.pub,
            {"code": code["code"], "preview_id": prepared["preview_id"]}, env.now), range(2)))
    assert results[0] == results[1] and status(env, original)["rebind_remaining"] == 6


def test_backend_shortcut_uses_existing_migration_and_preserves_wechat_balance(env):
    original = bound(env)
    migrated = env.store.issue_code(reference="service-move", now=env.now, mode="migration",
                                    license_id=original["id"], target_device="a" * 64)
    result = redeem(env, migrated, device="a" * 64)
    assert result["id"] == original["id"] and result["account"] == original["account"]
    assert env.store.binding_status("a" * 64, {"license_id": result["id"]}, env.now)["rebind_remaining"] == 1
    assert env.store.migration_quota(result["id"])["migration_remaining"] == 0


def test_legacy_reset_account_migration_cannot_bypass_wechat_quota(env):
    record = change(env, bound(env))
    migration = issue(env, owner="customer-1", mode="migration", license_id=record["id"],
                      target_device=env.device, reset_account=True)
    assert_error("rebind_exhausted", lambda: preview(env, migration))
    assert_error("rebind_exhausted", lambda: redeem(env, migration))
    assert env.store.refresh(env.device, {"license_id": record["id"]}, env.now)["account"] == record["account"]
    assert env.store.admin_code_detail(migration["code_id"], now=env.now)["status"] == "unredeemed"


def test_legacy_license_without_purchase_keeps_original_allowance_on_first_renewal(env):
    record = change(env, bound(env, "year"))
    with env.store.connection(write=True) as db:
        db.execute("UPDATE codes SET redeemed_license=NULL,redeemed_at=NULL WHERE redeemed_license=?", (record["id"],))
        db.execute("PRAGMA user_version=4")
    env.store = LicenseStore(env.path)
    assert status(env, record)["rebind_remaining"] == 9
    monthly = card(env)
    projected = preview(env, monthly)
    assert (projected["rebind_before"], projected["rebind_after"]) == (9, 10)
    renewed = redeem(env, monthly)
    env.store = LicenseStore(env.path)
    assert status(env, renewed)["rebind_remaining"] == 10
    assert status(env, renewed)["migration_remaining"] == 1
    assert env.store.admin_metrics(now=env.now)["gross_fen"] == 6900


def test_v3_migration_preserves_old_code_and_successful_wechat_changes(env):
    record = change(env, bound(env))
    code = issue(env, owner="old-unused")
    with env.store.connection(write=True) as db:
        db.execute("ALTER TABLE licenses DROP COLUMN encrypted_note")
        db.execute("ALTER TABLE codes DROP COLUMN rebind_credits")
        db.execute("ALTER TABLE rebindings DROP COLUMN extra_used")
        db.execute("PRAGMA user_version=3")
    env.store = LicenseStore(env.path)
    assert status(env, record)["rebind_remaining"] == 0
    assert env.store.admin_code_detail(code["code_id"], now=env.now)["code"] == code["code"]
    credited = redeem(env, card(env, mode="rebind_credit", rebind_credits=3))
    assert status(env, credited)["rebind_remaining"] == 3
    with env.store.connection() as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_customer_search_and_notes_are_encrypted_and_keep_codes_out_of_lists(env):
    # A four-digit search term can occur in unrelated random IDs and digests.
    marker = "order-note-7391"
    code = card(env, note=f"订单尾号 {marker}")

    def assert_private_fields_absent():
        with env.store.connection() as db:
            rows = [dict(row) for table in ("licenses", "codes", "audit") for row in db.execute(f"SELECT * FROM {table}")]
        contents = json.dumps(rows, ensure_ascii=False)
        assert all(text not in contents for text in (marker, "新备注", "修改发码", code["code"]))

    record = redeem(env, code)
    env.store.bind(env.device, {"license_id": record["id"], "account": "wxid_find_me"}, env.now)
    assert_private_fields_absent()
    for search in ("7391", "wxid_find_me", record["id"], code["code"].lower().replace("-", "")):
        assert env.store.admin_licenses(now=env.now, search=search)["total"] == 1
        result = env.store.admin_code_history(now=env.now, search=search)
        assert result["total"] == 1 and "code" not in result["items"][0]
    env.store.admin_update_note(now=env.now, license_id=record["id"], note="客户新备注 <script>")
    assert env.store.admin_licenses(now=env.now, search="新备注")["total"] == 1
    env.store.admin_update_note(now=env.now, code_id=code["code_id"], note="修改发码备注")
    assert env.store.admin_code_history(now=env.now, search="修改发码")["total"] == 1
    assert_private_fields_absent()
    env.store.admin_update_note(now=env.now, license_id=record["id"], note="")
    assert env.store.admin_license_detail(record["id"], now=env.now)["note"] == ""


@pytest.mark.parametrize("quantity", [0, -1, 101, True, "5", 1.5])
def test_invalid_batch_quantity_never_issues_codes(env, quantity):
    assert_error("invalid_data", lambda: env.store.issue_codes_batch(
        reference="WRB-20261223093000-0123456789ABCDEF", quantity=quantity, now=env.now, plan="year"))
    assert env.store.inspect()["codes"] == 0


@pytest.mark.parametrize("mode", ["new", "renewal", "recovery", "migration"])
def test_non_card_modes_reject_batch_issuance(env, mode):
    assert_error("invalid_data", lambda: env.store.issue_codes_batch(
        reference="WRB-20261223093000-0123456789ABCDEF", quantity=2, now=env.now, mode=mode, plan="year"))
    assert env.store.inspect()["codes"] == 0


def test_batch_issuance_is_atomic_deduped_and_year_metrics_use_588(env, monkeypatch):
    batch_ref = "WRB-20261223093000-ABCDEF0123456789"
    issued = env.store.issue_codes_batch(
        reference=batch_ref, quantity=3, now=env.now, mode="duration", plan="year",
        redeem_by=env.now + 365 * 86400, note="链动小铺年卡批次1",
    )
    assert len(issued) == 3 and len({item["code"] for item in issued}) == 3
    assert [item["reference"] for item in issued] == [f"{batch_ref}-001", f"{batch_ref}-002", f"{batch_ref}-003"]
    assert_error("reference_used", lambda: env.store.issue_codes_batch(
        reference=batch_ref, quantity=3, now=env.now, mode="duration", plan="year"))
    assert env.store.inspect()["codes"] == 3

    redeem(env, issued[0])
    assert env.store.admin_metrics(now=env.now)["gross_fen"] == 58800
    batch = env.store.admin_code_batch(batch_ref, now=env.now)
    assert [row["code"] for row in batch] == [item["code"] for item in issued]
    assert [row["status"] for row in batch] == ["redeemed", "unredeemed", "unredeemed"]

    def fail(*args, **kwargs):
        raise OSError("simulated batch failure")

    monkeypatch.setattr(env.store, "_audit", fail)
    with pytest.raises(OSError):
        env.store.issue_codes_batch(
            reference="WRB-20261223093001-ABCDEF0123456789", quantity=5, now=env.now, mode="duration", plan="month")
    assert env.store.inspect()["codes"] == 3


def test_same_plan_and_active_yearly_with_monthly_card_stack_time_and_credits(env):
    # Monthly + monthly accumulates 1 month and +1 rebind/+1 migration.
    monthly = bound(env, "month")
    second_month = card(env, plan="month")
    projected = preview(env, second_month, monthly)
    assert (projected["mode"], projected["plan"]) == ("renewal", "month")
    assert (projected["rebind_before"], projected["rebind_after"]) == (1, 2)
    assert (projected["migration_before"], projected["migration_after"]) == (1, 2)
    renewed_month = redeem(env, second_month)
    assert renewed_month["plan"] == "month"
    assert renewed_month["valid_until"] == timestamp("2026-03-31T10:20:30")
    assert status(env, renewed_month)["rebind_remaining"] == 2
    assert env.store.migration_quota(renewed_month["id"])["migration_remaining"] == 2

    # Upgrade to yearly + second yearly card accumulates 12 months and +10 rebind/+10 migration each.
    first_year = redeem(env, card(env, plan="year"))
    assert first_year["plan"] == "year"
    assert first_year["valid_until"] == timestamp("2027-03-31T10:20:30")
    assert status(env, first_year)["rebind_remaining"] == 12
    second_year_code = card(env, plan="year")
    year_preview = preview(env, second_year_code, first_year)
    assert (year_preview["rebind_before"], year_preview["rebind_after"]) == (12, 22)
    assert (year_preview["migration_before"], year_preview["migration_after"]) == (12, 22)
    second_year = redeem(env, second_year_code)
    assert second_year["plan"] == "year"
    assert second_year["valid_until"] == timestamp("2028-03-31T10:20:30")
    assert status(env, second_year)["rebind_remaining"] == 22

    # Active yearly + monthly card extends by 1 month and +1 credit without downgrading the yearly plan label.
    extra_month = card(env, plan="month")
    keep_preview = preview(env, extra_month, second_year)
    assert keep_preview["mode"] == "renewal" and keep_preview["plan"] == "month"
    assert "保留年付套餐" in keep_preview["message"]
    assert (keep_preview["rebind_before"], keep_preview["rebind_after"]) == (22, 23)
    kept_year = redeem(env, extra_month)
    assert kept_year["plan"] == "year"
    assert kept_year["valid_until"] == timestamp("2028-04-30T10:20:30")
    assert status(env, kept_year)["rebind_remaining"] == 23
    assert env.store.migration_quota(kept_year["id"])["migration_remaining"] == 23

    # After yearly subscription expires, a monthly card starts a fresh monthly period from now.
    env.now = kept_year["valid_until"] + 60
    resumed_month = redeem(env, card(env, plan="month"))
    assert resumed_month["id"] == kept_year["id"] and resumed_month["plan"] == "month"
    assert resumed_month["valid_until"] == timestamp("2028-05-30T10:21:30")
    assert status(env, resumed_month)["rebind_remaining"] == 24
