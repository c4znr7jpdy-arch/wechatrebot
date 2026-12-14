"""Reuse completed environment installations; verify files only during installation."""
from __future__ import annotations

import threading

from .runtime_install import ENVIRONMENT_JOURNAL, install_environment, reconcile_slot_environment
from .runtime_manifest import ENGINE_PATH, ENVIRONMENT_MANIFEST, environment_receipt_matches, load_environment
from .update_manifest import UpdateError
from .version_slots import active_version_root, read_current_slot


class RuntimeApiMixin:
    def _set_runtime_status(self, **values):
        lock = self.__dict__.setdefault("_runtime_status_lock", threading.RLock())
        with lock:
            self._runtime_status = {**getattr(self, "_runtime_status", {}), **values}

    def _runtime_environment_status(self):
        lock = self.__dict__.setdefault("_runtime_status_lock", threading.RLock())
        with lock:
            cached = getattr(self, "_runtime_status", {})
            if (not cached or cached.get("state") == "checking"
                    or (cached.get("ready") and (self._install_root / ENVIRONMENT_JOURNAL).exists())):
                self._check_runtime_environment()
            return dict(self._runtime_status)

    def _runtime_channel(self):
        channel = self._load_update_channel()
        if channel is None:
            raise UpdateError("运行环境校验配置不可用，请修复安装。")
        return channel

    def _check_runtime_environment(self):
        try:
            if (self._install_root / ENVIRONMENT_JOURNAL).exists():
                slot = read_current_slot(self._install_root)
                if slot and slot.get("pending_update_id"):
                    self._set_runtime_status(state="checking", ready=False, message="正在确认新版本启动。")
                    return
                # The fixed shell can roll back current.json before importing this manager.
                reconcile_slot_environment(self._install_root)
                if (self._install_root / ENVIRONMENT_JOURNAL).exists():
                    raise UpdateError("上次环境安装中断，请点击重试恢复。")
            version_root = active_version_root(self._install_root)
            has_manifest = (
                (self._install_root / ENVIRONMENT_MANIFEST).exists()
                or (version_root / ENVIRONMENT_MANIFEST).exists()
            )
            has_engine = (
                (self._install_root / ENGINE_PATH).exists()
                or (version_root / ENGINE_PATH).exists()
            )
            if not has_manifest and not has_engine:
                self._set_runtime_status(state="legacy", ready=True)
                return
            environment = load_environment(self._install_root, self._runtime_channel())
            if environment is None:
                raise UpdateError("运行环境清单缺失，请修复安装。")
            # The install transaction writes this receipt after verifying files.
            # Opening the manager or refreshing a license must not hash them again.
            ready = environment_receipt_matches(environment.identity, self._install_root)
            self._set_runtime_status(state="ready" if ready else "missing", ready=ready,
                                     download_size=0, percent=0,
                                     message="运行环境已就绪。" if ready else "请安装运行环境，已有环境会自动复用。")
        except Exception as exc:
            self._set_runtime_status(state="failed", ready=False, message=str(exc))

    def install_runtime_environment(self):
        if not self._update_lock.acquire(blocking=False):
            return self._ok({"accepted": False}, message="正在准备应用更新，请稍后重试。")
        if not self._action_lock.acquire(blocking=False):
            self._update_lock.release()
            return self._ok({"accepted": False}, message="正在处理机器人操作，请稍后重试。")
        try:
            status = self._runtime_environment_status()
            if (getattr(self, "_update_installing", False) or status["state"] in {"checking", "installing"}
                    or status["ready"]):
                raise UpdateError("正在安装或环境已就绪，请稍后重试。")
            if not self._lifecycle.maintenance_stopped():
                raise UpdateError("请先停止机器人，再安装运行环境。")
            channel = self._runtime_channel()
            self._set_runtime_status(state="installing", ready=False, percent=0, message="正在准备运行环境…")

            def worker():
                try:
                    install_environment(self._install_root, channel, progress_callback=self._runtime_progress)
                    self._check_runtime_environment()
                except Exception as exc:
                    self._set_runtime_status(state="failed", ready=False, message=str(exc))
                finally:
                    self._action_lock.release()
                    self._update_lock.release()

            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            if getattr(self, "_runtime_status", {}).get("state") == "installing":
                self._set_runtime_status(state="failed", ready=False, message=str(exc))
            self._action_lock.release()
            self._update_lock.release()
            return self._failed(exc)
        return self._ok({"accepted": True}, message="正在安装运行环境。")

    def _runtime_progress(self, phase, completed, total):
        labels = {"runtime_check": "正在检查可复用的环境", "runtime_download": "正在下载运行环境",
                  "prepare": "正在校验环境文件", "install": "正在安装运行环境", "remove": "正在整理旧环境"}
        self._set_runtime_status(state="installing", ready=False, phase=phase,
                                 percent=min(100, round(completed * 100 / total)) if total else 0,
                                 message=labels.get(phase, "正在准备运行环境"))
