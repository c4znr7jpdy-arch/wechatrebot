"""Private Sub2API configuration. No provider credentials are rendered into the page."""
from __future__ import annotations

from html import escape
from pathlib import Path

from wechatrebot_manager.licensing.protocol import (
    FREE_IMAGE_DEFAULT_MONTHLY_LIMIT,
    FREE_IMAGE_MAX_MONTHLY_LIMIT,
    LicenseError,
)
from ..free_models import CONFIG_FILENAME, FreeModelsBundle, ImageModelConfig, ModelConfig, SUB2_API
from .auth import private_json


def _current_bundle(directory: Path) -> FreeModelsBundle:
    try:
        return FreeModelsBundle.load(directory / CONFIG_FILENAME)
    except LicenseError as exc:
        if exc.code == "models_disabled":
            return FreeModelsBundle()
        raise


def _write_bundle(path: Path, bundle: FreeModelsBundle) -> None:
    if bundle.chat is None and bundle.image is None:
        path.unlink(missing_ok=True)
        return
    private_json(path, bundle.to_dict(), replace=True)


def update_models(directory: Path, fields) -> str:
    path = directory / CONFIG_FILENAME
    action = str(fields.get("action") or "")
    confirmed = (
        fields.get("image_confirm") == "on" or fields.get("confirm") == "on"
        if action in {"save_image", "disable_image"}
        else fields.get("confirm") == "on"
    )
    if not confirmed:
        raise LicenseError("confirmation_required", "请先确认免费模型的开放范围。")
    try:
        bundle = _current_bundle(directory)
    except LicenseError:
        bundle = FreeModelsBundle()

    if action == "disable":
        _write_bundle(path, FreeModelsBundle(chat=None, image=bundle.image))
        return "disabled"
    if action == "disable_image":
        _write_bundle(path, FreeModelsBundle(chat=bundle.chat, image=None))
        return "image_disabled"
    if action == "save":
        if fields.get("scope") not in {"group", "list"}:
            raise LicenseError("invalid_data", "请选择免费模型开放范围。")
        key = str(fields.get("key", "")).strip()
        if not key and bundle.chat is not None:
            key = bundle.chat.key
        models = "group" if fields["scope"] == "group" else str(fields.get("models", "")).split()
        if not models:
            raise LicenseError("invalid_data", "请至少填写一个开放的聊天模型 ID。")
        config = ModelConfig.validated(key, models)
        _write_bundle(path, FreeModelsBundle(chat=config, image=bundle.image))
        return fields["scope"]
    if action == "save_image":
        scope = str(fields.get("image_scope") or fields.get("scope") or "")
        if scope not in {"group", "list"}:
            raise LicenseError("invalid_data", "请选择免费生图模型开放范围。")
        key = str(fields.get("image_key") or fields.get("key") or "").strip()
        if not key and bundle.image is not None:
            key = bundle.image.key
        raw_models = fields.get("image_models") if "image_models" in fields else fields.get("models", "")
        models = "group" if scope == "group" else str(raw_models or "").split()
        if not models:
            raise LicenseError("invalid_data", "请至少填写一个开放的生图模型 ID。")
        raw_limit_val = fields.get("image_monthly_limit") if "image_monthly_limit" in fields else fields.get("monthly_limit", FREE_IMAGE_DEFAULT_MONTHLY_LIMIT)
        raw_limit = str(raw_limit_val).strip()
        try:
            monthly_limit = int(raw_limit)
        except ValueError:
            raise LicenseError(
                "invalid_data",
                f"每月免费生图张数须为 1 至 {FREE_IMAGE_MAX_MONTHLY_LIMIT} 的整数。",
            ) from None
        allow_trial = fields.get("image_allow_trial") == "on" or fields.get("allow_trial") == "on"
        image_config = ImageModelConfig.validated(
            key, models, monthly_limit=monthly_limit, allow_trial=allow_trial,
        )
        _write_bundle(path, FreeModelsBundle(chat=bundle.chat, image=image_config))
        return "image_" + scope
    raise LicenseError("invalid_data", "请选择免费模型开放范围。")


def model_settings(directory: Path, session, form, field) -> str:
    try:
        bundle = _current_bundle(directory)
        chat_summary = "已配置" if bundle.chat else "未开放"
        image_summary = "已配置" if bundle.image else "未开放"
    except LicenseError:
        bundle = FreeModelsBundle()
        chat_summary = "配置读取失败，请重新填写后保存"
        image_summary = "配置读取失败，请重新填写后保存"

    config = bundle.chat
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
    body = (f'<section class="panel"><h2>免费聊天模型 · {chat_summary}</h2>'
            f'<p class="hint">上游 {escape(SUB2_API)}。有效试用、月卡和年卡均可使用。用户自行选择，'
            '不收取模型费用。密钥仅保存在服务端，保存后不回显。</p>'
            + form(session, "models", fields) + '</section>')
    if config:
        body += '<details class="panel"><summary>暂停提供免费聊天模型</summary>' + form(
            session, "models", '<input type="hidden" name="action" value="disable">'
            '<label><input type="checkbox" required name="confirm">确认移除聊天密钥和名单，新的免费聊天调用将不可用</label>'
            '<button type="submit" class="danger">关闭免费模型</button>') + '</details>'

    img = bundle.image
    img_group = img is not None and img.models is None
    img_values = "\n".join(img.models) if img and img.models else ""
    img_limit = img.monthly_limit if img else FREE_IMAGE_DEFAULT_MONTHLY_LIMIT
    img_trial_checked = "checked" if (img and img.allow_trial) else ""
    img_fields = (
        '<input type="hidden" name="action" value="save_image">'
        + field("image_key", "Sub2API 生图专用密钥", kind="password", max_length=4096, required=not img,
                extra='autocomplete="new-password" placeholder="已配置时留空沿用原密钥"')
        + '<label>开放范围<select name="image_scope"><option value="list">仅开放指定生图模型</option>'
        f'<option value="group" {"selected" if img_group else ""}>同步专用分组的全部模型</option></select></label>'
        '<label>指定生图模型 ID（每行一个，如 gpt-image-2.6）'
        f'<textarea name="image_models" rows="4" maxlength="130000" spellcheck="false">{escape(img_values)}</textarea></label>'
        f'<label>每人每月免费张数（自然月 1 日重置）'
        f'<input type="number" name="image_monthly_limit" min="1" max="{FREE_IMAGE_MAX_MONTHLY_LIMIT}" '
        f'value="{img_limit}" required></label>'
        f'<label><input type="checkbox" name="image_allow_trial" {img_trial_checked}>同时允许 24 小时免费试用使用（不勾选则仅限月卡/年卡）</label>'
        '<label><input type="checkbox" required name="image_confirm">已核对生图模型范围与月额度，并确认由运营方承担上游用量</label>'
        '<button type="submit">保存免费生图模型</button>'
    )
    body += (f'<section class="panel"><h2>免费生图模型 · {image_summary}</h2>'
             f'<p class="hint">上游 {escape(SUB2_API)}。支持文生图与改图，按每份授权自然月计次，上游生图失败自动退回额度，不白扣。</p>'
             + form(session, "models", img_fields) + '</section>')
    if img:
        body += '<details class="panel"><summary>暂停提供免费生图模型</summary>' + form(
            session, "models", '<input type="hidden" name="action" value="disable_image">'
            '<label><input type="checkbox" required name="image_confirm">确认移除生图密钥和名单，新的免费生图调用将不可用</label>'
            '<button type="submit" class="danger">关闭免费生图模型</button>') + '</details>'
    return body
