# Agent 执行边界

本仓库由个人维护。默认在本地修改、提交并直接推送到 `master`，不创建任务分支或 PR。操作步骤见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 工作区与主干

- 本仓库与历史 `E:\Project` 项目完全独立。禁止把它当作源码、配置、测试夹具或构建依赖；不读取、同步或修改该项目。固定输入统一放在本仓库 `vendor/`，由 `vendor/manifest.json` 校验；缺失即报错，不允许回退到其他项目。
- 开始前检查工作区和分支，获取最新的 `origin/master`。在干净的 `master` 上快进同步后再修改，功能、修复、文档和 CI 配置均采用此流程。
- 若工作区有其他改动或正被占用，保留原状，在独立工作区基于最新 `origin/master` 处理本次任务。不得暂存、覆盖、清理或提交他人的改动，也不得用 stash 腾空工作区。
- 推送前再次检查远端进度。若主干已前进，在最新主干上整合本次提交并重新验证。禁止强推、覆盖远端历史或夹带无关提交。
- 本地更新测试使用已包含本次改动的最新远端 `master`。构建或验证前先同步，避免使用旧测试包。

## 验证与提交

- 不启动或运行机器人。本地只做必要的定向测试、语法检查或轻量检查，完整 CI 由 GitHub Actions `quality` 工作流执行。
- 独立回归用例与夹具保存在 `regression-tests` 分支，由产品提交中的 `.github/regression-tests.sha` 锁定。运行定向 `pytest` 前，先执行 `python scripts/quality_ci.py restore` 并设置 `PYTHONPATH=src`。新增或修改回归用例时，先向 `regression-tests` 提交并推送，再在 `master` 的产品提交中更新锁定值。
- 除非用户另有要求，定向检查通过后审阅差异，只提交本次改动，在提交信息中写明目标版本，直接推送到 `origin/master`。不创建或更新 PR，不等待合并。
- 跟踪本次提交 SHA 对应的 `quality` 运行，报告提交、检查结果和未验证项。手动触发和推送到 `master` 都执行全量检查。失败时排查原因，通过新提交修复或用 `git revert` 撤销本次改动，禁止改写主干历史。
- 只有候选提交的 `quality` 通过且用户明确授权发布后，才可打发布标签并在本地发布。签名私钥仅留在本地及离线备份中，不上传到 GitHub 或 CI。

## 版本与发布边界

- 以线上已发布版本为准确定下一个待发布版本。用户没有要求更新线上包时，后续工作继续沿用该待发布版本，不因每次修复递增；线上版本更新后再重算。
- 推送到 `master` 不代表允许打包或发布。只有用户明确要求打包、发布或上传时才进入对应流程；只有用户明确要求更新线上包时才更新线上。没有线上更新授权，不得执行或在最终答复中提供发布命令。
- 每次都说明目标版本及更新类型。项目现行交付架构为 **分层内容寻址与 A/B 版本槽位更新（1.0.34+ `ab_release`）+ 独立签名运行环境（1.0.30+ `runtime-environment.json`）**：
  - 客户端拆分为 `code`（管理器源码、引擎 `.py`、插件源码、`app/bridge/src`、法务与默认模板，日常约 8 MB）、`assets`（静态资源与前端产物）、`native`（HOOK 与原生 `.dll`/`.exe`/`.pyd`）、`shell`（PyInstaller `--onedir` 固定轻壳 `shells/<shell_id>/WeChatReBotShell.exe`，纯标准库 `scripts/shell_entry.py` 引导与 `UPD-1009` 跨壳自动回滚）和 `runtime`（便携 Python、第三方依赖与 FFmpeg，按 `runtime/environment-receipt.json` 指纹快速复用）五层，安装于只读槽位 `versions/<slot>/` 并通过 `current.json` 原子切换，详见 `docs/ab-layered-updates.md` 与 `docs/runtime-distribution.md`。
  - **线上日常更新默认使用 `scripts/publish-github-release.ps1` 的快速分层 A/B 模式（`--layered`，菜单 9）**：复用 `artifacts/layered-release/latest.json` 与 `artifacts/runtime-environment/latest.json` 中未变更的 `shell`、`assets`、`native` 与签名 `runtime`，跳过 PyInstaller 与 Inno Setup，仅构建、签名并上传变化层；修改 `scripts/shell_entry.py` 或 `release/build-requirements.lock` 时显式加 `--refresh-shell`。
  - **完整应用模式（`--application`，菜单 1）** 仅在需要同步刷新面向新客户的 Inno Setup 在线安装器 ZIP 与 `payload.wrb`、或重发完整应用包时使用，默认仍复用已发布的签名运行环境清单；Python、依赖锁或 FFmpeg 变化时，须先更新锁文件、说明耗时与资源开销并取得明确确认后显式重建环境（`--refresh-environment`）。依赖或基线检查失败不得自动回退到完整构建。
  - **双协议过渡模式（`--dual-protocol`，菜单 10）** 仅在需要同时照顾 `1.0.33` 及更早旧更新器客户端跨代迁移至 A/B 槽位时使用。管理器增量、组件增量和历史完整载荷模式（`--manager-only` / `--component-only` / `--full`）仅在明确选择历史流程时使用，详见 `docs/incremental-updates.md`。
