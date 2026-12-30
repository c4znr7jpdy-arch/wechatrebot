from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any

from .feature_policy import RETIRED_PLUGIN_MODULES
from .install_paths import INSTALL_MARKER
from .launcher import port_accepting
from .payload import sha256_file
from .version_slots import active_version_root
from .wechat_path import validate_wechat_executable


_SENSITIVE_KEY = re.compile(
    r"(?:^keys?$|api.?key|authorization|cookie|credential|password|secret|token)",
    re.IGNORECASE,
)
_PRIVATE_IDENTIFIER_KEY = re.compile(
    r"(?:admins?_id|wxid|group.?id|user.?id)",
    re.IGNORECASE,
)
_SECRET_VALUE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{8,}\b|\bAIza[0-9A-Za-z_-]{20,}\b|\btvly-[0-9A-Za-z_-]{8,}\b|\bBearer\s+[A-Za-z0-9._-]{12,}\b)"
)


def white_label_terms(value: Any) -> Any:
    """Remove implementation brand names from customer-facing diagnostics."""
    def clean(text: str) -> str:
        text = re.sub(r"天使(?:之)?心|(?i:angel[-_ ]?heart)", "robot-core", text)
        text = re.sub(r"(?i)kawayiyokami", "core-maintainer", text)
        text = re.sub(r"(?i)astrbot", "engine", text)
        text = re.sub(r"(?i)new[-_ ]?hook", "wechat-connection", text)
        text = re.sub(r"(?i)hook", "wechat-connection", text)
        return text

    if isinstance(value, dict):
        return {clean(str(key)): white_label_terms(child) for key, child in value.items()}
    if isinstance(value, list):
        return [white_label_terms(item) for item in value]
    if isinstance(value, str):
        return clean(value)
    return value


@dataclass(frozen=True, slots=True)
class DiagnosticCheck:
    name: str
    ok: bool
    severity: str
    message: str


def redact_sensitive(value: Any, *, key: str = "") -> Any:
    if _SENSITIVE_KEY.search(key) or _PRIVATE_IDENTIFIER_KEY.search(key):
        return "***REDACTED***"
    if isinstance(value, dict):
        return {
            str(child_key): redact_sensitive(child_value, key=str(child_key))
            for child_key, child_value in value.items()
        }
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, str):
        return _SECRET_VALUE.sub("***REDACTED***", value)
    return value


def _replace_case_insensitive(value: str, source: str, replacement: str) -> str:
    if not source:
        return value
    return re.sub(re.escape(source), lambda _match: replacement, value, flags=re.IGNORECASE)


