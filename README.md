# 连接微信 · 自研 iLink 客户端（Muse Skill）

给 Muse 用的技能：把个人微信接到 Muse。通道是腾讯官方 iLink Bot API；桥代码就是本仓库这两个 Python 文件，由 Muse 自己编写、经审查定版——不用 OpenClaw，不用任何第三方桥。

## 怎么安装

把这个仓库的链接发给你的 Muse，说一句：

> 按这个 skill，把我的个人微信接到你这里：<本仓库链接>

你的 Muse 会把文件放到它的 `~/workspace/wechat-ilink-client/`，照 `SKILL.md` 部署（放别的目录也行，钩子用环境变量 `ILINK_CLIENT_DIR` 指过去）。整个过程只有一步要你本人做：用微信扫它给出的二维码并在手机上确认。

## 里面有什么

- `SKILL.md`：给 Muse 的部署与运行说明。
- `skill.yaml`：技能描述文件。
- `ilink_client.py`、`cli.py`：客户端本体（纯 Python 标准库），说明见下文。
- `hook/ilink-watch.sh`：钩子脚本（每 5 秒触发、单实例锁、消息队列与告警处理），注册成钩子后负责把新消息送进微信专用旁聊。
- `hook/ilink-warm-wait.sh`：回复后守候脚本。worker 回完一条后运行它守候，连续聊天不用每条都冷启动。
- `hook/cdn-diag.sh`：出网路径诊断。打印出网代理、经代理看到的腾讯证书签发者（判断代理是只转发还是在中间解密）、是否注入了额外 CA。不发消息、不耗 token。
- `hook/media-size-test.sh`：视频大小测试脚本。把一段视频压成几个大小逐个发给主人，找出从多大开始发不出去（会真的发消息，跑前须主人同意）。

---

# 自研微信 iLink 客户端

自己写的、最薄的微信 iLink 客户端：只调腾讯官方 iLink Bot API，把微信消息接进 Muse。
不用 OpenClaw，不用任何第三方桥代码。协议逻辑全部在本仓库的 `ilink_client.py` 里，
用 Python 标准库实现；媒体加解密（AES-128-ECB）借系统自带的 `openssl` 命令行完成
（Python 标准库没有 AES，填充与校验在代码里自己做）。唯一的第三方库是 `qrcode`
（仅在本机把登录链接画成二维码图片，不参与任何协议逻辑，缺了它 CLI 会退化为保存链接文本）。

## 官方接口（网关 https://ilinkai.weixin.qq.com）

| 接口 | 干什么 | 关键点 |
| --- | --- | --- |
| `GET /ilink/bot/get_bot_qrcode?bot_type=3` | 取登录二维码 | 返回 `qrcode`（查状态用）和 `qrcode_img_content`（liteapp 链接，把它编码成二维码供微信扫）。响应**不带有效期字段**，过期只能靠查状态接口感知 |
| `GET /ilink/bot/get_qrcode_status?qrcode=...` | 查扫码状态 | **长轮询**：服务端挂住连接等状态变化，客户端等 45 秒（官方插件 35 秒 + 10 秒余量），超时按 `wait` 处理。状态流转 `wait → scaned → confirmed`（或 `expired`）；confirmed 时返回 `bot_token`、`ilink_bot_id`、`ilink_user_id`、`baseurl`。请求头带 `iLink-App-ClientVersion: 1` |
| `POST /ilink/bot/getupdates` | 长轮询收消息 | 服务端挂住连接约 35 秒，有消息立即返回；客户端等 45 秒，超时视为本轮无消息。返回 `ret` 或 `errcode` 为 -14 是登录态异常：先按 stale 处理（1 小时窗口内继续轮询、不判失效），持续超窗才判失效需重新扫码，详见「传输可靠性」。请求带上次响应给的 `get_updates_buf` 游标，防丢防重；每条消息带自己的 `context_token` |
| `POST /ilink/bot/sendmessage` | 发消息 | 请求体还要带 `msg.from_user_id`（空串）和外层 `base_info`，与官方插件一致。必须带该会话的 `context_token`，所以本质是「回复」：对方没发过消息就没有 token 可用。主动推送靠对方最近一次消息留下的 token（本客户端缓存在 state.json），它会失效，失效只能等对方再发一条消息刷新。一条消息只能放一个 item，文本与媒体不能同发一条（服务端 ret=-2） |
| `POST /ilink/bot/getuploadurl` | 发媒体前拿上传参数 | 带 filekey（随机 hex）、media_type（图 1 / 视频 2 / 文件 3）、明文大小与 MD5、填充后密文字节数、aeskey（hex）；返回 `upload_param` 与可选的 `upload_full_url` |

