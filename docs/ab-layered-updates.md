# 分层 A/B 版本槽位更新架构（Plan A）

本文档说明 WeChatReBot Windows 客户端采用的分层内容寻址与 A/B 版本槽位极速更新方案，用于替代缓慢的 `--onefile` 重打包与 Inno UI 全量覆盖流程。

## 1. 核心目标与实测体积对比

以 `1.0.33` 实际 Staging 产物（共 3,803 个文件、未压缩 172.3 MB、旧版整包 `wechatrebot-1.0.33-update.zip` 为 **100.78 MB**）实测：

| 层级 | 内容范围 | 文件数 | 未压缩体积 | ZIP 压缩体积 | 日常代码更新是否重传 |
| --- | --- | --- | --- | --- | --- |
| `code` | `manager/src`、引擎 `.py`、插件源码、`app/bridge/src`、法务文本、默认插件模板 | 2,283 | 27.78 MB | **7.86 MB** | 是（核心增量） |
| `assets` | 字体、音视频图片、`dashboard/dist`、日常分析 `pages`、`node_modules`、`>=512KB` 非 `.py` 数据资产 | 1,516 | 89.89 MB | **51.34 MB** | 仅当内容指纹变化时 |
| `native` | `app/bridge/vendor/**` 及 `app/` 下 `.dll`/`.exe`/`.pyd` | 2 | 10.96 MB | **4.36 MB** | 仅当 Hook/二进制变化时 |
| `shell` | 固定 PyInstaller `--onedir` 轻壳 `shells/<shell_id>/WeChatReBotShell.exe` | 独立目录 | — | 约 20–25 MB | 仅当运行壳源码或打包依赖变化时 |
| `runtime` | 独立复用的便携 Python + FFmpeg（`runtime-environment.json` 标识） | 32,363 | 998.93 MB | — | 仅当 `runtime-environment.json` ID 变化时 |

- **日常更新体积**：从 100.78 MB 降至 **~7.86 MB**。
- **发布耗时**：日常发布 `--layered` **完全跳过 PyInstaller 与 Inno Setup**。
- **客户机安装阶段**：绕过 `WeChatReBot-Updater.exe` 的文件备份与逐文件覆盖；未变更层通过 NTFS 硬链接复用（0 额外磁盘写入、0 下载），仅解压并流式校验变化层至新槽位 `versions/<slot>/`，最后原子切换 `current.json` 并拉起 `WeChatReBotShell.exe`。
- **运行环境校验**：当 `runtime/environment-receipt.json` 中的指纹与 `ab_release.runtime_environment_id` 一致时，直接跳过 32,363 个运行时文件的全盘重哈希（0 ms）。

## 2. 客户端目录布局

```text
<install_root>/
  current.json                     # 原子版本指针（active / previous / shell_id / pending_update_id / pending_attempts）
  .wechatrebot-install.json
  shells/
    shell-<16hex>/
      WeChatReBotShell.exe         # PyInstaller --onedir 无管理器业务代码的固定启动壳
      _internal/
      layer-manifest.json
  versions/
    1.0.34/                        # 只读不可变版本槽位（同版本高构建号为 1.0.34-b<build>）
      version-manifest.json        # 各层 content id 与文件清单
      manager/src/wechatrebot_manager/
      app/engine/python/
      app/bridge/{src,vendor}/
      app/astrbot/{ai_plugin,nonebot-plugin-mystool,data/plugins,data/config}/
      legal/
  cache/layers/                    # 内容寻址分层下载缓存
  app/astrbot/data/                # 客户持久数据与配置（跨槽位共享，更新不覆盖）
  config/                          # 客户配置、授权、端口
  runtime/                         # 便携 Python、FFmpeg 与 environment-receipt.json
```

## 3. 安全机制与自动回滚（`UPD-1009`）

1. **Ed25519 + 内容寻址**：`stable.json` 仍使用渠道 Ed25519 私钥签名；每一层压缩包内含 `layer-manifest.json`，流式解压时单趟计算 SHA-256 并校验文件大小、`layer_content_id` 与路径边界，拒绝符号链接/联接点/目录穿越与重名冲突。
2. **多源镜像回退**：`package` 与各分层包描述符可选包含 `mirrors`（最多 8 个无凭据 HTTPS URL），`download_verified` 按顺序回退并在每个源上强制执行精确的 `size` 与 `sha256` 校验。
3. **启动确认与自动回滚**：
   - `apply_ab_update` 原子写入 `current.json`（设置 `pending_update_id`、`pending_attempts=0`），并启动目标 `WeChatReBotShell.exe`。
   - 第一次进入桌面主窗口触发 `confirm_update_startup` -> 调用 `confirm_slot_startup` 清空 `pending_update_id` 并在后台清理过时版本槽位。
   - 若新版本在确认前崩溃、退出或二次启动时 `pending_attempts >= 1`：由无业务依赖的纯标准库入口 `shell_entry.py` 自动将 `current.json` 切回 `previous`（同步恢复 `previous_shell_id`），写入 `updates/update-result.json`（错误码 `UPD-1009`），重新拉起旧版本。

## 4. 旧客户端平滑过渡路径

1. **阶段一（过渡双协议发布 `--dual-protocol`）**：
   ```powershell
   py -3.13 scripts/publish_github_release.py --dual-protocol --title "极速更新架构升级" --note "升级后日常更新将秒级完成"
   ```
   - 同时生成旧版 `wechatrebot-<version>-update.zip` + `payload.wrb` + Inno 安装包，以及新版 `ab_release` 分层清单（通过单个 Ed25519 签名校验）。
   - `1.0.33` 老客户端按旧链路完成升级后，首次启动时自动执行幂等迁移（`migrate_legacy_to_version_slot`）建立 `versions/` 与 `current.json`；其携带的 `manager_entry.py` 支持识别 `current.json` 并自动转发到新版固定运行壳。
2. **阶段二（纯分层极速发布 `--layered`）**：
   ```powershell
   py -3.13 scripts/publish_github_release.py --layered --title "日常功能优化" --note "..."
   ```
   - 通过 `artifacts/layered-release/latest.json` 与 `artifacts/runtime-environment/latest.json` 复用未变的 `shell`、`assets`、`native` 与 `runtime`，只构建、签名并上传 ~7.8 MB 的 `code` 层。
   - 如修改了 `scripts/shell_entry.py`、`release/build-requirements.lock` 或需要重建固定运行壳，添加 `--refresh-shell`。
