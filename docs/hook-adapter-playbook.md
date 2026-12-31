# WeChatReBot 微信 Hook 适配架构与升级手册

> 本文档总结了 WeChatReBot 从微信 `4.1.8.27`（HTTP Hook DLL）平滑适配并共存微信 `4.2.2.13`（原生 `vxapi.dll`）的完整架构规范、契约清单、实机踩坑复盘与标准升级 SOP，供后续微信版本升级 / 新 Hook DLL 接入直接复用。

---

## 1. 分层架构与边界

WeChatReBot 通过 **Bridge 适配层** 将底层微信 Hook 与上层 AstrBot（28 个业务插件）以及 Manager UI 完全解耦：

```text
Manager UI / LifecycleController
  ├── 探测微信 PE 版本 (wechat_path.py / environment.py)
  ├── 生成运行时配置 (runtime_config.py -> manager.json + app/bridge/config.json)
  └── 校验二进制 SHA-256 白名单 (launcher.py + release/hook-binaries.json)
        │
        ▼
hook_bridge (app.py + callback_server.py + onebot_client.py)
  ├── 后端路由：settings.hook_backend
  │     ├── legacy_41827 -> HookClient (HTTP 19088 + x64 inject.exe + libGLESv1-c2c-video-v2.dll)
  │     └── vxapi_42213  -> VxApiHookClient + VxApiRuntime + vxapi_launcher + vxapi_events + vxapi_media
  ├── 内部统一协议：NormalizedEvent（入站） + HookClient 异步接口（出站/查询）
  └── 对外协议：OneBot v11 WebSocket -> AstrBot（28 个插件零感知底层差异）
```

**核心设计原则**：
1. **双版本共存**：`SUPPORTED_WECHAT_VERSIONS` 与 `hook_backend_for_version()` 按真实磁盘 `Weixin.exe` PE 版本自动选择后端，不破坏旧版本老用户。
2. **个人微信严格隔离**：启动前先释放已有微信单开互斥锁（`XWeChat_App_Instance_Identity_Mutex_Name`），强制拉起独立机器人微信进程并记录 `(pid, creation_time)` 到 `var/attached-wechat.json`，绝不附着已运行的个人微信。
3. **上层零入侵**：所有字段差异（如 `display_name` vs `displayName`、`room_wxid` vs `group_id`）、媒体转码规则（JPEG/SILK v3/720p MP4）、XML 前缀差异全部在 Hook 适配层消化。

---

## 2. 新 Hook 后端必须实现的统一契约

接入任何新版微信 Hook（`hook_backend = "<name>"`）时，只需实现 4 个模块即可无缝驱动全部 28 个 AstrBot 插件与 Manager UI：

### 2.1 `HookClient` 异步接口契约（参考 `runtime/hook_bridge_vxapi/vxapi_client.py`）

