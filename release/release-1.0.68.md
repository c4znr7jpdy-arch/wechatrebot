# 1.0.68 修复微信 4.2.2.13 抖音/短视频解析在 LGPL FFmpeg 下转码失败导致不发视频

线上基线为 1.0.67。本次采用快速分层 A/B 更新（`--layered`）发布：仅构建、签名并上传发生变更的 `code` 层；`native` 层、固定运行壳（`shell`）、资源层（`assets`）与便携运行环境（`runtime-environment.json`）均直接复用已发布公网资产。

## 修复与优化

- **修复商业版 LGPL FFmpeg 缺少 `libx264` 导致的原生视频发送失败**：
  - `vxapi.dll` 对原生视频上传（`10410`）严格校验 `width <= 1280 && height <= 720`，抖音/小红书等竖屏 `720x1280` 视频需等比转码为 `404x720` H.264 MP4；而随包分发的 LGPL FFmpeg 不包含 GPL `libx264`，导致 `Unknown encoder 'libx264'` 报错。
  - `vxapi_media.prepare_video` 改为自动探测随包 `ffmpeg` 可用编码器并按 **`h264_mf`（Windows MediaFoundation 原生加速）→ `libopenh264`（纯 CPU LGPL 兜底）→ `libx264`** 顺序转码与自动回退，彻底修复抖音、B 站、小红书、Twitter 等各类视频解析发送。
  - 为 `vxapi_media._run_tool` 增加 `120s` 超时与子进程回收保护，防止损坏视频阻塞转码任务。
- **完善视频预处理失败的兜底降级**：
  - `VxApiMediaError` 继承自 `MediaError`，避免异常逃逸成未处理 `retcode=1500`。
  - `VxApiHookClient.send_native_video` 在 `prepare_video` 或 `10410` 任一阶段失败时自动降级为 `send_file` 发送原视频文件，保证视频不丢失。

回退目标为 [1.0.67](https://github.com/c4znr7jpdy-arch/wechatrebot/releases/tag/v1.0.67)。
