# WeChat ReBot 商业版

面向 Windows 10/11 客户交付的独立微信机器人白标桌面控制台与可重复分发仓库（当前开发版本 `1.0.47`，线上基线 `1.0.46`，Python `3.13.9` x64 / AstrBot `4.26.6` / Edge WebView2）。

## 安装与更新

- **首次安装 Windows x64**　下载 [1.0.34 在线安装器 ZIP](https://github.com/c4znr7jpdy-arch/wechatrebot/releases/download/v1.0.34/WeChatReBot-1.0.34-Windows-x64-online-01fb81d3d1d8.zip)，从 [原始发布页](https://github.com/c4znr7jpdy-arch/wechatrebot/releases/tag/v1.0.34) 核对 SHA-256。解压后运行安装器，再通过控制台检查稳定版更新。旧安装器到现行授权域名的全新安装流程仍待实机复核。
- **已安装**　在控制台检查更新，保留原有数据和授权。发布页的分层压缩包由更新器自动处理。
- **卸载重装前**　将备份另存到安装目录外。重新安装后，请登录原微信并确认授权匹配。仍保留在本机且归属明确的历史会自动显示。独立设置、订阅、知识库及备忘需用原账号备份恢复，恢复的提醒与订阅需核实后启用。

[查看 1.0.47 更新说明](release/release-1.0.47.md) · [验收进度和回退范围](docs/acceptance-1.0.40.md)

> **仓库与安全边界**
> - 本仓库与开发机历史 `E:\Project` 完全独立，所有第三方及插件固定源码统一由本仓库 `vendor/` 提供，并通过 `vendor/manifest.json` 逐文件校验 SHA-256。
> - 仅接入固定哈希的 `hook_41827_astrbot_bridge` 新桥接组件（适配微信 `4.1.8.27`）。发布扫描强制拒绝旧 `Py/main.py`、`NoveLoader.dll`、`NoveHelper.dll`、旧 `6199` 端口、运行日志、数据库、敏感密钥及任何微信客户端文件。
> - 商业发行包**不包含**微信客户端或安装包；客户须自行从官方渠道安装受支持版本，控制台仅记录客户选定的本机 `Weixin.exe` 路径。

---

## 目录

1. [核心交付与分层 A/B 更新架构](#核心交付与分层-ab-更新架构)
2. [客户产品能力概览](#客户产品能力概览)
3. [代码架构与目录边界](#代码架构与目录边界)
4. [开发、测试与本地更新](#开发测试与本地更新)
5. [可重复构建与线上发布](#可重复构建与线上发布)
6. [关键清单与文档导航](#关键清单与文档导航)

---

## 核心交付与分层 A/B 更新架构

项目已完成从早期单文件整包覆盖，到 **1.0.30 应用与运行环境分离**，再到 **1.0.34+ 分层内容寻址与 A/B 版本槽位极速更新** 的两代架构演进：

### 1. 首次安装与独立运行环境（1.0.30+）

- **标准在线安装器**：新客户从 GitHub Releases 下载外层压缩包 `WeChatReBot-<版本>-Windows-x64-online-<sha12>.zip`，运行标准 Inno Setup 两步向导（选择安装目录 → 确认安装）。安装器单趟流式解压并校验 `payload.wrb`，保留事务落盘与失败回滚；安装阶段不要求预先安装微信、不要求理解模型配置，也不会自动启动机器人。（`build_distribution.py` 生成的 `WeChatReBot.exe + payload.wrb` 便携目录包仅保留供本地离线验证与历史兼容。）
- **运行环境按需一次安装**：进入控制台“运行中心”一键安装独立签名的运行环境（便携 Python `3.13.9`、锁定第三方依赖包及 LGPL shared `FFmpeg/FFprobe`，由 `runtime-environment.json` 标识）。已下载校验通过的分片缓存于 `cache/runtime-packages/`，失败重试直接复用；环境就绪前拦截机器人启动与微信授权连接。
- **回执级快速就绪检查**：日常打开控制台或状态轮询直接核对 `runtime/environment-receipt.json` 指纹、中断事务日志与核心可执行文件，跳过对 32,000+ 个运行时文件的重复全盘哈希扫描；应用更新或环境切换时仍执行完整摘要校验与可回滚事务。详见 [应用与运行环境分离](docs/runtime-distribution.md)。

### 2. 分层内容寻址与 A/B 版本槽位更新（1.0.34+）

控制台启动约 2 秒后及后台按通道间隔（默认 10 分钟，最小 5 分钟；断网静默不弹窗，支持设置页手动重试）检查固定签名清单 `stable/stable.json`。更新清单采用 Ed25519 签名，支持无凭据 HTTPS 多源镜像回退，所有包体同时校验大小、SHA-256、`layer_content_id` 与解压路径边界。

| 层级 | 内容范围 | 典型压缩体积 | 更新重传条件 |
| --- | --- | --- | --- |
| `code` | 管理器源码、引擎 `.py`、插件源码、`app/bridge/src`、法务文本、默认插件配置模板 | **~7.9 MB** | 日常业务/界面更新的核心增量 |
| `assets` | 字体、音视频图片、`dashboard/dist`、日报 `pages`、`node_modules`、`>=512KB` 非 `.py` 资产 | ~51.3 MB | 仅当静态资源内容指纹变化时 |
| `native` | `app/bridge/vendor/**` 及 `app/` 下 `.dll` / `.exe` / `.pyd` | ~4.4 MB | 仅当 HOOK 或原生二进制变化时 |
| `shell` | 固定 PyInstaller `--onedir` 轻壳 `shells/<shell_id>/WeChatReBotShell.exe` | ~20–25 MB | 仅当 `scripts/shell_entry.py` 或构建锁变化时 |
| `runtime` | 独立便携 Python + 第三方依赖 + FFmpeg（`runtime-environment.json`） | 按分片复用 | 仅当依赖锁、Python 或 FFmpeg 指纹变化时 |

- **零覆盖槽位构建**：客户端仅下载并流式解压变化层至只读新槽位 `versions/<slot>/`（支持 Windows 长路径），未变化层通过 NTFS 硬链接直接复用已有槽位文件（0 下载、0 额外文件拷贝，禁止覆盖已存在目标）。
- **毫秒级判停与精准强关（1.0.35+）**：用户确认安装更新后直接丢弃未保存草稿；更新器通过 Windows 内核 IPv4 TCP 监听表（`GetExtendedTcpTable`）毫秒级确认服务端口停止，并核对路径与进程身份后并行终止本安装托管服务子进程树及加载本安装 HOOK 的唯一微信进程树，不影响其他个人微信实例。
- **原子指针切换与自动回滚（`UPD-1009` / 1.0.37 环境可逆保护）**：
  - 写入 `<install_root>/current.json`（记录 `active`、`previous`、`shell_id`、`previous_shell_id`、`pending_update_id`、`pending_attempts`）并拉起 `WeChatReBotShell.exe`。
  - 新版桌面主窗口首次就绪后调用 `confirm_update_startup` 清空 `pending_update_id`，并异步清理过期槽位与 `.pending-*` 缓存。
  - 若新版在确认前崩溃、退出或二次启动检测到 `pending_attempts >= 1`，无业务依赖的纯标准库引导入口 `scripts/shell_entry.py` 自动将 `current.json` 切回 `previous` 与 `previous_shell_id`，同步回滚尚未提交确认的共享运行环境变更，写入 `updates/update-result.json`（`UPD-1009`）并拉起旧版本。
- **老版本平滑过渡**：`1.0.33` 及更早客户端通过双协议发布（`--dual-protocol`）完成升级后，首次启动幂等执行 `migrate_legacy_to_version_slot` 迁移至 `versions/` + `current.json` 结构。详见 [分层 A/B 版本槽位更新架构](docs/ab-layered-updates.md) 与 [商业版远程更新发布](docs/remote-updates.md)。

---

## 客户产品能力概览

### 统一白标控制台与主题体验

- **安全 WebView 架构**：使用系统 Edge/WebView2，仅暴露 `app_shell.py` 中显式登记的 `PUBLIC_API_METHODS` 白名单，不递归暴露窗口句柄、进程控制器或内部存储对象。
- **多皮肤与深浅色主题**：内置**默认、柔和、海盐蓝、暖杏色**四套主题皮肤及浅色/深色模式切换；品牌名称、简称、人格和欢迎语可在设置页一键统一替换。
- **已加载标签页状态保留**：在运行中心、功能中心、群聊&私聊管理、消息中心、定时任务、运行记录与设置页之间切换，或从系统托盘恢复/后台静默刷新失败时，保留已加载列表数据、筛选条件与未保存草稿，消除首帧白屏闪烁。
- **环境与忙时健康检测**：每次启动校验 `Weixin.exe`（`4.1.8.27`），未安装或版本不符时禁用启动并提供官方下载、手动选路径和重检入口。大群高并发期间，桥接跟踪在途 HOOK 请求并结合内核 TCP 表确认 `19088` 监听存活，将忙时 `hook_ready=False` 识别为临时繁忙而非账号登出，避免误报 `11007` 离线。

### 订阅授权与服务域名体系

- **签名授权闭环**：客户端内置 `src/wechatrebot_manager/licensing-channel.json` 信任根，使用 Ed25519 设备签名信封与服务端交互，支持连接微信后自助激活免费试用、统一时长激活码（月卡/年卡开通、试用转正与续期）、按购买账本累计的换电脑迁移码、微信自助换绑与换绑次数码，以及动态更新的客服群二维码。
- **断网续航与防锁死（1.0.33+）**：同一开机周期内已通过校验并持有匹配 `run_grant` 的运行会话，在临时断网期间不因 24 小时 `offline_expired` 中断，恢复联网后静默续租；真实订阅到期、远程撤销、重启/时钟回拨（单调时钟校时保护）及账号不符仍严格拦截。本地状态读写采用 `FILE_SHARE_DELETE` 与 Windows 内核级原子替换（`FileRenameInfoEx`）。
- **官方服务域名无感迁移（1.0.36+）**：内置幂等 `migrate_service_domains()`，升级后自动将旧官方地址迁移至 `yyslss.online`（保留用户自定义第三方地址不变，主更新通道仍固定在 GitHub Releases）：
  - 订阅与授权服务：`https://ss.yyslss.online/wechatrebot-license`（维护者后台：`https://ss.yyslss.online/wechatrebot-admin/`）
  - 短剧服务端播放器：`https://player.yyslss.online/short-drama/...`
  - 默认模型网关：`https://api.yyslss.online/v1`
  - 独立服务端与后台运维说明见 [授权服务说明](services/activation_service/README.md) 与 [维护者网页后台](docs/admin-console.md)。

### 模型服务中心与功能中心

- **模型服务中心**：统一管理 DeepSeek、GLM、MiMo、Qwen、火山引擎、混元、Gemini / 中转站、Sub2 及自定义聊天、向量和图片服务，清晰标注文本或多模态能力；不将 AstrBot 工厂模板展示为已配置服务。相同 API 端点下的多套模型服务按 `provider_source_id` 独立隔离密钥，互不覆盖；任何客户密钥均不写入源码或发行清单。运行时修改模型支持本机接口热更新与回读确认，回复、上下文压缩、视频理解与图片生成按用途绑定同一目录中的服务。
- **功能中心（25 个交付模块 / 22 项界面可见）**：由 `release/feature-set.json` 统一控制排序、默认启用策略与配置入口（`none` / `schema` / `page` / `schema-and-page`），诊断拒绝缺少声明配置资源的空壳模块。在线保存须通过实例重载、配置回读与初始化检查后才提示生效，失败自动回滚旧设置（详见 [功能热更新验收](docs/plugin-hot-config-acceptance.md)）：
  - **记忆与情感**：`LivingMemory` 为唯一默认长期记忆（明确回忆请求强制召回，普通寒暄跳过检索）；`Self Learning` 仅保留好感度、情绪与精简关系上下文（默认关闭原始消息采集与自动学习）。`Mnemosyne`、`HAPI Connector`、`jiang_yanyun_checkin` 等退役模块不进入客户交付。
  - **开箱即用内容服务**：点歌默认使用星之阁在线接口并自动回退网易云直连源（无 Node/PHP 侧车依赖）；短剧对接官方服务端播放中间页，隐藏底层地址与令牌；天气实时详情、逐小时预报与七日曲线内置瞬时超时有界重试。

### 聊天管理、有序并发、历史记录与备份卸载

- **群聊 & 私聊双标签管理**：群聊页支持按群配置总开关、回复触发方式、可用功能白名单、主动推送、安静时段与每日上限；私聊页按需拉取当前机器人微信通讯录资料（昵称、备注、微信号、头像、地区、签名等仅保留在当次运行内存），按机器人账号隔离联系人权限并通过修订号与审计记录保护并发修改。
- **会话级保序与跨会话有界并发（1.0.37+）**：桥接入站调度对同一群聊/私聊严格保持消息顺序，同时限制全局并发度并隔离慢媒体下载，避免大文件或慢图阻塞其他会话回复。
- **脱敏运行记录与诊断**：运行记录提供脱敏回复链路追踪（详见 [回复链路诊断](docs/reply-trace-diagnostics.md) 与 [运行诊断说明](docs/activity-diagnostics.md)），问题报告自动脱敏 API Key、`Bearer`/`AIza`/`tvly-` 等凭证。
- **统一定时任务与旧任务迁移**：集中管理热点资讯、天气、油价、星期四文案、短剧推荐与群聊分析日报（读取本机按账号+群聊双重隔离的近 1–7 天消息）。仅对 `account_id` 明确且与当前账号一致的旧 `cron_jobs` 及旧自动日报开放逐项预览迁移：确认后先核实服务与端口完全停止，再清理旧记录并生成暂停草稿（热点资讯固定每次 20 条）；停机等待期间可无损取消，清理中断会保留恢复记录阻止误启动，重试幂等不重复创建。详见 [统一定时任务与群聊分析迁移](docs/requirements/requirements-unified-scheduled-tasks.md#099-群聊分析实现与迁移)。
- **在线一致性备份与干净卸载**：设置与长期记忆备份使用 SQLite 在线快照并在恢复前清理残留 `-wal`/`-shm`/`-journal` 文件。双击安装目录 `卸载机器人.exe` 或在设置页“维护”触发卸载，独立卸载进程会停止本安装相关服务，支持 Windows 长路径完整清理安装目录、配置、日志、缓存、备份、更新暂存、快捷方式、Windows 卸载注册项及 `%LOCALAPPDATA%\WeChatReBot` 定位残留；**聊天记录数据库固定保存在 `%LOCALAPPDATA%\WeChatReBot\data\chat-history.db`**（受授权与当前登录账号门禁保护），更新和卸载均完整保留，重装后自动识别续用。

---

## 代码架构与目录边界

### 客户端安装目录布局（A/B 槽位模式）

```text
<install_root>/
  current.json                     # 原子版本指针（active / previous / shell_id / pending_update_id / pending_attempts）
  .wechatrebot-install.json        # 安装标记与元数据
  shells/
    shell-<16hex>/                 # PyInstaller --onedir 固定启动轻壳（WeChatReBotShell.exe）
  versions/
    1.0.39/                        # 只读不可变版本槽位（manager/src、app/engine、app/bridge、app/astrbot、legal）
  runtime/                         # 独立便携 Python 3.13.9、FFmpeg 与 environment-receipt.json
  cache/                           # layers/ 分层缓存与 runtime-packages/ 环境包缓存
  config/                          # 客户配置、设备授权密钥与端口配置（跨槽位保留）
  app/astrbot/data/                # 客户插件持久配置与业务数据（跨槽位共享）
  data/  logs/  backups/  updates/ # 运行状态、更新日志（logs/update.log）与备份回滚目录
```

### 管理器后端模块（`src/wechatrebot_manager/`）

`app_shell.py` 负责 `ApplicationApi` 装配、生命周期协调与 WebView `PUBLIC_API_METHODS` 白名单集中登记；各领域能力通过单一职责 Mixin 与底层服务解耦复用：

| 模块 | 职责 |
| --- | --- |
| `chat_api.py`（`ChatApiMixin`） | 群聊目录、通讯录联系人、群/私聊权限策略与消息历史查询 |
| `schedule_api.py`（`ScheduleApiMixin`） | 统一定时任务 CRUD、旧计划/群日报迁移、预览与执行记录 |
| `model_api.py`（`ModelApiMixin`） | 模型服务管理、端点凭据隔离、连通性测试、思考模式/联网搜索与用途绑定 |
| `update_api.py`（`UpdateApiMixin`） | 更新检查、分层/完整下载进度、安装确认交接与 `confirm_update_startup` |
| `runtime_api.py`（`RuntimeApiMixin`） | 独立运行环境回执检查、分片下载安装、重试恢复与状态同步 |
| `activity_api.py`（`ActivityApiMixin`） | 运行记录、脱敏回复链路追踪与问题诊断报告导出 |
| `licensing/api.py`（`LicensingApiMixin`） | 免费试用、激活码预览/兑换、微信绑定/换绑、换机设备编号与授权续租 |

核心基础设施模块边界：

- **分层 A/B 与更新事务**：`update_manifest.py` 集中维护更新清单 Schema、Ed25519 验签与版本/双协议选择规则（纯内存校验，不访问网络或磁盘）；`ab_layers.py`、`ab_update.py`、`version_slots.py` 负责分层内容寻址、NTFS 硬链接槽位组装、`current.json` 原子切换、旧安装向槽位迁移与槽位清理；`updates.py` 保留渠道协调、历史完整/增量事务及兼容导出；`scripts/shell_entry.py` 提供零业务依赖的固定轻壳引导与 `UPD-1009` 跨壳自动回滚。
- **功能中心与热配置**：`plugin_center.py` 维护功能目录与保存事务，`engine_api.py` 封装已鉴权的本机引擎请求，`plugin_configuration.py` 处理配置转换、脱敏、校验与冲突合并，`plugin_schema_profiles.py` 负责客户表单投影，`plugin_center_web.py` 负责静态资源、同源代理与 CSP，`plugin_errors.py` 提供共享异常。
- **进程、数据与迁移**：`lifecycle.py`、`launcher.py`、`windows_process_job.py` 管控托管子进程树与内核端口判停；`chat_history.py`、`backup.py`、`domain_migration.py` 分别负责跨重装消息库代数识别与查询缓存、SQLite 在线快照备份恢复，以及 `yyslss.online` 域名幂等迁移。

### 内置控制台前端（`src/wechatrebot_manager/app_webui/`）

前端不引入任何打包构建依赖。`app.js` 统一管理共享状态、路由导航、事件总线与启动装配，各页面与领域脚本显式接收共享上下文：

| 脚本文件 | 职责 |
| --- | --- |
| `features.js` / `feature-page-theme.js` | 功能中心目录、常用/专业配置表单与插件专属页面主题同步 |
| `chat-management.js` / `chat-profiles.js` / `contact-profile.js` | 群聊与私聊策略管理、群画像资源及联系人资料弹窗 |
| `message-history.js` | 消息中心会话列表、正文检索、分页缓存与删除同步 |
| `scheduled-tasks.js` / `date-range.js` | 统一定时任务编辑器、旧任务迁移向导与执行记录筛选 |
| `model-services.js` / `model-service-tests.js` | 模型服务卡片、供应商图标适配、模型发现与真实回答测试 |
| `settings.js` / `core-settings.js` | 白标品牌/人格设置、长期记忆与情感管理、备份恢复与首次引导 |
| `subscription.js` | 订阅授权卡片、免费试用激活、换绑/换机向导与客服群二维码 |
| `runtime-environment.js` / `runtime-alerts.js` | 独立运行环境安装进度、重试提示与运行中心状态告警 |
| `activity.js` / `activity-errors.js` | 运行记录流、脱敏回复链路展示与结构化错误码提示 |
| `updates.js` | 新版本提示弹窗、下载/校验进度与安装丢弃草稿确认 |
| `soft-theme.js` / `skins.json` | 默认、柔和、海盐蓝、暖杏色四套皮肤与深浅色样式切换 |
| `preview.js` | 离线浏览器预览与 UI 自动化测试使用的模拟 API |

> 新增前端静态脚本或样式时，必须同步登记到 `index.html` 加载顺序、`plugin_center_web.py` / 静态资源白名单及资源完整性测试中。

### 独立服务端（`services/` 与 `deploy/`）

- `services/activation_service/`：独立授权 API（`127.0.0.1:8091`）与维护者管理后台（`127.0.0.1:8092`，密码 + TOTP 动态码 + CSRF 保护，支持发码、客户授权查询、换电脑发码、二维码更新与分层版本发布校验），绝不打包进客户端载荷。
- `deploy/`：包含 `activation-service` 容器与 systemd 备份定时任务、`nginx` 反向代理与限流配置，以及 `wb-relay` 辅助服务配置。服务端改动须通过 `scripts/deploy-activation-service.ps1` 单独部署并先行上线验证。

---

## 开发、测试与本地更新

### 1. 独立回归测试分支（`regression-tests`，1.0.37+）

全量回归测试与测试夹具独立存放在 `regression-tests` 分支，主干产品提交通过 `.github/regression-tests.sha` 精确锁定配套测试版本：

- **恢复测试目录**：在新建工作树运行定向测试前，先执行 `python scripts/quality_ci.py restore`（仅检出锁定的 `tests/` 与中继自测脚本，不会覆盖本地已修改的测试文件）。
- **更新回归用例**：先在独立的 `regression-tests` 分支提交并推送测试改动，再在对应产品 PR 中更新 `.github/regression-tests.sha`。管理器内置自检（`self_test.py`）和模型连通性测试随产品源码维护。
- **固定源码校验**：构建与测试前由 `scripts/source_inputs.py` 核对 `vendor/manifest.json` 的逐文件哈希、额外文件与路径边界；严禁引用 `E:\Project`。

### 2. 本地测试环境与基准验证

日常开发遵循 [AGENTS.md](AGENTS.md) 与 [CONTRIBUTING.md](CONTRIBUTING.md)：从最新 `origin/master` 创建独立 worktree 与 `codex/<type>-<slug>-YYYYMMDD` 短期分支，本地仅运行与改动直接相关的定向检查（不启动真实机器人，全量矩阵由 GitHub Actions `quality` 工作流并行执行）：

```powershell
cd E:\worktree\<task-worktree>\wechatrebot
C:\Program Files\Python313\python.exe -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
.\.venv\Scripts\python.exe scripts\quality_ci.py restore
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m pytest tests/<target_test>.py -q
```

如需运行包含 40 项播放器回归在内的浏览器用例，需额外安装锁定的 Playwright Chromium（`.\.venv\Scripts\python.exe -m playwright install chromium`）及测试专用 FFmpeg。

- **启动性能预算**：管理器 `bootstrap` 响应通过 `startup_timing_ms` 记录配置读取、状态检测、体验与准备检查耗时，单次请求内每个插件配置仅读取一次。`scripts/benchmark_manager_bootstrap.py` 在离线预热条件下（Windows / Python 3.13.9、12 个模型、40 份插件配置）将启动中位数从 `212.421 ms` 降至 `17.784 ms`（集成工作树 `34.070 ms`），插件配置读取从 `1440` 次收敛为 `40` 次。
- **源码调试安装向导**：
  ```powershell
  $env:PYTHONPATH = "src"
  C:\Program Files\Python313\python.exe -m wechatrebot_manager gui --payload .\artifacts\staging
  ```

### 3. 开发机本地增量更新与离线完整打包

- **本地增量更新**（面向本机已有完整安装的日常快速验证）：代码合入并同步最新 `master` 后，使用 `scripts/update-local-incremental.ps1`（仅改管理器时可传 `-ManagerOnly`，预检用 `-Plan`）。脚本比对安装清单，仅事务替换变化文件并清理已登记废弃文件，不重建 Python 或 FFmpeg。兼容边界见 [本地增量更新](docs/incremental-updates.md)。
- **本地一键打包完整载荷**：桌面“本地打包完整载荷”快捷方式调用 `scripts/build-local-package.ps1`，依次构建管理器、便携 Python 运行时、完整 staging 与 Inno Setup 离线安装器，输出至 `artifacts/local-full-版本-时间/` 并生成 SHA-256 校验文件。自动复用同仓库其他工作树中通过锁定指纹校验的 wheelhouse 与运行时缓存；缺少锁定缓存或校验失败时立即停止，不会重新编译替代 wheel，也不上传线上或启动机器人。

---

## 可重复构建与线上发布

### 分步可重复构建参考

所有构建输出仅位于当前工作树 `artifacts/` 下，不触碰本机正在运行的微信或机器人实例：

```powershell
# 1. 构建固定 Python 3.13.9 x64 / AstrBot 4.26.6 便携运行时（首次生成私有 wheelhouse，后续可完全 --offline 离线重建）
& 'C:\Program Files\Python313\python.exe' scripts\build_runtime.py `
  --output .\artifacts\runtime-build `
  --wheelhouse .\artifacts\runtime-cache\wheels-py313-win-amd64

& 'C:\Program Files\Python313\python.exe' scripts\build_runtime.py `
  --offline `
  --output .\artifacts\runtime-build-offline `
  --wheelhouse .\artifacts\runtime-cache\wheels-py313-win-amd64

# 2. 构建冻结管理器（或追加 --mode shell 构建 A/B 固定启动轻壳）
& 'C:\Program Files\Python313\python.exe' scripts\build_manager.py --output .\artifacts\manager-build
& 'C:\Program Files\Python313\python.exe' scripts\build_manager.py --mode shell --output .\artifacts\shell-build

# 3. 组装完整 staging（严格校验 .\vendor 固定输入）
& 'C:\Program Files\Python313\python.exe' scripts\build_staging.py `
  --source-root .\vendor `
  --runtime-root .\artifacts\runtime-build-offline `
  --manager-exe .\artifacts\manager-build\dist\WeChatReBot.exe `
  --output .\artifacts\staging

# 4. 生成便携离线分发包（历史/离线验证格式，线上客户默认包由 Inno Setup 在线安装器交付）
& 'C:\Program Files\Python313\python.exe' scripts\build_distribution.py `
  --payload .\artifacts\staging `
  --output .\artifacts\WeChatReBot-Commercial `
  --archive
```

### 线上发布通道（GitHub Releases）

自 `1.0.0` 起，所有客户在线安装包、分层更新资产、独立运行环境包及签名稳定清单统一发布至本仓库 GitHub Releases（版本标签 `v<版本>`，固定稳定清单标签 `stable`）。统一入口为 `scripts/publish-github-release.ps1`（无参数运行打开中文交互菜单，底层调用 `scripts/publish_github_release.py`）：

| 发布场景 | 菜单项 / CLI 参数 | 行为与资产复用规则 |
| --- | --- | --- |
| **日常极速分层 A/B 更新（默认推荐）** | 菜单 `9` / `--layered` | 复用 `artifacts/layered-release/latest.json` 与 `artifacts/runtime-environment/latest.json`，跳过 PyInstaller 与 Inno Setup，仅打包上传变化层（日常仅 ~8 MB `code` 层）；改 `scripts/shell_entry.py` 或构建锁时追加 `--refresh-shell` |
| **完整应用发布（刷新客户在线安装器）** | 菜单 `1` / `--application`（预览候选选菜单 `2` / `--dry-run`） | 构建新客户 Inno Setup 在线安装器 ZIP、`payload.wrb` 与应用更新包，默认复用已发布的签名运行环境清单；Python/依赖锁/FFmpeg 变更时须显式加 `--refresh-environment` |
| **跨代双协议过渡发布** | 菜单 `10` / `--dual-protocol` | 同时签发传统更新包/安装器与 `ab_release` 分层清单，供 `1.0.33` 及更早客户端升级并自动迁移至 A/B 版本槽位 |
| **断点恢复上传与核验** | 菜单 `3` / `--resume --output <候选目录>` | 读取 `publish-candidate.json`，校验远端已传同名资产摘要，补传缺失文件后继续执行公网校验、清单切换与冒烟 |
| **线上稳定版回滚** | 菜单 `4` / `--rollback <版本号>` | 验签目标版本 Release 中的 `stable-<版本>.json`，原子覆盖至 `stable/stable.json` 并公网读回确认（不删除历史 Release） |
| **历史协议兼容发布** | 菜单 `5`–`8` / `--manager-only`、`--component-only`、`--full` | 仅在明确维护旧协议客户端或完整内置环境载荷时显式使用 |

**发布安全不变量**：
- 项目版本必须高于当前线上 `stable` 版本；Ed25519 更新签名私钥（`config/local/update-signing-private.pem`）仅保存在发布机与离线加密备份中，严禁提交入库或上传服务器。
- 发布器对所有新上传资产及复用的历史分层/环境资产执行公网跟随跳转后的大小与 SHA-256 逐一校验，全部通过后才切换 `stable/stable.json`，并按客户端真实逻辑执行远端下载冒烟，成功后提升 GitHub `Latest` 并落盘 `publication-receipt.json`；冒烟失败自动回滚上一份稳定清单。历史环境包与被引用分层资产必须永久保留。

### 发行合规与实机验收核对项

构建与安装校验清单格式、Ed25519 签名、路径边界与逐文件 SHA-256，不再依赖 `ready` 审批标记（包内保留 `source_manifest_status: ready` 仅作极早期客户端向后兼容）。正式对外分发前，维护者仍可按实际范围核对：

- `hook_41827_astrbot_bridge` 二进制的再分发授权、安全审查及真实微信 `4.1.8.27` 实机收发验收；
- Windows Authenticode 代码签名策略（非商业/已授权 `NotSigned` 发布须在发布记录中如实标记未签名状态）；
- 交付模块与锁定运行时的第三方许可证审查、NOTICE / 源码提供义务及 `release/sbom.cdx.json` 汇编；
- 干净 Windows 10/11 环境的全新安装、跨版本升级、异常回滚、干净卸载及主流安全软件兼容性实测。

---

## 关键清单与文档导航

### 核心清单与信任根

- `vendor/manifest.json`：独立固定源码输入的逐文件 SHA-256 清单。
- `.github/regression-tests.sha`：当前产品提交锁定的 `regression-tests` 分支测试提交号。
- `release/feature-set.json`：客户包 25 个交付模块（22 项功能中心可见）、配置模式与默认启用策略。
- `release/source-manifest.json`：发行文件白名单、目标路径映射与固定哈希。
- `release/plugin-manifest.json`：仓库登记插件归属、版本与许可证元数据。
- `release/hook-binaries.json`：新 HOOK 原生二进制架构、大小与固定哈希。
- `release/runtime-requirements.lock` / `release/runtime-wheelhouse.json`：便携 Python 运行时依赖精确锁与私有 wheelhouse 汇总指纹。
- `release/build-requirements.lock`：冻结管理器与固定轻壳的打包环境依赖锁定。
- `src/wechatrebot_manager/update-channel.json`：客户端内置的 GitHub `stable` 更新通道与 Ed25519 验签公钥（`59E10AD6E829BA64`）。
- `src/wechatrebot_manager/licensing-channel.json`：客户端内置的 `yyslss.online` 订阅授权服务地址与 Ed25519 授权公钥。

### 专题文档索引

- **更新与分发架构**：[分层 A/B 版本槽位更新](docs/ab-layered-updates.md) ｜ [应用与运行环境分离](docs/runtime-distribution.md) ｜ [商业版远程更新发布](docs/remote-updates.md) ｜ [本地增量更新（历史/开发机）](docs/incremental-updates.md)
- **商业授权与运维后台**：[微信群激活码授权服务](services/activation_service/README.md) ｜ [维护者网页后台](docs/admin-console.md) ｜ [授权服务部署与备份](deploy/activation-service/README.md)
- **功能验收与诊断**：[功能热更新验收](docs/plugin-hot-config-acceptance.md) ｜ [回复链路诊断](docs/reply-trace-diagnostics.md) ｜ [运行记录与故障诊断](docs/activity-diagnostics.md) ｜ [统一定时任务与群聊分析迁移](docs/requirements/requirements-unified-scheduled-tasks.md)
- **工程协作规范**：[Agent 强制执行边界](AGENTS.md) ｜ [开发与合并流程](CONTRIBUTING.md) ｜ [发布核对清单](release/RELEASE-CHECKLIST.md)
