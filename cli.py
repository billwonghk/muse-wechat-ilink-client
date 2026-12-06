#!/usr/bin/env python3
"""自研 iLink 客户端的最小 CLI 入口。

用法：
  python3 cli.py          完整流程：没登录先扫码登录，然后进入收消息循环
  python3 cli.py login    只做扫码登录（生成二维码 → 等确认 → 存 token）
  python3 cli.py serve    只进收消息循环（测试用，需要已有 token）
  python3 cli.py poll     一次性拉取：调一次 getupdates，新消息按旧队列格式
                          写进 ~/hooks/state/ilink-pending.json、落盘游标后退出；
                          图片/文件/视频会先下载解密落盘到 media/ 子目录，
                          队列条目带 media_path，下载失败带 media_error
  python3 cli.py send <to> <context_token> [文本 | -] [--key <幂等键>]
                          发一条文本；文本为 - 或省略时从 stdin 读；
                          --key 与旧桥同义：同 key 已发过则打印 SEND_ALREADY_SENT；
                          未发过的 key 先把发送意图（含固定 client_id）落盘再发，
                          断连时客户端内部用同一 client_id 重试 1 次（服务端
                          按 client_id 去重，不会发重）
  （context_token 写 auto：用该用户最近一次消息留下的 token，脚本主动发送时用）
  python3 cli.py send <to> <context_token> --file <路径> --kind image|file|video
                          [--key <幂等键>] [文本]
                          发一个媒体文件（走 CDN 上传）；给了文本时先单独
                          发文本、再发媒体（协议不许文本与媒体同发一条）
  python3 cli.py qr       只取一次二维码并保存图片（连通性自检用，不等扫码）
  python3 cli.py typing <user_id> start|stop
                          显示/取消"正在输入"（装饰性，失败不影响收发）
  python3 cli.py upload-probe <KB 或 文件路径> [...] [--kind file|video|image]
                          只上传到 CDN、不发消息，诊断上传问题（对方看不到任何东西）；
                          随机数据只适合 --kind file，视频要用真实文件
  python3 cli.py owner    查看主人白名单、登录账号、待批发信人（部署后自检用）
  python3 cli.py owner add <user_id>
                          把一个发信人加进主人白名单（只能由用户在主聊天里要求）

poll 的三道过滤（参照旧桥 gfydfhcf/wechat-ilink-muse-bridge，MIT）：
  - 主人白名单：只有 owner.json 里的账号的消息会入队、唤醒 Muse；名单外的
    不入队、不唤醒，发信人 ID 记进 unknown_senders.json 等用户批准。
    owner.json 不存在时，自动用扫码登录的账号（ilink_user_id）建立。
  - message_id 去重：服务端偶尔重复投递同一条消息，按最近 500 个 message_id 过滤。
  - 入队即点亮"正在输入"：消息落盘后马上对发信人点亮，不等 Muse 冷启动。

收消息循环里，收到文本消息（语音消息用腾讯转写文本）就回一句固定测试回复；
媒体消息会下载解密落盘并打印路径。Ctrl+C 退出。
收消息循环是纯 HTTP 长轮询，不消耗任何 token。

退出码：0 正常；1 登录失败或出错；2 用法错误；
3 登录态失效（-14 持续超过 1 小时），需要重新扫码；
4 登录态 stale（-14 在 1 小时回退窗口内），继续轮询即可，不用扫码、不要告警。
"""

import json
import os
import sys
import time
import uuid

from ilink_client import (ILinkClient, ILinkError, ILinkSessionExpired,
                          ILinkTransportError,
                          ILinkTokenStale, HERE, MEDIA_DIR, ITEM_TEXT,
                          ITEM_VOICE)

QR_IMAGE_PATH = os.path.join(HERE, "qrcode.png")
QR_URL_PATH = os.path.join(HERE, "qrcode.url.txt")
TEST_REPLY = "收到，这是自研 iLink 客户端的测试回复。"
MAX_QR_CODES = 4  # 第一张码 + 过期后最多再换 3 次

