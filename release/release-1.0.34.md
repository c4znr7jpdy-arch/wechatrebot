# 1.0.34 极速分层 A/B 更新架构过渡版

线上基线为 1.0.33。本次采用双协议（`--dual-protocol`）发布：同时提供旧版完整应用包、标准 Inno Setup 在线安装器以及新版分层 A/B 资产（`shell` / `code` / `assets` / `native`），复用已发布的签名运行环境（`runtime-environment.json`）；依赖锁、Python、FFmpeg 和环境包均无变化，不重建完整环境。

- 全新分层 A/B 版本槽位与固定 `--onedir` 轻壳架构（#248）：
  - 客户端引入 `current.json` 原子版本指针、`versions/<slot>/` 只读版本槽位与固定无业务代码的 `--onedir` 轻壳 `WeChatReBotShell.exe`（去除 `%TEMP%\_MEI` 自解压），并内置首次启动确认与未确认/崩溃自动回滚（`UPD-1009`）。
  - 拆分 `code` / `assets` / `native` / `shell` 分层内容寻址包，未变更层通过 NTFS 硬链接零拷贝复用，变更层单趟流式解压并校验；运行环境指纹与 `runtime/environment-receipt.json` 一致时直接跳过 32,363 个文件的全盘重哈希。
  - 清单预留多源 `mirrors` 回退位，继续严格执行 Ed25519 签名与 SHA-256 校验。
  - 完整适配 AstrBot 引擎（含插件目录与 WebUI `dist`）、Hook 桥接、授权守卫、定时任务与各插件的数据/配置路径隔离，客户数据原位保留不迁移、不写入只读版本槽。
- 1.0.33 老用户平滑过渡：老客户端按既有流程升级到 1.0.34 后自动幂等建立 `versions/` 与 `current.json`；自 1.0.35 起日常发版可直接切换至 `--layered` 极速更新模式（仅下载约 7~8 MB `code` 层，绕过更新进度弹窗，数秒完成重启切换）。
- 收录 1.0.33 之后已合入 `master` 的 GitHub 发布器网络重试与冒烟缓存加固（#247）及 Windows 长路径（`MAX_PATH`）A/B 解压兼容修复。

候选对应已合入 `master` 且通过全量 CI 的提交（PR #248 全部 7 项 CI 检查，含 5,811 项 `manager` 回归、全量 `browser-1`/`browser-2`/`player` 及真实 `frozen-manager` 轻壳自检均已通过）。

发布时将产物、SHA-256、环境清单、分层状态（`layered-state.json`）、原稳定清单和最终发布回执归档至 `artifacts/r34`；对全部新产物和复用的历史环境资产执行公网大小与 SHA-256 校验后切换 `stable`，完成从 GitHub 下载更新包的冒烟校验后再提升 `Latest`。回滚目标为 1.0.33，历史环境资产保留。

沿用已授权的 `NotSigned` Windows 产物交付策略，更新及环境清单继续执行 Ed25519 验签。本次未更换 HOOK、增加依赖或第三方组件；既有许可证、商业授权等人工记录保持 `pending`，真实微信、干净 Windows 和安全软件兼容性未在本会话重新验收。不修改维护者正在使用的客户端安装目录，也不启动机器人。
