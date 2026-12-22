"""Subscription actions exposed by the existing local application API."""
from __future__ import annotations

from typing import Callable

from .client import LicenseClient
from .contact_client import ContactClient
from .protocol import LicenseError


_AUTO_REFRESH_STATES = frozenset({"clock_error", "offline_expired", "lease_expired"})


class LicensingApiMixin:
    def _license_client(self) -> LicenseClient:
        client = getattr(self._lifecycle, "licenses", None)
        if client is None:
            client = getattr(self, "_licenses", None)
        if client is None:
            self._licenses = client = LicenseClient(self._install_root)
        return client

    def _license_failed(self, exc: LicenseError, *, record: bool = True) -> dict:
        event_id, saved = self._record_error(exc, f"LIC-{exc.code}", operation="subscription") if record else ("", None)
        return {"ok": False, "error": {"code": f"LIC-{exc.code}", "message": str(exc), "event_id": event_id, "recorded": saved}}

    def _license_operation(self, action: Callable[[], dict]) -> dict:
        try:
            return self._ok(action())
        except LicenseError as exc:
            return self._license_failed(exc)
        except (OSError, ValueError):
            return self._license_failed(LicenseError("operation_failed", "授权操作未完成，请稍后重试。"))

    def _license_account(self, *, required: bool = False) -> str:
        try:
            account = self._history_account_id()
        except OSError:
            account = ""
        if required and not account:
            raise LicenseError("account_required", "请先连接微信，登录后再确认账号。")
        return account

    def _license_status(self) -> dict:
        account = self._license_account()
        return {**self._license_client().snapshot(account), "current_account": account}

    def get_license_status(self) -> dict:
        return self._license_operation(self._license_status)

    def get_license_binding_status(self) -> dict:
        return self._license_operation(self._license_client().binding_status)

    def get_trial_status(self) -> dict:
        def status() -> dict:
            actual = self._license_account(required=True)
            trial = self._license_client().trial_status(actual)
            if self._license_account(required=True) != actual:
                raise LicenseError("account_changed", "微信登录账号已变化，请重新查看试用资格。")
            return {**self._license_status(), "free_trial": trial}
        return self._license_operation(status)

    def activate_free_trial(self, expected_account: str) -> dict:
        def activate() -> dict:
            actual = self._license_account(required=True)
            if not isinstance(expected_account, str) or expected_account != actual:
                raise LicenseError("account_changed", "微信登录账号已变化，请重新查看并确认试用。")
            status = self._license_client().claim_trial(actual)
            if self._license_account(required=True) != actual:
                raise LicenseError("account_changed", "微信登录账号已变化，试用已绑定原账号，请切回后查看。")
            trial = {"state": "active" if status["authorized"] else "ended", "eligible": False,
                     "recoverable": status["authorized"], "account": actual,
                     "valid_until": status["valid_until"], "remaining_seconds": status["remaining_seconds"]}
            return {**status, "current_account": actual, "free_trial": trial}
        return self._license_operation(activate)

    def prepare_license_device(self) -> dict:
        return self._license_operation(self._license_client().prepare_device)

    def preview_activation_code(self, code: str) -> dict:
        return self._license_operation(lambda: self._license_client().preview(code))

    def redeem_activation_code(self, code: str, preview_id: str) -> dict:
        def redeem() -> dict:
            self._license_client().redeem(code, preview_id)
            return self._license_status()
        return self._license_operation(redeem)

    def refresh_license(self) -> dict:
        def refresh() -> dict:
            self._license_client().refresh()
            return self._license_status()
        return self._license_operation(refresh)

    def _try_auto_refresh(self, status: dict, *, force: bool) -> bool:
        if not (
            status.get("enabled")
            and status.get("configured")
            and status.get("license_id")
            and status.get("state") in _AUTO_REFRESH_STATES
        ):
            return False
        client = self._license_client()
        try:
            if force:
                client.refresh()
            else:
                client.refresh_if_due()
        except LicenseError:
            pass
        return True

    def sync_license_status(self, force: bool = False) -> dict:
        if type(force) is not bool:
            return self._license_failed(LicenseError("invalid_data", "授权验证参数无效，请重试。"))

        def sync() -> dict:
            status = self._license_status()
            if self._try_auto_refresh(status, force=force):
                return self._license_status()
            return status

        return self._license_operation(sync)

    def bind_license_account(self, expected_account: str) -> dict:
        def bind() -> dict:
            actual = self._license_account(required=True)
            if not isinstance(expected_account, str) or expected_account != actual:
                raise LicenseError("account_changed", "微信登录账号已变化，请重新查看并确认绑定。")
            self._license_client().bind(actual)
            return self._license_status()
        return self._license_operation(bind)

    def rebind_license_account(self, new_account: str, previous_account: str, revision: int) -> dict:
        if not self._action_lock.acquire(blocking=False):
            return self._license_failed(LicenseError("busy", "正在处理机器人操作，请稍后重试换绑。"))
        try:
            def rebind() -> dict:
                if getattr(self, "_update_installing", False):
                    raise LicenseError("busy", "更新正在安装，请稍后重试换绑。")
                runtime = self._lifecycle.fresh_runtime_snapshot()
                if getattr(runtime, "engine_ready", False):
                    raise LicenseError("robot_running", "请先停止机器人，再更换绑定微信。")
                actual = self._license_account(required=True)
                if not isinstance(new_account, str) or new_account != actual:
                    raise LicenseError("account_changed", "微信登录账号已变化，请重新读取并确认换绑。")
                self._license_client().rebind(actual, expected_account=previous_account, expected_revision=revision)
                if self._license_account(required=True) != actual:
                    raise LicenseError("account_changed", "换绑已提交，微信账号随后发生变化，请切回换绑后的账号查看。")
                return self._license_status()
            return self._license_operation(rebind)
        finally:
            self._action_lock.release()

    def _check_license_start(self) -> None:
        client = self._license_client()
        status = client.snapshot()
        if not status["enabled"]:
            return
        actual = self._license_account()
        status = client.snapshot(actual)
        if not status["authorized"] and self._try_auto_refresh(status, force=True):
            status = client.snapshot(actual)
        if not status["authorized"]:
            raise LicenseError(status["state"], status["message"])
        if not status["account"] or (actual and status["account"] != actual):
            raise LicenseError("account_mismatch", "请先连接并确认授权绑定的微信账号。")

    def connect_license_wechat(self) -> dict:
        if self._mandatory_update:
            return self.start_robot()  # Reuse the existing mandatory-update response.
        try:
            client = self._license_client()
            status = client.snapshot()
            if status["enabled"] and not status["can_connect"] and self._try_auto_refresh(status, force=True):
                status = client.snapshot()
            if not status["enabled"] or not status["can_connect"]:
                raise LicenseError(status["state"], status["message"])
        except LicenseError as exc:
            return self._license_failed(exc)
        return self._queue_robot_action("connect_wechat", "正在连接微信，请完成登录。", "12001")

    def get_license_contact(self, force: bool = False) -> dict:
        def read_contact() -> dict:
            client = getattr(self, "_license_contacts", None)
            if client is None:
                self._license_contacts = client = ContactClient(self._install_root)
            return client.snapshot(force=force)
        return self._license_operation(read_contact)
