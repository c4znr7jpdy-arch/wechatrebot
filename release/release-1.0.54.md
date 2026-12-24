# 1.0.54 安装器切换为 onedir 运行壳根治临时目录报错 & 全面增强微信目录自动查找

本次更新根治部分 Windows 电脑安装或启动时因 PyInstaller `--onefile` 自解压触发的 `Could not create temporary directory!` 报错，并大幅提升本机微信目录自动查找覆盖率。更新后请重新启动机器人。

## 功能与修复

- 安装器全面切换为 `--onedir` 固定运行壳（`WeChatReBotShell.exe`）：安装引导、安装完成后启动、桌面与开始菜单快捷方式以及卸载前检查均不再依赖 `--onefile` 在 `%TEMP%` 创建 `_MEI*` 临时目录，从根源避免杀毒软件/受控文件夹访问/异常临时目录导致的 `Could not create temporary directory!` 报错；首次安装即落盘 `shells/<shell_id>/`，后续分层 A/B 更新可直接复用。
- 增强本机微信目录自动查找：在原有卸载注册表与默认路径基础上，新增正在运行的 `Weixin.exe` 进程路径探测、腾讯官方注册表键（`Software\Tencent\Weixin` / `WeChat`）与 `App Paths` 查询、桌面/开始菜单/任务栏 `.lnk` 快捷方式目标解析、以及多盘符常见安装目录扫描；手动选择时也支持直接指向微信安装目录并自动解析 `Weixin.exe`。
- 修复群内存在重名成员时 `@重名他人` 导致机器人误以为在叫自己的问题：严格以微信 `atuserlist`（`At.qq == self_id`）为权威判定，不再把指向他人的 `@显示名` 文本误判为自身昵称唤醒或交给秘书误回，并在对话账本中标注 `[仅@其他群友，非你]`；同步修复引用消息（`type=57`）在 `atuserlist` 已明确指向他人或引用重名他人消息时不再按昵称误补机器人 `wxid`。

回退目标为 [1.0.53](https://github.com/c4znr7jpdy-arch/wechatrebot/releases/tag/v1.0.53)。
