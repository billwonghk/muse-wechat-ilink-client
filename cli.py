#!/usr/bin/env python3
"""自研 iLink 客户端的最小 CLI 入口。

用法：
  python3 cli.py          完整流程：没登录先扫码登录，然后进入收消息循环
  python3 cli.py login    只做扫码登录（生成二维码 → 等确认 → 存 token）
  python3 cli.py serve    只进收消息循环（需要已有 token）
  python3 cli.py qr       只取一次二维码并保存图片（连通性自检用，不等扫码）

收消息循环里，收到文本消息（语音消息用腾讯转写文本）就回一句固定测试回复；
图片/文件等媒体消息只打印类型，不回复。Ctrl+C 退出。
收消息循环是纯 HTTP 长轮询，不消耗任何 token。

退出码：0 正常；1 登录失败或出错；2 用法错误；3 登录态失效（-14），需要重新扫码。
"""

import os
import sys
import time

from ilink_client import ILinkClient, ILinkError, ILinkSessionExpired, HERE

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
                print(f"收到非文本消息 from={m['from_user_id']}，条目类型={m['item_types']}，第一版只记录不回复。")
        # 这一批处理完才落盘游标；中途崩溃，重启后服务端会重发这一批
        client.commit()


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd not in ("all", "login", "serve", "qr"):
        print(__doc__)
        return 2
    client = ILinkClient()
    try:
        if cmd == "qr":
            do_qr(client)
            return 0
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
