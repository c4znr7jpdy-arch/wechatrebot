from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
import logging
from pathlib import Path
import threading
from typing import Callable, Protocol

from .diagnostics import collect_diagnostics, diagnostic_error_messages
from .content_services import apply_content_service_defaults
from .domain_migration import migrate_service_domains
from .environment import (
    WechatEnvironment,
    configured_wechat_path,
    inspect_wechat_environment,
    running_wechat_processes,
    save_wechat_environment,
    wechat_config_matches_environment,
)
from .error_catalog import ErrorCatalog, ErrorDefinition, load_error_catalog
from .events import EventStore
from .launcher import (
    AdoptedProcess, ProcessLike, ProcessSupervisor, ServiceLaunchError, ServiceSpec, ServiceStartCancelled,
    build_service_specs, capture_update_wechat_process, installation_services_stopped,
    force_stop_update_processes,
)
from .licensing.client import LicenseClient
from .licensing.protocol import LicenseError
from .runtime_status import RuntimeSnapshot, runtime_snapshot


_TRANSIENT_AUTH_STOP_STATES = frozenset({
    "cache_error", "storage_error", "device_error", "authorization_unavailable",
})
_TRANSIENT_AUTH_STOP_THRESHOLD = 5


class LifecycleState(StrEnum):
    STOPPED = "STOPPED"
    CHECKING = "CHECKING"
    CORE_STARTING = "CORE_STARTING"
    CORE_READY = "CORE_READY"
    CONNECTION_STARTING = "CONNECTION_STARTING"
    WAITING_WECHAT = "WAITING_WECHAT"
    VERIFYING_CONNECTION = "VERIFYING_CONNECTION"
    RUNNING = "RUNNING"
    LICENSE_READY = "LICENSE_READY"
    LICENSE_PAUSED = "LICENSE_PAUSED"
    STOP_WAIT_WECHAT = "STOP_WAIT_WECHAT"
    STOPPING = "STOPPING"
    ERROR = "ERROR"


class SupervisorLike(Protocol):
    running: list[object]

    def start(self) -> tuple[object, ...]: ...

    def stop(self, timeout_seconds: float = 15) -> None: ...

    def force_stop(self) -> None: ...

    def start_missing(self, names: tuple[str, ...]) -> tuple[object, ...]: ...

    def stop_names(self, names: tuple[str, ...], timeout_seconds: float = 15) -> None: ...


@dataclass(frozen=True, slots=True)
class LifecycleView:
    state: LifecycleState
    title: str
    message: str
    busy: bool
    online: bool
    can_start: bool
    can_stop: bool
    error: ErrorDefinition | None
    environment: WechatEnvironment
    runtime: RuntimeSnapshot
    start_pending: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "state": self.state.value,
            "title": self.title,
            "message": self.message,
            "busy": self.busy,
            "online": self.online,
            "can_start": self.can_start,
            "can_stop": self.can_stop,
            "start_pending": self.start_pending,
            "error": self.error.to_dict() if self.error is not None else None,
            "environment": self.environment.to_dict(),
            "runtime": {
                "engine_ready": self.runtime.engine_ready,
                "connection_ready": self.runtime.connection_ready,
                "wechat_logged_in": self.runtime.wechat_logged_in,
                "wechat_identity": self.runtime.wechat_identity,
                "account_session": getattr(self.runtime, "account_session", ""),
                "account_status_available": self.runtime.account_status_available,
                "hook_ready": self.runtime.hook_ready,
                "upstream_connected": self.runtime.upstream_connected,
                "heartbeat_fresh": self.runtime.heartbeat_fresh,
            },
        }


def _default_preflight(root: Path) -> tuple[str, ...]:
    return diagnostic_error_messages(collect_diagnostics(root))


