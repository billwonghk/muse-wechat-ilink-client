#!/usr/bin/env python3
"""最薄微信 iLink 客户端：只调腾讯官方 iLink Bot API，自己实现，不依赖任何第三方桥。

协议要点（腾讯官方 iLink Bot API，网关 https://ilinkai.weixin.qq.com）：
  - GET  /ilink/bot/get_bot_qrcode?bot_type=3   取登录二维码
  - GET  /ilink/bot/get_qrcode_status?qrcode=.. 查扫码状态（长轮询），confirmed 后拿到 bot_token
  - POST /ilink/bot/getupdates                  长轮询收消息（get_updates_buf 游标防丢防重）
  - POST /ilink/bot/sendmessage                 发消息（必须带会话的 context_token）
  - POST /ilink/bot/getuploadurl                发媒体前拿 CDN 上传参数

媒体（图片/文件/视频）走腾讯 CDN（https://novac2c.cdn.weixin.qq.com/c2c）：
  内容一律 AES-128-ECB + PKCS7 加密存放。收：按条目里的 media 引用下载密文、本地解密；
  发：本地加密 → getuploadurl 拿上传参数 → POST 密文到 CDN（响应头 x-encrypted-param
  即下载参数）→ sendmessage 带媒体条目发出。字段与流程按腾讯官方插件
  @tencent-weixin/openclaw-weixin 的公开协议文档核实。

设计边界：
  - 协议部分只用 Python 标准库（urllib）；AES 运算借系统 openssl 命令行完成
    （Python 标准库没有 AES），填充与校验在本文件里自己做。
  - bot_token 只存本地 credentials.json（0600 权限），任何地方都不打印 token 值。
  - 收消息是纯 HTTP 长轮询，不经过 Muse、不消耗任何 token；只有真收到消息时才需要唤醒 Muse。
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import random
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
CHANNEL_VERSION = "0.1.0"

HERE = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_PATH = os.path.join(HERE, "credentials.json")
STATE_PATH = os.path.join(HERE, "state.json")
MEDIA_DIR = os.path.join(HERE, "media")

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
ITEM_IMAGE = 2
ITEM_VOICE = 3
ITEM_FILE = 4
ITEM_VIDEO = 5

# 条目类型 -> 媒体类别名；也是 payload 字段名前缀（image_item / file_item / video_item）
MEDIA_ITEM_KIND = {ITEM_IMAGE: "image", ITEM_FILE: "file", ITEM_VIDEO: "video"}

# getuploadurl 的 media_type 编号（与条目类型编号不同，勿混）：图 1、视频 2、文件 3、语音 4
UPLOAD_MEDIA_TYPE = {"image": 1, "video": 2, "file": 3}

# CDN 上传失败重试上限（官方插件策略：4xx 立即放弃，其他失败共试 3 次）
CDN_UPLOAD_ATTEMPTS = 3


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


# ---------- 媒体加解密（AES-128-ECB + PKCS7） ----------

def parse_aes_key(value) -> bytes | None:
    """把协议里各种形态的 AES 密钥字符串归一成 16 字节原始密钥；解析不了返回 None。
    公开协议文档确认的三种形态：
      - 32 位 hex 字符串（image_item.aeskey 就是这种，纯 hex）；
      - base64(16 字节原始密钥)（media.aes_key 常见形态之一）；
      - base64(32 位 hex 字符串的 ASCII 字节)（media.aes_key 的另一形态，
        也是发送方写入的形态）。"""
    if not value or not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) == 32:
        try:
            return bytes.fromhex(v)
        except ValueError:
            pass
    try:
        raw = base64.b64decode(v, validate=True)
    except Exception:
        return None
    if len(raw) == 16:
        return raw
    if len(raw) == 32:
        try:
            return bytes.fromhex(raw.decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            return None
    return None


def aes_ecb_padded_size(raw_size: int) -> int:
    """AES-128-ECB + PKCS7 填充后的密文字节数（getuploadurl 的 filesize 用）。"""
    return (raw_size // 16 + 1) * 16


def _pkcs7_pad(data: bytes) -> bytes:
    n = 16 - (len(data) % 16)
    return data + bytes([n]) * n


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % 16:
        raise ILinkError("密文长度不是 16 的倍数，无法解密")
    n = data[-1]
    if n < 1 or n > 16 or data[-n:] != bytes([n]) * n:
        raise ILinkError("PKCS7 填充校验失败，解密结果不可信")
    return data[:-n]


def _openssl_ecb(key: bytes, data: bytes, decrypt: bool) -> bytes:
    """借系统 openssl 做单次 AES-128-ECB 运算（-nopad，填充由本文件处理）。
    Python 标准库没有 AES，这是唯一借用的系统工具；openssl 不在时明确报错。"""
    args = ["openssl", "enc", "-aes-128-ecb", "-K", key.hex(), "-nopad"]
    if decrypt:
        args.append("-d")
    try:
        proc = subprocess.run(args, input=data, capture_output=True, timeout=300)
    except FileNotFoundError as e:
        raise ILinkError("找不到 openssl 命令，媒体加解密不可用") from e
    except subprocess.TimeoutExpired as e:
        raise ILinkError("openssl 加解密超时") from e
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()[:200]
        raise ILinkError(f"openssl AES 运算失败：{detail}")
    return proc.stdout


def aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    return _openssl_ecb(key, _pkcs7_pad(data), decrypt=False)


def aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    return _pkcs7_unpad(_openssl_ecb(key, data, decrypt=True))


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

    @staticmethod
    def _http_bytes(method: str, url: str, data: bytes | None = None,
                    headers: dict | None = None, timeout: float = 120) -> tuple:
        """CDN 二进制请求：不走 JSON、不带 bot 鉴权头。
        返回 (status, 小写响应头 dict, body bytes)。HTTP 错误状态不抛异常、
        原样返回状态码，交给调用方按 CDN 策略判断（上传要区分 4xx 与其他失败）；
        网络层错误统一抛 ILinkError。"""
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as e:
            hdrs = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
            try:
                body = e.read() if e.fp else b""
            except Exception:
                body = b""
            return e.code, hdrs, body
        except urllib.error.URLError as e:
            raise ILinkError(f"CDN 请求失败：{e.reason}") from e
        except (TimeoutError, socket.timeout, OSError, http.client.HTTPException) as e:
            raise ILinkError(f"CDN 请求失败：{type(e).__name__}") from e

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
        按文本同样处理；图片/文件/视频条目（type=2/4/5）把原始条目收进
        media_items（{"kind", "item"}），由下载层按其中的 media 引用取文件。"""
        text = None
        item_types = []
        media_items = []
        for item in raw.get("item_list") or []:
            t = item.get("type")
            item_types.append(t)
            if t == ITEM_TEXT and text is None:
                text = (item.get("text_item") or {}).get("text")
            elif t == ITEM_VOICE and text is None:
                text = (item.get("voice_item") or {}).get("text")
            elif t in MEDIA_ITEM_KIND:
                media_items.append({"kind": MEDIA_ITEM_KIND[t], "item": item})
        return {
            "from_user_id": raw.get("from_user_id"),
            "message_type": raw.get("message_type"),
            "item_types": item_types,
            "text": text,
            "context_token": raw.get("context_token"),
            "media_items": media_items,
        }

    # ---------- 发消息 ----------

    def _resolve_context(self, to_user_id: str, context_token: str | None) -> str:
        """定下这次发送用的 context_token：调用方传的优先，否则用缓存里该用户
        最近一次消息留下的。都没有就明确报错（见 send_text 的说明）。"""
        ctx = context_token or self._last_context.get(to_user_id)
        if not ctx:
            raise ILinkError("没有可用的 context_token：对方还没发过消息，无法发送")
        return ctx

    def _send_item(self, to_user_id: str, item: dict, context_token: str) -> dict:
        """发一条只含单个 item 的消息。协议规定一条消息只能放一个 item，
        文本和媒体混在一发会被服务端以 ret=-2 拒绝（官方插件同样逐个发）。"""
        body = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": uuid.uuid4().hex,
                "message_type": MSG_TYPE_BOT,
                "message_state": MSG_STATE_COMPLETE,
                "item_list": [item],
                "context_token": context_token,
            },
            "base_info": {"channel_version": CHANNEL_VERSION},
        }
        path = "/ilink/bot/sendmessage"
        resp = self._request("POST", path, body=body, auth=True)
        self._check(resp, path)
        return resp

    def send_text(self, to_user_id: str, text: str, context_token: str | None = None) -> dict:
        """发一条文本。context_token 是硬性要求：协议规定 sendmessage 必须带会话的
        context_token，这个 token 只随用户发来的消息到达，所以本质上只能「回复」，
        不能凭空对一个从没说过话的用户发起会话。
        主动推送（如定时提醒）靠的是该用户最近一次消息留下的 context_token——
        本客户端把每个用户最近的 context_token 缓存在 state.json 里，调用方不传时用它；
        但它会随时间失效，失效时发送会失败，只能等用户再发一条消息刷新。
        请求体字段按官方插件补齐：msg.from_user_id 传空串、外层带 base_info，
        缺字段时接口可能返回成功但消息不投递。"""
        ctx = self._resolve_context(to_user_id, context_token)
        return self._send_item(to_user_id,
                               {"type": ITEM_TEXT, "text_item": {"text": text}}, ctx)

    def reply(self, msg: dict, text: str) -> dict:
        """回复一条收到的消息：收件人和 context_token 都取自该消息本身。"""
        return self.send_text(msg["from_user_id"], text, context_token=msg["context_token"])

    # ---------- 媒体：下载 ----------

    def download_media(self, media: dict | None, aeskey: str | None = None,
                       require_key: bool = False) -> bytes:
        """按一个 CDNMedia 引用下载并解密媒体，返回明文字节。
        media：条目里的 media 对象 {encrypt_query_param, aes_key, encrypt_type, full_url}。
        下载地址优先 full_url，否则拼 CDN 的 /download?encrypted_query_param=…。
        aeskey：条目级密钥字符串（如 image_item.aeskey，纯 hex），优先于 media.aes_key。
        require_key=False 且两处都没有密钥时，按明文原样返回下载字节——图片在服务端
        可能未加密，官方插件就是这样兜底的；文件/视频调用方传 require_key=True，
        没密钥直接报错，不把密文当明文交出去。解密失败同样抛 ILinkError，不静默。"""
        if not media:
            raise ILinkError("媒体条目缺少 media 引用，无法下载")
        url = media.get("full_url")
        if not url:
            eqp = media.get("encrypt_query_param")
            if not eqp:
                raise ILinkError("媒体条目缺少 encrypt_query_param，无法下载")
            url = (CDN_BASE_URL + "/download?encrypted_query_param="
                   + urllib.parse.quote(eqp, safe=""))
        status, _headers, body = self._http_bytes("GET", url)
        if status != 200:
            raise ILinkError(f"CDN 下载失败：HTTP {status}")
        key = parse_aes_key(aeskey) or parse_aes_key(media.get("aes_key"))
        if key is None:
            if require_key:
                raise ILinkError("媒体条目没有 AES 密钥，无法解密")
            return body
        return aes_ecb_decrypt(key, body)

    # ---------- 媒体：上传 + 发送 ----------

    def get_upload_url(self, to_user_id: str, media_type: int, raw_size: int,
                       raw_md5: str, cipher_size: int, aeskey_hex: str,
                       filekey: str) -> dict:
        """向 iLink 拿 CDN 上传参数。请求字段按官方协议文档：
        filekey（客户端随机 hex）、media_type（图1/视频2/文件3）、rawsize 与
        rawfilemd5（明文的大小与 MD5）、filesize（填充后密文字节数）、
        no_need_thumb=true（官方插件只传原图、不传缩略图）、aeskey（密钥 hex）。
        响应含 upload_param 与可选的 upload_full_url、thumb_upload_param（不用）。"""
        body = {
            "filekey": filekey,
            "media_type": media_type,
            "to_user_id": to_user_id,
            "rawsize": raw_size,
            "rawfilemd5": raw_md5,
            "filesize": cipher_size,
            "no_need_thumb": True,
            "aeskey": aeskey_hex,
            "base_info": {"channel_version": CHANNEL_VERSION},
        }
        path = "/ilink/bot/getuploadurl"
        resp = self._request("POST", path, body=body, auth=True)
        if resp.get("upload_full_url") or resp.get("upload_param"):
            return resp
        # 没有可用参数时让 _check 给出 -14 / 业务错误的确切说法
        self._check(resp, path)
        raise ILinkError("getuploadurl 响应里没有 upload_param / upload_full_url")

    def _upload_ciphertext(self, upload_resp: dict, filekey: str, ciphertext: bytes) -> str:
        """把密文 POST 到 CDN，返回下载参数（响应头 x-encrypted-param）。
        地址优先 upload_full_url，否则拼 /upload?encrypted_query_param=…&filekey=…。
        成功 = HTTP 200 且 x-encrypted-param 非空；4xx 立即放弃，其他失败共试 3 次
        （与官方插件的上传策略一致）。"""
        url = upload_resp.get("upload_full_url")
        if not url:
            url = (CDN_BASE_URL + "/upload?encrypted_query_param="
                   + urllib.parse.quote(upload_resp["upload_param"], safe="")
                   + "&filekey=" + urllib.parse.quote(filekey, safe=""))
        last_error = None
        for _attempt in range(CDN_UPLOAD_ATTEMPTS):
            try:
                status, headers, _body = self._http_bytes(
                    "POST", url, data=ciphertext,
                    headers={"Content-Type": "application/octet-stream"})
            except ILinkError as e:
                last_error = e
                continue
            param = headers.get("x-encrypted-param")
            if status == 200 and param:
                return param
            if 400 <= status < 500:
                raise ILinkError(f"CDN 上传被拒绝：HTTP {status}")
            last_error = ILinkError(
                f"CDN 上传失败：HTTP {status}，x-encrypted-param {'缺失' if not param else '异常'}")
        raise last_error or ILinkError("CDN 上传失败")

    def send_media(self, to_user_id: str, data: bytes, kind: str,
                   file_name: str | None = None,
                   context_token: str | None = None) -> dict:
        """发送一个媒体文件（kind：image / file / video），data 为文件明文字节。
        流程：随机生成本次专属 AES 密钥与 filekey → getuploadurl → 加密后 POST 到
        CDN 拿到下载参数 → sendmessage 发出媒体条目。条目组包按官方插件公开行为：
        media.aes_key 写 base64(hex 字符串)，encrypt_type=1；图片带 mid_size、
        视频带 video_size（均为密文字节数）；文件带 file_name 与 len（明文
        字节数的十进制字符串）。要附带文字说明时，调用方先 send_text 再
        send_media——文本与媒体不能同发一条（服务端 ret=-2）。"""
        if kind not in UPLOAD_MEDIA_TYPE:
            raise ILinkError(f"不支持的媒体类别：{kind}（只支持 image / file / video）")
        # 先确认有 context_token 再上传，免得文件传完才发现发不出去
        ctx = self._resolve_context(to_user_id, context_token)
        key = os.urandom(16)
        key_hex = key.hex()
        filekey = uuid.uuid4().hex
        ciphertext = aes_ecb_encrypt(key, data)
        upload_resp = self.get_upload_url(
            to_user_id, UPLOAD_MEDIA_TYPE[kind], len(data),
            hashlib.md5(data).hexdigest(), len(ciphertext), key_hex, filekey)
        download_param = self._upload_ciphertext(upload_resp, filekey, ciphertext)
        media_ref = {
            "encrypt_query_param": download_param,
            # 发送方约定：aes_key = base64(32 位 hex 字符串的 ASCII 字节)
            "aes_key": base64.b64encode(key_hex.encode("ascii")).decode(),
            "encrypt_type": 1,
        }
        if kind == "image":
            item = {"type": ITEM_IMAGE,
                    "image_item": {"media": media_ref, "mid_size": len(ciphertext)}}
        elif kind == "video":
            item = {"type": ITEM_VIDEO,
                    "video_item": {"media": media_ref, "video_size": len(ciphertext)}}
        else:
            item = {"type": ITEM_FILE,
                    "file_item": {"media": media_ref,
                                  "file_name": file_name or "file",
                                  "len": str(len(data))}}
        return self._send_item(to_user_id, item, ctx)
