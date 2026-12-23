# 1.0.52 接入国内 OSS 高速镜像（免代理安装、环境部署与在线更新）

本次包含面向新客户的在线安装器与面向已安装客户端的分层 A/B 更新。更新后请重新启动机器人。

## 功能更新

- 内置更新通道新增国内阿里云 OSS 加速镜像（`https://dl.yyslss.online/releases`），检查更新、首次安装运行环境（Python / 依赖 / FFmpeg）及后续分层增量更新默认优先走国内满速直连，不可达时自动回退 GitHub Releases，全程保留 Ed25519 签名与 SHA-256 强校验。
- 发布入口支持为新用户在线安装器指定国内 OSS `payload.wrb` 下载前缀，并配套零依赖同步脚本 `scripts/sync_oss_mirror.py`。

回退目标为 [1.0.51](https://github.com/c4znr7jpdy-arch/wechatrebot/releases/tag/v1.0.51)。
