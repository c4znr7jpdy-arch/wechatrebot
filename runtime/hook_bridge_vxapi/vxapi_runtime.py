"""Thread-safe ctypes runtime for the standalone VXRobot 4.2.2.13 vxapi.dll."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import ctypes
import json
import logging
from pathlib import Path
import threading
from typing import Any
import uuid


logger = logging.getLogger(__name__)

_DEFAULT_COMMAND_TIMEOUT_SECONDS = 15.0
_MAX_CALLBACK_PAYLOAD_BYTES = 32 * 1024 * 1024

_CB_TYPE = ctypes.CFUNCTYPE(
    None,
    ctypes.c_size_t,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.c_size_t,
)


class VxApiRuntimeError(RuntimeError):
    """Raised when a native vxapi.dll lifecycle call fails."""


class VxApiCommandError(RuntimeError):
    """Raised when a vxapi.dll command fails to enqueue or returns an error."""

    def __init__(
        self,
        cmd_type: int,
        message: str,
        *,
        native_code: int | None = None,
        ret: int | None = None,
        raw: Mapping[str, Any] | None = None,
    ) -> None:
        self.cmd_type = int(cmd_type)
        self.native_code = native_code
        self.ret = ret
        self.raw = dict(raw or {})
        super().__init__(f"VXAPI command {cmd_type} failed: {message}")


class _DllBinding:
    """Process-scoped singleton wrapper because VX_Init rejects re-initialization."""

    def __init__(self, dll_path: Path, lib: Any) -> None:
        self.dll_path = dll_path
        self.lib = lib
        self._lock = threading.Lock()
        self._delegate: VxApiRuntime | None = None
        self._initialized = False
        self._cb_enter = _CB_TYPE(self._on_enter)
        self._cb_leave = _CB_TYPE(self._on_leave)
        self._cb_data = _CB_TYPE(self._on_data)
        self._configure_prototypes()

    def _configure_prototypes(self) -> None:
        lib = self.lib
        specs = (
            ("VX_Init", [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
            ("VX_GetWeChatVersion", [ctypes.c_char_p, ctypes.c_uint32], ctypes.c_int),
            ("VX_GetWeChatPath", [ctypes.c_char_p, ctypes.c_uint32], ctypes.c_int),
            ("VX_AttachByPid", [ctypes.c_uint32], ctypes.c_int),
            ("VX_SendCommand", [ctypes.c_int, ctypes.c_char_p], ctypes.c_int),
            ("VX_Unload", [ctypes.c_int], ctypes.c_int),
            ("VX_UnloadAll", [], ctypes.c_int),
        )
        for name, argtypes, restype in specs:
            fn = getattr(lib, name, None)
            if fn is not None and hasattr(fn, "argtypes"):
                fn.argtypes = argtypes
                fn.restype = restype

    def ensure_initialized(self, delegate: "VxApiRuntime") -> None:
        with self._lock:
            self._delegate = delegate
            if self._initialized:
                return
            enter_ptr = ctypes.cast(self._cb_enter, ctypes.c_void_p)
            leave_ptr = ctypes.cast(self._cb_leave, ctypes.c_void_p)
            data_ptr = ctypes.cast(self._cb_data, ctypes.c_void_p)
            code = int(self.lib.VX_Init(enter_ptr, leave_ptr, data_ptr))
            if code != 0:
                self._delegate = None
                raise VxApiRuntimeError(
                    f"VX_Init failed with code {code} for {self.dll_path.name}"
                )
            self._initialized = True

    def clear_delegate(self, delegate: "VxApiRuntime") -> None:
        with self._lock:
            if self._delegate is delegate:
                self._delegate = None

    def _active_delegate(self) -> "VxApiRuntime | None":
        with self._lock:
            return self._delegate

    def _on_enter(self, client_id: int, _a: int, _b: int, _c: int) -> None:
        delegate = self._active_delegate()
        if delegate is not None:
            delegate._handle_native_enter(int(client_id))

    def _on_leave(self, client_id: int, _a: int, _b: int, _c: int) -> None:
        delegate = self._active_delegate()
        if delegate is not None:
            delegate._handle_native_leave(int(client_id))

    def _on_data(
        self, client_id: int, ptr: int, length: int, _reserved: int
    ) -> None:
        if not ptr or length <= 0 or length > _MAX_CALLBACK_PAYLOAD_BYTES:
            return
        try:
            raw_bytes = ctypes.string_at(ptr, int(length))
        except Exception:
            logger.exception("failed to copy vxapi onData buffer")
            return
        delegate = self._active_delegate()
        if delegate is not None:
            delegate._handle_native_data_bytes(int(client_id), raw_bytes)


_BINDINGS_LOCK = threading.Lock()
_BINDINGS: dict[Path, _DllBinding] = {}


def _get_or_load_binding(
    dll_path: Path,
    dll_loader: Callable[[str], Any] | None = None,
) -> _DllBinding:
    resolved = dll_path.expanduser().resolve()
    if dll_loader is not None:
        # Custom loaders (typically tests) own an isolated binding instance.
        return _DllBinding(resolved, dll_loader(str(resolved)))
    with _BINDINGS_LOCK:
        existing = _BINDINGS.get(resolved)
        if existing is not None:
            return existing
        if not resolved.is_file():
            raise VxApiRuntimeError(f"vxapi.dll does not exist: {resolved}")
        lib = ctypes.WinDLL(str(resolved))
        binding = _DllBinding(resolved, lib)
        _BINDINGS[resolved] = binding
        return binding


def _is_command_response(
    payload: Mapping[str, Any], pending: Mapping[str, Any]
) -> bool:
    if "ok" in payload or "ret" in payload:
        return True
    trace = payload.get("trace")
    return isinstance(trace, str) and trace in pending


class VxApiRuntime:
    """Async session controller over a single vxapi.dll instance."""

    def __init__(
        self,
        dll_path: Path,
        *,
        on_event: Callable[[int, dict[str, Any]], None] | None = None,
        on_leave: Callable[[int], None] | None = None,
        dll_loader: Callable[[str], Any] | None = None,
    ) -> None:
        self.dll_path = dll_path.expanduser().resolve()
        self._on_event = on_event
        self._on_leave_cb = on_leave
        self._dll_loader = dll_loader
        self._binding: _DllBinding | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._ready_waiters: dict[int, asyncio.Future[int]] = {}
        self._client_id: int | None = None
        self._attached_pid: int | None = None
        self._closed = False
        self.in_flight_requests = 0
        self.response_generation = 0

    @property
    def client_id(self) -> int | None:
        return self._client_id

    @property
    def attached_pid(self) -> int | None:
        return self._attached_pid

    @property
    def is_ready(self) -> bool:
        return not self._closed and self._client_id is not None

    def initialize(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if self._closed:
            raise VxApiRuntimeError("VxApiRuntime has been closed")
        self._loop = loop or asyncio.get_running_loop()
        if self._binding is None:
            self._binding = _get_or_load_binding(self.dll_path, self._dll_loader)
        self._binding.ensure_initialized(self)

    def get_wechat_version(self) -> str:
        if self._binding is None:
            self._binding = _get_or_load_binding(self.dll_path, self._dll_loader)
        lib = self._binding.lib
        if not hasattr(lib, "VX_GetWeChatVersion"):
            return ""
        buf = ctypes.create_string_buffer(256)
        code = int(lib.VX_GetWeChatVersion(buf, len(buf)))
        return buf.value.decode("utf-8", errors="replace").strip() if code == 0 else ""

    def get_wechat_path(self) -> str:
        if self._binding is None:
            self._binding = _get_or_load_binding(self.dll_path, self._dll_loader)
        lib = self._binding.lib
        if not hasattr(lib, "VX_GetWeChatPath"):
            return ""
        buf = ctypes.create_string_buffer(1024)
        code = int(lib.VX_GetWeChatPath(buf, len(buf)))
        return buf.value.decode("utf-8", errors="replace").strip() if code == 0 else ""

    async def attach_pid(
        self, pid: int, *, timeout_seconds: float = 30.0
    ) -> int:
        if pid <= 0:
            raise VxApiRuntimeError(f"invalid WeChat PID: {pid}")
        loop = asyncio.get_running_loop()
        self.initialize(loop)
        assert self._binding is not None

        waiter: asyncio.Future[int] = loop.create_future()
        self._ready_waiters[int(pid)] = waiter
        try:
            code = int(
                await asyncio.to_thread(self._binding.lib.VX_AttachByPid, int(pid))
            )
            if code != 0:
                raise VxApiRuntimeError(
                    f"VX_AttachByPid({pid}) failed with native code {code}"
                )
            client_id = await asyncio.wait_for(waiter, timeout=timeout_seconds)
            self._client_id = int(client_id)
            self._attached_pid = int(pid)
            return self._client_id
        except BaseException:
            self._ready_waiters.pop(int(pid), None)
            raise
        finally:
            self._ready_waiters.pop(int(pid), None)

    async def send_command(
        self,
        cmd_type: int,
        data: Mapping[str, Any] | None = None,
        *,
        timeout_seconds: float = _DEFAULT_COMMAND_TIMEOUT_SECONDS,
        client_id: int | None = None,
    ) -> dict[str, Any]:
        if self._closed or self._binding is None:
            raise VxApiCommandError(cmd_type, "vxapi runtime is not active")
        target_client_id = self._client_id if client_id is None else int(client_id)
        if not target_client_id:
            raise VxApiCommandError(cmd_type, "no active WeChat clientId")

        loop = asyncio.get_running_loop()
        trace = uuid.uuid4().hex
        envelope = {
            "type": int(cmd_type),
            "trace": trace,
            "data": dict(data or {}),
        }
        encoded = json.dumps(
            envelope, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")

        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[trace] = future
        self.in_flight_requests += 1
        try:
            code = int(self._binding.lib.VX_SendCommand(target_client_id, encoded))
            if code != 0:
                raise VxApiCommandError(
                    cmd_type,
                    f"VX_SendCommand returned native code {code}",
                    native_code=code,
                )
            response = await asyncio.wait_for(
                future, timeout=max(0.1, float(timeout_seconds))
            )
            self.response_generation += 1
            return response
        except asyncio.TimeoutError as exc:
            raise asyncio.TimeoutError(
                f"VXAPI command {cmd_type} timed out after {timeout_seconds:g}s"
            ) from exc
        finally:
            self._pending.pop(trace, None)
            self.in_flight_requests = max(0, self.in_flight_requests - 1)

    def unload(self) -> None:
        binding = self._binding
        client_id = self._client_id
        self._client_id = None
        self._attached_pid = None
        if binding is None:
            return
        try:
            if client_id is not None and hasattr(binding.lib, "VX_Unload"):
                binding.lib.VX_Unload(int(client_id))
            elif hasattr(binding.lib, "VX_UnloadAll"):
                binding.lib.VX_UnloadAll()
        except Exception:
            logger.exception("vxapi unload call failed")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._fail_pending(VxApiRuntimeError("vxapi runtime closed"))
        binding = self._binding
        if binding is not None:
            try:
                if hasattr(binding.lib, "VX_UnloadAll"):
                    binding.lib.VX_UnloadAll()
            except Exception:
                logger.exception("VX_UnloadAll failed during shutdown")
            binding.clear_delegate(self)
        self._client_id = None
        self._attached_pid = None

    def _fail_pending(self, exc: BaseException) -> None:
        for waiter in list(self._ready_waiters.values()):
            if not waiter.done():
                waiter.set_exception(exc)
        self._ready_waiters.clear()
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()

    def _handle_native_enter(self, client_id: int) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._on_enter_loop, client_id)

    def _on_enter_loop(self, client_id: int) -> None:
        logger.debug("vxapi onEnter clientId=%s", client_id)

    def _handle_native_leave(self, client_id: int) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._on_leave_loop, client_id)

    def _on_leave_loop(self, client_id: int) -> None:
        logger.info("vxapi onLeave clientId=%s", client_id)
        if self._client_id == client_id:
            self._client_id = None
            self._fail_pending(
                VxApiRuntimeError(f"vxapi clientId={client_id} left")
            )
        if self._on_leave_cb is not None:
            try:
                self._on_leave_cb(client_id)
            except Exception:
                logger.exception("vxapi on_leave handler failed")

    def _handle_native_data_bytes(self, client_id: int, raw_bytes: bytes) -> None:
        try:
            text = raw_bytes.decode("utf-8", errors="replace")
            payload = json.loads(text)
        except json.JSONDecodeError:
            logger.warning(
                "ignored invalid JSON from vxapi onData clientId=%s bytes=%s",
                client_id,
                len(raw_bytes),
            )
            return
        if not isinstance(payload, dict):
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._dispatch_payload, client_id, payload)

    def inject_native_payload(
        self, client_id: int, payload: Mapping[str, Any]
    ) -> None:
        """Test helper to feed a decoded onData payload on the event loop."""
        self._dispatch_payload(int(client_id), dict(payload))

    def _dispatch_payload(self, client_id: int, payload: dict[str, Any]) -> None:
        if _is_command_response(payload, self._pending):
            trace = payload.get("trace")
            if isinstance(trace, str):
                future = self._pending.get(trace)
                if future is not None and not future.done():
                    future.set_result(payload)
                    return
            logger.debug(
                "ignored unmatched vxapi command response type=%r trace=%r",
                payload.get("type"),
                trace,
            )
            return

        event_type = payload.get("type")
        data = payload.get("data")
        if event_type == 1001:
            data_map = data if isinstance(data, Mapping) else {}
            raw_pid = data_map.get("pid")
            try:
                pid = int(raw_pid) if raw_pid not in (None, "") else 0
            except (TypeError, ValueError):
                pid = 0
            logger.info("vxapi 1001 ready received: clientId=%s pid=%s", client_id, pid)
            waiter = self._ready_waiters.get(pid)
            if waiter is None and len(self._ready_waiters) == 1:
                # Some builds may report a slightly different child/parent PID;
                # only fall back when there is a single active attach attempt.
                waiter = next(iter(self._ready_waiters.values()))
            if waiter is not None and not waiter.done():
                # Bind client_id eagerly so an immediately following 1003 login
                # push event can call 10400/10103 before attach_pid resumes.
                self._client_id = int(client_id)
                if pid > 0:
                    self._attached_pid = pid
                waiter.set_result(client_id)

        if self._on_event is not None:
            try:
                self._on_event(client_id, payload)
            except Exception:
                logger.exception(
                    "vxapi event handler failed type=%r", event_type
                )
