#!/usr/bin/env python3
"""最薄微信 iLink 客户端：只调腾讯官方 iLink Bot API，自己实现，不依赖任何第三方桥。

协议要点（腾讯官方 iLink Bot API，网关 https://ilinkai.weixin.qq.com）：
  - GET  /ilink/bot/get_bot_qrcode?bot_type=3   取登录二维码
  - GET  /ilink/bot/get_qrcode_status?qrcode=.. 查扫码状态（长轮询），confirmed 后拿到 bot_token
  - POST /ilink/bot/getupdates                  长轮询收消息（get_updates_buf 游标防丢防重）
  - POST /ilink/bot/sendmessage                 发消息（必须带会话的 context_token）

设计边界（第一版）：
  - 协议部分只用 Python 标准库（urllib）。
  - bot_token 只存本地 credentials.json（0600 权限），任何地方都不打印 token 值。
  - 回复只支持文本；图片/文件等媒体消息只记录类型，不下载、不回复。
  - 收消息是纯 HTTP 长轮询，不经过 Muse、不消耗任何 token；只有真收到消息时才需要唤醒 Muse。
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE_URL = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "0.1.0"

HERE = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_PATH = os.path.join(HERE, "credentials.json")
STATE_PATH = os.path.join(HERE, "state.json")

# 超时参数。依据：官方插件 @tencent-weixin/openclaw-weixin 对 getupdates 和
# get_qrcode_status 两个长轮询接口，客户端都等 35 秒，超时按"没有新情况"处理。
# 这里在 35 秒上加 10 秒余量，避免服务端在 35 秒附近返回时被误判为超时。
LONG_POLL_TIMEOUT = 45   # getupdates
QR_STATUS_TIMEOUT = 45   # get_qrcode_status
REQUEST_TIMEOUT = 20     # 其他普通请求

# 服务端返回 ret 或 errcode 为 -14：登录态失效，只能重新扫码。
SESSION_EXPIRED_ERRCODE = -14

# 消息与条目类型（协议常量）
MSG_TYPE_USER = 1
MSG_TYPE_BOT = 2
MSG_STATE_COMPLETE = 2
ITEM_TEXT = 1
ITEM_VOICE = 3


def _random_uin_header() -> str:
    """X-WECHAT-UIN：随机 uint32 的十进制字符串再做 base64，官方协议要求每个请求都带。"""
    return base64.b64encode(str(random.randint(0, 2**32 - 1)).encode()).decode()


def _write_private_json(path: str, data: dict) -> None:
    """以 0600 权限写 JSON 文件（先写临时文件再改名，避免写一半损坏）。"""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


class ILinkError(Exception):
    pass


class ILinkTimeout(ILinkError):
    """客户端等待超时。对长轮询接口来说这是正常情况，不算错误。"""


class ILinkSessionExpired(ILinkError):
    """服务端返回 -14：bot_token 已失效，必须重新扫码登录。"""


class ILinkClient:
    def __init__(self, base_url: str = BASE_URL):
        # 登录接口固定走默认网关；收发消息走登录成功时服务端给的 baseurl。
        self.login_base_url = base_url.rstrip("/")
        self.base_url = self.login_base_url
        self.bot_token = None
        self.ilink_bot_id = None
        self.ilink_user_id = None
        self.session_expired = False
        self._load_credentials()
        state = _read_json(STATE_PATH)
        # get_updates_buf：内存里随每次响应前进，落盘只在 commit() 时做（见 get_updates 注释）。
        self.get_updates_buf = state.get("get_updates_buf", "")
        # 每个会话最近一次的 context_token，见 send_text 的注释。
        self._last_context = state.get("last_context", {})

    # ---------- 底层请求 ----------

    def _request(self, method: str, path: str, body: dict | None = None,
                 auth: bool = False, timeout: float = REQUEST_TIMEOUT,
                 base: str | None = None, extra_headers: dict | None = None) -> dict:
        url = (base or self.base_url) + path
        data = None
        headers = {"Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        if auth:
            if not self.bot_token:
                raise ILinkError("还没有 bot_token，先走扫码登录")
            headers["Authorization"] = f"Bearer {self.bot_token}"
            headers["AuthorizationType"] = "ilink_bot_token"
            headers["X-WECHAT-UIN"] = _random_uin_header()
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        # urllib 的异常不统一：连接阶段超时包成 URLError，读响应阶段超时是原始 TimeoutError，
        # 连接被重置是 ConnectionResetError / RemoteDisconnected，断流是 IncompleteRead。
        # 这里全部收口成 ILinkError / ILinkTimeout，调用方只需要处理这两种。
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise ILinkError(f"HTTP {e.code} on {path}") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise ILinkTimeout(f"等待超时 on {path}") from e
            raise ILinkError(f"网络错误 on {path}: {e.reason}") from e
        except (TimeoutError, socket.timeout) as e:
            raise ILinkTimeout(f"等待超时 on {path}") from e
        except (OSError, http.client.HTTPException) as e:
            raise ILinkError(f"连接异常 on {path}: {type(e).__name__}") from e
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError as e:
            raise ILinkError(f"响应不是 JSON on {path}") from e

    @staticmethod
    def _check(resp: dict, path: str) -> None:
        """官方插件同时检查 ret 和 errcode 两个字段，任一非 0 即为出错；-14 为登录态失效。"""
        ret, errcode = resp.get("ret"), resp.get("errcode")
        if SESSION_EXPIRED_ERRCODE in (ret, errcode):
            raise ILinkSessionExpired(f"{path} 返回 -14，登录态已失效，需要重新扫码")
        if ret not in (0, None) or errcode not in (0, None):
            raise ILinkError(f"{path} 返回 ret={ret} errcode={errcode} errmsg={resp.get('errmsg')}")

    # ---------- 登录：取码 + 查状态 ----------

    def get_qrcode(self) -> dict:
        """取登录二维码。返回 {qrcode, qrcode_img_content}；接口本身不返回有效期字段，
        二维码过期以查状态接口返回 expired 为准。"""
        resp = self._request("GET", "/ilink/bot/get_bot_qrcode?bot_type=3",
                             base=self.login_base_url)
        if not resp.get("qrcode"):
            raise ILinkError(f"取码失败，响应无 qrcode 字段：{list(resp.keys())}")
        return resp

    def get_qrcode_status(self, qrcode: str) -> dict:
        """查扫码状态：wait（未扫）→ scaned（已扫未确认）→ confirmed（已确认）/ expired。
        这是长轮询接口：服务端会挂住连接等状态变化。客户端等待超时按 wait 处理，
        和官方插件一致。confirmed 的响应里带 bot_token，存凭据由 wait_for_login() 做。"""
        path = "/ilink/bot/get_qrcode_status?qrcode=" + urllib.parse.quote(qrcode, safe="")
        try:
            return self._request("GET", path, timeout=QR_STATUS_TIMEOUT,
                                 base=self.login_base_url,
                                 extra_headers={"iLink-App-ClientVersion": "1"})
        except ILinkTimeout:
            return {"status": "wait"}

    def wait_for_login(self, qrcode: str, timeout_s: int = 480, poll_s: float = 1.0,
                       on_status=None) -> dict:
        """轮询扫码状态直到 confirmed / expired / 超时。
        二维码何时过期以服务端返回 expired 为准；timeout_s 只是本地兜底上限
        （公开接口文档写二维码有效期 8 分钟，即 480 秒）。
        on_status(status)：状态变化时回调，用来提示"已扫码，请在手机上确认"。
        成功后把凭据存本地并返回状态字典（返回值里不含 token 本身）。"""
        deadline = time.time() + timeout_s
        last_status = None
        last_error = None
        while time.time() < deadline:
            try:
                resp = self.get_qrcode_status(qrcode)
            except ILinkError as e:
                # 网络抖动不中断登录，继续查，直到本地兜底上限
                last_error = str(e)
                time.sleep(poll_s)
                continue
            status = resp.get("status")
            if status is not None and status != last_status:
                last_status = status
                if on_status:
                    on_status(status)
            if status == "confirmed":
                self.bot_token = resp.get("bot_token")
                self.ilink_bot_id = resp.get("ilink_bot_id")
                self.ilink_user_id = resp.get("ilink_user_id")
                if resp.get("baseurl"):
                    self.base_url = resp["baseurl"].rstrip("/")
                if not self.bot_token:
                    raise ILinkError("confirmed 响应里没有 bot_token")
                self.session_expired = False
                self._save_credentials()
                return {"status": "confirmed",
                        "ilink_bot_id": self.ilink_bot_id,
                        "ilink_user_id": self.ilink_user_id,
                        "baseurl": self.base_url}
            if status == "expired":
                return {"status": "expired"}
            time.sleep(poll_s)
        return {"status": "timeout", "last_status": last_status, "last_error": last_error}

    # ---------- 凭据与状态存取 ----------

    def _save_credentials(self) -> None:
        _write_private_json(CREDENTIALS_PATH, {
            "bot_token": self.bot_token,
            "ilink_bot_id": self.ilink_bot_id,
            "ilink_user_id": self.ilink_user_id,
            "baseurl": self.base_url,
            "session_expired": self.session_expired,
        })

    def _load_credentials(self) -> None:
        cred = _read_json(CREDENTIALS_PATH)
        if cred.get("bot_token"):
            self.bot_token = cred["bot_token"]
            self.ilink_bot_id = cred.get("ilink_bot_id")
            self.ilink_user_id = cred.get("ilink_user_id")
            self.session_expired = bool(cred.get("session_expired", False))
            if cred.get("baseurl"):
                self.base_url = cred["baseurl"].rstrip("/")

    def mark_session_expired(self) -> None:
        """服务端返回 -14 后调用：在凭据里记下失效，logged_in 随之变 False，
        这样再跑 `cli.py login` 会重新扫码，而不是提示"已有 token"。"""
        self.session_expired = True
        if self.bot_token:
            self._save_credentials()

    @property
    def logged_in(self) -> bool:
        return bool(self.bot_token) and not self.session_expired

    def _save_state(self) -> None:
        _write_private_json(STATE_PATH, {
            "get_updates_buf": self.get_updates_buf,
            "last_context": self._last_context,
        })

    def commit(self) -> None:
        """一批消息处理完之后调用，把游标和 context_token 落盘。
        游标落盘晚于处理：处理途中进程崩了，重启后服务端会把这批消息再发一次，
        不会丢；代价是极端情况下同一条消息可能被处理两次。"""
        self._save_state()

    # ---------- 收消息 ----------

    def get_updates(self) -> list:
        """长轮询收一批消息，返回解析后的消息列表（见 parse_message）。
        - 客户端等待超时视为"这一轮没有消息"，返回空列表，游标不变（与官方插件一致）。
        - 游标 get_updates_buf 在内存里前进，下一轮请求带新游标；
          落盘交给调用方处理完消息后调 commit()。
        - 网络错误抛 ILinkError，登录态失效抛 ILinkSessionExpired。"""
        path = "/ilink/bot/getupdates"
        try:
            resp = self._request(
                "POST", path,
                body={"get_updates_buf": self.get_updates_buf,
                      "base_info": {"channel_version": CHANNEL_VERSION}},
                auth=True, timeout=LONG_POLL_TIMEOUT)
        except ILinkTimeout:
            return []
        self._check(resp, path)
        if resp.get("get_updates_buf"):
            self.get_updates_buf = resp["get_updates_buf"]
        msgs = [self.parse_message(m) for m in resp.get("msgs") or []]
        for m in msgs:
            if m["context_token"]:
                self._last_context[m["from_user_id"]] = m["context_token"]
        return msgs

    @staticmethod
    def parse_message(raw: dict) -> dict:
        """把一条原始消息解析成统一结构。
        第一条文本条目取 text；语音条目（type=3）的 text 是腾讯给的转写文本，
        按文本同样处理；图片/文件等其他条目第一版只记类型，不下载。"""
        text = None
        item_types = []
        for item in raw.get("item_list") or []:
            t = item.get("type")
            item_types.append(t)
            if t == ITEM_TEXT and text is None:
                text = (item.get("text_item") or {}).get("text")
            elif t == ITEM_VOICE and text is None:
                text = (item.get("voice_item") or {}).get("text")
        return {
            "from_user_id": raw.get("from_user_id"),
            "message_type": raw.get("message_type"),
            "item_types": item_types,
            "text": text,
            "context_token": raw.get("context_token"),
        }

    # ---------- 发消息 ----------

    def send_text(self, to_user_id: str, text: str, context_token: str | None = None) -> dict:
        """发一条文本。context_token 是硬性要求：协议规定 sendmessage 必须带会话的
        context_token，这个 token 只随用户发来的消息到达，所以本质上只能「回复」，
        不能凭空对一个从没说过话的用户发起会话。
        主动推送（如定时提醒）靠的是该用户最近一次消息留下的 context_token——
        本客户端把每个用户最近的 context_token 缓存在 state.json 里，调用方不传时用它；
        但它会随时间失效，失效时发送会失败，只能等用户再发一条消息刷新。
        请求体字段按官方插件补齐：msg.from_user_id 传空串、外层带 base_info，
        缺字段时接口可能返回成功但消息不投递。"""
        ctx = context_token or self._last_context.get(to_user_id)
        if not ctx:
            raise ILinkError("没有可用的 context_token：对方还没发过消息，无法发送")
        body = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": uuid.uuid4().hex,
                "message_type": MSG_TYPE_BOT,
                "message_state": MSG_STATE_COMPLETE,
                "item_list": [{"type": ITEM_TEXT, "text_item": {"text": text}}],
                "context_token": ctx,
            },
            "base_info": {"channel_version": CHANNEL_VERSION},
        }
        path = "/ilink/bot/sendmessage"
        resp = self._request("POST", path, body=body, auth=True)
        self._check(resp, path)
        return resp

    def reply(self, msg: dict, text: str) -> dict:
        """回复一条收到的消息：收件人和 context_token 都取自该消息本身。"""
        return self.send_text(msg["from_user_id"], text, context_token=msg["context_token"])