- 用户明确要求发布线上版本时，从通过 CI 的 `master` 提交发布可选的 GitHub 线上更新，不自动覆盖安装开发机本机客户端，也不额外生成单独的本地离线完整载荷；允许线上发布所需的临时构建。沿用用户已确认的 `NotSigned` 策略（缺少 Authenticode 证书不阻塞线上发布，但必须在发布记录中如实标记 `NotSigned`），无需停在人工验收等待点，但必须实际完成自动校验、Ed25519 清单签名、全部新产物及复用历史资产的公网大小与 SHA-256 核对、远端下载冒烟及失败回滚，并如实区分和报告未执行的真实微信、干净 Windows 与安全软件验收。
- 不提供需要手工串联的环境变量、测试、构建、签名、打包或上传命令，也不提供备选发布命令；不要提供 `.cmd` 入口，PowerShell 脚本是受支持入口。管理器、插件中心或内置 Web UI 的常规改动不得触发完整载荷构建或完整 Python 环境扫描。
- 从 1.0.0 起，客户在线安装包、分层/应用更新资产、独立运行环境包和签名稳定清单统一发布到本仓库 GitHub Releases（版本标签 `v<版本>`，稳定清单固定标签 `stable`）；历史环境资产与仍被引用的分层资产必须永久保留，对象存储、CDN 与旧自建更新站点已退役，不得回退。1.0.36 起官方业务服务域名已统一迁移至 `yyslss.online`（授权 `ss.yyslss.online/wechatrebot-license`、后台 `ss.yyslss.online/wechatrebot-admin/`、短剧 `player.yyslss.online`、默认模型网关 `api.yyslss.online/v1`，客户端 `domain_migration.py` 幂等迁移旧官方域名并保留用户自定义地址）；`services/activation_service` 等服务端变更须通过 `scripts/deploy-activation-service.ps1` 单独部署并先于依赖新协议的客户端上线。
- 0.9.8 及以后面向新客户的默认安装包须由 `installer/WeChatReBot.iss` 生成标准 Inno Setup 在线安装器，ZIP 只作为外层容器；不得把 `build_distribution.py` 生成的旧版“EXE + payload.wrb”目录 ZIP 作为默认客户包。
- 本地离线完整载荷仅在用户明确要求本地整包测试时通过桌面“本地打包完整载荷”快捷方式（`scripts/build-local-package.ps1`）构建，不上传线上。

## 发布验收

- 发布前按 [release/RELEASE-CHECKLIST.md](release/RELEASE-CHECKLIST.md) 判断检查项是否适用于本次候选，并为适用项保存结论和证据。单人维护时由维护者本人承担责任人和验收人，不要求第二人审批。
- 仅发布明确授权的候选版本。候选必须对应已推送到 `master` 的提交，CI 通过，适用的许可证、安全、安装、更新和回滚检查完成；对外发布前记录产物版本、SHA-256、公网资产验证、回滚目标与 `publication-receipt.json`。
- 先对所有新上传资产及复用的历史分层/环境资产执行公网跟随跳转后的 HEAD、下载、大小与 SHA-256 验证，全部通过后再原子切换 `stable/stable.json`，完成远端下载冒烟后再提升 GitHub `Latest`；切换或冒烟失败时立即恢复上一份签名稳定清单并如实记录回滚结果。