媒体文件走腾讯 CDN（`https://novac2c.cdn.weixin.qq.com/c2c`），内容一律 AES-128-ECB + PKCS7
加密存放：收消息时按条目里的 media 引用 GET `/download?encrypted_query_param=…`（有 `full_url`
优先）下载密文、本地解密；发媒体时把密文 POST 到上传地址（优先 `upload_full_url`，否则
`/upload?encrypted_query_param=…&filekey=…`），响应头 `x-encrypted-param` 就是发消息要用的
下载参数。密钥在协议里有三种写法（纯 hex、base64 原始字节、base64 包 hex 字符串），
代码里的 `parse_aes_key` 统一解析。

后两个接口的请求头：`Authorization: Bearer <bot_token>`、`AuthorizationType: ilink_bot_token`、
`X-WECHAT-UIN`（随机 uint32 十进制串的 base64，每个请求重新生成）。

## 代码结构

- `ilink_client.py` — 协议客户端（类 `ILinkClient`）：取码、查状态/等登录、收消息（含游标落盘）、
  带 context_token 回复、媒体下载解密（`download_media`）、媒体上传发送（`get_upload_url` /
  `send_media`）。bot_token 存同目录 `credentials.json`，收消息游标与最近 context_token
  存 `state.json`，两个文件都是 0600 权限；代码任何地方都不打印 token 值。
  异常按性质收口：没拿到有效响应的传输失败是 `ILinkTransportError`、等待超时是
  `ILinkTimeout`、-14 窗口内是 `ILinkTokenStale`、-14 超窗判失效是 `ILinkSessionExpired`，
  其余（响应已收到但 ret/errcode 非 0 等）是普通 `ILinkError`。
  游标在内存里前进，调用方处理完一批消息后调 `commit()` 才落盘：中途崩溃重启，服务端会重发这一批，不丢消息。
- `cli.py` — 最小命令行入口：
  - `python3 cli.py` 完整流程（没登录先登录，然后进收消息循环）
  - `python3 cli.py login` 只扫码登录（码过期自动换新：第一张码 + 最多再换 3 次）
  - `python3 cli.py serve` 只进收消息循环：收到文本消息回一句固定测试回复；媒体消息下载落盘并打印路径。出错 2 秒后重试，连续 3 次失败退避 30 秒（与官方插件一致）；登录态失效时停止循环，退出码 3，提示重新扫码
  - `python3 cli.py poll` 一次性拉取（正式流水线用）：新消息写进 `~/hooks/state/ilink-pending.json`，其中图片/文件/视频先下载解密到 `media/` 子目录，队列条目带 `media_path`（失败带 `media_error`，如实标记不吞）。退出码区分 -14 的两种结局：stale 时打印 `TOKEN_STALE`、退出码 4（钩子只安静继续轮询）；真失效时打印 `TOKEN_EXPIRED`、退出码 3（钩子走告警）
  - `python3 cli.py send <to> <ctx> [文本|-] [--key 幂等键]` 发文本；`send <to> <ctx> --file <路径> --kind image|file|video [--key 幂等键] [文本]` 发媒体文件（给了文本先单独发文本、再发媒体）。带 key 时先把发送意图落盘再发，规则见「传输可靠性」
  - `python3 cli.py qr` 只取一次二维码存图（连通性自检）
  - `python3 cli.py typing <user_id> start|stop` 显示/取消"正在输入"（getconfig 取票据 + sendtyping，票据缓存 9 分钟；装饰性，失败不影响收发）
  - `python3 cli.py owner` 查看主人白名单、登录账号、收到过消息的发信人和待批发信人；`owner add <user_id>` 加一个账号进白名单
