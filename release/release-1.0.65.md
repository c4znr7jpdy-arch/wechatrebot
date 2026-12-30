# 1.0.65 修复微信 4.2.2.13 原地升级后桥接配置未自动切换导致无法拉起微信

线上基线为 1.0.64。本次采用快速分层 A/B 更新（`--layered`）发布：仅构建、签名并上传发生变更的 `code` 层；`native` 层、固定运行壳（`shell`）、资源层（`assets`）与便携运行环境（`runtime-environment.json`）均直接复用已发布公网资产。

## 修复内容

- **修复同路径升级微信后未切换到 `vxapi_42213` 后端的问题**：
  - 当用户在同一微信安装路径从 `4.1.8.27` 升级到 `4.2.2.13`（或从 `1.0.63` 升级到 `1.0.64`）时，`lifecycle` 启动前现在同时校验 `manager.json` 中的微信版本号与 `app/bridge/config.json` 中的 `hook_backend` / `hook_dll_path`，自动刷新为 `vxapi_42213` 与 `vendor/hook/vxapi.dll`，不再误走旧版 `x64 inject.exe` 注入流程。
  - `write_runtime_configs` 与 `bridge_config_payload` 优先读取磁盘上真实 `Weixin.exe` 的 PE 版本号，防止保存其他配置时被旧 `manager.json` 缓存版本号回写覆盖。
- **增强 4.2.2.13 启动稳定性与日志可观测性**：
  - 在检测到新拉起的独立微信 4.2.2.13 主窗口后增加短暂初始化稳定等待，再执行 `VX_AttachByPid` 附着；补充 `vxapi_42213` 启动、附着及 `1001` 就绪关键日志。

回退目标为 [1.0.64](https://github.com/c4znr7jpdy-arch/wechatrebot/releases/tag/v1.0.64)。
