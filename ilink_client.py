#!/usr/bin/env python3
"""最薄微信 iLink 客户端：只调腾讯官方 iLink Bot API，自己实现，不依赖任何第三方桥。

协议要点（腾讯官方 iLink Bot API，网关 https://ilinkai.weixin.qq.com）：
  - GET  /ilink/bot/get_bot_qrcode?bot_type=3   取登录二维码
  - GET  /ilink/bot/get_qrcode_status?qrcode=.. 查扫码状态（长轮询），confirmed 后拿到 bot_token
  - POST /ilink/bot/getupdates                  长轮询收消息（get_updates_buf 游标防丢防重）
  - POST /ilink/bot/sendmessage                 发消息（必须带会话的 context_token）
  - POST /ilink/bot/getuploadurl                发媒体前拿 CDN 上传参数
  - POST /ilink/bot/getconfig                   取某用户的 typing_ticket
  - POST /ilink/bot/sendtyping                  显示/取消"正在输入"（status 1 开 / 2 关）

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

传输可靠性（旧桥实测验证过的三项机制，按其语义在本文件重新实现）：
  - 发送带 client_id（请求体 msg.client_id），服务端按它去重：传输失败用
    同一个 client_id 重试 1 次，不会发重；应用错误不重试。带幂等键的发送
    由 cli.py 先把意图落盘、跨调用复用同一 client_id。
  - -14 先 stale 后 expired：1 小时回退窗口内只报 stale（继续轮询），
    持续超窗才判失效；任何一次成功调用清掉 stale 标记。
  - 幂等请求（取码、查状态、媒体下载）传输失败退避重试共 3 次（间隔 2/4 秒）；
    getupdates 长轮询不做内重试，靠调用方下一轮。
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
# 请求标识照抄腾讯官方插件 @tencent-weixin/openclaw-weixin 2.4.10（dist/src/api/api.js）：
# - base_info.channel_version = 包版本号 "2.4.10"
# - 每个请求都带 iLink-App-Id（包里 ilink_appid = "bot"）和
#   iLink-App-ClientVersion（版本号编码成 uint32：major<<16 | minor<<8 | patch）
CHANNEL_VERSION = "2.4.10"
ILINK_APP_ID = "bot"
ILINK_APP_CLIENT_VERSION = str((2 << 16) | (4 << 8) | 10)  # "2.4.10" → 132106

HERE = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_PATH = os.path.join(HERE, "credentials.json")
STATE_PATH = os.path.join(HERE, "state.json")
MEDIA_DIR = os.path.join(HERE, "media")
# "正在输入"票据缓存：user_id -> {"ticket", "at"}。票据 9 分钟内复用，
# 取值参照旧桥 gfydfhcf/wechat-ilink-muse-bridge（MIT）的实测做法。
TYPING_CACHE_PATH = os.path.join(HERE, "typing_cache.json")
TYPING_TICKET_TTL = 540
TYPING_START = 1
TYPING_STOP = 2

# 超时参数。依据：官方插件 @tencent-weixin/openclaw-weixin 对 getupdates 和
# get_qrcode_status 两个长轮询接口，客户端都等 35 秒，超时按"没有新情况"处理。
# 这里在 35 秒上加 10 秒余量，避免服务端在 35 秒附近返回时被误判为超时。
LONG_POLL_TIMEOUT = 45   # getupdates
QR_STATUS_TIMEOUT = 45   # get_qrcode_status
REQUEST_TIMEOUT = 20     # 其他普通请求

# 服务端返回 ret 或 errcode 为 -14：登录态异常。不是一出现就判失效：
# 先按 stale 处理（见 TOKEN_STALE_WINDOW），持续超过窗口才判失效需重扫。
SESSION_EXPIRED_ERRCODE = -14

# -14 stale 回退窗口（秒）与标记文件：窗口内只报 stale、不判失效；
# 任何一次成功调用清掉标记，下一轮 -14 重新起算新窗口。
TOKEN_STALE_WINDOW = 3600
TOKEN_STALE_PATH = os.path.join(HERE, "token_stale.json")

# sendmessage 的传输重试：断连/超时（没拿到有效响应）用同一个 client_id
# 最多重试 2 次（共 3 次），间隔 5 秒；服务端按 client_id 去重，重试不会发重。
SEND_ATTEMPTS = 3  # 与 TRANSPORT_ATTEMPTS 一致；同一 client_id 重发由服务端去重，不会发重
SEND_RETRY_DELAY_S = 5

# 幂等请求（取码、查状态、媒体下载）的传输重试：共 3 次，间隔 2 秒、4 秒。
TRANSPORT_ATTEMPTS = 3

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
# CDN 上传失败时记录的响应头（另外所有 x- 开头的头都记）
CDN_DIAG_HEADERS = ("server", "via", "date", "content-type", "content-length",
                    "connection", "proxy-agent", "x-cache")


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


class ILinkTransportError(ILinkError):
    """传输层失败：根本没拿到有效响应（断连、连接重置、HTTP 错误状态）。
    与应用错误（响应已收到、ret/errcode 非 0）相对：幂等请求可以退避重试，
    发送可以同 client_id 重试；应用错误一律不重试。"""


class ILinkTokenStale(ILinkError):
    """-14 在 1 小时回退窗口内：登录态先按 stale 处理（继续轮询），
    还不能判失效。持续超过窗口才升级为 ILinkSessionExpired。"""


class ILinkSessionExpired(ILinkError):
    """服务端返回 -14 且持续超过回退窗口：bot_token 已失效，必须重新扫码登录。"""


# ---------- -14 stale 追踪（跨进程靠 token_stale.json 落盘） ----------

def _note_token_stale() -> int:
    """记一次 -14，返回距本轮 streak 首次出现 -14 的秒数（首次为 0）。
    标记只存首次时间：窗口按 streak 起点算，持续期间不滑动、不续期。"""
    now = int(time.time())
    first = now
    try:
        first = int(_read_json(TOKEN_STALE_PATH).get("first_seen", now))
    except Exception:
        first = now
    try:
        _write_private_json(TOKEN_STALE_PATH, {"first_seen": first})
    except Exception:
        pass
    return now - first


def _clear_token_stale() -> None:
    """清掉 stale 标记：任何一次成功调用都证明 token 已恢复，
    下一轮 -14 重新起算一个新窗口。"""
    try:
        os.remove(TOKEN_STALE_PATH)
    except OSError:
        pass


def _retry_on_transport(fn, retry_timeouts: bool = True):
    """幂等请求的传输重试：没拿到有效响应时退避重试，共 3 次（间隔 2 秒、4 秒）。
    拿到了响应、但 ret/errcode 非 0 的应用错误由 _check 抛普通 ILinkError，
    不在这里重试。retry_timeouts=False 时等待超时直接向上抛（查扫码状态的
    长轮询靠超时判断"还没扫"，不能在里面空转重试）。"""
    last_error = None
    for attempt in range(TRANSPORT_ATTEMPTS):
        try:
            return fn()
        except ILinkTransportError as e:
            last_error = e
        except ILinkTimeout as e:
            if not retry_timeouts:
                raise
            last_error = e
        if attempt < TRANSPORT_ATTEMPTS - 1:
            time.sleep(2 * (attempt + 1))
    raise last_error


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
        headers = {"Content-Type": "application/json",
                   "iLink-App-Id": ILINK_APP_ID,
                   "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION}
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
        # 这里收口成三类：等待超时 ILinkTimeout；没拿到有效响应的传输失败
        # ILinkTransportError（含 HTTP 错误状态——那种情况下同样没有可用的
        # JSON 响应）；响应已收到但不是 JSON 才是普通 ILinkError。
        # 调用方按这三类决定重试与否，应用错误（_check 抛的）一律不重试。
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise ILinkTransportError(f"HTTP {e.code} on {path}") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise ILinkTimeout(f"等待超时 on {path}") from e
            raise ILinkTransportError(f"网络错误 on {path}: {e.reason}") from e
        except (TimeoutError, socket.timeout) as e:
            raise ILinkTimeout(f"等待超时 on {path}") from e
        except (OSError, http.client.HTTPException) as e:
            raise ILinkTransportError(f"连接异常 on {path}: {type(e).__name__}") from e
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError as e:
            raise ILinkError(f"响应不是 JSON on {path}") from e

    @staticmethod
    def _check(resp: dict, path: str) -> None:
        """官方插件同时检查 ret 和 errcode 两个字段，任一非 0 即为出错。
        -14 不是一出现就判失效：先按 stale 处理——1 小时回退窗口内抛
        ILinkTokenStale（继续轮询、不告警），持续超过窗口才抛
        ILinkSessionExpired；任何一次成功调用都会清掉 stale 标记
        （见 get_updates 与 _send_item 的成功路径）。"""
        ret, errcode = resp.get("ret"), resp.get("errcode")
        if SESSION_EXPIRED_ERRCODE in (ret, errcode):
            if _note_token_stale() < TOKEN_STALE_WINDOW:
                raise ILinkTokenStale(f"{path} 返回 -14（stale 窗口内），暂不判失效")
            _clear_token_stale()
            raise ILinkSessionExpired(
                f"{path} 返回 -14 且持续超过 1 小时，登录态已失效，需要重新扫码")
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
            raise ILinkTransportError(f"CDN 请求失败：{e.reason}") from e
        except (TimeoutError, socket.timeout, OSError, http.client.HTTPException) as e:
            raise ILinkTransportError(f"CDN 请求失败：{type(e).__name__}") from e

    # ---------- 登录：取码 + 查状态 ----------

    def get_qrcode(self) -> dict:
        """取登录二维码。返回 {qrcode, qrcode_img_content}；接口本身不返回有效期字段，
        二维码过期以查状态接口返回 expired 为准。取码是幂等请求：传输失败
        （没拿到有效响应）退避重试共 3 次，拿到了响应但内容不对不重试。"""
        resp = _retry_on_transport(lambda: self._request(
            "GET", "/ilink/bot/get_bot_qrcode?bot_type=3",
            base=self.login_base_url))
        if not resp.get("qrcode"):
            raise ILinkError(f"取码失败，响应无 qrcode 字段：{list(resp.keys())}")
        return resp

    def get_qrcode_status(self, qrcode: str) -> dict:
        """查扫码状态：wait（未扫）→ scaned（已扫未确认）→ confirmed（已确认）/ expired。
        这是长轮询接口：服务端会挂住连接等状态变化。客户端等待超时按 wait 处理，
        和官方插件一致。confirmed 的响应里带 bot_token，存凭据由 wait_for_login() 做。
        传输失败同样退避重试 3 次，但等待超时不重试——超时就意味着"还没扫"。"""
        path = "/ilink/bot/get_qrcode_status?qrcode=" + urllib.parse.quote(qrcode, safe="")
        try:
            return _retry_on_transport(
                lambda: self._request("GET", path, timeout=QR_STATUS_TIMEOUT,
                                      base=self.login_base_url,
                                      extra_headers={"iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION}),
                retry_timeouts=False)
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
        - 传输错误抛 ILinkTransportError（本轮不做内重试，靠调用方下一轮）；
          -14 窗口内抛 ILinkTokenStale、持续超窗抛 ILinkSessionExpired。"""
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
        _clear_token_stale()  # 成功调用：token 健康，清掉 -14 stale 标记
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
            "message_id": raw.get("message_id"),
            "from_user_id": raw.get("from_user_id"),
            "message_type": raw.get("message_type"),
            "item_types": item_types,
            "text": text,
            "context_token": raw.get("context_token"),
            "media_items": media_items,
        }

    # ---------- "正在输入" ----------

    def _typing_ticket(self, to_user_id: str, force: bool = False) -> str | None:
        """取（或刷新）某用户的 typing_ticket：getconfig 需要该用户最近一次
        消息留下的 context_token，取到的票据缓存 9 分钟。没有 context_token
        （对方还没发过消息）时返回 None。"""
        cache = {}
        try:
            cache = _read_json(TYPING_CACHE_PATH)
        except Exception:
            cache = {}
        entry = cache.get(to_user_id) or {}
        now = int(time.time())
        if (not force and entry.get("ticket")
                and now - int(entry.get("at", 0)) < TYPING_TICKET_TTL):
            return entry["ticket"]
        ctx = self._last_context.get(to_user_id)
        if not ctx:
            return None
        resp = self._request("POST", "/ilink/bot/getconfig",
                             body={"ilink_user_id": to_user_id, "context_token": ctx,
                                   "base_info": {"channel_version": CHANNEL_VERSION}},
                             auth=True)
        ticket = resp.get("typing_ticket")
        if ticket:
            cache[to_user_id] = {"ticket": ticket, "at": now}
            try:
                _write_private_json(TYPING_CACHE_PATH, cache)
            except OSError:
                pass
        return ticket

    def set_typing(self, to_user_id: str, start: bool = True) -> bool:
        """显示 / 取消"正在输入"。纯装饰性功能：任何失败都只返回 False，
        绝不抛异常、绝不影响收发主流程。票据失效（ret 非 0）时强制刷新重试一次。"""
        status = TYPING_START if start else TYPING_STOP
        try:
            for force in (False, True):
                ticket = self._typing_ticket(to_user_id, force=force)
                if not ticket:
                    return False
                resp = self._request(
                    "POST", "/ilink/bot/sendtyping",
                    body={"ilink_user_id": to_user_id, "typing_ticket": ticket,
                          "status": status,
                          "base_info": {"channel_version": CHANNEL_VERSION}},
                    auth=True)
                if resp.get("ret", 0) in (0, None) and resp.get("errcode", 0) in (0, None):
                    return True
            return False
        except Exception:
            return False

    # ---------- 发消息 ----------

    def _resolve_context(self, to_user_id: str, context_token: str | None) -> str:
        """定下这次发送用的 context_token：调用方传的优先，否则用缓存里该用户
        最近一次消息留下的。都没有就明确报错（见 send_text 的说明）。"""
        ctx = context_token or self._last_context.get(to_user_id)
        if not ctx:
            raise ILinkError("没有可用的 context_token：对方还没发过消息，无法发送")
        return ctx

    def _send_item(self, to_user_id: str, item: dict, context_token: str,
                   client_id: str | None = None) -> dict:
        """发一条只含单个 item 的消息。协议规定一条消息只能放一个 item，
        文本和媒体混在一发会被服务端以 ret=-2 拒绝（官方插件同样逐个发）。

        可靠性（旧桥实测验证过的机制）：client_id 写在请求体 msg.client_id，
        服务端按它去重。传输失败（断连/超时、没拿到有效响应）时用同一个
        client_id 重试 1 次——哪怕第一次其实已送达，重试也会被服务端
        去重挡下，不会发重；拿到了响应但 ret/errcode 非 0 的应用错误
        不重试、直接由 _check 抛出。client_id 由调用方传入时跨调用复用
        （带幂等键的发送靠它兜底，见 cli.py 的发送账本）；不传则现生成。"""
        body = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": client_id or uuid.uuid4().hex,
                "message_type": MSG_TYPE_BOT,
                "message_state": MSG_STATE_COMPLETE,
                "item_list": [item],
                "context_token": context_token,
            },
            "base_info": {"channel_version": CHANNEL_VERSION},
        }
        path = "/ilink/bot/sendmessage"
        last_error = None
        for attempt in range(SEND_ATTEMPTS):
            try:
                resp = self._request("POST", path, body=body, auth=True)
            except (ILinkTimeout, ILinkTransportError) as e:
                last_error = e
                if attempt + 1 < SEND_ATTEMPTS:
                    time.sleep(SEND_RETRY_DELAY_S)
                continue
            self._check(resp, path)
            _clear_token_stale()  # 发送成功同样证明 token 健康
            return resp
        raise last_error

    def send_text(self, to_user_id: str, text: str, context_token: str | None = None,
                  client_id: str | None = None) -> dict:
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
                               {"type": ITEM_TEXT, "text_item": {"text": text}}, ctx,
                               client_id=client_id)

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
        # 下载是幂等请求：网络层失败（_http_bytes 只对没拿到响应抛错）
        # 退避重试共 3 次；HTTP 状态非 200 是服务端给了明确答复，不重试。
        status, body = None, b""
        last_error = None
        for attempt in range(TRANSPORT_ATTEMPTS):
            try:
                status, _headers, body = self._http_bytes("GET", url)
                break
            except ILinkError as e:
                last_error = e
                if attempt + 1 < TRANSPORT_ATTEMPTS:
                    time.sleep(2 * (attempt + 1))
        else:
            raise last_error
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
        # 只是申请上传参数，没拿到有效响应时可以安全重试（与其他幂等请求同一策略）
        resp = _retry_on_transport(lambda: self._request("POST", path, body=body, auth=True))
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
        # 每次尝试都留诊断：状态码、耗时、腾讯 CDN 的 x-error-message（官方插件失败时读的就是它）、
        # 以及 server / via 等能看出响应出自谁（腾讯还是中间的出网代理）的头和响应体开头。
        attempts = []
        for attempt in range(1, CDN_UPLOAD_ATTEMPTS + 1):
            t0 = time.time()
            try:
                status, headers, body = self._http_bytes(
                    "POST", url, data=ciphertext,
                    headers={"Content-Type": "application/octet-stream"})
            except ILinkError as e:
                attempts.append({"attempt": attempt, "elapsed_s": round(time.time() - t0, 1),
                                 "transport_error": str(e)[:200]})
                last_error = e
                continue
            param = headers.get("x-encrypted-param")
            if status == 200 and param:
                return param
            diag = {"attempt": attempt, "status": status,
                    "elapsed_s": round(time.time() - t0, 1),
                    "headers": {k: v for k, v in headers.items()
                                if k in CDN_DIAG_HEADERS or k.startswith("x-")},
                    "body_head": (body or b"")[:300].decode("utf-8", "replace")}
            attempts.append(diag)
            errmsg = headers.get("x-error-message") or ""
            if 400 <= status < 500:
                err = ILinkError(f"CDN 上传被拒绝：HTTP {status}"
                                 + (f"，x-error-message={errmsg}" if errmsg else ""))
                err.http_status = status
                err.attempts = attempts
                raise err
            last_error = ILinkError(
                f"CDN 上传失败：HTTP {status}"
                + (f"，x-error-message={errmsg}" if errmsg
                   else f"，x-encrypted-param {'缺失' if not param else '异常'}"))
            last_error.http_status = status
        if last_error is None:
            last_error = ILinkError("CDN 上传失败")
        last_error.attempts = attempts
        raise last_error

    def probe_upload(self, to_user_id: str, data: bytes, kind: str = "file") -> dict:
        """只做 getuploadurl + CDN 上传，不发 sendmessage——对方微信里什么都不会出现。
        用来诊断上传问题（找大小门槛、看失败响应出自谁），不打扰用户。
        成功返回各段耗时；失败抛 ILinkError，带 stage / uploaded_bytes / attempts。"""
        if kind not in UPLOAD_MEDIA_TYPE:
            raise ILinkError(f"不支持的媒体类别：{kind}")
        key = os.urandom(16)
        key_hex = key.hex()
        filekey = uuid.uuid4().hex
        ciphertext = aes_ecb_encrypt(key, data)
        stage = "getuploadurl"
        t0 = time.time()
        try:
            upload_resp = self.get_upload_url(
                to_user_id, UPLOAD_MEDIA_TYPE[kind], len(data),
                hashlib.md5(data).hexdigest(), len(ciphertext), key_hex, filekey)
            t1 = time.time()
            stage = "cdn_upload"
            self._upload_ciphertext(upload_resp, filekey, ciphertext)
            t2 = time.time()
        except ILinkError as e:
            e.stage = stage
            e.uploaded_bytes = len(ciphertext)
            raise
        return {"getuploadurl_s": round(t1 - t0, 1), "cdn_upload_s": round(t2 - t1, 1),
                "cipher_bytes": len(ciphertext),
                "kb_per_s": round(len(ciphertext) / 1024 / max(t2 - t1, 0.001), 1)}

    def send_media(self, to_user_id: str, data: bytes, kind: str,
                   file_name: str | None = None,
                   context_token: str | None = None,
                   client_id: str | None = None) -> dict:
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
        # 每一段失败都在异常上标明 stage（getuploadurl / cdn_upload / sendmessage）
        # 和密文字节数，cli.py 据此写 send-errors.log，定位卡在哪一段。
        stage = "getuploadurl"
        try:
            upload_resp = self.get_upload_url(
                to_user_id, UPLOAD_MEDIA_TYPE[kind], len(data),
                hashlib.md5(data).hexdigest(), len(ciphertext), key_hex, filekey)
            stage = "cdn_upload"
            download_param = self._upload_ciphertext(upload_resp, filekey, ciphertext)
        except ILinkError as e:
            e.stage = stage
            e.uploaded_bytes = len(ciphertext)
            raise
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
        try:
            return self._send_item(to_user_id, item, ctx, client_id=client_id)
        except ILinkError as e:
            e.stage = "sendmessage"
            e.uploaded_bytes = len(ciphertext)
            raise