- 运行时生成的文件：`credentials.json`、`state.json`、`sent-keys.json`（发送账本）、
  `token_stale.json`（-14 stale 标记）、`owner.json`（主人白名单）、`unknown_senders.json`（待批发信人）、
  `seen_ids.json`（已投递 message_id）、`typing_cache.json`（输入状态票据）、`qrcode.png`、
  下载的媒体目录 `media/`（都在本目录，不入库）。

## 传输可靠性

三项机制，都是旧桥在生产里实测验证过的，这里按同样的语义用自己的代码实现：

- **发送不重复（client_id 去重 + 意图账本）**：每次 `sendmessage` 的请求体都带
  `msg.client_id`，服务端按它去重。发送遇到传输失败（断连/超时、没拿到有效响应）时，
  客户端用**同一个** client_id 自动重试 1 次（间隔 5 秒）——哪怕第一次其实已送达，
  重试也会被服务端去重挡下，不会发重；拿到了响应但 `ret`/`errcode` 非 0 的应用错误
  不重试。用 `--key` 发送时再加一层账本（`sent-keys.json`）：发送前先把意图
  `{client_id, status: intent}` 落盘，全部确认成功才标 `sent`；同 key 再次调用时，
  已 `sent` 直接打印 `SEND_ALREADY_SENT` 跳过，未 `sent` 复用原 client_id 继续发。
  一次调用发多条（文本 + 媒体）时，每条的 client_id 按顺序派生（`-1`、`-2`…），
  重入时逐条对回原 id。账本损坏时带 key 的发送直接中止，不冒换新 id 重发的风险。
- **-14 先 stale、后 expired**：服务端返回 -14 不等于立刻失效。客户端把首次出现
  -14 的时间记在 `token_stale.json` 里：1 小时回退窗口内只报 stale（`poll` 打印
  `TOKEN_STALE`、退出码 4，钩子安静继续轮询，不告警、不动凭据）；-14 持续超过
  1 小时才判真失效（`TOKEN_EXPIRED`、退出码 3，才需要重新扫码）。任何一次成功
  调用（收消息或发消息）都会清掉 stale 标记，下一轮 -14 重新起算新窗口。
- **幂等请求有限重试**：取码、查扫码状态、媒体下载这类可安全重做的请求，传输
  失败时退避重试共 3 次（间隔 2 秒、4 秒）；拿到响应后的应用错误不重试。
  `getupdates` 长轮询不做内重试——一轮失败就退出，靠钩子下一轮再拉，断连
  也不会被误报成 -14 或其他应用错误。

## 入站过滤与提速

这四项参照旧桥 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)
（MIT License）在生产里验证过的做法移植，`hook/ilink-warm-wait.sh` 由它的同名脚本改写而来：

- **主人白名单**：`poll` 只把 `owner.json` 里账号发来的消息放进队列、唤醒 Muse。名单外的消息
  不入队、不唤醒，游标照常越过它（不会卡住队列），发信人 ID 和次数记进 `unknown_senders.json`
  等用户批准。`owner.json` 不存在时，自动用扫码登录的账号（`ilink_user_id`）建立；名单为空
  等于拒绝所有人。被挡的条数会写进钩子的 `poll.log`（`FILTERED ...`）。
- **message_id 去重**：服务端偶尔会重复投递同一条消息。`poll` 按 `seen_ids.json` 里最近 500 个
  message_id 过滤，同一条消息不会进两次队列、不会被回两遍。顺序是：队列落盘 → 记已投递 ID →
  提交游标，任何一步之前崩溃都只会重拉，不丢消息。队列条目带 `message_id`，worker 回复时用它当
  `--key`。
- **入队即点亮"正在输入"**：`poll` 把消息写进队列后，马上对发信人点亮"正在输入"，不等 Muse
  冷启动；队列积压期间，钩子每轮续亮一次。
- **回复后守候**：worker 回完一条后运行 `hook/ilink-warm-wait.sh`，守候 180 秒（连续聊天最长
  30 分钟）。守候期间它每 5 秒刷新 `~/hooks/state/ilink-warm.json` 的心跳并看队列；钩子看到心跳
  新鲜（45 秒内）就只落盘、不重复唤醒，守候中的 worker 几秒内自己认领，跳过冷启动。worker
  死掉后心跳过期，钩子自动恢复唤醒。守候只是 shell 脚本看本地文件，不调模型、不耗 token。