# 收消息出错时的重试节奏，取值与官方插件 openclaw-weixin 的 monitor 一致：
# 单次失败 2 秒后重试；连续失败 3 次，退避 30 秒。
RETRY_DELAY_S = 2
BACKOFF_DELAY_S = 30
MAX_CONSECUTIVE_FAILURES = 3

EXIT_SESSION_EXPIRED = 3
EXIT_TOKEN_STALE = 4

# poll 写出的待处理队列，与旧桥流水线同一个文件、同一格式（{"msgs": [...]}）。
PENDING_PATH = os.path.join(os.path.expanduser("~"), "hooks", "state", "ilink-pending.json")
# send 的幂等键账本：key -> {"client_id", "status": intent|sent, "at"}。
# 发送前先落 intent（意图 + 固定 client_id），确认成功才标 sent；
# 同 key 重入：已 sent 直接跳过，未 sent 复用原 client_id 继续发。
# （旧格式 key -> 时间戳是更早的版本留下的，读到时按已 sent 对待。）
SENT_KEYS_PATH = os.path.join(HERE, "sent-keys.json")

# 主人白名单 / 待批发信人 / 已投递 message_id（入站去重）
OWNER_PATH = os.path.join(HERE, "owner.json")
UNKNOWN_SENDERS_PATH = os.path.join(HERE, "unknown_senders.json")
SEEN_PATH = os.path.join(HERE, "seen_ids.json")
SEEN_CAP = 500  # 记最近 500 个 message_id，与旧桥一致

# 轮询指标：每次 getupdates 一行（时间、结果、耗时、条数），用来算失败率、
# 看断线前挂了多少秒。约 5 秒一轮、每行约 80 字节，一天约 1.5 MB；
# 超过 4 MB 只留后一半，保证至少有一天多的数据可查。
POLL_METRICS_PATH = os.path.join(HERE, "poll-metrics.log")
POLL_METRICS_MAX_BYTES = 4 * 1024 * 1024
# 一次 poll 内断线后的重拉：间隔 2 秒（官方插件 monitor 的取值），最多拉 3 次，
# 且只在已用时间不到 60 秒时才重拉——最坏 45+2+45 秒，留在钩子 120 秒的封顶内。
POLL_RETRY_DELAY_S = 2
POLL_MAX_ATTEMPTS = 3
POLL_RETRY_BUDGET_S = 60
# 发送失败的完整记录：卡在哪一段、文件多大、用了多久、错误原文
SEND_ERRORS_PATH = os.path.join(HERE, "send-errors.log")


def save_qr_image(img_content: str) -> str:
    """qrcode_img_content 是一个 liteapp 网页 URL（页面靠 JS 渲染，没有现成图片可下载），
    官方流程就是把这个 URL 本身编码成二维码、微信扫码后打开该页完成绑定。
    这里在本机用 qrcode 库把 URL 画成 PNG（该库只负责画图，不参与任何协议逻辑）；
    库不可用时退而把 URL 存成文本文件，用其他工具生成二维码也可。返回保存路径。"""
    try:
        import qrcode  # 仅二维码绘图库，非协议/桥代码
        img = qrcode.make(img_content)
        img.save(QR_IMAGE_PATH)
        if os.path.exists(QR_URL_PATH):
            os.remove(QR_URL_PATH)
        return QR_IMAGE_PATH
    except Exception as e:
        print(f"二维码图片生成失败（{type(e).__name__}），改存链接文本。")
        with open(QR_URL_PATH, "w", encoding="utf-8") as f:
            f.write(img_content + "\n")
        return QR_URL_PATH


def do_qr(client: ILinkClient) -> dict:
    resp = client.get_qrcode()
    path = save_qr_image(resp.get("qrcode_img_content", ""))
    print(f"二维码已生成：{path}")
    return resp


def _print_status(status: str) -> None:
    if status == "scaned":
        print("已扫码，请在手机上点确认。")


