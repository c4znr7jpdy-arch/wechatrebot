# 1.0.69 修复图来发送与 n 秒撤回、短剧推荐卡片封面、入退群通知卡片及入站图片 CDN 校验

线上基线为 1.0.68。本次采用快速分层 A/B 更新（`--layered`）发布并同步阿里云 OSS 国内加速镜像：仅构建、签名并上传发生变更的 `code` 层；`native` 层、固定运行壳（`shell`）、资源层（`assets`）与便携运行环境（`runtime-environment.json`）均直接复用已发布公网资产。

## 修复与优化

- **修复「图来」命令发送失败并完善发送后 n 秒自动撤回**：
  - `VxApiHookClient._upload_media`（`10410`）新增对 CDN 传输瞬断错误（`WSA 10054` / `send failed` / `recv failed` / 超时等）的退避重试；`send_image` 在携带 `original_path` 的原图上传失败时自动降级为 `thumb_path + mid_path` 压缩图上传，消除大图上传失败问题。
  - `jiang_commands`「图来」命令标记 `event.is_at_or_wake_command = True` 并携带 `_wechatrebot_delivery="reply"` / `_wechatrebot_wake=True`，避免仅点名群拦截兜底回复；同时支持功能中心配置 `setu_recall_enabled` / `setu_recall_seconds` 与指令内临时指定撤回秒数（如 `图来 15` / `图来 30秒`，范围 1–120 秒）。
- **修复「短剧推荐」等链接卡片在微信 4.2.2.13 上不显示封面图**：
  - `vxapi_media.prepare_link_card_thumb` 将外链封面安全下载并压缩为 `<=24 KiB`（长边 `<=180px`）JPEG 缩略图。
  - `VxApiHookClient.send_link_card` 自动通过 `10410(file_type="image")` 上传非白名单外链封面，并将 `<cdnthumburl>` / `<cdnthumbaeskey>` / `<cdnthumblength>` / `<cdnthumbwidth>` / `<cdnthumbheight>` / `<cdnthumbmd5>` / `<encryver>0</encryver>` 写入 `<appattach>`（同时保留 `wx.qlogo.cn` 头像快路径与失败回退），修复短剧推荐与各类外链卡片无封面问题。
- **优化入群欢迎与退群通知卡片文案**：
  - `jiang_group_notice` 入群与退群卡片统一移除 `群昵称:` 行，第一行仅展示 `名称: ...`，第二行取功能中心自定义配置（入群取 `welcome_tail`，退群取 `leave_body`）。
  - 退群通知 `leave_body` 默认值改为 `时间：{leave_time}`（格式 `YYYY-MM-DD HH:MM:SS`，北京时间），取代原先的 `离开了 {group_name}`，并对升级后的存量 `jiang_group_notice_config.json` 自动平滑迁移。
  - `vxapi_events` 的 `3006` 入群事件不再将微信昵称重复写入 `group_nickname`。
- **修复微信 4.2.2.13 入站图片 `10420` 下载解密大小校验失败**：
  - `hook_bridge.inbound_image` 从入站 `<img length/hdlength/cdnthumblength>` 提取明文 `file_size`，并在 `app._download_cdn_candidates` 调用 `10420` 时显式透传，彻底消除 `解密后大小不符` 报错；同时为 `10420` 增加瞬断自动重试。

回退目标为 [1.0.68](https://github.com/c4znr7jpdy-arch/wechatrebot/releases/tag/v1.0.68)。
