# 连接微信 · 自研 iLink 客户端（Muse Skill）

给 Muse 用的技能：把个人微信接到 Muse。通道是腾讯官方 iLink Bot API；桥代码就是本仓库这两个 Python 文件，由 Muse 自己编写、经审查定版——不用 OpenClaw，不用任何第三方桥。

## 怎么安装

把这个仓库的链接发给你的 Muse，说一句：

> 按这个 skill，把我的个人微信接到你这里：<本仓库链接>

你的 Muse 会把文件下载到它的 `~/workspace/custom-skills/wechat_ilink_client/`，照 `SKILL.md` 部署。整个过程只有一步要你本人做：用微信扫它给出的二维码并在手机上确认。

## 里面有什么

- `SKILL.md`：给 Muse 的部署与运行说明。
- `skill.yaml`：技能描述文件。
- `ilink_client.py`、`cli.py`：客户端本体（纯 Python 标准库），说明见下文。

---

# 自研微信 iLink 客户端（第一版）

自己写的、最薄的微信 iLink 客户端：只调腾讯官方 iLink Bot API，把微信消息接进 Muse。
不用 OpenClaw，不用任何第三方桥代码。协议逻辑全部在本仓库的 `ilink_client.py` 里，
只用 Python 标准库实现；唯一的第三方库是 `qrcode`（仅在本机把登录链接画成二维码图片，
不参与任何协议逻辑，缺了它 CLI 会退化为保存链接文本）。

## 官方接口（网关 https://ilinkai.weixin.qq.com）

| 接口 | 干什么 | 关键点 |
| --- | --- | --- |
| `GET /ilink/bot/get_bot_qrcode?bot_type=3` | 取登录二维码 | 返回 `qrcode`（查状态用）和 `qrcode_img_content`（liteapp 链接，把它编码成二维码供微信扫）。响应**不带有效期字段**，过期只能靠查状态接口感知 |
| `GET /ilink/bot/get_qrcode_status?qrcode=...` | 查扫码状态 | **长轮询**：服务端挂住连接等状态变化，客户端等 45 秒（官方插件 35 秒 + 10 秒余量），超时按 `wait` 处理。状态流转 `wait → scaned → confirmed`（或 `expired`）；confirmed 时返回 `bot_token`、`ilink_bot_id`、`ilink_user_id`、`baseurl`。请求头带 `iLink-App-ClientVersion: 1` |
| `POST /ilink/bot/getupdates` | 长轮询收消息 | 服务端挂住连接约 35 秒，有消息立即返回；客户端等 45 秒，超时视为本轮无消息。返回 `ret` 或 `errcode` 为 -14 表示登录态失效，必须重新扫码。请求带上次响应给的 `get_updates_buf` 游标，防丢防重；每条消息带自己的 `context_token` |
| `POST /ilink/bot/sendmessage` | 发消息 | 请求体还要带 `msg.from_user_id`（空串）和外层 `base_info`，与官方插件一致。必须带该会话的 `context_token`，所以本质是「回复」：对方没发过消息就没有 token 可用。主动推送靠对方最近一次消息留下的 token（本客户端缓存在 state.json），它会失效，失效只能等对方再发一条消息刷新 |

后两个接口的请求头：`Authorization: Bearer <bot_token>`、`AuthorizationType: ilink_bot_token`、
`X-WECHAT-UIN`（随机 uint32 十进制串的 base64，每个请求重新生成）。

## 代码结构

- `ilink_client.py` — 协议客户端（类 `ILinkClient`）：取码、查状态/等登录、收消息（含游标落盘）、
  带 context_token 回复。bot_token 存同目录 `credentials.json`，收消息游标与最近 context_token
  存 `state.json`，两个文件都是 0600 权限；代码任何地方都不打印 token 值。
  网络超时、连接重置等异常统一收口为 `ILinkError`，登录态失效单独抛 `ILinkSessionExpired`。
  游标在内存里前进，调用方处理完一批消息后调 `commit()` 才落盘：中途崩溃重启，服务端会重发这一批，不丢消息。
- `cli.py` — 最小命令行入口：
  - `python3 cli.py` 完整流程（没登录先登录，然后进收消息循环）
  - `python3 cli.py login` 只扫码登录（码过期自动换新：第一张码 + 最多再换 3 次）
  - `python3 cli.py serve` 只进收消息循环：收到文本消息回一句固定测试回复。出错 2 秒后重试，连续 3 次失败退避 30 秒（与官方插件一致）；登录态失效时停止循环，退出码 3，提示重新扫码
  - `python3 cli.py qr` 只取一次二维码存图（连通性自检）
- 运行时生成的文件：`credentials.json`、`state.json`、`qrcode.png`（都在本目录，不入库）。

## 第一版边界（如实）

- 收消息是纯 HTTP 长轮询，**不经过 Muse、不消耗 token**；只有真收到消息才需要唤醒 Muse。
- 回复只支持**文本**。语音消息腾讯会给转写文本，按文本处理、可以回复。
- 图片/文件等媒体消息：只记录条目类型，**不下载、不回复**。
- `serve` 循环是独立测试循环，**还没有接进 Muse 的微信消息处理流程**（钩子/唤醒那一层未做）。
- ClawBot 插件目前只在 iOS 微信 8.0.70+、且在灰度放量中，不是所有微信号都能启用。

## 和现有桥的切换关系

- 现有第三方桥（gfydfhcf/wechat-ilink-muse-bridge）**原样不动、继续在跑**，本客户端与它互不干扰。
- 切换还差的步骤（需要 Bill 本人做）：在本目录跑 `python3 cli.py login`，用手机微信扫生成的
  `qrcode.png` 并在手机上确认。注意：同一个微信号在 iLink 侧重新绑定后，旧桥那边的登录态
  预计会失效——所以扫码这一步要和「停旧桥、起新客户端」放在同一次操作里连着做，不要提前单独扫。
- 扫码之后还剩的工程（下一版）：把 `serve` 的收发循环接进 Muse 现有的微信唤醒/处理流程，
  替掉旧桥的轮询钩子，再停旧桥进程并清掉它的文件。