| 能力域 | 方法签名 | 对应 4.2.2.13 命令 | 关键注意事项 |
| --- | --- | --- | --- |
| 文本发送 | `send_text(wxid, text) -> SendResult` | `10502` | 返回 `newmsgid` 以便支持撤回 |
| 群 @ 发送 | `send_at_text(room_id, text, wxids) -> SendResult` | `10512` | 支持 `notify@all`（`@所有人`）与多人 `{$@}` 占位符校验 |
| 引用回复 | `send_reply_text(wxid, text, target: ReplyTarget) -> SendResult` | `10576`（兜底 `10571`） | 显式传 `self_wxid` 与整数 `newmsgid`；失败回退 `<type>57</type>` XML |
| 图片发送 | `send_image(wxid, path) -> SendResult` | `10410(image)` + `10522` | 预处理为 JPEG thumb(≤180) + mid(≤1280) + 可选原图(≤5000×3750) |
| 文件发送 | `send_file(wxid, path, *, file_name="") -> SendResult` | `10410(file)` + `10542` | 保留 `File(name=...)` 自定义展示文件名与后缀（如点歌 `歌名_歌手.mp3`） |
| 语音发送 | `send_silk_voice` / `send_mp3_voice` | `10410(voice)` + `10561` | 统一转 24kHz 单声道 SILK v3（`0x02#!SILK_V3`），时长 ≤60s |
| 视频发送 | `send_native_video(wxid, path) -> SendResult` | `10410(video)` + `10532` | 合规 720p H.264/HEVC MP4 + JPEG 封面；封面或上传失败时，仅用合规本地视频走 10531；不自动改发文件 |
| 表情发送 | `send_emotion(wxid, path) -> SendResult` | `10562`（兜底 `send_image`） | 命中入站已知 `(md5, size)` 走 `10562`，未知贴图平滑降级普通图片 |
| 链接/音乐卡 | `send_link_card(...)` / `send_app_xml(wxid, content, app_type)` | `10571` | `<appmsg appid="" sdkver="0">...</appmsg>` 根节点，无需多余 `<msg>` 包装 |
| 拍一拍 | `send_pat(wxid, room_id="") -> SendResult` | `10581` | 显式传 `self_wxid`，支持 `send_poke`/`group_poke`/`friend_poke` |
| 撤回消息 | `recall(message_id, create_time, to_user_name) -> SendResult` | `10582` | 显式传 `self_wxid` 与 `newmsgid` |
| 登录信息 | `get_profile(*, require_license=True, require_account_scope=True)` | `10103` | 同时返回平铺字段与 `userInfo` / `userInfoExt` 视图，更新内部 `_self_wxid` |
| 好友/联系人 | `get_friends(force_refresh=False)` / `get_contact(wxid)` | `10201` / `10211` | 同时提供 snake_case 与 legacy camelCase 别名（`userName`/`nickName`/`remarkName`/`smallHeadImgUrl`） |
| 群与成员 | `get_groups_strict` / `get_groups_with_members` / `get_group_members_strict` / `get_group_qrcode` | `10301` / `10310` / `10381` | `get_groups_with_members` 用单次 `10301(detail_type=2)` 批量拉全群成员；成员补齐 `displayName`/`nickName`/`userName` |
| CDN 会话与下载 | `init_cdn()` / `download_cdn(file_id, aes_key, image_type, destination, ...)` | `10400` / `10420` | 遇到 CDN 会话/凭据错误自动触发一次 `10400` 并重试一次 |

### 2.2 `NormalizedEvent` 入站事件契约（参考 `runtime/hook_bridge_vxapi/vxapi_events.py`）

- 生命周期：`login`（`1003`）、`logout`（`1004`）
- 聊天消息：`message`（`2001` 文本/图片/语音/视频/表情/文件/引用/链接卡/拍到机器人），其中：
  - **必须处理群消息无 `room_wxid` 但 `from_wxid` 以 `@chatroom` 结尾的情况**（例如群撤回、群系统消息、部分群 XML 消息）。
  - **必须剥离 `raw_msg` 开头可能存在的 `wxid_sender:\n` 前缀**，并把干净的 XML 同步写入 `raw["data"]` 的 `raw_msg` / `content_xml` / `real_content` / `content`，确保下游 `parse_quoted_message`、`parse_file_attachment`、`parse_share_card`、`extract_*_cdn`、`extract_pat_participants` 全部一次解析成功。
  - 系统杂项（`wx_type` 为 `37`/`51`/`128`、公众号 `gh_*`、`weixin`/`filehelper`、`self_sent=True` 非撤回消息）统一归为 `ignored`。
  - 撤回（`<revokemsg>`）统一归为 `history`（即使 `self_sent=True`）。
- 群成员实时变动：`group_member_update`（`3001`）、`group_increase`（`3006`）、`group_decrease`（`3005`）、`vxapi_group_removed`（`3004`）。

### 2.3 上层 28 个插件依赖的 OneBot Action / Segment 全量矩阵

所有 28 个已交付插件实际使用的 Bridge 能力已完整覆盖：
- **发送动作**：`send_group_msg`、`send_private_msg`、`send_msg`、`send_message`、`send_group_forward_msg`、`send_private_forward_msg`、`send_raw_xml`（音乐卡片）、`send_voice`、`upload_group_file`、`upload_private_file`、`upload_file`、`send_poke` / `group_poke` / `friend_poke`
- **撤回与延迟撤回**：`delete_msg`、`recall_last_msg`、`auto_recall_last_msg`、`auto_recall_delay`（含 `jiang_commands` 图来自动撤回）
- **查询动作**：`get_login_info`、`get_self_info`、`get_status`、`get_version`、`get_version_info`、`get_msg`、`get_friend_list`、`get_group_list`、`get_group_info`、`get_group_member_list`、`get_group_member_info`、`get_group_member_cache`、`get_group_msg_history`、`get_stranger_info` / `get_user_info`
- **消息段**：`text`、`at`、`reply`、`image`（含 `sub_type="emoji"`）、`record`/`voice`、`video`、`file`（保留 `name`）、`xml`/`app_xml`、`wechat_link_card`、`share`

