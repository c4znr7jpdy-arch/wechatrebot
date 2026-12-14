# 1.0.36 全项目稳定性加固、18 项缺陷修复与服务域名迁移

线上基线为 1.0.35。本次使用 `--layered` 分层 A/B 更新发布：因修复跨壳回滚更新了固定轻壳入口（`scripts/shell_entry.py`），本次将重建轻壳（`shell`）与 `code` 层；资源层（`assets`）、原生依赖层（`native`）与运行环境（`runtime-environment.json`）均直接复用历史公网资产。

- 修复大群请求并发时 `/api/health` 误判离线（11007）：
  - 桥接跟踪在途 HOOK 请求并在忙时使用 Windows 内核 TCP 监听表确认 19088 监听状态，放宽探针超时至 0.8s，`group_directory` 正确将 `hook_ready=False` 视为临时不可用而非登出。
- 修复全项目审计排查出的 18 项缺陷：
  - **数据与更新安全**：A/B 更新改为先解压下载层再硬链接复用层并禁止覆盖已存在目标；备份改为 SQLite 在线快照并在恢复前清理残留 `-wal`/`-shm`/`-journal` 伴生文件；修复跨壳回滚被 `WECHATREBOT_SHELL_FORWARDED` 拦截与 `Popen` 失败未回退指针；修复纯分层版本 `--rollback` 大小错配；卸载接入 Windows 长路径并隔离薄壳源码到 `%TEMP%`；A/B 启动确认后立即清理过期 `.pending-*` 缓存目录并为清单检查增加瞬时 SSL EOF 重试。
  - **运行时稳定性、授权与安全隔离**：AstrBot 与桥接异步路径的授权检查全部卸载至 `asyncio.to_thread()` 并去重；NTP 正向校时在同启动会话内严格按单调时钟推进 `trusted_time`，同时容忍慢时钟本机事件时间戳；`ContactDirectoryService` 保留 `GroupDirectoryUnavailable` 并同步清理旧账号缓存；诊断脱敏补齐 AstrBot `"key"` 与 `AIza`/`tvly-`/`Bearer` 凭证并修复 Unicode 大小写替换；定时任务支持暂停旧版 `definition_version=0` 记录并保留运行中状态；桥接 `/send_raw_xml` 补齐回环/来源/令牌校验，`send_voice` 透传群回复策略，入站贴纸跳过无缓冲原生下载，语音回退解析 `<voicemsg>` XML，原生图片/语音下载禁用 `retry_read`；修复前端功能中心跨页事件重复绑定、插件页并发串配/死代码/隐藏报错与切号筛选残留；修复 `schedules.py` SQLite 句柄关闭、`chat_history.py` URI 编码与删除后缓存立即失效、普通停止清理子进程树及 `wechat_path.py` Win32 `ctypes` 原型与空指针校验。
- 服务域名切换至 `yyslss.online`（保留 GitHub 主更新通道）：
  - 激活与二维码服务切换至 `https://ss.yyslss.online/wechatrebot-license`；
  - 短剧播放器与短链选集切换至 `https://player.yyslss.online/short-drama/...`；
  - 默认模型网关切换至 `https://api.yyslss.online/v1`；
  - 新增幂等无感迁移 `migrate_service_domains()`，老用户升级后自动把已有配置中的旧官方地址迁移到新域名，不改动用户自定义地址。

发布时将新轻壳、`code` 层、SHA-256、`layered-state.json` 和最终发布回执归档至 `artifacts/r36`，对全部新产物和复用的历史资产执行公网校验后切换 `stable` 并完成远端分层冒烟测试，随后提升 `Latest`。回滚目标为 1.0.35。