def redact_local_paths(value: Any, replacements: dict[str, str]) -> Any:
    normalized = sorted(
        ((str(source), target) for source, target in replacements.items() if source),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    if isinstance(value, dict):
        return {
            str(key): redact_local_paths(child, replacements)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [redact_local_paths(item, replacements) for item in value]
    if isinstance(value, str):
        result = value
        for source, replacement in normalized:
            result = _replace_case_insensitive(result, source, replacement)
        return result
    return value


def _load_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None, "文件不存在"
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"无法读取：{exc}"
    if not isinstance(payload, dict):
        return None, "JSON 根节点不是对象"
    return payload, None


def _installed_payload_summary(path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    files = payload.get("files")
    return {
        "schema_version": payload.get("schema_version"),
        "file_count": len(files) if isinstance(files, list) else None,
        "file_list_valid": isinstance(files, list),
        "manifest_size": path.stat().st_size,
        "manifest_sha256": sha256_file(path),
    }


def _feature_configuration_issues(plugin_root: Path, feature: dict[str, Any]) -> list[str]:
    module = str(feature.get("module") or "").strip()
    display_name = str(feature.get("display_name") or module or "未命名功能")
    mode = str(feature.get("configuration") or "").strip()
    root = plugin_root / module
    issues: list[str] = []
    if not module:
        return [f"{display_name}：功能目录缺失"]
    if not root.is_dir():
        # Optional features can be removed by the customer. Their absence must
        # not prevent the remaining robot services from starting again.
        if feature.get("default_enabled") is False:
            return []
        return [f"{display_name}：功能目录缺失"]
    if mode in {"schema", "schema-and-page"}:
        schema, schema_error = _load_json(root / "_conf_schema.json")
        if schema_error is not None or not schema:
            issues.append(f"{display_name}：配置表单定义缺失或无效")
    if mode in {"page", "schema-and-page", "page-and-global-schedule-center"}:
        page_root = root / "pages"
        if not page_root.is_dir() or not any(page_root.rglob("index.html")):
            issues.append(f"{display_name}：高级配置页面缺失")
    if mode not in {
        "none",
        "schema",
        "page",
        "schema-and-page",
        "page-and-global-schedule-center",
    }:
        issues.append(f"{display_name}：配置方式未登记")
    return issues


def collect_diagnostics(install_root: str | Path) -> dict[str, Any]:
    root = Path(install_root).expanduser().resolve()
    checks: list[DiagnosticCheck] = []
    captured: dict[str, Any] = {}

    marker, error = _load_json(root / INSTALL_MARKER)
    marker_ready = error is None and marker is not None and marker.get("state") == "ready"
    checks.append(
        DiagnosticCheck(
            "install-marker",
            marker_ready,
            "error",
            error or f"安装状态：{marker.get('state')!r}",
        )
    )
    if marker is not None:
        captured["install_marker"] = marker

    for name, path in (
        ("manager_config", root / "config" / "manager.json"),
        ("brand_config", root / "config" / "brand.json"),
        ("bridge_config", root / "app" / "bridge" / "config.json"),
        ("engine_config", root / "app" / "astrbot" / "data" / "cmd_config.json"),
        ("installed_payload", root / "config" / "installed-payload.json"),
    ):
        payload, config_error = _load_json(path)
        checks.append(
            DiagnosticCheck(
                name.replace("_", "-"),
                config_error is None,
                "error",
                config_error or "配置可读取",
            )
        )
        if payload is not None:
            captured[name] = (
                _installed_payload_summary(path, payload)
                if name == "installed_payload"
                else redact_sensitive(payload)
            )

    code_root = active_version_root(root)
    feature_set_path = code_root / "legal" / "feature-set.json"
    if not feature_set_path.is_file() and code_root != root:
        feature_set_path = root / "legal" / "feature-set.json"
    feature_set, feature_error = _load_json(feature_set_path)
    feature_items = feature_set.get("features") if feature_set is not None else None
    active_feature_items = (
        [
            feature for feature in feature_items
            if not isinstance(feature, dict)
            or str(feature.get("module") or "") not in RETIRED_PLUGIN_MODULES
        ]
        if isinstance(feature_items, list)
        else None
    )
    feature_issues: list[str] = []
    if isinstance(active_feature_items, list):
        plugin_root = code_root / "app" / "astrbot" / "data" / "plugins"
        for feature in active_feature_items:
            if not isinstance(feature, dict):
                feature_issues.append("功能清单条目格式错误")
                continue
            feature_issues.extend(_feature_configuration_issues(plugin_root, feature))
    feature_ready = (
        feature_error is None
        and isinstance(active_feature_items, list)
        and bool(active_feature_items)
        and not feature_issues
    )
    checks.append(
        DiagnosticCheck(
            "feature-bundle",
            feature_ready,
            "error",
            feature_error
            or (
                "；".join(feature_issues)
                if feature_issues
                else f"已交付 {len(active_feature_items)} 项功能"
            ),
        )
    )
    if isinstance(active_feature_items, list):
        captured["feature_bundle"] = {
            "feature_count": len(active_feature_items),
            "issue_count": len(feature_issues),
        }

    required_files = [
        ("python-runtime", root / "runtime" / "python" / "python.exe"),
        ("engine-runtime", root / "app" / "astrbot" / ".astrbot"),
        ("wechat-connection-launcher", code_root / "app" / "bridge" / "vendor" / "hook" / "x64 inject.exe"),
        (
            "wechat-connection-library",
            code_root
            / "app"
            / "bridge"
            / "vendor"
            / "hook"
            / "libGLESv1-c2c-video-v2.dll",
        ),
        ("wechat-connection-integrity", code_root / "legal" / "hook-binaries.json"),
    ]
    vxapi_dll = code_root / "app" / "bridge" / "vendor" / "hook" / "vxapi.dll"
    if vxapi_dll.is_file() or (
        isinstance(captured.get("manager_config"), dict)
        and str(captured["manager_config"].get("wechat_version") or "") == "4.2.2.13"
    ):
        required_files.append(("wechat-connection-library-42213", vxapi_dll))
    for name, path in required_files:
        exists = path.is_file()
        checks.append(
            DiagnosticCheck(name, exists, "error", "文件存在" if exists else "文件缺失")
        )

    optional_media_tools = (
        ("ffmpeg", root / "runtime" / "ffmpeg" / "bin" / "ffmpeg.exe"),
        ("ffprobe", root / "runtime" / "ffmpeg" / "bin" / "ffprobe.exe"),
    )
    for name, path in optional_media_tools:
        exists = path.is_file()
        checks.append(
            DiagnosticCheck(
                name,
                exists,
                "warning",
                "文件存在" if exists else "未随包提供；视频转码功能可能不可用",
            )
        )

    manager = captured.get("manager_config", {})
    wechat_exe = manager.get("wechat_exe_path") if isinstance(manager, dict) else None
    if isinstance(wechat_exe, str) and wechat_exe.strip():
        item = validate_wechat_executable(wechat_exe)
        checks.append(
            DiagnosticCheck(
                "wechat-executable",
                item.supported,
                "error",
                "微信路径、版本与架构受支持"
                if item.supported
                else "；".join(item.errors),
            )
        )
    else:
        checks.append(
            DiagnosticCheck("wechat-executable", False, "error", "未配置微信主程序路径")
        )
    ports = manager.get("ports", {}) if isinstance(manager, dict) else {}
    port_state: dict[str, Any] = {}
    if isinstance(ports, dict):
        for name, value in ports.items():
            try:
                port = int(value)
                accepting = port_accepting("127.0.0.1", port)
                port_state[str(name)] = {"port": port, "accepting": accepting}
            except (TypeError, ValueError):
                port_state[str(name)] = {"port": value, "error": "端口格式错误"}
    captured["local_ports"] = port_state

    error_count = sum(not item.ok and item.severity == "error" for item in checks)
    warning_count = sum(not item.ok and item.severity == "warning" for item in checks)
    report = {
        "schema_version": 1,
        "ok": error_count == 0,
        "install_root": "<INSTALL_ROOT>",
        "summary": {
            "error_count": error_count,
            "warning_count": warning_count,
            "check_count": len(checks),
        },
        "checks": [asdict(item) for item in checks],
        "configuration": captured,
    }
    replacements = {
        str(root): "<INSTALL_ROOT>",
        str(Path.home()): "<USER_HOME>",
    }
    if isinstance(wechat_exe, str):
        replacements[wechat_exe] = "<WECHAT_EXE>"
    return white_label_terms(redact_local_paths(report, replacements))


def diagnostic_error_messages(report: dict[str, Any]) -> tuple[str, ...]:
    checks = report.get("checks")
    if not isinstance(checks, list):
        return ("诊断报告格式错误。",)
    return tuple(
        f"{item.get('name', 'unknown')}：{item.get('message', '检查失败')}"
        for item in checks
        if isinstance(item, dict)
        and not item.get("ok")
        and item.get("severity") == "error"
    )
