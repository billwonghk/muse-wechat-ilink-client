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
                          --key 与旧桥同义：同 key 已发过则打印 SEND_ALREADY_SENT
  python3 cli.py send <to> <context_token> --file <路径> --kind image|file|video
                          [--key <幂等键>] [文本]
                          发一个媒体文件（走 CDN 上传）；给了文本时先单独
                          发文本、再发媒体（协议不许文本与媒体同发一条）
  python3 cli.py qr       只取一次二维码并保存图片（连通性自检用，不等扫码）

收消息循环里，收到文本消息（语音消息用腾讯转写文本）就回一句固定测试回复；
媒体消息会下载解密落盘并打印路径。Ctrl+C 退出。
收消息循环是纯 HTTP 长轮询，不消耗任何 token。

退出码：0 正常；1 登录失败或出错；2 用法错误；3 登录态失效（-14），需要重新扫码。
"""

import json
import os
import sys
import time

from ilink_client import (ILinkClient, ILinkError, ILinkSessionExpired, HERE,
                          MEDIA_DIR, ITEM_TEXT, ITEM_VOICE)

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

# poll 写出的待处理队列，与旧桥流水线同一个文件、同一格式（{"msgs": [...]}）。
PENDING_PATH = os.path.join(os.path.expanduser("~"), "hooks", "state", "ilink-pending.json")
# send 的幂等键账本（旧桥 --key 语义的最小复刻）：key -> 发送时间戳。
SENT_KEYS_PATH = os.path.join(HERE, "sent-keys.json")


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


def do_poll(client: ILinkClient) -> int:
    """一次性拉取（旧流水线同款）：调一次 getupdates，有新消息就按旧队列
    格式合并写进 ilink-pending.json，写成功后才落盘游标（client.commit），
    然后退出。顺序与旧桥一致：先落盘、后提交——崩溃只会重拉，不丢消息。
    登录态失效打印 TOKEN_EXPIRED 并以退出码 3 退出，供 hook 脚本走告警流程。"""
    try:
        msgs = client.get_updates()
    except ILinkSessionExpired:
        client.mark_session_expired()
        print("TOKEN_EXPIRED")
        return EXIT_SESSION_EXPIRED
    if msgs:
        entries = []
        for m in msgs:
            e = {"from_user_id": m["from_user_id"],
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
    client.commit()
    print(json.dumps({"count": len(msgs)}, ensure_ascii=False))
    return 0


def _load_sent_keys() -> dict:
    if not os.path.exists(SENT_KEYS_PATH):
        return {}
    try:
        with open(SENT_KEYS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def do_send(client: ILinkClient, to_user_id: str, context_token: str,
            text: str, key: str | None, file_path: str | None = None,
            kind: str | None = None) -> int:
    """按旧 worker 的调用方式发送：收件人 + 该消息的 context_token。
    纯文本就发文本；带 file_path 时发媒体文件（kind 为 image / file / video），
    同时给了文本就先单独发文本、再发媒体（协议不许文本与媒体同发一条）。
    带 --key 时与旧桥同义：同 key 已成功发过，打印 SEND_ALREADY_SENT 不再发；
    key 在整组发送全部成功后才记账。"""
    keys = _load_sent_keys() if key else {}
    if key and key in keys:
        print("SEND_ALREADY_SENT")
        return 0
    try:
        if file_path:
            try:
                with open(file_path, "rb") as f:
                    data = f.read()
            except OSError as e:
                print(f"SEND_FAILED: 读不到文件 {file_path}：{e}")
                return 1
            if text:
                client.send_text(to_user_id, text, context_token=context_token)
            client.send_media(to_user_id, data, kind,
                              file_name=os.path.basename(file_path),
                              context_token=context_token)
        else:
            client.send_text(to_user_id, text, context_token=context_token)
    except ILinkSessionExpired:
        print("TOKEN_EXPIRED")
        return EXIT_SESSION_EXPIRED
    except ILinkError as e:
        print(f"SEND_FAILED: {e}")
        return 1
    if key:
        keys[key] = int(time.time())
        if len(keys) > 500:
            keys = dict(list(keys.items())[-500:])
        tmp = SENT_KEYS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(keys, f, ensure_ascii=False)
        os.replace(tmp, SENT_KEYS_PATH)
    print("SEND_OK")
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd not in ("all", "login", "serve", "qr", "poll", "send"):
        print(__doc__)
        return 2
    client = ILinkClient()
    try:
        if cmd == "qr":
            do_qr(client)
            return 0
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
            return do_send(client, pos[0], pos[1], text, key,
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