def do_login(client: ILinkClient) -> bool:
    for attempt in range(1, MAX_QR_CODES + 1):
        resp = do_qr(client)
        print(f"请用手机微信扫码并确认（第 {attempt}/{MAX_QR_CODES} 张码）。等待确认中……")
        result = client.wait_for_login(resp["qrcode"], on_status=_print_status)
        if result["status"] == "confirmed":
            print(f"登录成功：bot={result['ilink_bot_id']}，token 已存本地（0600），未打印。")
            return True
        if result["status"] in ("expired", "timeout"):
            if attempt < MAX_QR_CODES:
                print("二维码已过期，换一张新码。")
            continue
        print(f"登录未完成：{result}")
        return False
    print("二维码多次过期，登录放弃，稍后重试。")
    return False


def _session_expired(client: ILinkClient) -> int:
    client.mark_session_expired()
    print("登录态已失效（-14），已停止收消息。请重新扫码：python3 cli.py login")
    return EXIT_SESSION_EXPIRED


def do_serve(client: ILinkClient) -> int:
    print("进入收消息循环（Ctrl+C 退出）。")
    failures = 0
    while True:
        try:
            msgs = client.get_updates()
        except ILinkTokenStale:
            # -14 在窗口内：不是失效，歇一下继续守着，等它自己恢复或超窗判失效
            print("登录态 stale（-14 窗口内），继续轮询。")
            time.sleep(RETRY_DELAY_S)
            continue
        except ILinkSessionExpired:
            return _session_expired(client)
        except ILinkError as e:
            failures += 1
            if failures >= MAX_CONSECUTIVE_FAILURES:
                failures = 0
                print(f"收消息连续出错（{e}），{BACKOFF_DELAY_S} 秒后重试。")
                time.sleep(BACKOFF_DELAY_S)
            else:
                print(f"收消息出错：{e}，{RETRY_DELAY_S} 秒后重试。")
                time.sleep(RETRY_DELAY_S)
            continue
        failures = 0
        for m in msgs:
            if m["text"]:
                print(f"收到文本 from={m['from_user_id']}：{m['text'][:50]}")
                try:
                    client.reply(m, TEST_REPLY)
                    print("已回复测试消息。")
                except ILinkSessionExpired:
                    return _session_expired(client)
                except ILinkError as e:
                    print(f"回复失败：{e}")
            else:
                paths, err = _download_message_media(client, m)
                for p in paths:
                    print(f"收到媒体 from={m['from_user_id']}，已下载：{p}")
                if err:
                    print(f"媒体下载失败 from={m['from_user_id']}：{err}")
                if not paths and not err:
                    print(f"收到非文本消息 from={m['from_user_id']}，条目类型={m['item_types']}，无可下载媒体。")
        # 这一批处理完才落盘游标；中途崩溃，重启后服务端会重发这一批
        client.commit()


def _entry_kind(m: dict) -> str:
    """按旧桥队列的 kind 命名给一条消息定类：text / voice / image / file / video。"""
    types = m["item_types"]
    if m["text"]:
        return "voice" if (ITEM_VOICE in types and ITEM_TEXT not in types) else "text"
    names = {2: "image", 4: "file", 5: "video"}
    for t in types:
        if t in names:
            return names[t]
    return f"unknown_{types[0]}" if types else "unknown"


