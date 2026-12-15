# WeChatReBot 官方免代理推特中转服务 (`twitter_relay`)

独立部署于 `https://tw.yyslss.online`（容器监听 `127.0.0.1:8093`，加入 `mihomo-net`），为 **月付/年付付费授权客户** 提供免自备代理的推特订阅、链接解析与媒体中转能力。

## 核心隔离与安全边界

- **零授权私钥 / 零授权库耦合**：只读 `licensing-channel.json` 中的 Ed25519 公钥字典，本地验证客户端 `lease` + 设备私钥 `proof`（PoP），不接触 `licensing-private.pem` 或 `activation.sqlite3`。
- **仅付费套餐开放**：`plan` 必须为 `month` 或 `year`，免费试用（`trial`）直接返回 `403 paid_plan_required`。
- **推文仅存内存不落盘**：活跃推主表与时间线缓存全部驻留内存（10 分钟无活跃授权自动停止抓取并清理），重启后由客户端下一轮 `/sync` 自动重建。
- **全免费上游多源栈**：
  - 时间线主源：`Twitter Syndication`，通过 `mihomo` 多端口出口池（`172.19.0.1:17893~17902`）LRU 轮换 + 每出口独立冷却（常规 15s / 429 冷却 180s）；
  - 时间线备源：`FxTwitter v2`；
  - 资料与单帖：`FxTwitter` 主源 + `VxTwitter` 备源；
  - 媒体中转：不透明 `GET /v1/twitter/media/{id}`（仅允许服务端抓取推文时登记过的 `pbs.twimg.com` / `video.twimg.com` / `abs.twimg.com` 资源），流式写入有界磁盘 LRU（默认上限 1.5 GiB；单图 ≤ 15 MiB，单视频 ≤ 25 MiB 且优先中码率 MP4）。
- **单授权配额**：最多同步 50 个推主，单日媒体流量上限 300 MiB（北京时间自然日）。

## 接口清单

| 接口 | 说明 |
| --- | --- |
| `GET /v1/twitter/health` | 存活与出口池就绪检查 |
| `POST /v1/twitter/sync` | 同步活跃订阅、续期并批量返回增量推文 + `recommended_poll_seconds` |
| `GET /v1/twitter/profile/{username}` | 查博主资料与最新 `latest_tweet_id`（`/推特关注`） |
| `GET /v1/twitter/status/{tweet_id}` | 单条推文解析（`/推特解析` 与群聊链接识别） |
| `GET/HEAD /v1/twitter/media/{media_id}` | 不透明媒体代理下载（流式传输，计入单日 300 MiB 额度） |
| `GET /internal/stats` | 仅 `127.0.0.1` 可访问的运行指标快照 |
