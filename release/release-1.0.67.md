# 1.0.67 深度修复微信 4.2.2.13 头像覆写、登录后附着竞态、原生视频与卸载进程隔离等 9 项缺陷

线上基线为 1.0.66。本次采用快速分层 A/B 更新（`--layered`）发布：仅构建、签名并上传发生变更的 `code` 层；`native` 层、固定运行壳（`shell`）、资源层（`assets`）与便携运行环境（`runtime-environment.json`）均直接复用已发布公网资产。

## 修复与优化

- **修复登录时机器人头像被清零**：`BridgeState.set_identity` 在同一 `wxid` 再次同步（例如 `onebot.set_identity(wxid, nickname)` 传入默认空头像）时保留已有非空 `bot_avatar` 与 `bot_nickname`，避免每次登录擦除头像并消除多余的 `10103` 回退等待。
- **加固登录后附着检测并消除阻塞与 `1001`/`1003` 竞态**：
  - `has_open_db_storage` 精确匹配 `\db_storage\` 下的 `.db`/`.db-wal`/`.db-shm` 句柄；`wait_until_wechat_logged_in` 并行轮询 `db_storage` 与用户互斥锁，不再将 `db_storage` 强绑在互斥锁之后，登录就绪稳定窗口调整为 `2.0s`。
  - `VxApiRuntime.attach_pid` 经 `asyncio.to_thread` 执行原生 `VX_AttachByPid`，避免附着阶段阻塞 `/api/health` 轮询；收到 `1001` 就绪包时立即绑定 `_client_id`，消除紧随其后的 `1003` 登录事件调用 `10400` 时尚未绑定 `clientId` 的竞态。
- **修复 `10400` CDN 初始化伪成功缓存**：`_ensure_vxapi_cdn_initialized` 仅在 `10400` 返回 `data.status == 1` 时缓存已初始化账号；遇到 `status=0` 或瞬时异常时延迟 `2.0s` 自动重试一次。
- **启用 4.2.2.13 原生视频发送与旧配置自动升级**：`runtime_config.bridge_config_payload` 对 `vxapi_42213` 默认输出 `video_send_mode="native"`（直连 `10410(video)` + `10532`，失败自动降级文件），同时 `wechat_config_matches_environment` 自动识别并升级既有 `1.0.66` 配置中的 `video_send_mode="file"`。
- **修复卸载时孤立 4.2.2.13 机器人微信进程**：`uninstaller.stop_installation_processes` 在停止 `python.exe` 前先读取 `app/bridge/var/attached-wechat.json`，严格核对 `(pid, creation_time)` 与进程名后精准结束机器人微信，既不残留孤立窗口也绝不误关个人微信。
- **修复入站表情包下载与多项媒体/XML 边界问题**：
  - 入站 `wx_type=47` 表情包新增 `<emoji cdnurl="https://...">` HTTP 下载校验兜底，恢复表情图片转发。
  - `vxapi_media` 支持未转义裸 `&` 的 XML 容错解析、修正 `extract_video_cdn` 原片 URL 与 AES 密钥配对、强制校验转码后 SILK v3 带 `0x02` 头部。
  - `vxapi_client` 修正空 `wxids` 的 `send_at_text` 降级 `send_text`、裸 `@所有人` 补空格正文、群引用回退 XML 的 `<fromusr>` 填写群 ID、以及无后缀自定义文件名在 `10542` 自动补齐扩展名。

回退目标为 [1.0.66](https://github.com/c4znr7jpdy-arch/wechatrebot/releases/tag/v1.0.66)。