def _image_ext(data: bytes) -> str:
    """按文件头魔数判图片扩展名，判不出默认 .jpg。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    return ".jpg"


def _media_file_path(kind: str, payload: dict, data: bytes) -> str:
    """给下载的媒体定落盘路径：media/ 下，时间戳前缀防重名；
    文件类保留原文件名（只取 basename 并清掉危险字符），图片按内容判扩展名，
    视频默认 .mp4。"""
    stamp = f"{int(time.time() * 1000)}"
    if kind == "file":
        name = os.path.basename(payload.get("file_name") or "file")
        name = name.replace("/", "_").replace("\x00", "").strip() or "file"
        filename = f"{stamp}-{name}"
    elif kind == "image":
        filename = f"{stamp}-image{_image_ext(data)}"
    else:  # video
        filename = f"{stamp}-video.mp4"
    return os.path.join(MEDIA_DIR, filename)


def _download_message_media(client: ILinkClient, m: dict) -> tuple:
    """把一条消息里的媒体条目逐个下载解密落盘到 media/。
    返回 (已落盘路径列表, 错误说明或 None)：任何一个条目失败都在错误说明里
    如实写明（已成功的路径仍保留），绝不静默吞掉。"""
    paths = []
    errors = []
    for mi in m.get("media_items") or []:
        kind = mi["kind"]
        payload = mi["item"].get(f"{kind}_item") or {}
        try:
            data = client.download_media(payload.get("media"),
                                         aeskey=payload.get("aeskey"),
                                         require_key=(kind != "image"))
            os.makedirs(MEDIA_DIR, exist_ok=True)
            path = _media_file_path(kind, payload, data)
            with open(path, "wb") as f:
                f.write(data)
            paths.append(path)
        except (ILinkError, OSError) as e:
            errors.append(f"{kind}: {e}")
    return paths, ("; ".join(errors) if errors else None)


def _atomic_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_owner_ids(client: ILinkClient) -> set:
    """主人白名单。owner.json 不存在时用扫码登录的账号（ilink_user_id）自动建立；
    都没有时返回空集合——空名单等于拒绝所有人（宁可不回，也不让陌生人唤醒 Muse）。"""
    try:
        with open(OWNER_PATH, encoding="utf-8") as f:
            data = json.load(f)
        ids = data.get("owner_ids") or []
        return {str(i) for i in ids if i}
    except FileNotFoundError:
        pass
    except (ValueError, OSError):
        # 文件坏了：不自动覆盖（可能有用户手工加的账号），按空名单处理并提示
        print("OWNER_FILE_CORRUPT", file=sys.stderr)
        return set()
    if client.ilink_user_id:
        _atomic_json(OWNER_PATH, {"owner_ids": [client.ilink_user_id],
                                  "source": "login", "at": int(time.time())})
        return {str(client.ilink_user_id)}
    return set()


def note_unknown_sender(from_id: str) -> None:
    """记一个被白名单挡下的发信人：ID、次数、首次/最近时间。不记消息内容。"""
    try:
        with open(UNKNOWN_SENDERS_PATH, encoding="utf-8") as f:
            book = json.load(f)
        if not isinstance(book, dict):
            book = {}
    except (OSError, ValueError):
        book = {}
    now = int(time.time())
    e = book.get(from_id) or {"count": 0, "first_seen": now}
    e["count"] = int(e.get("count", 0)) + 1
    e["last_seen"] = now
    book[from_id] = e
    try:
        _atomic_json(UNKNOWN_SENDERS_PATH, book)
    except OSError:
        pass


def load_seen() -> list:
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            ids = json.load(f)
        return [str(i) for i in ids] if isinstance(ids, list) else []
    except (OSError, ValueError):
        return []


def mark_seen(ids: list) -> None:
    """把这一批已入队的 message_id 记为已投递。保留量取 500 和本批大小的较大者，
    避免一大批消息把自己前面的 ID 挤掉。"""
    if not ids:
        return
    seen = load_seen()
    have = set(seen)
    merged = seen + [i for i in ids if i not in have]
    keep = max(SEEN_CAP, len(ids))
    _atomic_json(SEEN_PATH, merged[-keep:])


def _poll_metric(outcome: str, elapsed: float, count: int, error: str = "") -> None:
    """记一行轮询指标（制表符分隔：时间、结果、耗时秒、条数、错误摘要）。
    写失败不影响收消息。"""
    try:
        line = "\t".join([time.strftime("%Y-%m-%dT%H:%M:%S%z"), outcome,
                          f"{elapsed:.1f}", str(count), error[:120]]) + "\n"
        with open(POLL_METRICS_PATH, "a", encoding="utf-8") as f:
            f.write(line)
        if os.path.getsize(POLL_METRICS_PATH) > POLL_METRICS_MAX_BYTES:
            with open(POLL_METRICS_PATH, "rb") as f:
                f.seek(-POLL_METRICS_MAX_BYTES // 2, os.SEEK_END)
                tail = f.read().split(b"\n", 1)[-1]
            with open(POLL_METRICS_PATH + ".tmp", "wb") as f:
                f.write(tail)
            os.replace(POLL_METRICS_PATH + ".tmp", POLL_METRICS_PATH)
    except OSError:
        pass


def _log_send_error(key, to_user_id, kind, file_bytes, e, elapsed) -> str:
    """把一次发送失败完整记进 send-errors.log（一行一个 JSON），返回卡住的阶段。"""
    stage = getattr(e, "stage", "sendmessage" if not kind else "unknown")
    rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "key": key, "kind": kind or "text",
           "file_bytes": file_bytes, "stage": stage, "elapsed_s": round(elapsed, 1),
           "error_type": type(e).__name__, "error": str(e)[:500]}
    for attr in ("uploaded_bytes", "http_status", "attempts"):
        if getattr(e, attr, None) is not None:
            rec[attr] = getattr(e, attr)
    try:
        with open(SEND_ERRORS_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return stage


def do_upload_probe(client: ILinkClient, args: list) -> int:
    """upload-probe <KB 或 文件路径> [...] [--kind file|video|image]：
    参数是数字时按该大小生成随机数据，是已存在的文件路径时上传该文件的真实内容；
    只上传到 CDN、不发消息（对方微信里什么都看不到）。
    注意：随机数据只适合 --kind file。服务端拿得到 aeskey 和明文 MD5，视频/图片类型
    可能会校验内容，随机数据当视频传会被拒，测不出大小或网络问题。
    每档打印一行 JSON：成功给出耗时与速度；失败给出阶段、状态码和每次尝试的诊断。"""
    kind = "file"
    if "--kind" in args:
        i = args.index("--kind")
        kind = args[i + 1] if i + 1 < len(args) else "file"
        args = args[:i] + args[i + 2:]
    owners = sorted(load_owner_ids(client))
    if not owners:
        print("没有主人账号（owner.json），无法申请上传参数")
        return 2
    usage = "用法：python3 cli.py upload-probe <KB 或 文件路径> [...] [--kind file|video|image]"
    items = []
    for a in args:
        if os.path.isfile(a):
            items.append(("file", a))
        else:
            try:
                items.append(("random", float(a)))
            except ValueError:
                print(f"既不是数字也不是存在的文件：{a}\n{usage}")
                return 2
    if not items:
        print(usage)
        return 2
    worst = 0
    for src, val in items:
        if src == "file":
            with open(val, "rb") as f:
                data = f.read()
            rec = {"source": os.path.basename(val), "plain_bytes": len(data), "kind": kind}
        else:
            data = os.urandom(int(val * 1024))
            rec = {"source": f"random {val} KB", "plain_bytes": len(data), "kind": kind}
        try:
            rec.update(client.probe_upload(owners[0], data, kind))
            rec["result"] = "UPLOAD_OK"
        except ILinkError as e:
            worst = 1
            rec.update({"result": "UPLOAD_FAILED", "stage": getattr(e, "stage", "unknown"),
                        "http_status": getattr(e, "http_status", None),
                        "error": str(e)[:300], "attempts": getattr(e, "attempts", None)})
        print(json.dumps(rec, ensure_ascii=False))
        sys.stdout.flush()
    return worst


def do_poll(client: ILinkClient) -> int:
    """一次性拉取（旧流水线同款）：调一次 getupdates，有新消息就按旧队列
    格式合并写进 ilink-pending.json，写成功后才落盘游标（client.commit），
    然后退出。顺序与旧桥一致：先落盘、后提交——崩溃只会重拉，不丢消息。
    -14 的两种结局分开报：窗口内是 stale——打印 TOKEN_STALE、退出码 4，
    不动凭据，hook 只安静继续轮询；持续超过 1 小时才判失效——打印
    TOKEN_EXPIRED、退出码 3，hook 走告警流程请用户重新扫码。"""
    start = time.time()
    msgs = None
    for attempt in range(1, POLL_MAX_ATTEMPTS + 1):
        t0 = time.time()
        try:
            msgs = client.get_updates()
            _poll_metric("ok" if msgs else "empty", time.time() - t0, len(msgs))
            break
        except ILinkTransportError as e:
            # 断线：游标没前进，重拉不会丢消息。记下这次挂了多少秒再断的
            _poll_metric("disconnect", time.time() - t0, 0, str(e))
            if attempt >= POLL_MAX_ATTEMPTS or time.time() - start >= POLL_RETRY_BUDGET_S:
                raise ILinkTransportError(
                    f"{e}（本轮重拉 {attempt} 次仍断，最后一次挂了 {time.time() - t0:.1f} 秒）") from e
            time.sleep(POLL_RETRY_DELAY_S)
        except ILinkTokenStale:
            _poll_metric("token_stale", time.time() - t0, 0)
            print("TOKEN_STALE")
            return EXIT_TOKEN_STALE
        except ILinkSessionExpired:
            _poll_metric("token_expired", time.time() - t0, 0)
            client.mark_session_expired()
            print("TOKEN_EXPIRED")
            return EXIT_SESSION_EXPIRED
    owners = load_owner_ids(client)
    seen = set(load_seen())
    kept, new_ids, filtered, dups = [], [], 0, 0
    for m in msgs:
        mid = m.get("message_id")
        if mid is not None:
            mid = str(mid)
            if mid in seen:
                dups += 1
                continue
            seen.add(mid)
            new_ids.append(mid)
        sender = m.get("from_user_id")
        if not sender or str(sender) not in owners:
            # 名单外：不入队、不唤醒；ID 已进 new_ids，提交后游标越过它，不会卡队列
            filtered += 1
            if sender:
                note_unknown_sender(str(sender))
            continue
        kept.append(m)
    msgs = kept
    if msgs:
        entries = []
        for m in msgs:
            e = {"message_id": m.get("message_id"),
                 "from_user_id": m["from_user_id"],
                 "context_token": m["context_token"],
                 "kind": _entry_kind(m),
                 "item_types": m["item_types"]}
            if m["text"]:
                e["text"] = m["text"]
            if m.get("media_items"):
                # 与旧桥队列同一契约：worker 按 media_path 读媒体内容；
                # 下载失败时不给 media_path、改给 media_error 如实说明。
                paths, media_error = _download_message_media(client, m)
                if paths:
                    e["media_path"] = paths[0]
                    if len(paths) > 1:
                        e["media_paths"] = paths
                if media_error:
                    e["media_error"] = media_error
                for mi in m["media_items"]:
                    if mi["kind"] == "file":
                        fname = (mi["item"].get("file_item") or {}).get("file_name")
                        if fname:
                            e["file_name"] = fname
                        break
            entries.append(e)
        existing = []
        if os.path.exists(PENDING_PATH):
            try:
                with open(PENDING_PATH, encoding="utf-8") as f:
                    existing = json.load(f).get("msgs", [])
            except ValueError:
                existing = []
        tmp = PENDING_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"msgs": existing + entries}, f, ensure_ascii=False)
        os.replace(tmp, PENDING_PATH)
    # 顺序：队列落盘 → 记已投递 ID → 提交游标。任何一步之前崩溃，
    # 消息都会被重新拉到（至少一次），不会丢。
    mark_seen(new_ids)
    client.commit()
    # 入队即点亮"正在输入"（每个发信人一次；失败忽略）
    for sender in dict.fromkeys(m["from_user_id"] for m in msgs):
        client.set_typing(sender, start=True)
    print(json.dumps({"count": len(msgs), "filtered": filtered,
                      "duplicates": dups}, ensure_ascii=False))
    return 0


def do_owner(client: ILinkClient, args: list) -> int:
    """owner：查看白名单与自检信息；owner add <id>：加一个账号进白名单。"""
    if args[:1] == ["add"]:
        if len(args) < 2 or not args[1]:
            print("用法：python3 cli.py owner add <user_id>")
            return 2
        owners = load_owner_ids(client)
        owners.add(args[1])
        _atomic_json(OWNER_PATH, {"owner_ids": sorted(owners), "source": "manual",
                                  "at": int(time.time())})
        print(f"OWNER_ADDED:{args[1]}")
        return 0
    owners = sorted(load_owner_ids(client))
    try:
        with open(UNKNOWN_SENDERS_PATH, encoding="utf-8") as f:
            unknown = json.load(f)
    except (OSError, ValueError):
        unknown = {}
    known_senders = sorted(client._last_context.keys())
    print(json.dumps({
        "owner_ids": owners,
        "login_user_id": client.ilink_user_id,
        "senders_seen": known_senders,
        "owner_matches_a_seen_sender": bool(set(owners) & set(known_senders)),
        "unknown_senders": unknown,
    }, ensure_ascii=False, indent=2))
    return 0


def _load_send_ledger() -> dict:
    """读发送账本。文件不存在读作空账本；存在但解析不了直接抛错——
    带 key 的发送宁可中止，也不能把坏账本当空账本继续：那会忘掉已经
    发过的记录、换一个新 client_id 重发，服务端去重就兜不住了。"""
    if not os.path.exists(SENT_KEYS_PATH):
        return {}
    with open(SENT_KEYS_PATH, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("发送账本不是 JSON 对象")
    return data


def _save_send_ledger(book: dict) -> None:
    """原子写发送账本（临时文件 + 改名）；超过 500 条时按时间丢最旧的。"""
    if len(book) > 500:
        def _at(entry):
            return entry.get("at", 0) if isinstance(entry, dict) else entry
        book = dict(sorted(book.items(), key=lambda kv: _at(kv[1]))[-500:])
    tmp = SENT_KEYS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(book, f, ensure_ascii=False)
    os.replace(tmp, SENT_KEYS_PATH)


def do_send(client: ILinkClient, to_user_id: str, context_token: str,
            text: str, key: str | None, file_path: str | None = None,
            kind: str | None = None) -> int:
    """按旧 worker 的调用方式发送：收件人 + 该消息的 context_token。
    纯文本就发文本；带 file_path 时发媒体文件（kind 为 image / file / video），
    同时给了文本就先单独发文本、再发媒体（协议不许文本与媒体同发一条）。

    带 --key 时是旧桥验证过的意图账本流程：
    - 同 key 已标 sent（或旧格式的时间戳记录）→ 打印 SEND_ALREADY_SENT，不再发；
    - 否则先把意图 {client_id, status: intent} 落盘，再开始发送——意图
      落不了盘就中止，绝不用一个没记录的 client_id 去发；
    - 整组发送全部确认成功后才把账本标 sent；中途失败账本停在 intent，
      同 key 重入时复用同一个 client_id 继续发，服务端按 client_id 去重，
      已送达的那部分不会重复投递。
    一次调用发多条（文本 + 媒体）时，每条的 client_id 由账本 client_id
    按顺序派生（-1、-2…），保证重入时每条都对回原来那个 id。"""
    client_id = None
    book = {}
    if key:
        try:
            book = _load_send_ledger()
        except (ValueError, OSError) as e:
            print(f"LEDGER_CORRUPT: 发送账本读不了（{e}），已中止发送")
            return 1
        entry = book.get(key)
        if isinstance(entry, int) or (isinstance(entry, dict)
                                      and entry.get("status") == "sent"):
            print("SEND_ALREADY_SENT")
            return 0
        if isinstance(entry, dict) and entry.get("client_id"):
            client_id = entry["client_id"]
        else:
            client_id = uuid.uuid4().hex
            book[key] = {"client_id": client_id, "status": "intent",
                         "at": int(time.time())}
            try:
                _save_send_ledger(book)
            except OSError as e:
                print(f"LEDGER_ERROR: 发送意图落盘失败（{e}），已中止发送")
                return 1

    def part_id(n: int) -> str | None:
        # 无 key 时返回 None，客户端为每条现生成 client_id（其内部的
        # 传输重试仍复用同一个）；有 key 时按条号派生，重入可复现。
        return f"{client_id}-{n}" if client_id else None

    t_start = time.time()
    data = b""
    try:
        if file_path:
            try:
                with open(file_path, "rb") as f:
                    data = f.read()
            except OSError as e:
                print(f"SEND_FAILED: 读不到文件 {file_path}：{e}")
                return 1
            part = 0
            if text:
                part += 1
                client.send_text(to_user_id, text, context_token=context_token,
                                 client_id=part_id(part))
            part += 1
            client.send_media(to_user_id, data, kind,
                              file_name=os.path.basename(file_path),
                              context_token=context_token,
                              client_id=part_id(part))
        else:
            client.send_text(to_user_id, text, context_token=context_token,
                             client_id=part_id(1))
    except ILinkTokenStale:
        print("TOKEN_STALE")
        return EXIT_TOKEN_STALE
    except ILinkSessionExpired:
        print("TOKEN_EXPIRED")
        return EXIT_SESSION_EXPIRED
    except ILinkError as e:
        stage = _log_send_error(key, to_user_id, kind if file_path else None,
                                len(data) if file_path else None, e, time.time() - t_start)
        print(f"SEND_FAILED[{stage}]: {e}")
        return 1
    if key:
        book[key] = {"client_id": client_id, "status": "sent",
                     "at": int(time.time())}
        try:
            _save_send_ledger(book)
        except OSError as e:
            # 消息已送达但账本没标上：报未确认而不是成功。之后同 key
            # 重入会复用同一 client_id，服务端去重兜底，不会发重。
            print(f"LEDGER_WRITE_FAILED: {e}")
            return 1
    print("SEND_OK")
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd not in ("all", "login", "serve", "qr", "poll", "send", "typing", "owner",
                   "upload-probe"):
        print(__doc__)
        return 2
    client = ILinkClient()
    try:
        if cmd == "qr":
            do_qr(client)
            return 0
        if cmd == "typing":
            if len(sys.argv) < 4 or sys.argv[3] not in ("start", "stop"):
                print("用法：python3 cli.py typing <user_id> start|stop")
                return 2
            ok = client.logged_in and client.set_typing(sys.argv[2], start=(sys.argv[3] == "start"))
            print("TYPING_OK" if ok else "TYPING_FAILED")
            return 0 if ok else 1
        if cmd == "owner":
            return do_owner(client, sys.argv[2:])
        if cmd == "upload-probe":
            if not client.logged_in:
                print("还没有有效登录")
                return 1
            return do_upload_probe(client, sys.argv[2:])
        if cmd == "poll":
            if not client.logged_in:
                print("NO_TOKEN")
                return EXIT_SESSION_EXPIRED
            return do_poll(client)
        if cmd == "send":
            args = sys.argv[2:]
            key = None
            file_path = None
            kind = None
            pos = []
            i = 0
            while i < len(args):
                if args[i] == "--key" and i + 1 < len(args):
                    key = args[i + 1]
                    i += 2
                elif args[i] == "--file" and i + 1 < len(args):
                    file_path = args[i + 1]
                    i += 2
                elif args[i] == "--kind" and i + 1 < len(args):
                    kind = args[i + 1]
                    i += 2
                else:
                    pos.append(args[i])
                    i += 1
            if len(pos) < 2:
                print("用法：python3 cli.py send <to> <context_token> [文本 | -] [--key <幂等键>]")
                print("  或：python3 cli.py send <to> <context_token> --file <路径> "
                      "--kind image|file|video [--key <幂等键>] [文本]")
                return 2
            if file_path and kind not in ("image", "file", "video"):
                print("发送失败：--file 必须配 --kind image|file|video。")
                return 2
            if len(pos) > 2:
                text = pos[2]
            elif file_path:
                text = ""  # 只发媒体时文本可省略
            else:
                text = "-"
            if text == "-":
                text = sys.stdin.read().strip()
            if not text and not file_path:
                print("发送失败：文本为空。")
                return 2
            if not client.logged_in:
                print("还没有有效登录，先运行：python3 cli.py login")
                return 1
            # context_token 写 auto 时用缓存里该用户最近一次消息留下的 token
            ctx_arg = None if pos[1] == "auto" else pos[1]
            return do_send(client, pos[0], ctx_arg, text, key,
                           file_path=file_path, kind=kind)
        if cmd in ("all", "login") and not client.logged_in:
            if not do_login(client):
                return 1
            if cmd == "login":
                return 0
        elif cmd == "login":
            print("已有有效登录，无需重复扫码。")
            return 0
        if not client.logged_in:
            if client.session_expired:
                print("登录态已失效，先运行：python3 cli.py login")
            else:
                print("还没有 token，先运行：python3 cli.py login")
            return 1
        return do_serve(client)
    except ILinkError as e:
        print(f"出错：{e}")
        return 1
    except KeyboardInterrupt:
        print("\n已退出。")
        return 0


if __name__ == "__main__":
    sys.exit(main())