class LifecycleController:
    """Owns the service lifecycle; UI code only requests transitions."""

    def __init__(
        self,
        install_root: str | Path,
        *,
        environment_checker: Callable[[Path], WechatEnvironment] | None = None,
        environment_saver: Callable[[Path, WechatEnvironment], None] | None = None,
        snapshotter: Callable[[], RuntimeSnapshot] | None = None,
        process_probe: Callable[[], tuple[str, ...]] = running_wechat_processes,
        preflight: Callable[[Path], tuple[str, ...]] = _default_preflight,
        supervisor_factory: Callable[
            [Callable[[str, ServiceSpec], None]], SupervisorLike
        ]
        | None = None,
        catalog: ErrorCatalog | None = None,
        event_store: EventStore | None = None,
        license_client: LicenseClient | None = None,
    ) -> None:
        self.install_root = Path(install_root).expanduser().resolve()
        from .version_slots import read_current_slot, reconcile_slot_defaults

        pending = True
        try:
            pending = bool((read_current_slot(self.install_root) or {}).get("pending_update_id"))
            if not pending:
                reconcile_slot_defaults(self.install_root)
                apply_content_service_defaults(self.install_root)
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("热点与天气默认配置未能写入，请检查本机内容服务配置。")
        try:
            if not pending:
                migrate_service_domains(self.install_root)
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("服务域名迁移未能完成，请检查本机配置文件权限。")
        self.licenses = license_client or LicenseClient(self.install_root)
        self._environment_checker = environment_checker or (
            lambda root: inspect_wechat_environment(root)
        )
        self._environment_saver = environment_saver or save_wechat_environment
        self._snapshotter = snapshotter or (
            lambda: runtime_snapshot(install_root=self.install_root)
        )
        self._process_probe = process_probe
        self._preflight = preflight
        self._start_cancel_event = threading.Event()
        self._uses_default_supervisor = supervisor_factory is None
        self._supervisor_factory = supervisor_factory or (
            lambda progress: ProcessSupervisor(
                build_service_specs(self.install_root),
                start_cancel_event=self._start_cancel_event,
                progress_callback=progress,
                state_path=(
                    self.install_root
                    / "data"
                    / "manager"
                    / "service-state.json"
                ),
            )
        )
        self.catalog = catalog or load_error_catalog(self.install_root)
        self.events = event_store or EventStore(self.install_root)
        self._lock = threading.RLock()
        self.state = LifecycleState.STOPPED
        self._error: ErrorDefinition | None = None
        self._stop_error: ErrorDefinition | None = None
        self._adoption_error: ErrorDefinition | None = None
        self._runtime_config_error: ErrorDefinition | None = None
        self._supervisor: SupervisorLike | None = None
        self._recorded_runtime_processes: dict[str, ProcessLike] = {}
        self._environment = self._environment_checker(self.install_root)
        self._runtime = RuntimeSnapshot(False, False, "", account_status_available=False)
        self._running_events_emitted = False
        self._wechat_closed_confirmations = 0
        self._start_in_progress = False
        self._pending_start_account = ""
        self._start_generation = 0
        self._maintenance_processes: list[ProcessLike] = []
        self._license_pause_failed = False
        self._transient_auth_failures = 0
        self.events.emit("APP_START", "success")
        runtime_available = self._refresh_runtime_for_view()
        if runtime_available:
            self._adopt_services()

    def _adopt_services(self) -> None:
        """Recover service ownership once this installation can be inspected."""
        if not self._uses_default_supervisor or self._supervisor is not None:
            return
        candidate = None
        try:
            candidate = self._supervisor_factory(self._on_progress)
            adopter = getattr(candidate, "adopt", None)
            if callable(adopter) and adopter():
                self._supervisor = candidate
                connection_only = {item.spec.name for item in candidate.running} == {"new-hook-bridge"}
                if connection_only and self._license_snapshot()["enabled"]:
                    self.state = LifecycleState.LICENSE_READY
                elif not bool(getattr(candidate, "adoption_complete", False)):
                    self.state = LifecycleState.ERROR
                    self._error = self.catalog.get("13002")
                    self._adoption_error = self._error
                    self.events.emit(
                        "APP_ERROR",
                        "failed",
                        code=self._error.code,
                        message="检测到上次未完整启动的后台服务，请点击停止后重试。",
                    )
                elif self._runtime.online:
                    self._mark_running()
                elif self._runtime.login_required:
                    self.state = LifecycleState.WAITING_WECHAT
                    self._error = None
                else:
                    self.state = LifecycleState.VERIFYING_CONNECTION
                    self._error = None
        except (OSError, ServiceLaunchError, ValueError):
            if candidate is not None and candidate.running:
                # Adoption may already have verified live process identities
                # before log/state I/O failed. Retain their safe stop handles.
                self._supervisor = candidate
                candidate.adoption_complete = False
                self.state = LifecycleState.ERROR
                self._error = self.catalog.get("13002")
                self._adoption_error = self._error

    def _has_incomplete_adoption(self) -> bool:
        return (
            self._adoption_error is not None and self._supervisor is not None
            and bool(self._supervisor.running)
        )

    def _refresh_runtime_for_view(self) -> bool:
        """Keep the window usable on invalid config without probing other ports."""
        try:
            self._runtime = self._snapshotter()
        except (OSError, ValueError):
            self.cancel_pending_start()
            self._runtime = RuntimeSnapshot(False, False, "", account_status_available=False)
            self.state = LifecycleState.ERROR
            if self._runtime_config_error is None:
                self._runtime_config_error = replace(
                    self.catalog.get("13001"),
                    title="本地服务配置需要检查",
                    message="本地服务端口配置无效或无法读取，暂时无法确认机器人状态。",
                    solutions=("请恢复此前有效的本地服务端口配置，修复后会自动重新检查。",
                               "如不确定如何修复，请导出诊断信息并联系技术支持。"),
                )
                self.events.emit("APP_ERROR", "failed", code="13001", message=self._runtime_config_error.message)
            self._error = self._runtime_config_error
            return False
        if self._runtime_config_error is not None:
            if self._error is None or self._error == self._runtime_config_error:
                self._error = None
                self.state = LifecycleState.STOPPED
            self._runtime_config_error = None
            self._adopt_services()
        return True

    def _set_error(
        self, code: str, *, detail: str = "", details: dict[str, object] | None = None,
    ) -> LifecycleView:
        self.cancel_pending_start()
        self.state = LifecycleState.ERROR
        self._error = self.catalog.get(code)
        self.events.emit(
            "APP_ERROR",
            "failed",
            code=self._error.code,
            message=detail or self._error.message,
            details=details,
        )
        return self.view()

    @staticmethod
    def _service_exit_details(exited: list[tuple[object, int]]) -> dict[str, object]:
        # Capture only exit facts before cleanup removes handles or stops peers.
        # Never include process argv, environment, or the logged-in account.
        services = []
        for item, code in exited:
            spec = getattr(item, "spec", None)
            services.append({"service": getattr(spec, "label", getattr(spec, "name", "unknown")),
                             "exit_code": code})
        return {"operation": "runtime_supervision", "technical": {"exited_services": services}}

    def _record_runtime_outcome(self, item, code: int | None, authorization: str) -> None:
        if self.state == LifecycleState.STOPPING:
            return
        service, process = item.spec.name, item.process
        if self._recorded_runtime_processes.get(service) is process:
            return
        if code is None:
            event = "authorization_stop_requested"
        elif isinstance(process, AdoptedProcess):
            # The adopted facade detects lost identity and has no OS exit status.
            event, code = "process_no_longer_owned", None
        else:
            event = "exit_observed"
        if self.events.record_runtime_outcome(event, service, authorization, code):
            self._recorded_runtime_processes[service] = process

    def _stop_services(
        self, names: tuple[str, ...] | None = None, *,
        timeout_seconds: float = 15, force: bool = False,
    ) -> None:
        """Keep ownership and a retryable failure until shutdown succeeds."""
        supervisor = self._supervisor
        try:
            if supervisor is not None:
                if names is not None:
                    supervisor.stop_names(names, timeout_seconds=timeout_seconds)
                elif force and callable(operation := getattr(supervisor, "force_stop", None)):
                    operation()
                else:
                    supervisor.stop(timeout_seconds=0 if force else timeout_seconds)
        except Exception as exc:
            self._stop_error = self.catalog.get("13008")
            self._set_error("13008", detail=str(exc))
            raise
        self._stop_error = None
        if supervisor is None or not supervisor.running:
            self._adoption_error = None

    def _on_progress(self, event: str, spec: ServiceSpec) -> None:
        with self._lock:
            if spec.name == "astrbot":
                if event == "starting":
                    self.state = LifecycleState.CORE_STARTING
                    self.events.emit("CORE_START", "started")
                else:
                    self.state = LifecycleState.CORE_READY
                    self.events.emit("CORE_READY", "success")
            elif event == "starting":
                self.state = LifecycleState.CONNECTION_STARTING
                self.events.emit("CONNECTION_START", "started")

    def check_environment(self) -> LifecycleView:
        with self._lock:
            self.state = LifecycleState.CHECKING
            self._error = None
            self.events.emit("CHECK_WECHAT", "started")
            self._environment = self._environment_checker(self.install_root)
            if self._environment.ready:
                self.events.emit(
                    "WECHAT_READY",
                    "success",
                    details={"version": self._environment.version},
                )
                self.state = (
                    LifecycleState.RUNNING
                    if self._runtime.online
                    else LifecycleState.STOPPED
                )
                if self._pending_start_account and self._license_snapshot()["authorized"]:
                    self.state = (LifecycleState.CORE_STARTING if self.pending_start_ready()
                                  else LifecycleState.WAITING_WECHAT)
            else:
                self.state = LifecycleState.STOPPED
                self._error = self.catalog.get(self._environment.code)
            return self.view()

    def _license_snapshot(self) -> dict:
        account = self._runtime.wechat_identity if self._runtime.account_status_available else ""
        return self.licenses.snapshot(account)

    def _pause_license(self, *, stop_on_error: bool = True) -> None:
        try:
            self.licenses.pause()
            self._license_pause_failed = False
        except LicenseError as exc:
            # A refresh may hold the writer lock. Until the run grant is revoked,
            # bridge tasks could still send; stop both owned services in this
            # exceptional path instead of leaving a live sender with the old grant.
            self._license_pause_failed = True
            self.events.emit("APP_ERROR", "failed", code=f"LIC-{exc.code}", message=str(exc))
            if stop_on_error and self._supervisor is not None:
                self._stop_services(timeout_seconds=0)
                self._runtime = self._snapshotter()

    def connect_wechat(self, *, start_generation: int | None = None) -> LifecycleView:
        """Connect WeChat for identity checks or binding, without reply plugins."""
        status = self._license_snapshot()
        if not status["enabled"]:
            return self._start_services(start_generation=start_generation)
        if not status["can_connect"]:
            raise LicenseError(status["state"], status["message"])
        owned_core = self._supervisor and any(
            item.spec.name == "astrbot" and item.process.poll() is None
            for item in self._supervisor.running
        )
        if not owned_core:
            # Also clears a grant left behind if the previous UI could not save
            # its pause. Reconnecting must never resume bridge automation.
            self.licenses.pause()
            self._license_pause_failed = False
        return self._start_services(("new-hook-bridge",), start_generation=start_generation)

    def start_request_generation(self) -> int:
        """Bind an accepted queue action to its current cancellation boundary."""
        with self._lock:
            return self._start_generation

    def start(self, *, start_generation: int | None = None) -> LifecycleView:
        with self._lock:
            generation = self._start_generation if start_generation is None else start_generation
            if generation != self._start_generation:
                return self.view()
        if not self._license_snapshot()["enabled"]:
            return self._start_services(start_generation=generation)
        with self._lock:
            if (generation != self._start_generation
                    or self._start_in_progress or self._pending_start_account):
                return self.view()
            self._runtime = self._snapshotter()
            reconnect = not self._connected_account()
            if reconnect:
                status = self._license_snapshot()
                if not status["authorized"]:
                    raise LicenseError(status["state"], status["message"])
                if not status.get("account"):
                    raise LicenseError("account_required", "请先连接微信并确认绑定实际账号。")
                self._pending_start_account = status["account"]
        if reconnect:
            try:
                connection = self.connect_wechat(start_generation=generation)
            except Exception:
                self.cancel_pending_start()
                raise
            if connection.state == LifecycleState.ERROR or not connection.environment.ready:
                self.cancel_pending_start()
                return connection
        with self._lock:
            if generation != self._start_generation:
                return self.view()
            self._runtime = self._snapshotter()
            account = self._connected_account()
            if not account:
                # Retain only this explicit start request. Status polling can
                # resume it after the owned bridge confirms the bound account.
                return self.refresh()
            self._pending_start_account = account
        return self._start_authorized(account, generation)

    def _start_authorized(self, account: str, generation: int) -> LifecycleView:
        try:
            result = self._start_services(
                ("astrbot", "new-hook-bridge"), authorize_account=account,
                start_generation=generation,
            )
            if result.state == LifecycleState.ERROR or not result.environment.ready:
                self._pause_license()
        except Exception:
            self._pause_license()
            raise
        finally:
            self.cancel_pending_start(generation)
        return self.view()

    def cancel_pending_start(self, generation: int | None = None) -> None:
        with self._lock:
            if generation is not None and generation != self._start_generation:
                return
            self._pending_start_account = ""
            self._start_generation += 1

    def pending_start_ready(self) -> bool:
        with self._lock:
            return bool(not self._start_in_progress and self._pending_start_account
                        and self._connected_account() == self._pending_start_account)

    def cancel_start_request(self) -> None:
        """Revoke automation now; the action queue owns service teardown."""
        with self._lock:
            self.cancel_pending_start()
            self._start_cancel_event.set()
            if self._license_snapshot()["enabled"]:
                self._pause_license(stop_on_error=False)

    def resume_pending_start(self, *, start_generation: int | None = None) -> LifecycleView:
        """Continue one explicit start through the application's action queue."""
        with self._lock:
            if start_generation is not None and start_generation != self._start_generation:
                return self.view()
            expected = self._pending_start_account
            generation = self._start_generation
            if not expected:
                return self.view()
            self._runtime = self._snapshotter()
            status = self._license_snapshot()
            account = self._connected_account()
            if not status["authorized"] or status.get("account") != expected or (account and account != expected):
                self.cancel_pending_start()
                return self.refresh()
            if not account:
                return self.refresh()
        return self._start_authorized(account, generation)

    def _connected_account(self) -> str:
        """Only a live, owned bridge can supply the account used to start a run."""
        if self._supervisor is None or not any(
            item.spec.name == "new-hook-bridge" and item.process.poll() is None
            for item in self._supervisor.running
        ):
            return ""
        if (
            not self._runtime.connection_ready
            or self._runtime.hook_ready is not True
            or not self._runtime.account_status_available
        ):
            return ""
        return self._runtime.wechat_identity

    def _start_services(
        self, names: tuple[str, ...] | None = None, *, authorize_account: str = "",
        start_generation: int | None = None,
    ) -> LifecycleView:
        with self._lock:
            if self._start_in_progress or self._stop_error is not None or self._has_incomplete_adoption():
                return self.view()
            if start_generation is not None and start_generation != self._start_generation:
                return self.view()
            if authorize_account:
                self._runtime = self._snapshotter()
                if self._connected_account() != authorize_account:
                    raise LicenseError("account_changed", "微信登录账号已变化，请确认后重新启动。")
                # Keep the run grant and start guard under the same lock. A
                # status poll must not revoke a fresh grant before core launch.
                self.licenses.authorize_run(authorize_account)
                self._pending_start_account = authorize_account
            existing = self._supervisor
            if existing is not None and existing.running:
                owned = {
                    getattr(getattr(item, "spec", None), "name", "")
                    for item in existing.running
                    if getattr(item, "process", None) is None or item.process.poll() is None
                }
                if names is None or set(names) <= owned:
                    return self.refresh()
            environment = self.check_environment()
            if not environment.environment.ready:
                return environment
            try:
                if not wechat_config_matches_environment(self.install_root, self._environment):
                    self._environment_saver(self.install_root, self._environment)
                preflight_errors = self._preflight(self.install_root)
                if preflight_errors:
                    return self._set_error("13001", detail="；".join(preflight_errors))
                supervisor = existing or self._supervisor_factory(self._on_progress)
                self._supervisor = supervisor
                self._start_cancel_event.clear()
                self._transient_auth_failures = 0
                self._start_in_progress = True
            except (OSError, ServiceLaunchError, ValueError) as exc:
                self._supervisor = existing
                self._start_in_progress = False
                return self._set_error("13001", detail=str(exc))

        # Service readiness can take over a minute on first run.  It must not
        # hold the lifecycle lock, otherwise status polling cannot show the
        # bridge launch or tell the user to log in to WeChat.
        try:
            if names is None:
                supervisor.start()
            else:
                supervisor.start_missing(names)
        except ServiceStartCancelled:
            with self._lock:
                self._start_in_progress = False
                self.state = LifecycleState.STOPPING
                self._error = None
                self.events.emit("CORE_STOP", "cancelled", message="本次启动已取消，正在停止后台服务。")
                return self.view()
        except (OSError, ServiceLaunchError, ValueError) as exc:
            with self._lock:
                code = (
                    "12001"
                    if self.state == LifecycleState.CONNECTION_STARTING
                    else "13001"
                )
                if self._supervisor is supervisor and not supervisor.running:
                    self._supervisor = None
                self._start_in_progress = False
                return self._set_error(code, detail=str(exc))

        with self._lock:
            self._start_in_progress = False
            self._runtime = self._snapshotter()
            self._error = None
            if names is not None:
                return self.refresh()
            if self._runtime.online:
                self._mark_running()
            elif self._runtime.login_required:
                self.state = LifecycleState.WAITING_WECHAT
                self._error = None
            else:
                self.state = LifecycleState.VERIFYING_CONNECTION
                self._error = None
            return self.view()

    def _mark_running(self) -> None:
        self.state = LifecycleState.RUNNING
        self._error = None
        if not self._running_events_emitted:
            self.events.emit("CONNECTION_CONNECTED", "success")
            self.events.emit("FUNCTION_LOADED", "success")
            self._running_events_emitted = True

    def fresh_runtime_snapshot(self) -> RuntimeSnapshot:
        """Probe account state without waiting for lifecycle actions or changing them."""
        return self._snapshotter()

    def refresh(self) -> LifecycleView:
        with self._lock:
            if self._stop_error is not None and self._license_pause_failed:
                # A busy license writer may recover after process shutdown
                # failed. Revoke that old grant without retrying termination.
                self._pause_license(stop_on_error=False)
            # Environment discovery is expensive and belongs to the explicit
            # check/start paths. Polling still probes runtime and account state.
            if not self._refresh_runtime_for_view():
                return self.view()
            if self._stop_error is not None:
                return self.view()
            if self._start_in_progress:
                if self._runtime.online:
                    self._mark_running()
                return self.view()
            if self.state == LifecycleState.STOP_WAIT_WECHAT:
                wechat_active = self._bot_wechat_active()
                if wechat_active:
                    self._wechat_closed_confirmations = 0
                    return self.view()
                self._wechat_closed_confirmations += 1
                if self._wechat_closed_confirmations >= 2:
                    return self._finish_stop()
                return self.view()
            adoption_error = self._adoption_error if self._has_incomplete_adoption() else None
            try:
                status = self._license_snapshot()
                licensed_view = self._refresh_licensed(status)
            except Exception:
                if self._stop_error is None:
                    raise
                return self.view()
            if (
                adoption_error is not None and self._supervisor is not None
                and self._supervisor.running
                and (self._error is None or self._error == adoption_error)
            ):
                # License enforcement still runs, but an incomplete recovery
                # must keep its stop/retry action available across status polls.
                self.state = LifecycleState.ERROR
                self._error = adoption_error
                return self.view()
            if licensed_view is not None:
                return licensed_view
            if self._supervisor is not None and self._supervisor.running:
                exited = [
                    (item, code)
                    for item in self._supervisor.running
                    if getattr(item, "process", None) is not None
                    and (code := item.process.poll()) is not None
                ]
                if exited:
                    if not status["enabled"]:
                        for item, code in exited:
                            self._record_runtime_outcome(item, code, "disabled")
                    details = self._service_exit_details(exited)
                    try:
                        self._stop_services()
                    except Exception:
                        return self.view()
                    self._supervisor = None
                    return self._set_error("13002", detail="托管服务意外退出。", details=details)
                if self._runtime.online:
                    self._mark_running()
                elif self._runtime.login_required:
                    self.state = LifecycleState.WAITING_WECHAT
                    self._error = None
                else:
                    self.state = LifecycleState.VERIFYING_CONNECTION
                    self._error = None
            elif self._runtime.online:
                self.state = LifecycleState.RUNNING
                self._error = None
            elif self.state not in {LifecycleState.ERROR, LifecycleState.CHECKING}:
                self.state = LifecycleState.STOPPED
            return self.view()

    def _refresh_licensed(self, status: dict) -> LifecycleView | None:
        if not status["enabled"]:
            return None
        supervisor = self._supervisor
        if self._pending_start_account and (
            not status["authorized"] or status.get("account") != self._pending_start_account
            or (self._runtime.account_status_available and self._runtime.wechat_identity
                and self._runtime.wechat_identity != self._pending_start_account)
            or (supervisor is not None and any(
                item.spec.name == "new-hook-bridge" and item.process.poll() is not None
                for item in supervisor.running
            ))
        ):
            self.cancel_pending_start()
        if not supervisor or not supervisor.running:
            self._transient_auth_failures = 0
            if self.state != LifecycleState.ERROR:
                self.state = self._licensed_idle_state(status)
            return self.view(licensing=status)
        by_name = {item.spec.name: item for item in supervisor.running}
        bridge = by_name.get("new-hook-bridge")
        core = by_name.get("astrbot")
        authorization = status.get("state", "unknown")
        if status["can_run"]:
            authorization = "running"
        if bridge is not None and (bridge_exit_code := bridge.process.poll()) is not None:
            self._transient_auth_failures = 0
            self._record_runtime_outcome(bridge, bridge_exit_code, authorization)
            if core is not None and (core_exit_code := core.process.poll()) is not None:
                self._record_runtime_outcome(core, core_exit_code, authorization)
            self._pause_license()
            return None  # The existing lifecycle handles an unexpected bridge crash.
        grant = status
        if core is not None and not self._runtime.account_status_available:
            # Check the existing grant without substituting the bound account
            # for a fresh login probe. Explicit authorization denials still win.
            bound_account = str(status.get("account") or "")
            if bound_account:
                grant = self.licenses.snapshot(bound_account)
            authorization = (
                "account_status_unavailable" if grant["can_run"] else grant.get("state", "unknown")
            )
        core_exit_code = core.process.poll() if core is not None else None
        if core_exit_code is not None:
            self._transient_auth_failures = 0
            self._record_runtime_outcome(core, core_exit_code, authorization)
        if core is not None and core_exit_code is not None and grant["can_run"]:
            details = self._service_exit_details([(core, core_exit_code)])
            self._pause_license()
            self._stop_services(("astrbot",), timeout_seconds=3)
            self._running_events_emitted = False
            return self._set_error("13004", detail="机器人核心服务意外退出。", details=details)
        paused = False
        if core is not None and not status["can_run"]:
            if not self._runtime.account_status_available and grant["can_run"]:
                # An unavailable probe cannot confirm logout or an account
                # change. Verify only that the existing signed run grant is
                # still valid; this does not authorize actions for that account.
                # Runtime guards continue to require a fresh actual identity.
                self._transient_auth_failures = 0
                self.state = LifecycleState.VERIFYING_CONNECTION
                self._error = None
                return self.view(licensing=status)
            if core_exit_code is None and authorization in _TRANSIENT_AUTH_STOP_STATES:
                self._transient_auth_failures += 1
                if self._transient_auth_failures < _TRANSIENT_AUTH_STOP_THRESHOLD:
                    self.state = LifecycleState.VERIFYING_CONNECTION
                    self._error = None
                    return self.view(licensing=grant)
            self._transient_auth_failures = 0
            # The runtime also enforces this independently when the manager is closed.
            if core_exit_code is None:
                self._record_runtime_outcome(core, None, authorization)
            self._pause_license()
            paused = True
            self._stop_services(("astrbot",), timeout_seconds=3)
            self._running_events_emitted = False
            core = None
        if core is None:
            self._transient_auth_failures = 0
            if self.state == LifecycleState.ERROR:
                return self.view(licensing=None if paused else status)
            if status["can_run"]:
                self._pause_license()
                paused = True
            self.state = (
                LifecycleState.CORE_STARTING if self.pending_start_ready()
                else LifecycleState.WAITING_WECHAT
                if self._pending_start_account or (status["authorized"] and self._runtime.login_required)
                else self._licensed_idle_state(status)
            )
            self._error = None
        elif self._runtime.online:
            self._transient_auth_failures = 0
            self._mark_running()
        else:
            self._transient_auth_failures = 0
            self.state = LifecycleState.VERIFYING_CONNECTION
        return self.view(licensing=None if paused else status)

    def _licensed_idle_state(self, status: dict) -> LifecycleState:
        """Keep entitlement problems separate from a user choosing not to run."""
        if (
            self._license_pause_failed or not status["authorized"]
            or status.get("state") == "account_mismatch"
        ):
            return LifecycleState.LICENSE_PAUSED
        if self._supervisor is not None and self._supervisor.running:
            return LifecycleState.LICENSE_READY
        return LifecycleState.STOPPED

    def request_stop(self) -> LifecycleView:
        with self._lock:
            if self._stop_error is not None:
                # A stale normal-stop request must finish the failed shutdown,
                # including a surviving bridge, before clearing its error.
                return self.force_stop()
            self._transient_auth_failures = 0
            self.cancel_pending_start()
            status = self._license_snapshot()
            if status["enabled"]:
                self._pause_license()
                self._stop_services(("astrbot",))
                self.state = self._licensed_idle_state(status)
                self._error = None
                self._running_events_emitted = False
                return self.view()
            return self._request_full_stop()

    def _request_full_stop(self) -> LifecycleView:
        if self._supervisor is None or not self._supervisor.running:
            self._stop_services()
            self.state = LifecycleState.STOPPED
            self._error = None
            return self.view()
        if not self._refresh_runtime_for_view():
            return self.view()
        if self._bot_wechat_active():
            self.state = LifecycleState.STOP_WAIT_WECHAT
            self._error = self.catalog.get("12003")
            self._wechat_closed_confirmations = 0
            return self.view()
        return self._finish_stop()

    def stop_for_maintenance(self) -> bool:
        """Request normal shutdown and only confirm a provably stopped runtime."""
        with self._lock:
            if self._start_in_progress:
                return False
            try:
                if self._supervisor is not None:
                    for item in tuple(self._supervisor.running):
                        process = item.process
                        if not any(process is known for known in self._maintenance_processes):
                            self._maintenance_processes.append(process)
                self.request_stop()
                if self.state in {LifecycleState.LICENSE_READY, LifecycleState.LICENSE_PAUSED}:
                    # A licensed user stop preserves the bridge. Maintenance
                    # must also stop it, using the normal WeChat-close boundary.
                    self._request_full_stop()
                return self.maintenance_stopped()
            except Exception:
                # Failure leaves the caller's maintenance transaction pending.
                # In particular, never clear surviving processes via force_stop.
                return False

    def maintenance_stopped(self) -> bool:
        """Read-only maintenance gate; False includes unavailable probe results."""
        with self._lock:
            # An expired license may label a stopped installation as paused.
            # Neither UI state is proof: all probes below must pass.
            if self._start_in_progress or self.state not in {
                LifecycleState.STOPPED, LifecycleState.LICENSE_PAUSED,
            }:
                return False
            try:
                if self._supervisor is not None and self._supervisor.running:
                    return False
                if any(process.poll() is None for process in self._maintenance_processes):
                    return False
                runtime = self._snapshotter()
                if (
                    runtime.engine_ready or runtime.connection_ready
                    or runtime.wechat_identity or runtime.hook_ready
                    or runtime.upstream_connected or runtime.heartbeat_fresh
                ):
                    return False
                if not installation_services_stopped(self.install_root):
                    return False
            except Exception:
                return False
            self._maintenance_processes.clear()
            return True

    def force_stop(self) -> LifecycleView:
        """Stop owned services immediately, without waiting for WeChat."""
        with self._lock:
            self._transient_auth_failures = 0
            self.cancel_pending_start()
            if self._license_snapshot()["enabled"]:
                self._pause_license(stop_on_error=False)
            supervisor = self._supervisor
            if supervisor is None:
                self._stop_error = None
                self.state = LifecycleState.STOPPED
                self._error = None
                return self.view()
            self.state = LifecycleState.STOPPING
            self._error = None
            self._stop_services(force=True)
            self._supervisor = None
            self.state = LifecycleState.STOPPED
            self._running_events_emitted = False
            self._wechat_closed_confirmations = 0
            self._refresh_runtime_for_view()
            return self.view()

    def force_stop_for_update(self) -> LifecycleView:
        """Force-stop owned services and only this robot's connected WeChat."""
        with self._lock:
            self._runtime = self._snapshotter()
            wechat_process = capture_update_wechat_process(
                self.install_root, required=self._bot_wechat_active(),
            )
            self.force_stop()
            force_stop_update_processes(self.install_root, wechat_process=wechat_process)
            self._runtime = self._snapshotter()
            return self.view()

    def _bot_wechat_active(self) -> bool:
        """Track only the WeChat instance owned by the active HOOK session.

        A customer may already have a personal WeChat open before starting the
        robot.  Process-name probing cannot distinguish that window from the
        dedicated instance launched by the bridge, while the HOOK and heartbeat
        signals are scoped to the latter.
        """
        return bool(
            self._runtime.hook_ready
            or self._runtime.heartbeat_fresh
            or self._runtime.wechat_identity
        )

    def _finish_stop(self) -> LifecycleView:
        self._transient_auth_failures = 0
        self.state = LifecycleState.STOPPING
        self._error = None
        self.events.emit("WECHAT_CLOSED", "success")
        if self._supervisor is not None:
            try:
                self._stop_services()
            except Exception:
                return self.view()
            self._supervisor = None
        self.events.emit("CONNECTION_STOP", "success")
        self.events.emit("CORE_STOP", "success")
        self.state = LifecycleState.STOPPED
        self._running_events_emitted = False
        self._wechat_closed_confirmations = 0
        self._refresh_runtime_for_view()
        return self.view()

    def view(self, *, licensing: dict | None = None) -> LifecycleView:
        if self._runtime_config_error is not None:
            self.state = LifecycleState.ERROR
        elif self._stop_error is not None:
            self.state = LifecycleState.ERROR
            self._error = self._stop_error
        elif self._has_incomplete_adoption():
            self.state = LifecycleState.ERROR
            self._error = self._adoption_error
        titles = {
            LifecycleState.STOPPED: ("机器人未启动", "环境就绪后即可启动机器人。"),
            LifecycleState.CHECKING: ("正在检查环境", "正在确认微信和运行文件。"),
            LifecycleState.CORE_STARTING: ("正在启动机器人", "正在准备核心功能。"),
            LifecycleState.CORE_READY: ("核心功能已就绪", "正在准备微信连接。"),
            LifecycleState.CONNECTION_STARTING: (
                "正在打开机器人微信",
                "微信窗口打开后请完成登录，机器人功能会在后台继续准备。",
            ),
            LifecycleState.WAITING_WECHAT: ("等待登录微信", "请在微信窗口完成登录。"),
            LifecycleState.VERIFYING_CONNECTION: ("正在确认连接", "正在检查消息通信是否正常。"),
            LifecycleState.RUNNING: ("机器人可用", "微信连接和全部功能运行正常。"),
            LifecycleState.LICENSE_READY: ("机器人未启动", "微信连接已保留，点击启动机器人。"),
            LifecycleState.LICENSE_PAUSED: ("未授权", "客户数据已保留，可前往订阅与授权继续处理。"),
            LifecycleState.STOP_WAIT_WECHAT: ("请先关闭微信", "检测到微信关闭后会自动继续停止。"),
            LifecycleState.STOPPING: ("正在停止机器人", "正在安全结束后台服务。"),
            LifecycleState.ERROR: ("机器人启动失败", "请根据错误提示处理后重试。"),
        }
        title, message = titles[self.state]
        pending_start = bool(self._pending_start_account)
        if pending_start and not self._start_in_progress:
            title = "微信已登录，正在启动机器人功能" if self._connected_account() else "等待登录微信"
            message = "本次启动会在确认微信登录和授权账号后自动继续，无需再次点击。"
        if self.state == LifecycleState.ERROR and self._error is not None and self._error.code == "13004":
            title = self._error.title
            message = (
                "机器人核心服务已停止，微信连接仍保留；点击启动可重新运行机器人。"
                if self._runtime.connection_ready
                else "机器人核心服务已停止，点击启动可重新连接并运行机器人。"
            )
        if self._runtime_config_error is not None:
            title, message = self._runtime_config_error.title, self._runtime_config_error.message
        elif self._stop_error is not None:
            title, message = self._stop_error.title, self._stop_error.message
        if (
            self._start_in_progress
            and self._runtime.wechat_identity
            and not self._runtime.online
        ):
            title = "微信已登录，正在启动机器人功能"
            message = "账号连接成功，剩余功能正在后台加载，完成后会自动变为可用。"
        busy = self._start_in_progress or self.state in {
            LifecycleState.CHECKING,
            LifecycleState.CORE_STARTING,
            LifecycleState.CORE_READY,
            LifecycleState.CONNECTION_STARTING,
            LifecycleState.VERIFYING_CONNECTION,
            LifecycleState.STOPPING,
        }
        owned = self._supervisor is not None and bool(self._supervisor.running)
        verification_stop_available = (
            owned
            and self.state == LifecycleState.VERIFYING_CONNECTION
            and not self._start_in_progress
            and not pending_start
        )
        licensing = self._license_snapshot() if licensing is None else licensing
        licensed = licensing["enabled"]
        online = self._stop_error is None and self._runtime.online and (not licensed or licensing["can_run"])
        if verification_stop_available:
            message = "连接状态暂时无法确认，可以停止机器人；微信窗口会保留。"
        if (licensed and self.state in {
            LifecycleState.STOPPED, LifecycleState.LICENSE_READY, LifecycleState.LICENSE_PAUSED,
        } and not (pending_start and licensing["authorized"]
                   and self._environment.ready and self._error is None)):
            if self.state == LifecycleState.LICENSE_PAUSED:
                title = {
                    "unactivated": "未授权",
                    "configuration_pending": "授权服务待配置",
                    "expired": "订阅已到期",
                    "subscription_expired": "订阅已到期",
                    "revoked": "授权已撤销",
                    "license_revoked": "授权已撤销",
                    "license_unavailable": "授权不可用",
                    "offline_expired": "授权待验证",
                    "clock_error": "授权待验证",
                    "account_mismatch": "授权账号不匹配",
                }.get(licensing.get("state"), "授权待验证")
            if self._license_pause_failed:
                title = "机器人未启动"
                message = "授权暂停未能写入，已停止后台服务；请稍后重新连接微信。"
            elif self.state != LifecycleState.LICENSE_PAUSED and licensing.get("state") in {"paused", "ready", "running"}:
                message = "授权有效，点击启动机器人即可运行。"
            elif licensing.get("state") == "active_unbound":
                message = "订阅已生效，点击启动后确认微信账号。"
            else:
                message = licensing["message"]
        return LifecycleView(
            state=self.state,
            title=title,
            message=message,
            busy=busy,
            online=online,
            can_start=(
                self._environment.ready
                and self._runtime_config_error is None
                and not self._has_incomplete_adoption()
                and self._stop_error is None
                and not busy
                and not pending_start
                and (not owned or licensed)
                and not online
            ),
            can_stop=(owned or self._stop_error is not None) and (
                not busy or pending_start or verification_stop_available
            ),
            error=self._runtime_config_error or self._error,
            environment=self._environment,
            runtime=self._runtime,
            start_pending=pending_start,
        )


__all__ = ["LifecycleController", "LifecycleState", "LifecycleView"]