## 省 token 与可观测性

原则：能用脚本做的都用脚本做，只有真要理解和回复消息时才唤醒 Muse。

- **按批次唤醒**：同一批消息（以队列第一条的 message_id 认）只唤醒一次。超过 180 秒没人认领、
  且没有 worker 在干活（`ilink-processing.json` 不存在），才补唤醒一次，并在 `poll.log` 记
  `REWAKE`。改之前积压期间每 5 秒唤醒一次，在旁聊里堆出大量空转回合。180 秒按冷启动 1~3 分钟的
  上限定，可用环境变量 `ILINK_REWAKE_S` 调。
- **断线在脚本里重拉**：一次 `poll` 内 getupdates 断线，隔 2 秒重拉，最多 3 次、只在已用时间不到
  60 秒时重拉（最坏 45+2+45 秒，在钩子 120 秒封顶内）。断线时游标没前进，重拉不会丢消息。
- **轮询指标** `poll-metrics.log`：每次 getupdates 一行（时间、ok/empty/disconnect、耗时秒、条数、
  错误摘要）。用来算失败率，看断线前挂了多少秒：集中在固定秒数多半是出网通道的空闲超时，
  分散则更像网络或出口切换。超过 4 MB 只留后一半。
- **发送失败完整记录** `send-errors.log`：每次失败一行 JSON，记卡在哪一段
  （getuploadurl / cdn_upload / sendmessage）、文件字节数、已上传密文字节数、HTTP 状态、
  耗时和错误原文。`send` 的输出也带阶段：`SEND_FAILED[cdn_upload]: …`。
- **CDN 上传诊断**：上传失败时，每次尝试都记状态码、耗时、腾讯 CDN 的 `x-error-message`
  （官方插件失败时读的就是这个头）、`server` / `via` 等能看出响应出自谁的头和响应体开头，
  写进 `send-errors.log` 的 `attempts`。
- **只上传、不发消息的探测**：`python3 cli.py upload-probe <KB 或 文件路径> [...] [--kind file|video|image]`
  走 getuploadurl + CDN 上传，不调 sendmessage，对方微信里什么都看不到。参数是数字时用随机数据，
  是文件路径时用文件真实内容。随机数据只适合 `--kind file`：服务端拿得到 aeskey 和明文 MD5，
  视频类型可能校验内容，随机数据当视频传会被拒（实测全部 HTTP 500），测视频要用真实视频文件。
- **发送重试在脚本里做**：sendmessage 断线用同一个 client_id 共试 3 次（服务端按 client_id 去重，
  不会发重）；getuploadurl 断线退避重试共 3 次；CDN 上传失败共试 3 次（4xx 立即放弃）。
- **脚本主动发送**：`send` 的 context_token 写 `auto`，用该用户最近一次消息留下的 token，
  后台任务做完后可以直接用脚本把结果发回微信。

## 边界与说明（如实）

- 收消息是纯 HTTP 长轮询，**不经过 Muse、不消耗 token**；只有真收到消息才需要唤醒 Muse。
- 文本、图片、文件、视频都可收可发。收到的媒体由 `poll` 在入队前下载解密落盘，路径写进
  队列条目的 `media_path`；下载失败的条目带 `media_error` 说明原因，不会静默丢弃。
- 语音消息按腾讯给的转写文本处理、可以回复；机器人**发不出语音**（腾讯通道会丢弃），
  只能回文字或媒体文件。
- `serve` 循环是独立测试循环，只用于初次验证连通性；正式运行走 `poll` + 钩子（见下节）。
- ClawBot 插件目前只在 iOS 微信 8.0.70+、且在灰度放量中，不是所有微信号都能启用。

## 和现有桥的切换关系

- 切换已完成（2026-12-05）：机主已扫码重新绑定，第三方桥已停用并清除，现行链路就是本客户端。
- 现行接法：钩子每 5 秒调一次 `cli.py poll` 把新消息拉进待处理队列，有消息就唤醒微信专用
  旁聊里的 Muse 处理，回复用 `cli.py send` 发回微信。`serve` 测试循环只用于初次验证连通性，
  正式运行不用它。