---

## 3. 4.2.2.13 适配实机踩坑与核心经验（下次更新必读！）

以下每一条都是本次实机验证与排查中付出血泪代价总结出的根因与防线：

### 经验 1：严禁在微信登录完成前调用 `VX_AttachByPid`（最致命的根因！）
- **现象**：微信能拉起、能扫码、能收发纯文本，但**所有 `10410` 上传全部报 `CDN 上传缺少账号凭据（uin/clientversion/clientostype）`**、**所有 `10576` 引用报 `拿不到自己的 wxid`**、**所有 `10571` 音乐/链接卡报 `BaseResponse.ret=4294967294`**（导致点歌、发图、发文件、引用回复、短剧卡片等多命令集体失效）。
- **根因**：查 `vxapi.dll` 原生诊断日志（`%LOCALAPPDATA%\vxapi\logs\vxapi_*.log` 与 `vxapi_cdn_diag.log`）证实：在扫码页未登录状态提前 `VX_AttachByPid` 时，`db_storage` 尚未打开、`Type13` 凭据提供器不可用，导致 DLL 内部 `HOOK-SEED ok=0`、`deps_uin=0`、`self_wxid=""`，且**登录后调用 `10400` 也无法恢复**。
- **正确做法（零注入前置检测 + 登录后附着）**：
  1. 先 `launch_dedicated_wechat()` 拉起独立微信，写 `attached-wechat.json(client_id=0)` 并置 `_hook_ready=True` 让 Manager UI 弹出“请登录微信”。
  2. 后台任务 `wait_until_wechat_logged_in()` 通过 Windows 内核句柄枚举（严格按对象类型过滤，绝不触碰管道）检测：
     - 进程持有 `*_WeChat_Win_User_Identity_Mutex_Name` Mutant 句柄；
     - 进程打开了 `FILE_TYPE_DISK` 且路径包含 `\db_storage\` 的文件句柄；
     - 稳定 `1.5s` 后再执行 `VX_Init` + `VX_AttachByPid` + `10103` 身份补齐 + `10400` CDN 初始化。

### 经验 2：一定要第一时间看 Hook DLL 自己的原生日志！
- `vxapi.dll` 在 `%LOCALAPPDATA%\vxapi\logs\` 自动输出 `vxapi_YYYYMMDD.log`、`vxapi_cdn_diag.log`、`vxapi_msg_diag.log`、`vxapi_online_mat.log`。
- 下次接入新 DLL 时，先确认其自身日志目录，比从上层业务错误反推快 10 倍。

### 经验 3：原地覆盖升级微信时，配置比对绝不能只比对路径！
- **现象**：用户把 `D:\SofeWare\Weixin\Weixin.exe` 从 `4.1.8.27` 原地覆盖升级到 `4.2.2.13` 后，路径没变，`lifecycle.py` 误判配置一致，未重写 `app/bridge/config.json`，导致仍尝试用旧 `libGLESv1-c2c-video-v2.dll` 注入，微信直接拉不起来。
- **防线**：
  1. `wechat_config_matches_environment()` 必须同时校验 `path` + `wechat_version` + `hook_backend` + `hook_dll_path`。
  2. `runtime_config.write_runtime_configs()` 必须以真实磁盘 PE 版本 `read_file_version(wechat_path)` 优先覆盖可能过期的 `manager.json["wechat_version"]`。

### 经验 4：不要用 15 秒全群 `10310` 轮询拖垮原生推送型 Hook！
- **现象**：旧 4.1.8.27 需要 15 秒轮询每个群补偿缺失的入/退群回调；在 4.2.2.13 上，单次 `10310` 约 415ms，7 个群每 15 秒就要连续占满 3.4 秒（50 个群就是 25 秒死循环），严重拖慢消息链路。
- **正确做法**：
  1. 4.2.2.13 原生推送 `3001`/`3003`/`3004`/`3005`/`3006`，轮询仅做 180 秒低频对账；
  2. 用单次批量接口 `10301(detail_type=2)`（`get_groups_with_members()`）替代 `10301 + N × 10310`，将后台负载降低 >95%。

### 经验 5：补丁维护与回归测试防线
- **Bridge 补丁生成**：始终在独立 `bridge-stage` 中保留原文件 CRLF/LF 行尾风格生成 `patches/hook-bridge-*.patch`，不要传 `-c core.autocrlf=false`。
- **`state.set_identity` 保留字段**：`app.py` 写入 `(wxid, nickname, avatar)` 后紧接着会调 `onebot.set_identity(wxid, nickname)`（默认 `avatar=""`），因此同一 `wxid` 刷新时必须保留已有的非空 `bot_avatar` 与 `bot_nickname`，避免每次登录把头像清零。
- **原生异步化与 `1001`/`1003` 竞态**：同步 C 导出调用（如 `VX_AttachByPid`）必须经 `asyncio.to_thread` 移出事件循环避免阻塞 `/api/health`；收到 `1001` 就绪包时必须先绑定 `_client_id` 再分发事件，防止紧随其后的 `1003` 登录事件调用 `10400` 竞态报错。
- **进程外 DLL 卸载与升级隔离**：`vxapi.dll` 加载在 `python.exe` 进程内而非 `Weixin.exe` 内，卸载（`uninstaller.py`）和更新停服（`launcher.py`）都必须**在停止 `python.exe` 之前**读取并校对 `var/attached-wechat.json` 的 `(pid, creation_time)`，精准停止机器人微信且绝不误杀个人微信。
- **视频发送模式与 LGPL FFmpeg 编码器**：4.2.2.13 支持原生 `10410(video)` + `10532`（且 DLL 内部严格校验 `width <= 1280 && height <= 720`，竖屏 `720x1280` 需等比缩放到 `404x720`）。商业版随包 `ffmpeg.exe` 为 **LGPL 编译版（不含 GPL `libx264`）**，转码必须按 `h264_mf`（Windows 原生加速）→ `libopenh264`（纯 CPU LGPL）→ `libx264` 动态探测并逐级回退。编码、分辨率和帧率合规的 MOV 或分片 MP4 优先无损换封装为普通 MP4；换封装失败再转码。转码失败时停止并报告；已通过检查的视频若不能生成封面、10410 上传失败或回执缺少关键字段，则仅调用一次本地视频接口 10531。10531 或 10532 已提交后不因回执不明补发；显式文件消息仍走文件通道。`runtime_config.py` 对 `vxapi_42213` 默认输出 `video_send_mode="native"` 并由 `wechat_config_matches_environment()` 驱动老配置自动同步；`10400` 必须校验 `data.status == 1` 才缓存为已初始化。
- **CDN `10410` 传输容错、`10571` 卡片封面上传与 `10420` 明文大小校验**：
  - `10410` 上传大图（带 `original_path`）可能偶发 `send failed (WSA 10054)` 瞬断，须自动退避重试并在 `original_path` 失败后降级为 `thumb_path + mid_path` 发送。
  - 微信 4.2.2.13 `10571`（`sendappmsg`）不会替调用方转存外链 `<thumburl>`（超过 ~32 KB 或非微信白名单域名的封面在卡片中不显示）；`send_link_card` 须先安全下载外链封面、压缩为 `<=24 KiB` / `<=180px` JPEG 并经 `10410(image)` 上传到 C2C CDN，再将 `<cdnthumburl>`/`<cdnthumbaeskey>`/`<cdnthumblength>`/`<cdnthumbwidth>`/`<cdnthumbheight>`/`<cdnthumbmd5>`/`<encryver>0</encryver>` 写入 `<appattach>`（`wx.qlogo.cn` 头像可走直连快路径）。
  - `10420` 下载解密校验明文大小；入站图片（`wx_type=3`）必须从 `<img length/hdlength/cdnthumblength>` 提取 `file_size` 传入 `10420`，否则 `vxapi.dll` 会以 AES 块填充后的密文长度（16 字节对齐）做校验并拒绝 15/16 的入站图片。
- **防御性 `getattr`**：老单测大量使用 `BridgeApplication.__new__` 绕过 `__init__`，所有新增实例属性访问（如 `_vxapi_runtime`/`_vxapi_attach_task`/`_vxapi_attached`）必须用 `getattr(self, ..., default)`。
- **签名兼容**：`launcher._hook_integrity_files(root, backend=...)` 等内部 helper 新增参数必须带默认值，避免破坏已有 monkeypatch 单测。
- **不要改动 `OneBotClient._receive_loop` 与断连日志契约**：`test_bridge_connection_close.py` 对 `cancelling() == 1/2` 有严格契约；`test_bridge_paused_reconnect.py` 要求未登录/未知状态下断连保持 `WARNING`（仅已验证暂停态降级 `DEBUG`）。
- **发布后必须同步国内 OSS 镜像**：客户端更新优先访问 `dl.yyslss.online` / 阿里云 OSS，每次 `publish_github_release.py` 后必须紧跟 `scripts/sync_oss_mirror.py --config E:\worktree\oss-mirror-config.json --release-dir <out>`，否则客户端点“检查更新”仍显示旧版本。

---

## 4. 下次升级微信版本 / 替换 Hook DLL 标准 SOP

1. **前置核验（15 分钟）**
   - 核对新 DLL SHA-256、PE 架构（x64）、导出函数签名、是否需要额外依赖、自身日志目录。
   - 通读新接口文档：确认附着时机要求（是否要求已登录）、同步/异步回调协议、命令表、事件表、媒体预处理要求。
2. **Manager 层双版本接入（30 分钟）**
   - `src/wechatrebot_manager/wechat_path.py`：注册新版本到 `SUPPORTED_WECHAT_VERSIONS`、`hook_backend_for_version()`、`hook_dll_for_backend()`。
   - `runtime/hook/`：放入新 DLL；更新 `release/hook-binaries.json`、`release/source-manifest.json`、`scripts/source_inputs.py`、`scripts/sync_signed_hook_metadata.py`、`scripts/validate_release_metadata.py`。
   - `src/wechatrebot_manager/launcher.py` & `runtime_config.py` & `environment.py`：确认哈希校验、配置同步与多开隔离记录。
3. **Bridge 适配层实现（1~2 小时）**
   - 新建/更新 `runtime/hook_bridge_<backend>/`：实现 `runtime`、`launcher`（含登录后附着检测）、`client`（实现 §2.1 全量契约 + 显式 `self_wxid` + CDN 自动恢复 + 字段别名）、`events`（含群 `@chatroom` 与 `sender:\n` 剥离）、`media`。
   - 在 `app.py` / `config.py` / `onebot_client.py` 注册后端并生成最小补丁。
4. **本地与 CI 验证（30 分钟）**
   - 运行 `scripts/source_inputs.py` + `scripts/validate_release_metadata.py`。
   - 运行定向 `pytest`（新后端测试 + `test_bridge_*` + `test_lifecycle*` + `test_hook_*`）。
   - 同步更新 `regression-tests` 线性分支与 `.github/regression-tests.sha`，推送触发 7-job `quality` CI 全绿。
5. **分层发布 + OSS 镜像同步 + 实机回归（15 分钟）**
   - 执行 `publish_github_release.py --layered --yes` 与 `sync_oss_mirror.py`，验证 GitHub / 阿里云 OSS / `dl.yyslss.online` 三端 `latest.json` 一致。
   - 实机必测清单（7 项全过才算验收完成）：
     1. 个人微信已开时，自动多开独立机器人微信且不干扰个人号；
     2. 扫码登录后 `1003`/`10103` + `10400` 成功，`vxapi` 日志无 `cdn-cred-failed`；
     3. 群聊 `@机器人` 触发原生引用回复（带引用气泡，不回退纯文本）；
     4. `点歌 晴天` 成功发出音乐卡片或带正确歌名的 MP3 文件；
     5. 发图/识图、发文件/收文件、发语音（≤60s）/收语音、发视频/收视频；
     6. 链接/短剧/群通知卡片（`wechat_link_card`）与自动撤回（`图来`）；
     7. 群成员入/退群与改名通知实时到达，后台无高频 `10310` 刷屏。
