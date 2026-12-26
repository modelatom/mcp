# -*- coding: utf-8 -*-
"""夸克网盘官方开放接口客户端（仅使用 Python 标准库）。

实现范围
--------
* OAuth token 轮换（access_token 临近过期时自动 refresh，原子落盘）
* 文件列举（游标分页、遵守 metadata.tq_gap、可选递归）
* 建目录 / 移动 / 批量取下载地址 / 下载（Range 断点续传）
* 上传（upload_pre 证明码 -> get_upload_urls -> 分片并发 PUT ->
  update/hash -> upload_finish，含 43009 重试）
* 创建分享、账号/会员信息

协议要点（对齐 quark-skill-driver v0.2.0 的实测结论）
------------------------------------------------------
* BASE ``https://open-api-drive.quark.cn``
* 签名：``x-pan-token = sha256("METHOD&path&tm&signKey")``，tm 为毫秒。
* 每个请求都带 ``X-Agent-ID``（值为 agent_id 去掉 ``cloud`` 后缀）、
  ``x-pan-client-id``、``x-pan-tm``、``x-pan-token``、Content-Type、Accept。
* 文件/账号/分享接口额外带 ``Authorization: Bearer <token>`` 与查询参数
  ``access_token``、``device_id``（优先 server_device_id）、``platform``、
  ``req_id``（UUIDv4）。刷新 token 的接口不 Bearer、不带 ``access_token`` 查询。
* 不发送 User-Agent（通过清空 urllib opener 的默认请求头实现）。
* 下载 CDN 使用 ``Cookie: x_pan_client_id=...; x_pan_access_token=...``。
* 上传证明码材料是 upload_pre 请求实际携带的 ``x-pan-token``，因此先签名、
  再用该签名生成证明码，随后原样复用同一组签名头发出请求。

安全约定
--------
客户端不记录、不打印 token；异常与日志只携带接口路径、req_id 和服务端消息。
``tokens`` 属性返回副本。测试请使用假 token，勿指向生产的 token 文件。

进度回调
--------
``progress`` 形如 ``callable(done_bytes, total_bytes)``。下载时 total 优先取
``known_size``，否则尝试从 Content-Range / Content-Length 推导；上传时按已
成功完成的字节数上报（内容与长度均在哈希/分片阶段流式计算或读取）。

异常
----
所有失败都会抛出 :class:`QuarkError`，其 ``code`` / ``message`` / ``errno`` /
``status`` / ``http_status`` 等属性保留协议错误信息。HTTP 429 一律不重试。
客户端本地校验/协议错误使用字符串 code（如 ``protocol_error``、``no_token``），
服务端错误使用服务端 errno（无 errno 时用 status 或 HTTP 状态码）。
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import mimetypes
import os
import platform as _platform
import socket
import ssl
import stat as _stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 协议常量
# ---------------------------------------------------------------------------

BASE = "https://open-api-drive.quark.cn"
CLIENT_ID = "third_party_agent"
SIGN_KEY = "cf134812e2de4032bd1cb7c3727e84b3"
DEFAULT_AGENT_ID = "openclaw"

ACCESS_TOKEN_REFRESH_MARGIN_MS = 5 * 60 * 1000
DEFAULT_PART_SIZE = 10 * 1024 * 1024
MAX_PART_SIZE = 100 * 1024 * 1024
# QUARK-PART-LIST-20261219：get_upload_urls 的 part_info_list 有数量上限
# （实测1034片/4MB → 14001 "part list exceed"；130片/32MB 通过）。
# 保守取500：超过就按 文件大小/500 放大分片重切（上限 MAX_PART_SIZE）。
_PART_LIST_SAFE = 500
PART_CONCURRENCY = 3
PART_RETRIES = 3
PART_RETRY_BACKOFF_S = 0.5
MAX_SYNC_MOVE_ITEMS = 100
DOWNLOAD_PART_SUFFIX = ".quarkpart"

EP_FILE_LIST = "/open/v1/file/list"
EP_DIR = "/open/v1/dir"
EP_FILE_MOVE = "/open/v1/file/move"
EP_GET_DOWNLOAD_URL = "/open/v1/file/get_download_url"
EP_MULTI_GET_DOWNLOAD_URL = "/open/v1/file/multi_get_download_url"
EP_UPLOAD_PRE = "/open/v1/file/upload_pre"
EP_GET_UPLOAD_URLS = "/open/v1/file/get_upload_urls"
EP_UPDATE_HASH = "/open/v1/file/update/hash"
EP_UPLOAD_FINISH = "/open/v1/file/upload_finish"
EP_USER_INFO = "/open/v1/user/info"
EP_VIP_INFO = "/open/v1/user/get_vip_info"
EP_SHARE_CREATE = "/agent/v1/share/create"
EP_TOKEN_ROTATE = "/agent/v1/oauth/access_token/rotate"

# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class QuarkError(Exception):
    """夸克接口调用失败。

    Attributes
    ----------
    message: 适合展示的消息（优先服务端 agent_msg，其次 error_info）。
    code: 业务错误码；服务端有 errno 时为其值，否则为 status/HTTP 状态码，
        本地错误则为字符串（如 ``protocol_error``、``no_token``）。
    errno / status / error_info / agent_msg / http_status / req_id / path:
        原始错误上下文（用于排障，不含 token）。
    """

    def __init__(
        self,
        message: Any = "",
        *,
        code: Any = None,
        status: Any = None,
        errno: Any = None,
        error_info: Any = None,
        agent_msg: Any = None,
        http_status: Optional[int] = None,
        path: Optional[str] = None,
        req_id: Optional[str] = None,
    ) -> None:
        self.message = "" if message is None else str(message)
        self.code = code
        self.status = status
        self.errno = errno
        self.error_info = error_info
        self.agent_msg = agent_msg
        self.http_status = http_status
        self.path = path
        self.req_id = req_id
        super().__init__(self.message)

    @property
    def rate_limited(self) -> bool:
        """是否为限流错误（HTTP 429 / errno 42900 / 429）。"""
        return (
            self.http_status == 429
            or self.code in (429, 42900)
            or self.errno in (429, 42900)
        )

    def __str__(self) -> str:
        bits: List[str] = []
        if self.code is not None:
            bits.append("code=%s" % (self.code,))
        if self.http_status is not None:
            bits.append("http=%s" % (self.http_status,))
        if self.errno not in (None, 0) and self.errno != self.code:
            bits.append("errno=%s" % (self.errno,))
        if (
            self.status not in (None, 0)
            and self.status != self.code
            and self.status != self.errno
        ):
            bits.append("status=%s" % (self.status,))
        if self.req_id:
            bits.append("req_id=%s" % (self.req_id,))
        if self.path:
            bits.append("path=%s" % (self.path,))
        prefix = "QuarkError"
        if bits:
            prefix += "(" + ", ".join(bits) + ")"
        return prefix + ": " + self.message


# ---------------------------------------------------------------------------
# 小型工具
# ---------------------------------------------------------------------------


def _now_ms() -> int:
    return int(time.time() * 1000)


def _as_int(value: Any) -> Optional[int]:
    """尽力把数字/数字字符串转成 int；失败返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _as_text(value: Any) -> str:
    return "" if value is None else str(value)


def _strip_cloud_suffix(agent_id: str) -> str:
    """X-Agent-ID 使用去掉 cloud 后缀的宿主标识（官方 mr() 语义）。"""
    value = _as_text(agent_id)
    if len(value) > len("cloud") and value.endswith("cloud"):
        return value[: -len("cloud")]
    return value


def _guess_platform() -> str:
    """官方 buildUrl 的 platform 兜底值：Mac / Linux / Windows。"""
    system = _platform.system()
    if system == "Darwin":
        return "Mac"
    if system == "Linux":
        return "Linux"
    if system == "Windows":
        return "Windows"
    return system or "Windows"


def _default_device_name() -> str:
    return (
        os.environ.get("COMPUTERNAME")
        or os.environ.get("HOSTNAME")
        or socket.gethostname()
        or "localhost"
    )


# ---------------------------------------------------------------------------
# 签名
# ---------------------------------------------------------------------------


