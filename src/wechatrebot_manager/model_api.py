"""Model service configuration and dependent feature bindings."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from .config_lock import CONFIG_FILE_LOCK
from .licensing.protocol import FREE_MODEL_MARKER, LicenseError
from .customer_config import (
    ProviderService,
    delete_provider_profile,
    delete_provider_thinking_preference,
    apply_web_search_values,
    load_provider_profile,
    load_provider_services,
    load_web_search_settings,
    provider_reference_modules,
    replace_provider_references,
    replace_provider_value,
    save_provider_profile,
    save_web_search_settings,
    save_provider_thinking_preference,
    set_default_provider,
    set_provider_thinking,
    web_search_settings_from_config,
)
from .json_io import write_json_atomic
from .embedding_default import (
    EMBEDDING_MODULE, embedding_config_path,
    save_embedding_default, with_embedding_default,
)
from .plugin_center import EngineApiClient, EngineUnavailableError, PluginCenterError
from .plugin_errors import ConfigConflictError, ProviderTestError
from .provider import (
    provider_service_label,
    DEFAULT_PROVIDER_MODEL,
    DEFAULT_PROVIDER_SOURCE_ID,
    OpenAIProviderProfile,
    discover_openai_models,
    normalize_api_base,
    normalize_service_kind,
    provider_source_id,
    supports_thinking_toggle,
)
from .runtime_config import bind_missing_analysis_model
from .provider_test_results import (
    ProviderTestAttempt,
    ProviderTestHistoryError,
    begin_provider_test,
    finish_provider_test,
    load_provider_test_results,
)


class AnalysisModelBindingError(PluginCenterError):
    """A provider was saved, but its dependent analysis binding was not confirmed."""


@dataclass(frozen=True)
class _PendingBinding:
    provider_id: str
    previous_id: str
    revision: str


def _provider_api_key(values: dict[str, Any], selected: ProviderService | None) -> str:
    """Reuse a saved secret only when editing its unchanged API endpoint."""
    api_key = str(values.get("api_key") or "").strip()
    if api_key:
        return api_key
    if selected is not None:
        api_base = normalize_api_base(str(values.get("api_base") or ""))
        if api_base != normalize_api_base(selected.api_base):
            raise ProviderTestError(
                "API 地址已更改，请重新填写此地址对应的 API Key / Token Plan。",
                code="15004",
            )
        if selected.api_key:
            return selected.api_key
    raise ProviderTestError("模型 API Key / Token Plan 不能为空。", code="15004")


class ModelApiMixin:
    _pending_analysis_binding: _PendingBinding | None = None

    def get_free_models(self) -> dict:
        return self._license_operation(self._license_client().free_models)

    def add_free_model(self, model: str) -> dict:
        try:
            catalog = self._license_client().free_models()
            if not isinstance(model, str) or model not in catalog["items"]:
                raise LicenseError("model_unavailable", "此免费模型已下线，请重新选择。")
            with CONFIG_FILE_LOCK:
                if any(item.api_key == FREE_MODEL_MARKER and item.model == model
                       for item in load_provider_services(self._install_root)):
                    raise LicenseError("model_exists", "该免费模型已添加，可在模型列表中切换使用。")
                return self._save_provider({
                    "api_base": catalog["api_base"], "api_key": FREE_MODEL_MARKER,
                    "model": model, "service_kind": "chat", "modalities": "text",
                })
        except LicenseError as exc:
            return self._license_failed(exc)
        except (ValueError, OSError) as exc:
            return self._failed(exc, "15001")

    def save_provider(self, values: dict[str, Any]) -> dict[str, object]:
        with CONFIG_FILE_LOCK:
            return self._save_provider(values)

    def _save_provider(self, values: dict[str, Any]) -> dict[str, object]:
        try:
            services = load_provider_services(self._install_root)
            original_id = str(values.get("provider_id") or "").strip()
            selected = next(
                (item for item in services if item.provider_id == original_id),
                None,
            )
            if original_id and selected is None:
                raise ValueError("所选模型服务不存在，请刷新后重试。")
            if selected and selected.api_key == FREE_MODEL_MARKER:
                raise ValueError("免费模型由管理员提供，请从免费模型列表中添加其他模型。")
            service_kind = normalize_service_kind(
                values.get("service_kind")
                or (getattr(selected, "service_kind", "chat") if selected is not None else "chat")
            )
            model = str(values.get("model") or "").strip()
            if (selected is not None and selected.is_default and selected.model == model
                    and service_kind != "chat"):
                raise ProviderTestError(
                    "此模型正在用于回复，请先切换默认回复模型，再更改用途。", code="15001"
                )
            chat_services = [
                item for item in services
                if getattr(item, "service_kind", "chat") == "chat"
                and not (
                    getattr(item, "is_recommended", False)
                    and str(getattr(item, "model", "")).casefold() == DEFAULT_PROVIDER_MODEL.casefold()
                )
            ]
            make_default = service_kind == "chat" and (
                not chat_services or bool(selected is not None and selected.is_default)
            )
            editing_embedding = selected is not None and getattr(selected, "service_kind", "chat") == "embedding"
            if editing_embedding and service_kind != "embedding" and (
                getattr(selected, "is_default_embedding", False) or selected.reference_modules
            ):
                raise ValueError("此向量模型仍在使用中，请先切换默认向量模型及相关功能，再更改用途。")
            current = load_provider_profile(self._install_root)
            api_key = _provider_api_key(values, selected)
            api_base = normalize_api_base(str(values.get("api_base") or ""))
            profile = OpenAIProviderProfile(
                api_key=api_key,
                api_base=api_base,
                model=model,
                provider_id=(original_id if selected is not None and selected.model == model else ""),
                source_id=(
                    selected.source_id
                    if (
                        selected is not None
                        and normalize_api_base(selected.api_base) == api_base
                    )
                    else provider_source_id(api_base, model)
                ),
                thinking_enabled=(
                    self._requested_thinking(values["thinking_enabled"])
                    if "thinking_enabled" in values else None
                ),
                service_kind=service_kind,
                modalities=tuple(
                    item.strip()
                    for item in str(values.get("modalities") or "").split(",")
                    if item.strip()
                ),
            )
            errors = profile.validate()
            if errors:
                raise ValueError("；".join(errors))
            client = EngineApiClient(self._install_root)
            hot_applied = client.is_available()
            if hot_applied:
                saved = client.save_provider(
                    profile,
                    original_provider_id=(
                        original_id
                        if selected is not None and selected.model == model
                        and not (editing_embedding and original_id != profile.normalized().model_id)
                        else None
                    ),
                    make_default=make_default,
                    create_new=selected is None or selected.model != model,
                )
                if saved.thinking_enabled is not None:
                    save_provider_thinking_preference(
                        self._install_root, saved.model_id, saved.thinking_enabled
                    )
            else:
                saved = save_provider_profile(
                    self._install_root,
                    profile,
                    make_default=make_default,
                    create_new=selected is None or selected.model != model,
                )
            if editing_embedding and service_kind == "embedding" and original_id != saved.model_id:
                migrated = self.delete_provider(original_id, saved.model_id)
                if not migrated.get("ok"):
                    raise PluginCenterError(
                        "新向量模型已保存，但旧模型绑定迁移未完成；旧模型已保留。"
                        "请重新读取列表并核对默认向量模型。"
                    )
            if saved.service_kind == "chat":
                self._bind_group_analysis_model(
                    saved if make_default else current,
                    client,
                    hot_applied,
                    previous_model_id=current.model_id if current is not None else "",
                )
            return self._ok(
                {
                    "id": saved.model_id,
                    "name": next(
                        (
                            item.display_name
                            for item in load_provider_services(self._install_root)
                            if item.provider_id == saved.model_id
                        ),
                        saved.model,
                    ),
                    "configured": True,
                    "api_base": saved.api_base,
                    "model": saved.model,
                    "api_key_configured": bool(saved.api_key),
                    "is_default": make_default,
                    "is_default_embedding": any(
                        item.provider_id == saved.model_id and item.is_default_embedding
                        for item in load_provider_services(self._install_root)
                    ),
                    "is_recommended": (
                        saved.source_id == DEFAULT_PROVIDER_SOURCE_ID
                        and saved.model == DEFAULT_PROVIDER_MODEL
                    ),
                    "service_kind": saved.service_kind,
                    "modalities": list(saved.modalities),
                    "modality_label": provider_service_label(saved.service_kind),
                    "thinking_supported": supports_thinking_toggle(saved.api_base, saved.model),
                    "thinking_enabled": profile.thinking_enabled,
                    "apply_state": "applied" if hot_applied else "saved_for_start",
                },
                message=(
                    (
                        "回复模型已热更新并立即生效。"
                        if hot_applied
                        else "回复模型已保存，机器人启动时会直接使用。"
                    )
                    if make_default
                    else "模型服务已保存，当前回复模型保持不变。"
                ),
            )
        except ProviderTestError as exc:
            result = self._failed(exc, exc.error_code)
            result["error"].update(message=str(exc), detail=str(exc))
            return result
        except (OSError, ValueError, PluginCenterError) as exc:
            return self._failed(exc, "15001")

    def _bind_group_analysis_model(
        self,
        profile: OpenAIProviderProfile | None,
        client: EngineApiClient,
        online: bool,
        *,
        previous_model_id: str = "",
        switch_plugins: list | None = None,
        retry: _PendingBinding | None = None,
    ) -> str | None:
        data_root = self._install_root / "app" / "astrbot" / "data"
        module = "astrbot_plugin_angel_heart"
        if profile is None or not (data_root / "plugins" / module).is_dir():
            return
        try:
            path = data_root / "config" / f"{module}_config.json"
            if online:
                snapshot = (client.get_config(module, plugins=switch_plugins)
                            if switch_plugins is not None else client.get_config(module))
                config = snapshot["config"]
                if retry and snapshot["revision"] != retry.revision:
                    raise ConfigConflictError("主动接话设置已改变，未覆盖新的绑定。")
            else:
                config = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
            if not isinstance(config, dict):
                raise ValueError("机器人核心配置格式不正确。")
            config = config.copy()
            changed = bind_missing_analysis_model(
                config, profile, previous_model_id=previous_model_id
            )
            if not changed:
                if (switch_plugins is not None and "analysis_switch" in snapshot
                        and config.get("analyzer_model") == profile.model_id):
                    status = snapshot["analysis_switch"]
                    if (not isinstance(status, dict) or status.get("active") is not snapshot["activated"]
                            or (snapshot["activated"] and status.get("binding") != profile.model_id)):
                        raise ConfigConflictError("主动接话模型的运行状态未确认。")
                    return "applied" if snapshot["activated"] else "pending_enable"
                return
            if online:
                if switch_plugins is not None:
                    if "analysis_switch" in snapshot:
                        self._pending_analysis_binding = _PendingBinding(
                            profile.model_id, previous_model_id, snapshot["revision"]
                        )
                    receipt = client.save_analysis_binding(snapshot, config, previous_model_id)
                    self._pending_analysis_binding = None
                    return receipt["state"]
                client.save_config(module, config, snapshot["revision"])
            else:
                write_json_atomic(path, config)
        except (OSError, ValueError, PluginCenterError) as exc:
            if switch_plugins is not None and isinstance(exc, (ConfigConflictError, EngineUnavailableError)):
                self._pending_analysis_binding = None
                raise AnalysisModelBindingError(
                    "回复模型已切换，主动接话模型同步结果未确认。请重新读取设置，不要重复提交。"
                ) from exc
            if self._pending_analysis_binding is not None and switch_plugins is not None:
                raise AnalysisModelBindingError(
                    "回复模型已切换，主动接话模型未同步。可单独重试同步，或在机器人核心中核对绑定。"
                ) from exc
            raise AnalysisModelBindingError(
                "模型已保存，但主动接话模型自动绑定未完成。"
                "请在机器人核心的模型设置中核对绑定，并查看运行记录。"
            ) from exc

    @staticmethod
    def _requested_thinking(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.casefold() in {"true", "false"}:
            return value.casefold() == "true"
        raise ValueError("思考模式只能选择开启或关闭。")

    def _public_provider_services(self, services: tuple[ProviderService, ...]) -> list[dict[str, object]]:
        results = load_provider_test_results(self._install_root, services)
        return [{**item.to_public_dict(), "last_test": results.get(item.provider_id)}
                for item in services]

    def get_providers(self) -> dict[str, object]:
        try:
            return self._ok(self._public_provider_services(load_provider_services(self._install_root)))
        except (OSError, ValueError) as exc:
            return self._failed(exc, "15001")

    def get_web_search_settings(self) -> dict[str, object]:
        try:
            client = EngineApiClient(self._install_root)
            if client.is_available():
                system = client.request("GET", "/api/v1/system-config")
                config = system.get("config") if isinstance(system, dict) else None
                if not isinstance(config, dict):
                    raise PluginCenterError("无法读取当前机器人核心配置，请刷新后重试。")
                settings = web_search_settings_from_config(config)
                settings["apply_state"] = "applied"
                return self._ok(settings)
            return self._ok(load_web_search_settings(self._install_root))
        except (OSError, ValueError, PluginCenterError, EngineUnavailableError) as exc:
            return self._failed(exc, "15001")

    def save_web_search_settings(self, values: dict[str, Any]) -> dict[str, object]:
        submitted = False
        try:
            client = EngineApiClient(self._install_root)
            hot_applied = client.is_available()
            if hot_applied:
                system = client.request("GET", "/api/v1/system-config")
                config = system.get("config") if isinstance(system, dict) else None
                if not isinstance(config, dict):
                    raise PluginCenterError("无法读取当前机器人核心配置，请刷新后重试。")
                # Build the expected patch with the same validation used for
                # saving. An empty key intentionally leaves saved secrets alone.
                expected = {"provider_settings": {}}
                apply_web_search_values(expected, values)
                apply_web_search_values(config, values)
                # A transport failure during PUT may follow a successful write.
                # Ask for a readback instead of inviting repeated submission.
                submitted = True
                client.request("PUT", "/api/v1/system-config", config)
                verified = client.request("GET", "/api/v1/system-config")
                verified_config = verified.get("config") if isinstance(verified, dict) else None
                if not isinstance(verified_config, dict):
                    raise PluginCenterError("联网搜索设置已提交，但没有收到生效确认，请刷新后重试。")
                verified_settings = verified_config.get("provider_settings")
                if not isinstance(verified_settings, dict) or any(
                    verified_settings.get(key) != value
                    for key, value in expected["provider_settings"].items()
                ):
                    raise PluginCenterError("联网搜索设置已提交，但未能确认生效，请刷新后重试。")
                saved = web_search_settings_from_config(verified_config)
            else:
                saved = save_web_search_settings(self._install_root, values)
            saved["apply_state"] = "applied" if hot_applied else "saved_for_start"
            return self._ok(
                saved,
                message=(
                    "联网搜索设置已热更新，下一条消息使用新配置。"
                    if hot_applied
                    else "联网搜索设置已保存，机器人启动时使用。"
                ),
            )
        except (OSError, ValueError, PluginCenterError, EngineUnavailableError) as exc:
            return self._failed(exc, "15006" if submitted else "15001")

    def set_default_provider(self, provider_id: str, retry_binding: bool = False) -> dict[str, object]:
        with CONFIG_FILE_LOCK:
            return self._switch_default_provider(provider_id, retry_binding=retry_binding)

    def _switch_default_provider(self, provider_id: str, *, retry_binding: bool) -> dict[str, object]:
        started = time.monotonic()
        retry = self._pending_analysis_binding if retry_binding else None
        if retry_binding and (retry is None or retry.provider_id != provider_id):
            return self._failed(ConfigConflictError("本次同步已失效，请重新读取设置。"), "15001")
        self._pending_analysis_binding = None
        try:
            services = load_provider_services(self._install_root, include_references=False)
            selected = next(
                (item for item in services if item.provider_id == provider_id),
                None,
            )
            if selected is None or not selected.configured:
                raise ValueError("所选模型服务不存在或尚未完成配置。")
            if getattr(selected, "service_kind", "chat") != "chat":
                raise ValueError("只有聊天模型可以设为默认回复模型。")
            previous_default = next(
                (item for item in services if item.is_default and item.service_kind == "chat"),
                None,
            )
            previous_model_id = previous_default.provider_id if previous_default else ""
            selected_profile = OpenAIProviderProfile(
                api_key=selected.api_key,
                api_base=selected.api_base,
                model=selected.model,
                source_id=selected.source_id,
                provider_id=selected.provider_id,
                thinking_enabled=selected.thinking_enabled,
                service_kind=selected.service_kind,
                modalities=selected.modalities,
            ).normalized()
            client = EngineApiClient(self._install_root)
            scanned = time.monotonic()
            plugins = client.probe_plugins()
            probed = time.monotonic()
            hot_applied = plugins is not None
            if hot_applied:
                if retry:
                    client.confirm_default_provider(provider_id)
                    previous_model_id = retry.previous_id
                else:
                    previous_model_id = client.set_default_provider(provider_id, switch=True)
            else:
                if retry or not self._lifecycle.maintenance_stopped():
                    raise EngineUnavailableError("无法确认回复引擎已停止。")
                set_default_provider(self._install_root, provider_id)
            applied = time.monotonic()
            binding_state = self._bind_group_analysis_model(
                selected_profile,
                client,
                hot_applied,
                previous_model_id=previous_model_id,
                switch_plugins=plugins,
                retry=retry,
            )
            completed = time.monotonic()
            logging.getLogger(__name__).info(
                "model_switch online=%s scan_ms=%.1f probe_ms=%.1f system_ms=%.1f binding_ms=%.1f total_ms=%.1f",
                hot_applied, (scanned - started) * 1000, (probed - scanned) * 1000,
                (applied - probed) * 1000, (completed - applied) * 1000, (completed - started) * 1000,
            )
            return self._ok(
                {
                    "id": provider_id,
                    "apply_state": "applied" if hot_applied else "saved_for_start",
                    "binding_state": binding_state,
                },
            )
        except AnalysisModelBindingError as exc:
            result = self._failed(exc, "15001")
            result["error"].update(
                switched_id=provider_id, retry_binding=self._pending_analysis_binding is not None,
                detail=str(exc),
            )
            return result
        except (EngineUnavailableError, ConfigConflictError) as exc:
            result = self._failed(exc, "15001")
            detail = ("切换结果待确认，请重新读取模型列表，不要重复提交。"
                      if isinstance(exc, EngineUnavailableError) else str(exc))
            result["error"].update(message=detail, detail=detail, readback_required=True)
            return result
        except (OSError, ValueError, PluginCenterError) as exc:
            return self._failed(exc, "15001")

    def set_default_embedding_provider(self, provider_id: str) -> dict[str, object]:
        try:
            selected = next((item for item in load_provider_services(self._install_root)
                             if item.provider_id == provider_id), None)
            if selected is None or not selected.configured or selected.service_kind != "embedding":
                raise ValueError("请选择一个已配置的向量模型。")
            client = EngineApiClient(self._install_root)
            apply_state = save_embedding_default(
                self._install_root, provider_id, client, client.is_available(),
            )
            return self._ok({"id": provider_id, "apply_state": apply_state},
                            message="默认向量模型已保存，其余向量模型将自动兜底。")
        except (OSError, ValueError, PluginCenterError) as exc:
            return self._failed(exc, "15001")

    def set_provider_thinking(self, provider_id: str, enabled: bool) -> dict[str, object]:
        try:
            requested = self._requested_thinking(enabled)
            client = EngineApiClient(self._install_root)
            hot_applied = client.is_available()
            if hot_applied:
                protocol_applied = client.set_provider_thinking(provider_id, requested)
                save_provider_thinking_preference(
                    self._install_root, provider_id, requested
                )
            else:
                protocol_applied = set_provider_thinking(
                    self._install_root, provider_id, requested
                )
            saved = next(
                (
                    item
                    for item in load_provider_services(self._install_root)
                    if item.provider_id == provider_id
                ),
                None,
            )
            if saved is None or saved.thinking_enabled is not requested:
                raise PluginCenterError("思考模式未能确认保存，请刷新后重试。")
            return self._ok(
                {
                    "id": provider_id,
                    "thinking_enabled": requested,
                    "thinking_supported": protocol_applied,
                    "apply_state": (
                        "applied" if hot_applied and protocol_applied
                        else "saved_for_start" if protocol_applied
                        else "saved_preference"
                    ),
                },
                message=(
                    "思考模式已热更新，下一条消息立即生效。"
                    if hot_applied and protocol_applied
                    else "思考模式已保存，机器人下次启动时生效。"
                    if protocol_applied
                    else "思考模式偏好已保存；当前模型不支持时会自动忽略。"
                ),
            )
        except (OSError, ValueError, PluginCenterError) as exc:
            return self._failed(exc, "15001")

    def _record_provider_test(
        self, attempt: ProviderTestAttempt | None, *, status: str,
        elapsed_ms: float, error_code: str = "",
    ) -> dict[str, object]:
        if attempt is None:
            return {"last_test": None}
        try:
            result = finish_provider_test(
                self._install_root, attempt, load_provider_services(self._install_root),
                status=status, elapsed_ms=elapsed_ms, error_code=error_code,
            )
            return {"last_test": result}
        except (OSError, ValueError) as exc:
            # An actual model result must not become a model failure merely
            # because optional history could not be written to disk.
            finish_provider_test(self._install_root, attempt, (), status=status,
                                 elapsed_ms=elapsed_ms, error_code=error_code)
            logging.getLogger(__name__).warning("Model test completed but its history could not be saved.")
            return {
                "last_test": exc.result if isinstance(exc, ProviderTestHistoryError) else None,
                "history_warning": "本次测试已完成，但测试记录未能保存。",
            }

    def test_provider(self, provider_id: str) -> dict[str, object]:
        attempt = None
        started = time.perf_counter()
        try:
            selected = next((item for item in load_provider_services(self._install_root)
                             if item.provider_id == provider_id), None)
            if selected is None:
                raise ProviderTestError("所选模型服务不存在，请刷新后重试。", code="16001")
            attempt = begin_provider_test(self._install_root, selected)
            client = EngineApiClient(self._install_root)
            if not client.is_available():
                raise ProviderTestError(
                    "回复引擎尚未就绪。请先到运行中心启动机器人，待服务就绪后再返回测试模型。",
                    code="13002",
                )
            data = client.test_provider(provider_id)
            return self._ok({**data, **self._record_provider_test(
                attempt, status="success", elapsed_ms=data["elapsed_ms"],
            )})
        except ProviderTestError as exc:
            result = self._failed(exc, exc.error_code)
            result["error"].update(message=str(exc), detail=str(exc))
        except (OSError, ValueError, PluginCenterError) as exc:
            result = self._failed(exc, "15001")
        result["error"].update(self._record_provider_test(
            attempt, status="error", elapsed_ms=(time.perf_counter() - started) * 1000,
            error_code=result["error"]["code"],
        ))
        return result

    def discover_provider_models(self, values: dict[str, Any]) -> dict[str, object]:
        try:
            provider_id = str(values.get("provider_id") or "").strip()
            selected = next(
                (
                    item
                    for item in load_provider_services(self._install_root)
                    if item.provider_id == provider_id
                ),
                None,
            )
            api_key = _provider_api_key(values, selected)
            api_base = normalize_api_base(str(values.get("api_base") or ""))
            models = discover_openai_models(
                api_key=api_key,
                api_base=api_base,
            )
            return self._ok(
                {"items": list(models), "total": len(models), "api_base": api_base},
                message=f"已读取 {len(models)} 个可用模型。",
            )
        except ProviderTestError as exc:
            result = self._failed(exc, exc.error_code)
            result["error"].update(message=str(exc), detail=str(exc))
            return result
        except (OSError, ValueError) as exc:
            return self._failed(exc, "15001")

    def delete_provider(
        self, provider_id: str, replacement_provider_id: str = ""
    ) -> dict[str, object]:
        try:
            services = load_provider_services(self._install_root)
            selected = next(
                (item for item in services if item.provider_id == provider_id),
                None,
            )
            if selected is None:
                raise ValueError("所选模型服务不存在，请刷新后重试。")
            reference_modules = provider_reference_modules(
                self._install_root, provider_id, strict=True
            )
            embedding_default = bool(getattr(selected, "is_default_embedding", False))
            if embedding_default and EMBEDDING_MODULE not in reference_modules:
                reference_modules = (*reference_modules, EMBEDDING_MODULE)
            needs_replacement = selected.is_default or embedding_default or bool(reference_modules)
            if needs_replacement:
                replacement = next(
                    (
                        item
                        for item in services
                        if item.provider_id == replacement_provider_id
                        and item.provider_id != provider_id
                        and item.configured
                        and getattr(item, "service_kind", "chat") == getattr(selected, "service_kind", "chat")
                    ),
                    None,
                )
                if replacement is None:
                    raise ValueError("请先选择一个已配置的模型接替当前服务及相关功能。")
            client = EngineApiClient(self._install_root)
            if client.is_available():
                snapshots: dict[str, dict[str, Any]] = {}
                prepared: dict[str, dict[str, Any]] = {}
                for module_name in reference_modules:
                    snapshot = client.get_config(module_name)
                    updated, count = replace_provider_value(
                        snapshot["config"], provider_id, replacement_provider_id
                    )
                    if embedding_default and module_name == EMBEDDING_MODULE:
                        updated = with_embedding_default(updated, replacement_provider_id)
                        count += 1
                    if count:
                        snapshots[module_name] = snapshot
                        prepared[module_name] = updated

                applied: list[tuple[str, str]] = []
                try:
                    for module_name, updated in prepared.items():
                        receipt = client.save_config(
                            module_name,
                            updated,
                            base_revision=str(snapshots[module_name]["revision"]),
                        )
                        applied.append(
                            (module_name, str(receipt.get("revision") or ""))
                        )
                    if selected.is_default:
                        client.set_default_provider(replacement_provider_id)
                    client.delete_provider(provider_id, selected.source_id)
                except PluginCenterError:
                    rollback_errors = []
                    for module_name, revision in reversed(applied):
                        try:
                            client.save_config(
                                module_name,
                                snapshots[module_name]["config"],
                                base_revision=revision or None,
                            )
                        except PluginCenterError as rollback_error:
                            rollback_errors.append(rollback_error)
                    if rollback_errors:
                        raise PluginCenterError("模型删除未完成，相关功能绑定未能完整恢复，请重新读取模型列表并核对配置。") from rollback_errors[0]
                    raise
                delete_provider_thinking_preference(
                    self._install_root, provider_id
                )
                hot_applied = True
            else:
                if embedding_default:
                    self._delete_default_embedding_offline(
                        provider_id, replacement_provider_id, reference_modules,
                    )
                else:
                    if reference_modules:
                        replace_provider_references(
                            self._install_root,
                            provider_id,
                            replacement_provider_id,
                        )
                    if selected.is_default:
                        set_default_provider(self._install_root, replacement_provider_id)
                    delete_provider_profile(self._install_root, provider_id)
                hot_applied = False
            if hot_applied and reference_modules:
                message = "模型服务已删除，相关功能已切换并立即生效。"
            elif hot_applied:
                message = "模型服务已删除并立即生效。"
            elif reference_modules:
                message = "模型服务已删除，相关功能已切换。"
            else:
                message = "模型服务已删除。"
            return self._ok(
                {
                    "id": provider_id,
                    "updated_features": list(reference_modules),
                },
                message=message,
            )
        except (OSError, ValueError, PluginCenterError) as exc:
            return self._failed(exc, "15001")

    def _delete_default_embedding_offline(
        self, provider_id: str, replacement_id: str, modules: tuple[str, ...],
    ) -> None:
        with CONFIG_FILE_LOCK:
            config_root = embedding_config_path(self._install_root).parent
            pending = []
            for module in modules:
                path = config_root / f"{module}_config.json"
                original = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
                updated, _ = replace_provider_value(original, provider_id, replacement_id)
                if module == EMBEDDING_MODULE:
                    updated = with_embedding_default(updated, replacement_id)
                pending.append((path, original, updated))
            written = []
            try:
                for path, original, updated in pending:
                    write_json_atomic(path, updated)
                    written.append((path, original, updated))
                delete_provider_profile(self._install_root, provider_id)
            except (OSError, ValueError):
                rollback_errors = []
                for path, original, updated in reversed(written):
                    try:
                        if json.loads(path.read_text(encoding="utf-8-sig")) != updated:
                            raise ValueError("模型绑定已被其他操作修改。")
                        write_json_atomic(path, original)
                    except (OSError, ValueError) as error:
                        rollback_errors.append(error)
                if rollback_errors:
                    raise PluginCenterError("模型删除未完成，相关功能绑定未能完整恢复，请重新读取后核对配置。") from rollback_errors[0]
                raise
