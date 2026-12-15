"""Private Sub2API configuration. No provider credentials are rendered into the page."""
from __future__ import annotations

from html import escape
from pathlib import Path

from wechatrebot_manager.licensing.protocol import LicenseError
from ..free_models import CONFIG_FILENAME, ModelConfig, SUB2_API
from .auth import private_json


def _current(directory: Path) -> ModelConfig | None:
    try:
        return ModelConfig.load(directory / CONFIG_FILENAME)
    except LicenseError as exc:
        if exc.code == "models_disabled":
            return None
        raise


def update_models(directory: Path, fields) -> str:
    path = directory / CONFIG_FILENAME
    if fields.get("confirm") != "on":
        raise LicenseError("confirmation_required", "请先确认免费模型的开放范围。")
    if fields.get("action") == "disable":
        path.unlink(missing_ok=True)
        return "disabled"
    if fields.get("action") != "save" or fields.get("scope") not in {"group", "list"}:
        raise LicenseError("invalid_data", "请选择免费模型开放范围。")
    key = str(fields.get("key", "")).strip()
    if not key:
        current = _current(directory)
        key = current.key if current else ""
    models = "group" if fields["scope"] == "group" else str(fields.get("models", "")).split()
    if not models:
        raise LicenseError("invalid_data", "请至少填写一个开放的聊天模型 ID。")
    config = ModelConfig.validated(key, models)
    private_json(path, {"api_key": config.key, "models": config.models if config.models is not None else "group"},
                 replace=True)
    return fields["scope"]


def model_settings(directory: Path, session, form, field) -> str:
    try:
        config = _current(directory)
        summary = "已配置" if config else "未开放"
    except LicenseError:
        config = None
        summary = "配置读取失败，请重新填写后保存"
    group = config is not None and config.models is None
    values = "\n".join(config.models) if config and config.models else ""
    fields = (
        '<input type="hidden" name="action" value="save">'
        + field("key", "Sub2API 专用密钥", kind="password", max_length=4096, required=not config,
                extra='autocomplete="new-password" placeholder="已配置时留空沿用原密钥"')
        + '<label>开放范围<select name="scope"><option value="list">仅开放指定聊天模型</option>'
        f'<option value="group" {"selected" if group else ""}>同步专用分组的全部聊天模型</option></select></label>'
        '<label>指定模型 ID（每行一个）'
        f'<textarea name="models" rows="6" maxlength="130000" spellcheck="false">{escape(values)}</textarea></label>'
        '<p class="hint">同步分组时忽略上面的名单，每两分钟刷新。请使用仅包含免费聊天模型的专用分组，'
        '分组新增模型也会自动开放。自备模型不受影响。</p>'
        '<label><input type="checkbox" required name="confirm">已核对模型范围并确认由运营方承担上游用量</label>'
        '<button type="submit">保存免费模型</button>'
    )
    body = (f'<section class="panel"><h2>免费聊天模型 · {summary}</h2>'
            f'<p class="hint">上游 {escape(SUB2_API)}。有效试用、月卡和年卡均可使用。用户自行选择，'
            '不收取模型费用。密钥仅保存在服务端，保存后不回显。</p>'
            + form(session, "models", fields) + '</section>')
    if config:
        body += '<details class="panel"><summary>暂停提供免费模型</summary>' + form(
            session, "models", '<input type="hidden" name="action" value="disable">'
            '<label><input type="checkbox" required name="confirm">确认移除密钥和名单，新的免费调用将不可用</label>'
            '<button type="submit" class="danger">关闭免费模型</button>') + '</details>'
    return body