def sign(method: str, path: str, tm: int) -> str:
    """计算 ``x-pan-token``：sha256("METHOD&path&tm&signKey")。"""
    raw = "%s&%s&%d&%s" % (method.upper(), path, int(tm), SIGN_KEY)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sign_headers(
    method: str,
    path: str,
    tm: Optional[int] = None,
    agent_id: Optional[str] = None,
    client_id: str = CLIENT_ID,
) -> Dict[str, str]:
    """构造签名相关的请求头。``agent_id`` 非空时附带剥离 cloud 后的 X-Agent-ID。"""
    tm = _now_ms() if tm is None else int(tm)
    headers: Dict[str, str] = {
        "x-pan-client-id": client_id,
        "x-pan-tm": str(tm),
        "x-pan-token": sign(method, path, tm),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if agent_id:
        headers["X-Agent-ID"] = _strip_cloud_suffix(agent_id)
    return headers


# ---------------------------------------------------------------------------
# 本地文件哈希 / 上传证明码
# ---------------------------------------------------------------------------


def file_hashes(path: os.PathLike | str) -> Dict[str, Any]:
    """流式计算本地文件的 SHA1/MD5。

    Returns
    -------
    dict
        ``{"sha1": 小写 hex, "md5": 小写 hex, "size": int}``
    """
    sha1 = hashlib.sha1()
    md5 = hashlib.md5()
    size = 0
    try:
        with open(os.fspath(path), "rb") as fh:
            while True:
                block = fh.read(1024 * 1024)
                if not block:
                    break
                size += len(block)
                sha1.update(block)
                md5.update(block)
    except OSError as exc:
        raise QuarkError(
            "读取本地文件失败: %s" % (os.fspath(path),), code="file_error"
        ) from exc
    return {"sha1": sha1.hexdigest(), "md5": md5.hexdigest(), "size": size}


def _md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def proof_seed1(user_id: str, x_pan_token: str) -> str:
    """proof_seed1 = md5(md5(user_id + x_pan_token))，参数为 upload_pre 实际 x-pan-token。"""
    inner = _md5_hex((_as_text(user_id) + _as_text(x_pan_token)).encode("utf-8"))
    return _md5_hex(inner.encode("ascii"))


def proof_seed2(size: int) -> str:
    """proof_seed2 = md5(md5(str(size)))。"""
    inner = _md5_hex(str(int(size)).encode("ascii"))
    return _md5_hex(inner.encode("ascii"))


def _proof_offset(seed_hex: str, size: int) -> Tuple[int, int]:
    """按官方算法从 seed 取文件内读取范围：u64(seed[:16]) % size 起 8 字节。"""
    if size <= 0:
        return 0, 0
    try:
        start = int(seed_hex[:16], 16) % size
    except (ValueError, TypeError):
        start = 0
    return start, min(start + 8, size)


def proof_codes(
    fileobj: Any, size: int, user_id: str, x_pan_token: str
) -> Tuple[str, str, str, str]:
    """计算 v1 证明码。

    Returns
    -------
    (proof_seed1, proof_seed2, proof_code1, proof_code2)
        空文件或读取范围为空时对应 code 为空字符串。
    """
    size = int(size)
    if size < 0:
        raise QuarkError("size 不能为负数", code="invalid_parameter")
    seed1 = proof_seed1(user_id, x_pan_token)
    seed2 = proof_seed2(size)

    def code_of(seed: str) -> str:
        if size == 0:
            return ""
        start, end = _proof_offset(seed, size)
        if end <= start:
            return ""
        try:
            fileobj.seek(start)
            chunk = fileobj.read(end - start)
        except (OSError, ValueError) as exc:
            raise QuarkError("读取证明码字节失败", code="file_error") from exc
        if len(chunk) != end - start:
            raise QuarkError("读取证明码字节失败（文件长度变化）", code="file_error")
        return base64.b64encode(chunk).decode("ascii")

    return seed1, seed2, code_of(seed1), code_of(seed2)


def _is_dir_item(item: Mapping[str, Any]) -> bool:
    """与 Go 驱动一致：file_type == "0" 或 category == 0 即目录。"""
    file_type = item.get("file_type")
    if file_type is not None and str(file_type) == "0":
        return True
    category = item.get("category")
    if category is not None and str(category) == "0":
        return True
    return False


def _tq_gap_ms(metadata: Any) -> int:
    if not isinstance(metadata, Mapping):
        return 0
    try:
        gap = int(metadata.get("tq_gap"))
    except (TypeError, ValueError):
        return 0
    return gap if gap > 0 else 0


def _build_parts(size: int, part_size: int) -> List[Dict[str, int]]:
    """按 part_size 切分文件，末片可小于 part_size；空文件产出单个 0 字节分片。"""
    if size == 0:
        return [{"part_number": 1, "part_size": 0}]
    if part_size <= 0:
        raise QuarkError("part_size 必须大于 0", code="protocol_error")
    parts: List[Dict[str, int]] = []
    offset = 0
    number = 1
    while offset < size:
        chunk = min(part_size, size - offset)
        parts.append({"part_number": number, "part_size": chunk})
        offset += chunk
        number += 1
    return parts


_SHA1_MASK = (1 << 32) - 1


def _sha1_states_at(path: str, offsets: Sequence[int]) -> Dict[int, List[int]]:
    """QUARK-STATES-CACHE-20261219：纯Python状态计算很慢（约1MB/s，4GB≈1小时），
    按 (path,size,mtime,offsets) 缓存到系统临时目录，重试/重传秒级完成。"""
    try:
        import tempfile as _tf
        st = os.stat(path)
        key = "%s|%d|%d|%d" % (os.path.abspath(path), st.st_size,
                               st.st_mtime_ns, len(offsets))
        cache = os.path.join(_tf.gettempdir(),
                             "quark_states_%s.json" %
                             hashlib.sha1(key.encode("utf-8")).hexdigest()[:24])
        if os.path.exists(cache):
            with open(cache, encoding="utf-8") as _f:
                _c = json.load(_f)
            out = {int(k): [int(x) for x in v] for k, v in (_c.get("states") or {}).items()}
            if len(out) == len(offsets) and all(o in out for o in offsets):
                _stage("sha1_states cache hit: %d offsets" % len(out))
                return out
    except Exception:
        out = None
    out = _sha1_states_at_uncached(path, offsets)
    try:
        with open(cache, "w", encoding="utf-8") as _f:
            json.dump({"states": {str(k): v for k, v in out.items()}}, _f)
        _stage("sha1_states cached: %d offsets" % len(out))
    except Exception:
        pass
    return out


def _sha1_states_at_uncached(path: str, offsets: Sequence[int]) -> Dict[int, List[int]]:
    """Pure-python SHA1 with exportable chaining state.

    Returns {byte_offset: [h0..h4]} snapshotted immediately after processing
    `offset` bytes.  Offsets must be multiples of 64 (part boundaries from the
    server-issued part_size always are).  Needed because get_upload_urls for
    parts k>1 must carry parallel_sha1_ctx {part_offset, h[5]}; without it
    Quark rejects multi-part uploads with 43001 "ccp error".
    """
    import struct

    offsets = sorted({int(o) for o in offsets if int(o) > 0})
    if not offsets:
        return {}
    out: Dict[int, List[int]] = {}
    h = [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0]
    mask = _SHA1_MASK
    processed = 0
    oi = 0
    buf = bytearray()

    def process(block: bytes) -> None:
        w = list(struct.unpack(">16I", block))
        for i in range(16, 80):
            x = w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]
            w.append(((x << 1) | (x >> 31)) & mask)
        a, b, c, d, e = h
        for i in range(80):
            if i < 20:
                f = (b & c) | ((~b) & d)
                k = 0x5A827999
            elif i < 40:
                f = b ^ c ^ d
                k = 0x6ED9EBA1
            elif i < 60:
                f = (b & c) | (b & d) | (c & d)
                k = 0x8F1BBCDC
            else:
                f = b ^ c ^ d
                k = 0xCA62C1D6
            temp = ((((a << 5) | (a >> 27)) & mask) + f + e + k + w[i]) & mask
            e, d = d, c
            c = ((b << 30) | (b >> 2)) & mask
            b, a = a, temp
        h[0] = (h[0] + a) & mask
        h[1] = (h[1] + b) & mask
        h[2] = (h[2] + c) & mask
        h[3] = (h[3] + d) & mask
        h[4] = (h[4] + e) & mask

    with open(path, "rb") as f:
        carry = b""
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            data = carry + chunk
            usable = (len(data) // 64) * 64
            if usable:
                # NOTE: never `del buf[:64]` on a bytearray — front deletion
                # memmoves the whole remainder per block (~8GB copied per MB
                # read), which made this step ~1100x slower than hashlib and
                # looked like a hang on multi-GB files (2026-12-18).
                mv = memoryview(data)
                for i in range(0, usable, 64):
                    process(bytes(mv[i:i + 64]))
                    processed += 64
                    while oi < len(offsets) and processed >= offsets[oi]:
                        out[offsets[oi]] = list(h)
                        oi += 1
                    if oi >= len(offsets):
                        return out
            carry = data[usable:]
    return out


# -- per-thread stage sink (transfer instrumentation, 2026-12-18) ----------
_STAGE_LOCAL = threading.local()


def set_stage_sink(fn) -> None:
    """Install a per-thread sink for transfer stage messages: fn(str).

    Used by the async task runner so upload stages (upload_pre / sha1_states
    / get_upload_urls / parts / finish) become visible in status polling —
    a silent multi-minute gap is exactly what made the 2026-12-182GB hang
    undiagnosable.
    """
    _STAGE_LOCAL.sink = fn


def _stage(msg: str) -> None:
    fn = getattr(_STAGE_LOCAL, "sink", None)
    if fn is not None:
        try:
            fn(msg)
        except Exception:
            pass


def _create_ssl_context(insecure_tls: bool) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if insecure_tls:
        # 显式关闭校验（仅用于自签证书/调试环境）。
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class QuarkClient:
    """夸克开放接口客户端。

    Parameters
    ----------
    tokens:
        可选的 token dict（内存）。为 None 时从 token_file 读取。
    token_file:
        token JSON 文件路径；提供后刷新结果会原子写回（0600），
        且只有同时具备 refresh_token 时才允许自动刷新。
    agent_id:
        覆盖 agent_id；否则取 tokens["agent_id"]，再否则 ``openclaw``。
    device_name:
        上传登记的设备名；默认 COMPUTERNAME / hostname。
    base_url:
        接口基址，默认官方地址；测试可指向本地 mock。
    timeout:
        单次 HTTP 操作超时（秒），None 表示使用底层默认值。
    insecure_tls:
        为 True 时跳过 TLS 证书校验。
    """

    def __init__(
        self,
        tokens: Optional[Mapping[str, Any]] = None,
        token_file: Optional[os.PathLike | str] = None,
        agent_id: Optional[str] = None,
        device_name: Optional[str] = None,
        base_url: str = BASE,
        timeout: Optional[float] = 60,
        insecure_tls: bool = False,
    ) -> None:
        if token_file is not None:
            token_file = os.fsdecode(os.fspath(token_file))
        if tokens is None:
            if token_file:
                tokens = self._read_token_file(token_file)
            else:
                tokens = {}
        if not isinstance(tokens, Mapping):
            raise QuarkError("tokens 必须是 dict", code="invalid_parameter")
        loaded = dict(tokens)

        if timeout is not None:
            try:
                timeout = float(timeout)
            except (TypeError, ValueError) as exc:
                raise QuarkError("timeout 无效", code="invalid_parameter") from exc
            if timeout <= 0:
                raise QuarkError("timeout 必须大于 0", code="invalid_parameter")

        self._token_file: Optional[str] = token_file
        self._tokens: Dict[str, Any] = loaded
        self._base_url: str = str(base_url or BASE).rstrip("/")
        self._timeout: Optional[float] = timeout
        self._insecure_tls: bool = bool(insecure_tls)
        self._ssl_context: ssl.SSLContext = _create_ssl_context(self._insecure_tls)
        self._lock = threading.Lock()
        self._platform: str = _guess_platform()

        if agent_id is not None and str(agent_id):
            self._agent_id = str(agent_id)
        else:
            token_agent = loaded.get("agent_id")
            self._agent_id = str(token_agent) if token_agent else DEFAULT_AGENT_ID
        self._device_name = (
            str(device_name) if device_name else _default_device_name()
        )

        # 单独构造 opener 并清空默认请求头，避免 urllib 自动发送 User-Agent。
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self._ssl_context)
        )
        self._opener.addheaders = []

    # -- token -------------------------------------------------------------

    @staticmethod
    def _read_token_file(path: str) -> Dict[str, Any]:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError as exc:
            raise QuarkError(
                "token 文件不存在: %s" % (path,), code="token_file_missing"
            ) from exc
        except json.JSONDecodeError as exc:
            raise QuarkError(
                "token 文件不是有效 JSON: %s" % (path,), code="token_file_invalid"
            ) from exc
        except OSError as exc:
            raise QuarkError(
                "读取 token 文件失败: %s" % (path,), code="token_file_read_error"
            ) from exc
        if not isinstance(data, dict):
            raise QuarkError(
                "token 文件内容必须是 JSON 对象: %s" % (path,),
                code="token_file_invalid",
            )
        return data

    @property
    def tokens(self) -> Dict[str, Any]:
        """当前 token 的副本（请勿打印/记录）。"""
        with self._lock:
            return dict(self._tokens)

    def token_snapshot(self, include_refresh: bool = False) -> Dict[str, Any]:
        """返回 token 快照（默认不含 refresh_token）。

        注意：快照不触发刷新。若要把 access_token 交给其他进程/节点使用，
        请先调用 :meth:`ensure_token` 确保其有效。
        """
        with self._lock:
            tk = self._tokens
            snap: Dict[str, Any] = {
                "access_token": tk.get("access_token", ""),
                "user_id": tk.get("user_id", ""),
                "device_id": tk.get("device_id", ""),
                "server_device_id": tk.get("server_device_id", ""),
                "access_token_expires_at": tk.get("access_token_expires_at", 0),
            }
            if include_refresh:
                snap["refresh_token"] = tk.get("refresh_token", "")
            return snap

    def ensure_token(self) -> str:
        """返回当前可用 access_token；临近过期时自动刷新。

        只有 ``refresh_token`` 与 ``token_file`` 同时存在时才会发起刷新。
        没有刷新能力时：access_token 未过期则返回，过期/缺失则抛错。
        """
        with self._lock:
            return self._ensure_token_locked()

    def _ensure_token_locked(self) -> str:
        now = _now_ms()
        token = _as_text(self._tokens.get("access_token"))
        expires_at = _as_int(self._tokens.get("access_token_expires_at"))
        # 缺失/为 0 的过期时间按“未提供”处理（与 Go 驱动零值语义一致）。
        expiry_known = expires_at is not None and expires_at > 0
        near_expiry = expiry_known and (expires_at - now) <= ACCESS_TOKEN_REFRESH_MARGIN_MS
        needs_refresh = (not token) or near_expiry

        if needs_refresh and self._token_file and self._tokens.get("refresh_token"):
            self._refresh_locked()
            fresh = _as_text(self._tokens.get("access_token"))
            if not fresh:
                raise QuarkError(
                    "刷新后仍未获得 access_token", code="no_token"
                )
            return fresh

        # 无刷新能力：仍有效的 token 直接使用。
        if token and (not expiry_known or now < expires_at):
            return token
        if not token:
            raise QuarkError(
                "access_token 缺失，且缺少 refresh_token 或 token_file，无法刷新",
                code="no_token",
            )
        raise QuarkError(
            "access_token 已过期，且缺少 refresh_token 或 token_file，无法刷新",
            code="token_expired",
        )

    def _rotation_device_id_locked(self) -> str:
        return _as_text(
            self._tokens.get("server_device_id") or self._tokens.get("device_id") or ""
        )

    def _upload_device_id_locked(self) -> str:
        # upload_pre 的 device_id 是上传设备标识；优先 token 的 device_id，
        # 缺失时回退 server_device_id。
        return _as_text(
            self._tokens.get("device_id") or self._tokens.get("server_device_id") or ""
        )

    def _query_device_id_locked(self) -> str:
        # 查询参数优先使用服务端登记设备 ID。
        return _as_text(
            self._tokens.get("server_device_id") or self._tokens.get("device_id") or ""
        )

    def _refresh_locked(self) -> None:
        token_file = self._token_file
        refresh_token = _as_text(self._tokens.get("refresh_token"))
        if not token_file or not refresh_token:
            raise QuarkError(
                "缺少 refresh_token 或 token_file，不能刷新",
                code="no_refresh_token",
            )
        body = {
            "refresh_token": refresh_token,
            "device_id": self._rotation_device_id_locked(),
        }
        # 刷新接口使用相同签名，但不带 Bearer，也不带 access_token 查询参数。
        env = self._request("POST", EP_TOKEN_ROTATE, body, auth=False)
        data = env.get("data")
        if not isinstance(data, dict):
            raise QuarkError(
                "刷新响应 data 不是对象",
                code="protocol_error",
                path=EP_TOKEN_ROTATE,
                req_id=_as_text(env.get("req_id")) or None,
            )
        new_access = data.get("access_token")
        if not isinstance(new_access, str) or not new_access:
            raise QuarkError(
                "刷新响应缺少 access_token，凭证未变更",
                code="protocol_error",
                path=EP_TOKEN_ROTATE,
                req_id=_as_text(env.get("req_id")) or None,
            )

        merged = dict(self._tokens)
        for key in ("access_token", "refresh_token", "scope", "user_id", "device_id"):
            value = data.get(key)
            if value not in (None, ""):
                merged[key] = value
        for key in ("access_token_expires_at", "refresh_token_expires_at"):
            value = data.get(key)
            if value is None:
                continue
            int_value = _as_int(value)
            if int_value is None:
                raise QuarkError(
                    "刷新响应字段 %s 无效" % (key,),
                    code="protocol_error",
                    path=EP_TOKEN_ROTATE,
                    req_id=_as_text(env.get("req_id")) or None,
                )
            # 0 视为服务端未提供，保留旧值。
            if int_value > 0:
                merged[key] = int_value

        # 响应可能省略 scope/user_id/device_id —— 上述合并已保留旧值；
        # agent_id、status 等其它字段始终保留。
        self._tokens = merged
        self._save_tokens_locked()

    def save_tokens(self) -> None:
        """把当前 token 原子写回 token_file（需要构造时提供 token_file）。"""
        with self._lock:
            self._save_tokens_locked()

    def _save_tokens_locked(self) -> None:
        token_file = self._token_file
        if not token_file:
            raise QuarkError(
                "未配置 token_file，无法保存 tokens", code="no_token_file"
            )
        directory = os.path.dirname(os.path.abspath(token_file))
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise QuarkError(
                "创建 token 目录失败: %s" % (directory,), code="token_save_error"
            ) from exc

        fd: Optional[int] = None
        tmp_path: Optional[str] = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=".tokens.", suffix=".tmp", dir=directory
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = None  # 由 with 负责关闭
                json.dump(self._tokens, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, token_file)
            tmp_path = None
            try:
                os.chmod(token_file, 0o600)
            except OSError:
                pass
        except OSError as exc:
            raise QuarkError(
                "保存 token 文件失败: %s" % (token_file,), code="token_save_error"
            ) from exc
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    # -- HTTP --------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        query: Optional[Mapping[str, Any]] = None,
        *,
        auth: bool = True,
        headers: Optional[Mapping[str, str]] = None,
        _retried: bool = False,
    ) -> Dict[str, Any]:
        """发送开放接口请求并解析统一包络，成功返回整个包络 dict。"""
        method = method.upper()
        if not isinstance(path, str) or not path.startswith("/"):
            raise QuarkError("API path 必须以 / 开头", code="invalid_parameter")

        access_token = self.ensure_token() if auth else ""
        device_id = ""
        if auth:
            with self._lock:
                device_id = self._query_device_id_locked()

        params: Dict[str, Any] = {}
        if query:
            for key, value in query.items():
                if value is not None:
                    params[str(key)] = value
        req_id = str(uuid.uuid4())
        params["req_id"] = req_id
        if auth:
            params["access_token"] = access_token
            if device_id:
                params["device_id"] = device_id
            params["platform"] = self._platform
        url = self._base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)

        request_headers: Dict[str, str] = (
            dict(headers)
            if headers
            else sign_headers(method, path, agent_id=self._agent_id)
        )
        if auth:
            request_headers["Authorization"] = "Bearer " + access_token
        if self._agent_id and not any(
            key.lower() == "x-agent-id" for key in request_headers
        ):
            request_headers["X-Agent-ID"] = _strip_cloud_suffix(self._agent_id)
        if not any(key.lower() == "content-type" for key in request_headers):
            request_headers["Content-Type"] = "application/json"
        if not any(key.lower() == "accept" for key in request_headers):
            request_headers["Accept"] = "application/json"

        data: Optional[bytes] = None
        if body is not None:
            data = json.dumps(
                body, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        http_status: Optional[int] = None
        raw = b""
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                http_status = int(getattr(resp, "status", 200))
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            http_status = int(exc.code)
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            finally:
                exc.close()
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            raise QuarkError(
                "网络请求失败: %s: %s" % (type(exc).__name__, reason),
                code="network_error",
                path=path,
            ) from exc

        env: Optional[Dict[str, Any]] = None
        if raw:
            try:
                parsed = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                parsed = None
            if isinstance(parsed, dict):
                env = parsed

        errno_i: Optional[int] = None
        status_i: Optional[int] = None
        error_info = ""
        agent_msg = ""
        env_req_id = req_id
        if env is not None:
            errno_i = _as_int(env.get("errno"))
            status_i = _as_int(env.get("status"))
            error_info = _as_text(env.get("error_info"))
            agent_msg = _as_text(env.get("agent_msg"))
            env_req_id = _as_text(env.get("req_id")) or req_id

        def _code(http_code: Optional[int]) -> Any:
            if errno_i not in (None, 0):
                return errno_i
            if status_i not in (None, 0):
                return status_i
            return http_code

        def _raise(message: str, http_code: Optional[int]) -> None:
            raise QuarkError(
                message,
                code=_code(http_code),
                status=status_i,
                errno=errno_i,
                error_info=error_info,
                agent_msg=agent_msg,
                http_status=http_code,
                path=path,
                req_id=env_req_id,
            )

        if http_status == 429:
            message = agent_msg or error_info or "请求过于频繁，请稍后重试（HTTP 429）"
            _raise(message, 429)
        if http_status is None or not (200 <= http_status < 300):
            # 11001 = access token invalid/expired; the server hint is
            # "失败后刷新" (refresh after failure).  Push the expiry marker
            # into the refresh window, refresh via refresh_token, and retry
            # the same request exactly once — this makes a silently expired
            # token self-heal instead of failing every later call.
            if (auth and errno_i == 11001 and not _retried
                    and self._token_file and self._tokens.get("refresh_token")):
                try:
                    with self._lock:
                        now_ms = _now_ms()
                        exp = _as_int(self._tokens.get("access_token_expires_at")) or 0
                        if exp > now_ms:
                            # server says expired while we still think it is
                            # valid: force the refresh window open
                            self._tokens["access_token_expires_at"] = now_ms + 1
                        self._ensure_token_locked()
                    return self._request(method, path, body, query, auth=auth,
                                         headers=headers, _retried=True)
                except QuarkError:
                    pass  # fall through to the original error below
            message = agent_msg or error_info or "HTTP %s" % (http_status,)
            _raise(message, http_status)
        if env is None:
            raise QuarkError(
                "响应不是有效的 JSON 对象（HTTP %s）" % (http_status,),
                code="protocol_error",
                http_status=http_status,
                path=path,
                req_id=req_id,
            )
        if status_i is None:
            message = agent_msg or error_info or "响应缺少有效的 status"
            raise QuarkError(
                message,
                code="protocol_error",
                errno=errno_i,
                error_info=error_info,
                agent_msg=agent_msg,
                http_status=http_status,
                path=path,
                req_id=env_req_id,
            )
        if status_i != 0:
            message = (
                agent_msg
                or error_info
                or "请求失败（status=%s, errno=%s）" % (status_i, errno_i)
            )
            _raise(message, http_status)
        if env.get("data") is None:
            if agent_msg or error_info:
                _raise(agent_msg or error_info, http_status)
            raise QuarkError(
                "服务端返回成功状态但缺少 data",
                code="protocol_error",
                status=status_i,
                errno=errno_i,
                http_status=http_status,
                path=path,
                req_id=env_req_id,
            )
        return env

    def _data_request(
        self,
        method: str,
        path: str,
        body: Any = None,
        query: Optional[Mapping[str, Any]] = None,
        *,
        auth: bool = True,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Any:
        env = self._request(
            method, path, body, query, auth=auth, headers=headers
        )
        return env.get("data")

    # -- 文件列举 ----------------------------------------------------------

    def list_children(
        self,
        parent_fid: str = "0",
        size: int = 100,
        cursor: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """列出一个目录的直接子项（单页）。

        Returns
        -------
        dict
            服务端 data 的全部字段（``file_list``、``last_page``、
            ``next_query_cursor`` 等）外加 ``metadata``（含 ``tq_gap``）。
            ``cursor`` 传上一页的 ``next_query_cursor`` 对象（也接受裸 token
            字符串，此时按 version="v1" 组装）。
        """
        if not parent_fid:
            parent_fid = "0"
        parent_fid = str(parent_fid)
        try:
            size_i = int(size)
        except (TypeError, ValueError) as exc:
            raise QuarkError("size 必须是整数", code="invalid_parameter") from exc
        if size_i <= 0:
            size_i = 100

        body: Dict[str, Any] = {"parent_fid": parent_fid, "size": size_i}
        if cursor is not None:
            if isinstance(cursor, Mapping):
                cursor_obj = dict(cursor)
            elif isinstance(cursor, str):
                if not cursor:
                    raise QuarkError("cursor 不能为空字符串", code="invalid_parameter")
                cursor_obj = {"version": "v1", "token": cursor}
            else:
                raise QuarkError(
                    "cursor 必须是 dict 或 token 字符串", code="invalid_parameter"
                )
            if not cursor_obj:
                raise QuarkError("cursor 不能为空", code="invalid_parameter")
            body["query_cursor"] = cursor_obj

        env = self._request("POST", EP_FILE_LIST, body)
        data = env.get("data")
        if not isinstance(data, dict):
            raise QuarkError(
                "file/list 响应 data 不是对象",
                code="protocol_error",
                path=EP_FILE_LIST,
                req_id=_as_text(env.get("req_id")) or None,
            )
        metadata_raw = env.get("metadata")
        if metadata_raw is None:
            metadata: Dict[str, Any] = {}
        elif isinstance(metadata_raw, Mapping):
            metadata = dict(metadata_raw)
        else:
            raise QuarkError(
                "file/list 响应 metadata 不是对象",
                code="protocol_error",
                path=EP_FILE_LIST,
                req_id=_as_text(env.get("req_id")) or None,
            )
        member_hint = env.get("member_hint")
        if member_hint:
            metadata.setdefault("member_hint", member_hint)

        result = dict(data)
        file_list = result.get("file_list")
        if file_list is None:
            file_list = []
        if not isinstance(file_list, list):
            raise QuarkError(
                "file/list 响应 file_list 不是数组",
                code="protocol_error",
                path=EP_FILE_LIST,
                req_id=_as_text(env.get("req_id")) or None,
            )
        if any(not isinstance(item, dict) for item in file_list):
            raise QuarkError(
                "file/list 响应 file_list 含非对象元素",
                code="protocol_error",
                path=EP_FILE_LIST,
                req_id=_as_text(env.get("req_id")) or None,
            )
        result["file_list"] = file_list
        result["last_page"] = bool(result.get("last_page"))
        result.setdefault("next_query_cursor", None)
        result["metadata"] = metadata
        return result

    def list_all(self, parent_fid: str = "0", recursive: bool = False) -> List[Dict[str, Any]]:
        """列出目录全部子项（自动翻页，遵守 tq_gap 与游标协议）。

        ``recursive=True`` 时返回所有层级的条目（目录本身也会返回），每个条目
        在服务端字段之外附加 ``rel_path``（相对 parent 的 POSIX 路径）与
        ``is_dir``（bool）。结果按名称/相对路径确定性排序。游标缺失、重复
        等分页协议错误会抛出 :class:`QuarkError`。
        """
        if not parent_fid:
            parent_fid = "0"
        parent_fid = str(parent_fid)
        result: List[Dict[str, Any]] = []

        def walk(dir_fid: str, prefix: str) -> None:
            items: List[Dict[str, Any]] = []
            cursor: Optional[Mapping[str, Any]] = None
            seen: set = set()
            while True:
                page = self.list_children(dir_fid, size=100, cursor=cursor)
                for raw_item in page.get("file_list") or []:
                    item = dict(raw_item)
                    name = _as_text(item.get("filename")) or _as_text(
                        item.get("fid")
                    )
                    rel_path = "%s/%s" % (prefix, name) if prefix else name
                    if recursive:
                        item["rel_path"] = rel_path
                        item["is_dir"] = _is_dir_item(item)
                    items.append(item)

                if page.get("last_page"):
                    break

                next_cursor = page.get("next_query_cursor")
                if not isinstance(next_cursor, Mapping) or not next_cursor.get("token"):
                    raise QuarkError(
                        "file/list 非末页未返回有效的 next_query_cursor",
                        code="protocol_error",
                        path=EP_FILE_LIST,
                    )
                cursor_key = (
                    _as_text(next_cursor.get("version")),
                    _as_text(next_cursor.get("token")),
                )
                if cursor_key in seen:
                    raise QuarkError(
                        "file/list 分页返回了重复的 next_query_cursor",
                        code="protocol_error",
                        path=EP_FILE_LIST,
                    )
                seen.add(cursor_key)
                cursor = dict(next_cursor)

                gap = _tq_gap_ms(page.get("metadata"))
                if gap > 0:
                    time.sleep(gap / 1000.0)

            result.extend(items)
            if recursive:
                for item in items:
                    if item.get("is_dir"):
                        child_fid = _as_text(item.get("fid"))
                        if not child_fid:
                            raise QuarkError(
                                "目录条目缺少 fid，无法递归列举",
                                code="protocol_error",
                                path=EP_FILE_LIST,
                            )
                        walk(child_fid, item["rel_path"])

        walk(parent_fid, "")

        if recursive:
            result.sort(
                key=lambda it: (
                    _as_text(it.get("rel_path")),
                    _as_text(it.get("fid")),
                )
            )
        else:
            result.sort(
                key=lambda it: (
                    _as_text(it.get("filename")),
                    _as_text(it.get("fid")),
                )
            )
        return result

    def find_child_by_name(self, parent_fid: str, name: str) -> Optional[Dict[str, Any]]:
        """在 parent_fid 的直接子项中按名称查找，找不到返回 None。"""
        if name is None or str(name) == "":
            raise QuarkError("name 不能为空", code="invalid_parameter")
        target = str(name)
        for item in self.list_all(parent_fid, recursive=False):
            if _as_text(item.get("filename")) == target:
                return item
        return None

    # -- 目录 / 移动 -------------------------------------------------------

    def mkdir(self, pdir_fid: str, name: str) -> str:
        """在 pdir_fid 下创建目录，返回目录 fid（服务端幂等）。"""
        if not isinstance(name, str) or not name:
            raise QuarkError("目录名不能为空", code="invalid_parameter")
        parent = str(pdir_fid) if pdir_fid not in (None, "") else "0"
        env = self._request(
            "POST", EP_DIR, {"dir_path": name, "pdir_fid": parent}
        )
        data = env.get("data")
        if not isinstance(data, dict):
            raise QuarkError(
                "dir 响应 data 不是对象",
                code="protocol_error",
                path=EP_DIR,
                req_id=_as_text(env.get("req_id")) or None,
            )
        fid = data.get("fid")
        if not fid:
            raise QuarkError(
                "dir 响应缺少 fid",
                code="protocol_error",
                path=EP_DIR,
                req_id=_as_text(env.get("req_id")) or None,
            )
        return str(fid)

    def move(self, fid_list: Sequence[str], to_pdir_fid: str) -> bool:
        """同步移动目标条目（action_type=1），返回服务端 data.finish。

        服务端偶发转为异步时会返回 False（此时客户端不轮询，调用方需自行
        确认）；其余失败一律抛出异常。单次最多 100 项。
        """
        if not fid_list or isinstance(fid_list, (str, bytes)):
            raise QuarkError("fid_list 不能为空", code="invalid_parameter")
        fids = list(fid_list)
        if any(not isinstance(fid, str) or not fid for fid in fids):
            raise QuarkError("fid_list 含无效 fid", code="invalid_parameter")
        if len(fids) > MAX_SYNC_MOVE_ITEMS:
            raise QuarkError(
                "同步移动单次最多 %d 项" % (MAX_SYNC_MOVE_ITEMS,),
                code="invalid_parameter",
            )
        if to_pdir_fid is None or str(to_pdir_fid) == "":
            raise QuarkError("to_pdir_fid 不能为空", code="invalid_parameter")
        env = self._request(
            "POST",
            EP_FILE_MOVE,
            {
                "fid_list": fids,
                "to_pdir_fid": str(to_pdir_fid),
                "action_type": 1,
            },
        )
        data = env.get("data")
        if not isinstance(data, dict):
            raise QuarkError(
                "file/move 响应 data 不是对象",
                code="protocol_error",
                path=EP_FILE_MOVE,
                req_id=_as_text(env.get("req_id")) or None,
            )
        if "finish" not in data:
            raise QuarkError(
                "file/move 响应缺少 finish",
                code="protocol_error",
                path=EP_FILE_MOVE,
                req_id=_as_text(env.get("req_id")) or None,
            )
        return bool(data.get("finish"))

    # -- 下载 --------------------------------------------------------------

    def get_download_urls(self, fids: Sequence[str]) -> List[Dict[str, Any]]:
        """批量获取下载地址。

        服务端 data 是数组，元素按请求 fids 的索引一一对应（响应中的 fid
        可能被重新编码，调用方应按索引而不是按 fid 匹配）。
        """
        if not fids or isinstance(fids, (str, bytes)):
            raise QuarkError("fids 不能为空", code="invalid_parameter")
        fid_list = list(fids)
        if any(not isinstance(fid, str) or not fid for fid in fid_list):
            raise QuarkError("fids 含无效 fid", code="invalid_parameter")
        env = self._request(
            "POST", EP_MULTI_GET_DOWNLOAD_URL, {"fids": fid_list}
        )
        data = env.get("data")
        if not isinstance(data, list):
            raise QuarkError(
                "multi_get_download_url 响应 data 不是数组",
                code="protocol_error",
                path=EP_MULTI_GET_DOWNLOAD_URL,
                req_id=_as_text(env.get("req_id")) or None,
            )
        if any(not isinstance(item, dict) for item in data):
            raise QuarkError(
                "multi_get_download_url 响应数组含非对象元素",
                code="protocol_error",
                path=EP_MULTI_GET_DOWNLOAD_URL,
                req_id=_as_text(env.get("req_id")) or None,
            )
        return data

    def _get_download_url(self, fid: str) -> str:
        env = self._request("POST", EP_GET_DOWNLOAD_URL, {"fid": fid})
        data = env.get("data")
        if not isinstance(data, dict):
            raise QuarkError(
                "get_download_url 响应 data 不是对象",
                code="protocol_error",
                path=EP_GET_DOWNLOAD_URL,
                req_id=_as_text(env.get("req_id")) or None,
            )
        url = data.get("download_url")
        if not isinstance(url, str) or not url:
            raise QuarkError(
                "服务端未返回 download_url",
                code="protocol_error",
                path=EP_GET_DOWNLOAD_URL,
                req_id=_as_text(env.get("req_id")) or None,
            )
        return url

    @staticmethod
    def _choose_download_dest(dest: str, overwrite: bool) -> str:
        if os.path.exists(dest) and not overwrite:
            directory = os.path.dirname(dest)
            base = os.path.basename(dest)
            stem, ext = os.path.splitext(base)
            index = 1
            while True:
                name = "%s(%d)%s" % (stem, index, ext)
                candidate = os.path.join(directory, name) if directory else name
                if not os.path.exists(candidate):
                    return candidate
                index += 1
        return dest

    def download_file(
        self,
        fid: str,
        dest: str,
        known_size: int = 0,
        overwrite: bool = False,
        progress: Optional[Callable[[int, int], None]] = None,
        download_url: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> str:
        """下载文件到 dest，返回最终本地路径。

        * dest 已存在且 overwrite=False 时自动改名为 ``name(1).ext`` 等。
        * 使用 ``dest + ".quarkpart"`` 作为中间文件；再次调用时依据其大小
          发 Range 续传。已知总大小且残件不小于总大小时删除残件重下。
        * CDN 请求携带 ``Cookie: x_pan_client_id=...; x_pan_access_token=...``。
        * 若服务端忽略 Range 并返回 200，会从 0 重新写入（避免拼接损坏）。
        """
        if not isinstance(fid, str) or not fid:
            raise QuarkError("fid 不能为空", code="invalid_parameter")
        if dest is None:
            raise QuarkError("dest 不能为空", code="invalid_parameter")
        dest_path = os.fspath(dest)
        if not dest_path:
            raise QuarkError("dest 不能为空", code="invalid_parameter")
        try:
            known = int(known_size or 0)
        except (TypeError, ValueError) as exc:
            raise QuarkError("known_size 必须是整数", code="invalid_parameter") from exc
        if known < 0:
            raise QuarkError("known_size 不能为负数", code="invalid_parameter")

        dest_path = self._choose_download_dest(dest_path, bool(overwrite))
        if os.path.isdir(dest_path):
            if overwrite:
                raise QuarkError(
                    "dest 是目录，不能覆盖: %s" % (dest_path,),
                    code="invalid_parameter",
                )
        part_path = dest_path + DOWNLOAD_PART_SUFFIX

        already = 0
        try:
            if os.path.exists(part_path):
                already = int(os.path.getsize(part_path))
        except OSError as exc:
            raise QuarkError(
                "读取下载断点文件失败: %s" % (part_path,), code="file_error"
            ) from exc
        if known > 0 and already >= known:
            # 残件长度不小于已知总大小：不可信，按 Go 驱动语义删掉重下。
            try:
                os.remove(part_path)
            except OSError as exc:
                raise QuarkError(
                    "清理过期下载残件失败: %s" % (part_path,), code="file_error"
                ) from exc
            already = 0

        if download_url:
            url = download_url
            headers = dict(extra_headers or {})
        else:
            url = self._get_download_url(fid)
            access_token = self.ensure_token()
            headers = {
                "Cookie": "x_pan_client_id=%s; x_pan_access_token=%s"
                % (CLIENT_ID, access_token)
            }
            if extra_headers:
                headers.update(dict(extra_headers))
        if already > 0:
            headers["Range"] = "bytes=%d-" % (already,)

        req = urllib.request.Request(
            url, headers=headers, method="GET"
        )
        try:
            resp = self._opener.open(req, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                exc.read()
            except Exception:
                pass
            finally:
                exc.close()
            raise QuarkError(
                "下载失败（HTTP %s）" % (status,),
                code=status,
                http_status=status,
            ) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            raise QuarkError(
                "下载请求失败: %s: %s" % (type(exc).__name__, reason),
                code="network_error",
            ) from exc

        parent_dir = os.path.dirname(dest_path)
        try:
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
        except OSError as exc:
            resp.close()
            raise QuarkError(
                "创建下载目录失败: %s" % (parent_dir,), code="file_error"
            ) from exc

        with resp:
            status = int(getattr(resp, "status", 200))
            # 请求了 Range 但服务端返回 200（或其它非 206）：忽略已有残件，
            # 从零写入，避免把完整内容追加到残件后面。
            if already > 0 and status != 206:
                already = 0
            if already > 0:
                mode = "ab"
            else:
                mode = "wb"

            total = known if known > 0 else 0
            if total <= 0:
                content_range = resp.headers.get("Content-Range")
                if content_range and "/" in content_range:
                    tail = content_range.rsplit("/", 1)[1].strip()
                    if tail.isdigit():
                        total = int(tail)
                if total <= 0:
                    content_length = resp.headers.get("Content-Length")
                    length_i = _as_int(content_length)
                    if length_i is not None and length_i > 0:
                        total = already + length_i

            part_file = None
            try:
                part_file = open(part_path, mode)
            except OSError as exc:
                raise QuarkError(
                    "打开下载临时文件失败: %s" % (part_path,), code="file_error"
                ) from exc
            written = already
            try:
                if progress is not None:
                    progress(written, total)
                while True:
                    chunk = resp.read(512 * 1024)
                    if not chunk:
                        break
                    part_file.write(chunk)
                    written += len(chunk)
                    if progress is not None:
                        progress(written, total)
            except QuarkError:
                raise
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                reason = getattr(exc, "reason", exc)
                raise QuarkError(
                    "下载中断: %s: %s" % (type(exc).__name__, reason),
                    code="network_error",
                ) from exc
            finally:
                part_file.close()

        try:
            os.replace(part_path, dest_path)
        except OSError as exc:
            raise QuarkError(
                "下载完成但重命名失败: %s" % (dest_path,), code="file_error"
            ) from exc
        return dest_path

    # -- 上传 --------------------------------------------------------------

    @staticmethod
    def _read_part_bytes(local_path: str, offset: int, length: int) -> bytes:
        try:
            with open(local_path, "rb") as fh:
                fh.seek(offset)
                data = fh.read(length)
        except OSError as exc:
            raise QuarkError(
                "读取上传分片失败: %s" % (local_path,), code="file_error"
            ) from exc
        if len(data) != length:
            raise QuarkError(
                "读取上传分片时本地文件长度发生变化", code="file_error"
            )
        return data

    def _put_part(self, url: str, headers: Mapping[str, str], data: bytes) -> None:
        """把一个分片直传到服务端下发的 upload_url（不经过 API 包络）。"""
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise QuarkError("上传分片地址无效", code="protocol_error")
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query

        conn = None
        status = None
        try:
            if scheme == "https":
                conn = http.client.HTTPSConnection(
                    parsed.hostname,
                    parsed.port,
                    timeout=self._timeout,
                    context=self._ssl_context,
                )
            else:
                conn = http.client.HTTPConnection(
                    parsed.hostname, parsed.port, timeout=self._timeout
                )
            conn.request("PUT", target, body=data, headers=dict(headers))
            response = conn.getresponse()
            response.read()
            status = int(response.status)
        except (OSError, http.client.HTTPException) as exc:
            raise QuarkError(
                "分片上传请求失败: %s: %s" % (type(exc).__name__, exc),
                code="network_error",
            ) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if status is None or not (200 <= status < 300):
            raise QuarkError(
                "分片上传失败（HTTP %s）" % (status,),
                code=status,
                http_status=status,
            )

    def _upload_part_with_retry(
        self,
        local_path: str,
        part: Mapping[str, int],
        offset: int,
        url: str,
        signature: str,
        common_headers: Mapping[str, str],
    ) -> None:
        headers: Dict[str, str] = {
            str(key): str(value) for key, value in common_headers.items()
        }
        if signature:
            headers["Authorization"] = signature
        data = self._read_part_bytes(local_path, offset, int(part["part_size"]))

        last_error: Optional[QuarkError] = None
        for attempt in range(PART_RETRIES):
            if attempt > 0:
                time.sleep(PART_RETRY_BACKOFF_S)
            try:
                self._put_part(url, headers, data)
                return
            except QuarkError as exc:
                # 429 一律不重试。
                if exc.http_status == 429:
                    raise
                last_error = exc
        if last_error is not None:
            raise last_error

    def _parse_upload_urls(
        self, data: Any
    ) -> Dict[int, Tuple[str, str]]:
        if not isinstance(data, dict):
            raise QuarkError(
                "get_upload_urls 响应 data 不是对象",
                code="protocol_error",
                path=EP_GET_UPLOAD_URLS,
            )
        upload_urls = data.get("upload_urls")
        if not isinstance(upload_urls, list):
            raise QuarkError(
                "get_upload_urls 响应缺少 upload_urls 数组",
                code="protocol_error",
                path=EP_GET_UPLOAD_URLS,
            )
        result: Dict[int, Tuple[str, str]] = {}
        for item in upload_urls:
            if not isinstance(item, Mapping):
                raise QuarkError(
                    "get_upload_urls 响应含非对象分片",
                    code="protocol_error",
                    path=EP_GET_UPLOAD_URLS,
                )
            part_number = _as_int(item.get("part_number"))
            upload_url = item.get("upload_url")
            if (
                part_number is None
                or not isinstance(upload_url, str)
                or not upload_url
            ):
                raise QuarkError(
                    "get_upload_urls 响应含无效分片地址",
                    code="protocol_error",
                    path=EP_GET_UPLOAD_URLS,
                )
            signature = ""
            sig_info = item.get("signature_info")
            if isinstance(sig_info, Mapping):
                sig_value = sig_info.get("signature")
                if isinstance(sig_value, str):
                    signature = sig_value
            result[part_number] = (upload_url, signature)
        return result

    def upload_file(
        self,
        local_path: str,
        pdir_fid: str,
        file_name: Optional[str] = None,
        progress: Optional[Callable[[int, int], None]] = None,
        hashes: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """上传单个文件到 pdir_fid（不做覆盖/重命名编排）。

        Parameters
        ----------
        local_path:
            本地文件。
        pdir_fid:
            目标目录 fid；空字符串视为根目录 ``"0"``。
        file_name:
            远端文件名；默认取本地文件名。
        progress:
            可选进度回调 ``(done_bytes, total_bytes)``；仅按已完成分片上报。
        hashes:
            可选 ``{"sha1", "md5", "size"}``（如来自 :func:`file_hashes`），
            传入后不再重复计算 SHA1/MD5；若给出 size 必须与本地文件一致。

        Returns
        -------
        dict
            ``{"fid", "instant", "size", "sha1", "md5"}``。``instant`` 为
            True 表示 upload_pre 直接秒传完成。
        """
        if local_path is None:
            raise QuarkError("local_path 不能为空", code="invalid_parameter")
        local = os.fspath(local_path)
        try:
            st = os.stat(local)
        except OSError as exc:
            raise QuarkError(
                "本地文件不存在或不可访问: %s" % (local,), code="file_error"
            ) from exc
        if not _stat.S_ISREG(st.st_mode):
            raise QuarkError(
                "local_path 必须是普通文件: %s" % (local,), code="file_error"
            )
        actual_size = int(st.st_size)

        if hashes is not None:
            if not isinstance(hashes, Mapping):
                raise QuarkError("hashes 必须是 dict", code="invalid_parameter")
            sha1 = hashes.get("sha1")
            md5 = hashes.get("md5")
            if (
                not isinstance(sha1, str)
                or not sha1
                or not isinstance(md5, str)
                or not md5
            ):
                raise QuarkError(
                    "hashes 必须包含非空 sha1 与 md5", code="invalid_parameter"
                )
            if hashes.get("size") is not None:
                provided_size = _as_int(hashes.get("size"))
                if provided_size is None or provided_size != actual_size:
                    raise QuarkError(
                        "hashes.size 与本地文件大小不一致",
                        code="invalid_parameter",
                    )
            sha1 = sha1.lower()
            md5 = md5.lower()
            size = actual_size
        else:
            computed = file_hashes(local)
            sha1 = computed["sha1"]
            md5 = computed["md5"]
            size = int(computed["size"])

        try:
            mtime_ms = int(os.stat(local).st_mtime_ns // 1_000_000)
        except OSError as exc:
            raise QuarkError(
                "读取本地文件时间失败: %s" % (local,), code="file_error"
            ) from exc

        if file_name is not None and str(file_name) != "":
            remote_name = str(file_name)
        else:
            remote_name = os.path.basename(local)
        if not remote_name:
            raise QuarkError("file_name 不能为空", code="invalid_parameter")
        pdir = str(pdir_fid) if pdir_fid not in (None, "") else "0"
        format_type = (
            mimetypes.guess_type(remote_name)[0] or "application/octet-stream"
        )

        # 先生成 upload_pre 的签名头：证明码必须以该请求实际携带的
        # x-pan-token 为材料（Go 驱动 transfer/hash.go 的 ProofCodes 语义）。
        _stage("upload_file start: %.1f MB name=%s" % (
            size / 1048576.0, remote_name))
        pre_headers = sign_headers(
            "POST", EP_UPLOAD_PRE, agent_id=self._agent_id
        )
        with self._lock:
            user_id = _as_text(self._tokens.get("user_id"))
            upload_device_id = self._upload_device_id_locked()
        pre_body: Dict[str, Any] = {
            "file_name": remote_name,
            "size": size,
            "sha1": sha1,
            "md5": md5,
            "pdir_fid": pdir,
            "format_type": format_type,
            "l_created_at": mtime_ms,
            "l_updated_at": mtime_ms,
            "l_shot_at": mtime_ms,
            "same_path_file_reuse": True,
            "parallel_upload": True,
            "hash_update": False,
            "device_id": upload_device_id,
            "device_name": self._device_name,
            "agent_id": self._agent_id,
            "part_info_list": [{"part_number": 1, "part_size": size}],
        }
        if user_id:
            try:
                with open(local, "rb") as fh:
                    seed1, seed2, code1, code2 = proof_codes(
                        fh, size, user_id, pre_headers["x-pan-token"]
                    )
            except OSError as exc:
                raise QuarkError(
                    "读取本地文件失败: %s" % (local,), code="file_error"
                ) from exc
            pre_body["proof_version"] = "v1"
            pre_body["proof_seed1"] = seed1
            pre_body["proof_seed2"] = seed2
            if code1:
                pre_body["proof_code1"] = code1
            if code2:
                pre_body["proof_code2"] = code2

        if progress is not None:
            progress(0, size)

        pre_env = self._request(
            "POST", EP_UPLOAD_PRE, pre_body, auth=True, headers=pre_headers
        )
        pre_data = pre_env.get("data")
        pre_req_id = _as_text(pre_env.get("req_id")) or None
        if not isinstance(pre_data, dict):
            raise QuarkError(
                "upload_pre 响应 data 不是对象",
                code="protocol_error",
                path=EP_UPLOAD_PRE,
                req_id=pre_req_id,
            )
        pre_fid = _as_text(pre_data.get("fid"))
        if pre_data.get("finish") and pre_fid:
            if progress is not None:
                progress(size, size)
            return {
                "fid": pre_fid,
                "instant": True,
                "size": size,
                "sha1": sha1,
                "md5": md5,
            }

        task_id = _as_text(pre_data.get("task_id"))
        if not task_id:
            raise QuarkError(
                "upload_pre 未返回 task_id（且不是秒传）",
                code="protocol_error",
                path=EP_UPLOAD_PRE,
                req_id=pre_req_id,
            )

        part_size = _as_int(pre_data.get("part_size")) or 0
        if part_size <= 0:
            part_size = DEFAULT_PART_SIZE
        if part_size > MAX_PART_SIZE:
            part_size = MAX_PART_SIZE
        parts = _build_parts(size, part_size)
        # QUARK-PART-LIST-20261219：分片数超服务端上限时自动放大 part_size 重切
        # （列表自带的 part_size 服务端接受，见 diag2 实测32MB/130片 OK）。
        if len(parts) > _PART_LIST_SAFE:
            new_ps = min(MAX_PART_SIZE,
                         max(part_size, -(-size // _PART_LIST_SAFE)))
            new_ps = (new_ps + 0xFFFFF) & ~0xFFFFF        # 向上取整到 1MB
            if new_ps > part_size:
                part_size = new_ps
                parts = _build_parts(size, part_size)
                _stage("part_size raised to %d -> %d parts (part list limit)" % (
                    part_size, len(parts)))
        _stage("upload_pre ok: instant=%s task_id=%s part_size=%d parts=%d" % (
            bool(pre_data.get("finish")), bool(task_id), part_size, len(parts)))

        urls_parts: List[Dict[str, Any]] = [dict(p) for p in parts]
        if len(urls_parts) > 1:
            # Multi-part get_upload_urls must carry the SHA1 chaining state of
            # all preceding bytes on every part after the first
            # (parallel_sha1_ctx {part_offset, h[5]}); without it Quark rejects
            # with 43001 "ccp error" (verified 2026-12-18, single-part is fine).
            _stage("sha1_states start: %d offsets, %.1f MB" % (
                len(urls_parts) - 1, size / 1048576.0))
            states_ok = False
            try:
                states = _sha1_states_at(
                    local,
                    [(p["part_number"] - 1) * part_size for p in urls_parts
                     if p["part_number"] > 1])
                for p in urls_parts:
                    if p["part_number"] <= 1:
                        continue
                    off = (p["part_number"] - 1) * part_size
                    st = states.get(off)
                    if st is not None:
                        p["parallel_sha1_ctx"] = {"part_offset": off, "h": st}
                states_ok = True
            except Exception:
                pass  # plain parts; server will re-raise if ctx was required
            _stage("sha1_states %s" % ("done" if states_ok else "skipped(error)"))

        _stage("get_upload_urls start: %d parts" % len(urls_parts))
        urls_env = self._request(
            "POST",
            EP_GET_UPLOAD_URLS,
            {"task_id": task_id, "part_info_list": urls_parts},
        )
        urls_data = urls_env.get("data")
        urls_req_id = _as_text(urls_env.get("req_id")) or None
        url_map = self._parse_upload_urls(urls_data)
        _stage("get_upload_urls ok: %d urls" % len(url_map))

        common_headers_raw: Any = None
        if isinstance(urls_data, Mapping):
            common_headers_raw = urls_data.get("common_headers")
        if common_headers_raw is None:
            common_headers_raw = pre_data.get("common_headers")
        if common_headers_raw is None:
            common_headers_raw = {}
        if not isinstance(common_headers_raw, Mapping):
            raise QuarkError(
                "common_headers 不是对象",
                code="protocol_error",
                path=EP_GET_UPLOAD_URLS,
                req_id=urls_req_id,
            )
        common_headers = {
            str(key): str(value) for key, value in common_headers_raw.items()
        }

        offsets: Dict[int, int] = {}
        offset = 0
        for part in parts:
            number = int(part["part_number"])
            offsets[number] = offset
            offset += int(part["part_size"])
            if number not in url_map:
                raise QuarkError(
                    "服务端未返回分片 %d 的上传地址" % (number,),
                    code="protocol_error",
                    path=EP_GET_UPLOAD_URLS,
                    req_id=urls_req_id,
                )

        completed = 0
        upload_errors: List[QuarkError] = []
        _stage("parts start: %d parts, workers=%d" % (
            len(parts), PART_CONCURRENCY))
        with ThreadPoolExecutor(max_workers=PART_CONCURRENCY) as executor:
            futures = {}
            for part in parts:
                number = int(part["part_number"])
                upload_url, signature = url_map[number]
                future = executor.submit(
                    self._upload_part_with_retry,
                    local,
                    part,
                    offsets[number],
                    upload_url,
                    signature,
                    common_headers,
                )
                futures[future] = part
            for future in as_completed(futures):
                part = futures[future]
                try:
                    future.result()
                except QuarkError as exc:
                    upload_errors.append(exc)
                else:
                    completed += int(part["part_size"])
                    if progress is not None:
                        progress(completed, size)
        if upload_errors:
            raise upload_errors[0]
        _stage("parts done: %.1f MB" % (completed / 1048576.0))

        # 哈希上报（官方流程在 finish 前）；随后 finish。
        def report_hash() -> None:
            self._request(
                "POST",
                EP_UPDATE_HASH,
                {"task_id": task_id, "sha1": sha1, "md5": md5},
            )

        def finish_upload() -> Dict[str, Any]:
            env = self._request(
                "POST",
                EP_UPLOAD_FINISH,
                {"task_id": task_id, "part_info_list": parts},
            )
            data = env.get("data")
            if not isinstance(data, dict):
                raise QuarkError(
                    "upload_finish 响应 data 不是对象",
                    code="protocol_error",
                    path=EP_UPLOAD_FINISH,
                    req_id=_as_text(env.get("req_id")) or None,
                )
            if not data.get("finish"):
                raise QuarkError(
                    "服务端未确认上传完成（finish=false）",
                    code="protocol_error",
                    path=EP_UPLOAD_FINISH,
                    req_id=_as_text(env.get("req_id")) or None,
                )
            return data

        report_hash()
        try:
            finish_data = finish_upload()
        except QuarkError as exc:
            if exc.errno == 43009 or exc.code == 43009:
                # 哈希索引未就绪：重报哈希后重试 finish 一次（Go 驱动语义）。
                report_hash()
                finish_data = finish_upload()
            else:
                raise

        final_fid = _as_text(finish_data.get("fid")) or pre_fid
        if not final_fid:
            raise QuarkError(
                "upload_finish 未返回 fid",
                code="protocol_error",
                path=EP_UPLOAD_FINISH,
            )
        _stage("upload finish ok: fid=%s" % final_fid)
        return {
            "fid": final_fid,
            "instant": False,
            "size": size,
            "sha1": sha1,
            "md5": md5,
        }

    # -- 分享 / 账号 -------------------------------------------------------

    def share_create(
        self,
        fid_list: Sequence[str],
        title: Optional[str] = None,
        url_type: int = 2,
        expired_type: int = 2,
    ) -> Dict[str, Any]:
        """创建分享链接，返回含 share_id/share_url/passcode 的 data dict。"""
        if not fid_list or isinstance(fid_list, (str, bytes)):
            raise QuarkError("fid_list 不能为空", code="invalid_parameter")
        fids = list(fid_list)
        if any(not isinstance(fid, str) or not fid for fid in fids):
            raise QuarkError("fid_list 含无效 fid", code="invalid_parameter")
        try:
            url_type_i = int(url_type)
            expired_type_i = int(expired_type)
        except (TypeError, ValueError) as exc:
            raise QuarkError(
                "url_type / expired_type 必须是整数", code="invalid_parameter"
            ) from exc
        if url_type_i not in (1, 2):
            raise QuarkError(
                "url_type 仅支持 1(公开)/2(私密)", code="invalid_parameter"
            )
        if not 1 <= expired_type_i <= 7:
            raise QuarkError(
                "expired_type 仅支持 1-7", code="invalid_parameter"
            )
        env = self._request(
            "POST",
            EP_SHARE_CREATE,
            {
                "fid_list": fids,
                "title": "" if title is None else str(title),
                "url_type": url_type_i,
                "expired_type": expired_type_i,
            },
        )
        data = env.get("data")
        if not isinstance(data, dict):
            raise QuarkError(
                "share/create 响应 data 不是对象",
                code="protocol_error",
                path=EP_SHARE_CREATE,
                req_id=_as_text(env.get("req_id")) or None,
            )
        return data

    def user_info(self) -> Dict[str, Any]:
        """查询当前账号用户信息（GET /open/v1/user/info）。"""
        env = self._request("GET", EP_USER_INFO)
        data = env.get("data")
        if not isinstance(data, dict):
            raise QuarkError(
                "user/info 响应 data 不是对象",
                code="protocol_error",
                path=EP_USER_INFO,
                req_id=_as_text(env.get("req_id")) or None,
            )
        return data

    def vip_info(self) -> Dict[str, Any]:
        """查询会员与容量信息（GET /open/v1/user/get_vip_info）。"""
        env = self._request("GET", EP_VIP_INFO)
        data = env.get("data")
        if not isinstance(data, dict):
            raise QuarkError(
                "user/get_vip_info 响应 data 不是对象",
                code="protocol_error",
                path=EP_VIP_INFO,
                req_id=_as_text(env.get("req_id")) or None,
            )
        return data


__all__ = [
    "BASE",
    "CLIENT_ID",
    "SIGN_KEY",
    "DEFAULT_AGENT_ID",
    "QuarkError",
    "QuarkClient",
    "sign",
    "sign_headers",
    "file_hashes",
    "proof_seed1",
    "proof_seed2",
    "proof_codes",
]
