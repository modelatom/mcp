# -*- coding: utf-8 -*-
"""ModelAtom MCP Server —— 自动选路（局域网 → ZeroTier → 临时 SSH 通道）

设计（2026-12-13 晚，用户定稿）
  · MCP 只暴露命令/文件工具，内部不关心"路"是什么
  · 正常路径：局域网 LAN → ZeroTier，自动探测、自动直连（0 阿里云流量）
  · 兜底：LAN/ZT 都不通时，主动向中间服务申请「临时 SSH 通道」
         —— 只能 5 分钟、限量 500MB，过期/超量即断，之后必须回到 ZT 路径
  · 客户端绝不自己走 FRPS；FRPS 只作为临时通道的底层承载，由中间服务控制
  · 协议：MCP stdio（每行一条 JSON-RPC 2.0）

工具
  list_hosts()                          列出机器 + 候选路径 + 临时通道是否可用
  route_probe(host)                     探测当前走哪条路（lan/zt/public）
  ssh_exec(host, command, timeout_s)    执行命令
  put_file(host, local, remote)         上传（SFTP，返回 MB/s）
  get_file(host, remote, local)         下载（SFTP，返回 MB/s）
  ls(host, path)                        列目录
  temp_channel(host)                    手动查看/申请临时通道状态
  project_submit(host, root, ...)       提交项目进展/规划/文件说明 → <root>/_collab/entries/<id>.md
  project_pull(host, root, since, limit)拉取项目记录（时间倒序，可增量）
  project_view(host, root, id)          查看一条项目记录的完整 Markdown

v1.9.0 新增（同一账号密码登录；平台会话与中间服务会话一起拿）：
  collab_*    项目协作 v1.2（建组/项目/邀请/任务/评审/提交/算力审批/事件 等）
  console_*   网页控制台动作（审批、组与网络、节点与 SSH、任务派发、会话、运行概览）
              + console_api（网页同款 /plat/*、/api/* 接口，写操作 confirm=true）

v1.9.1 跟随平台协作 v1.4：collab_tools 37 个（新增 plan/create_stage/approve_stage/
  plan_task/close_project/resources/compute_result），工具总数 86。
"""
import ast
import datetime
import json
import os
import re
import socket
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

import quark_transfer

try:
    import collab_tools as _collab_bridge   # COLLAB-20261226：专家项目协作工具（可选模块）
except Exception:  # pragma: no cover - 模块缺失时只是不注册协作工具
    _collab_bridge = None

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "config.json")
# 随包分发的 MCP 专用密钥（用户无需自己配密钥）
BUNDLED_KEY = os.path.join(HERE, "keys", "mcp_id_ed25519")

# SSH-CONC-20261221(C)：ZT 首包常要对端发现/打洞，1秒经常误判“不可达”
# → 降级临时通道 → 撞网关单会话限制。zt 放宽到3秒。
PROBE_TIMEOUTS = {"lan": 300, "zt": 3000, "public": 1500}
ROUTE_CACHE_TTL = 300           # 秒
TEMP_MIN_INTERVAL_S = 600       # 同一目标两次临时通道申请的最小间隔
TEMP_DEFAULT_TTL = 300          # 5 分钟
TEMP_DEFAULT_BYTES = 500 * 1024 * 1024  # 500MB
# >100MB 文件只允许 ZT 节点文件服务 / 直连 SSH，不走任何中继
# （中间服务临时通道 / MIO 等）——2026-12-18 用户策略。
DIRECT_ONLY_MAX = 100 * 1024 * 1024

_route_cache = {}   # host -> (route, addr, port, ts)
_temp_cache = {}    # host -> {sid, host, port, user, password, expires_at, bytes_limit, used}
_temp_last_ask = {} # host -> ts
_ready = {}         # 初始化时的自检结果（ZeroTier 状态等）

DEFAULT_ZT_CLI = r"C:\Program Files (x86)\ZeroTier\One\zerotier-cli.bat"


def _log(msg):
    sys.stderr.write("[bib-mcp] %s\n" % msg)
    sys.stderr.flush()


def load_config():
    path = os.environ.get("MODELATOM_MCP_CONFIG") or DEFAULT_CONFIG
    with open(path, "r", encoding="utf-8-sig") as f:
        cfg = json.load(f)
    cfg["_config_path"] = os.path.abspath(path)
    return cfg


def _tcp_alive(host, port, timeout_ms):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout_ms / 1000.0)
    try:
        return s.connect_ex((host, port)) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


class Unreachable(Exception):
    pass


def resolve_direct(cfg, host_name, use_cache=True):
    """只探测 LAN → ZT → public（不碰临时通道）。返回 (route, addr, port)。"""
    host = (cfg.get("hosts") or {}).get(host_name)
    if not host:
        raise KeyError("unknown host: %s" % host_name)

    if use_cache:
        cached = _route_cache.get(host_name)
        if cached and time.time() - cached[3] < ROUTE_CACHE_TTL:
            return cached[0], cached[1], cached[2]

    candidates = []
    if host.get("lan"):
        candidates.append(("lan", host["lan"]))
    if host.get("zt"):
        candidates.append(("zt", host["zt"]))
    if host.get("public"):
        candidates.append(("public", host["public"]))

    port = int(host.get("port", 22))
    for route, target in candidates:
        # SSH-CONC-20261221(C)：zt 探测重试3次（首包发现延迟），其余1次。
        tries = 3 if route == "zt" else 1
        ok = False
        for attempt in range(tries):
            ok = _tcp_alive(target, port, PROBE_TIMEOUTS.get(route, 1000))
            _log("probe %s -> %s:%s = %s (try %d/%d)" % (route, target, port, ok, attempt + 1, tries))
            if ok:
                break
            if attempt + 1 < tries:
                time.sleep(0.5)
        if ok:
            _route_cache[host_name] = (route, target, port, time.time())
            return route, target, port

    raise Unreachable("host %s 直连不可达（LAN/ZT/public 全部失败）" % host_name)


# ---------------------------------------------------------------------------
# 临时 SSH 通道（向中间服务申请，5 分钟 / 500MB）
# ---------------------------------------------------------------------------

def _http_json(url, token, body=None, timeout=15, insecure_tls=True):
    import urllib.request
    import urllib.error
    import ssl
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    ctx = ssl._create_unverified_context() if (insecure_tls and url.startswith("https")) else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read(500).decode("utf-8", "replace"))
        except Exception:
            return e.code, {"error": "http_%d" % e.code}
    except Exception as e:
        return 0, {"error": str(e)[:200]}


def request_temp(cfg, host_name, reason=""):
    """向中间服务申请临时 SSH 通道，返回 session dict。"""
    api = cfg.get("temp_api") or {}
    base = (api.get("base") or "").rstrip("/")
    token = api.get("token") or ""
    if not base or not token:
        raise RuntimeError("未配置 temp_api（中间服务临时通道），无法降级")

    last = _temp_last_ask.get(host_name, 0)
    if time.time() - last < TEMP_MIN_INTERVAL_S:
        raise RuntimeError("临时通道申请过于频繁（10 分钟内只能申请一次），请稍后再试")

    body = {"requester": api.get("requester", "bib-mcp"),
            "target": host_name,
            "ttl_s": int(api.get("ttl_s") or TEMP_DEFAULT_TTL),
            "bytes_limit": int(api.get("bytes_limit") or TEMP_DEFAULT_BYTES),
            "reason": reason}
    st, j = _http_json(base + "/api/ssh/temp", token, body,
                       insecure_tls=bool(api.get("insecure_tls", True)))
    _temp_last_ask[host_name] = time.time()
    if st != 200 or not j.get("ok"):
        raise RuntimeError("临时通道申请失败: HTTP %s %s" % (st, json.dumps(j, ensure_ascii=False)[:200]))

    sess = {
        "sid": j.get("session_id") or j.get("sid"),
        "host": j.get("host"),
        "port": int(j.get("port")),        "user": j.get("user"),
        "password": j.get("password") or "",
        "key_file": j.get("key_file") or "",
        "expires_at": float(j.get("expires_at") or (time.time() + int(j.get("ttl_s") or TEMP_DEFAULT_TTL))),
        "bytes_limit": int(j.get("bytes_limit") or TEMP_DEFAULT_BYTES),
        "used": 0,
    }
    _temp_cache[host_name] = sess
    # 网关若返回 0.0.0.0/空，用 temp_api 的 base 主机名兜底
    if not sess["host"] or sess["host"] in ("0.0.0.0", "::", "localhost", "127.0.0.1"):
        from urllib.parse import urlparse
        sess["host"] = urlparse(base).hostname or sess["host"]
        _temp_cache[host_name] = sess
    _log("temp channel for %s: %s:%s user=%s ttl=%ss limit=%dMB" % (
        host_name, sess["host"], sess["port"], sess["user"],
        int(sess["expires_at"] - time.time()), sess["bytes_limit"] // 2**20))
    return sess


def get_temp(cfg, host_name):
    sess = _temp_cache.get(host_name)
    if sess and time.time() < sess["expires_at"] and sess["used"] < sess["bytes_limit"]:
        return sess
    if sess:
        _log("temp channel expired/quota reached for %s, dropping" % host_name)
        _temp_cache.pop(host_name, None)
    return request_temp(cfg, host_name)


def drop_temp(host_name):
    _temp_cache.pop(host_name, None)


# ---------------------------------------------------------------------------
# 连接
# ---------------------------------------------------------------------------

def _expand(p):
    if not p:
        return p
    p = os.path.expandvars(os.path.expanduser(p))
    if not os.path.isabs(p):
        p = os.path.join(HERE, p)
    return p


def _resolve_key(cfg, host):
    """密钥查找顺序：host.key_file → cfg.key_file → 随包密钥。"""
    for cand in (host.get("key_file"), cfg.get("key_file")):
        if cand:
            p = _expand(cand)
            if p and os.path.isfile(p):
                return p
    if os.path.isfile(BUNDLED_KEY):
        return BUNDLED_KEY
    return ""


# ---------------------------------------------------------------------------
# ZeroTier 自检（初始化时自动完成，用户只需装好 ZeroTier）
# ---------------------------------------------------------------------------

def _run_quiet(cmd, timeout=20):
    import subprocess
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="gbk", errors="replace")
        return ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        return "ERR: %s" % e


def zt_state(cfg, auto_join=True):
    zt = cfg.get("zerotier") or {}
    nwid = (zt.get("network_id") or "").strip()
    cli = _expand(zt.get("cli") or DEFAULT_ZT_CLI)
    st = {"installed": False, "network_id": nwid, "joined": False, "status": "",
          "ip": "", "node_id": "", "detail": ""}
    if not cli or not os.path.isfile(cli):
        st["detail"] = "未检测到 ZeroTier 客户端，请先安装 ZeroTier One"
        return st

    st["installed"] = True
    info = _run_quiet([cli, "info"])
    parts = info.split()
    if len(parts) >= 4 and parts[0] == "200":
        st["node_id"] = parts[2]
    else:
        # CLI 需要管理员权限（authtoken）；改用连通性判断网络是否可用
        reachable = False
        for name, h in (cfg.get("hosts") or {}).items():
            ztip = h.get("zt")
            if not ztip:
                continue
            port = int(h.get("port", 22))
            if _tcp_alive(ztip, port, 1200):
                reachable = True
                st["reachable_via"] = "%s(%s)" % (name, ztip)
                break
        st["reachable"] = reachable
        st["joined"] = reachable
        st["detail"] = ("ZeroTier 客户端已安装；CLI 需管理员权限查看详情，"
                        "网络连通性：%s" % ("可用（%s）" % st.get("reachable_via", "") if reachable
                                          else "不可用（请以管理员运行一次 MCP 自动加入网络）"))
        return st

    nets = _run_quiet([cli, "listnetworks"])
    line = ""
    for ln in nets.splitlines():
        if nwid and nwid in ln:
            line = ln
            break
    if not line:
        if nwid and auto_join:
            out = _run_quiet([cli, "join", nwid], timeout=25)
            st["detail"] = "已尝试加入网络: %s" % out[:80]
            nets = _run_quiet([cli, "listnetworks"])
            for ln in nets.splitlines():
                if nwid in ln:
                    line = ln
                    break
        if not line:
            st["detail"] = st["detail"] or "尚未加入网络（或以管理员身份运行一次以自动加入）"
            return st

    toks = line.split()
    try:
        idx = toks.index(nwid)
        st["status"] = toks[idx + 3] if len(toks) > idx + 3 else ""
        if len(toks) > idx + 6:
            st["ip"] = toks[idx + 6].split("/")[0]
    except ValueError:
        pass
    st["joined"] = st["status"] == "OK"
    if not st["joined"]:
        st["detail"] = "网络状态 %s（需要在 ZeroTier 控制台授权本设备）" % (st["status"] or "?")
    return st


def ensure_ready(cfg):
    """MCP 初始化时调用：确认 ZeroTier 就绪、网络已加入、密钥可用。"""
    global _ready
    zt = zt_state(cfg)
    key = _resolve_key(cfg, {})
    _ready = {"zerotier": zt,
              "key": {"path": key, "present": bool(key and os.path.isfile(key))},
              "hosts": sorted((cfg.get("hosts") or {}).keys())}
    _log("ready: zt installed=%s joined=%s ip=%s | key=%s | hosts=%s" % (
        zt["installed"], zt["joined"], zt["ip"] or "-", bool(key), _ready["hosts"]))
    return _ready


def _paramiko_connect(addr, port, user, cfg, host=None, password="", key_file=""):
    import paramiko
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs = {
        "hostname": addr, "port": port, "username": user,
        "timeout": int(cfg.get("connect_timeout_s", 12)),
        "banner_timeout": 20, "auth_timeout": 20,
        "allow_agent": bool(cfg.get("allow_agent", False)),
        "look_for_keys": False,
    }
    host = host or {}
    key = _resolve_key(cfg, host) if not key_file else _expand(key_file)
    if key and os.path.isfile(key):
        kwargs["key_filename"] = key
        pw = password or host.get("password") or cfg.get("default_password", "")
        if pw:
            kwargs["password"] = pw
    elif password or host.get("password") or cfg.get("default_password"):
        kwargs["password"] = password or host.get("password") or cfg.get("default_password", "")
        kwargs["look_for_keys"] = True
    else:
        kwargs["look_for_keys"] = True
    c.connect(**kwargs)
    return c


def _connect(cfg, host_name):
    """返回 (client, route, addr, port, temp_session_or_None)。

    直连失败不再只指“TCP 连不上”：ZT 端口常在但 SSH 握手超时/重置时也会
    降级到临时通道。主机可设置 ``prefer_temp`` / ``temp_only``；认证失败绝不
    冒用临时通道，避免掩盖密钥或账号问题。
    """
    import paramiko
    host = cfg["hosts"][host_name]
    user = host.get("user") or cfg.get("default_user", "atomops")

    def temp_connect():
        sess = get_temp(cfg, host_name)
        addr, port = sess["host"], sess["port"]
        tuser = sess.get("user") or user
        _log("connect %s via temp -> %s:%s user=%s" % (host_name, addr, port, tuser))
        c = _paramiko_connect(addr, port, tuser, cfg, host=host,
                              password=sess.get("password") or "",
                              key_file=sess.get("key_file") or "")
        return c, "temp", addr, port, sess

    prefer = bool(host.get("prefer_temp"))
    temp_only = bool(host.get("temp_only"))
    if prefer or temp_only:
        try:
            return temp_connect()
        except paramiko.AuthenticationException:
            raise
        except Exception as e:
            _log("temp connect failed for %s: %r" % (host_name, e))
            if temp_only:
                raise

    # 1) 直连：LAN / ZT / public
    try:
        route, addr, port = resolve_direct(cfg, host_name)
        _log("connect %s via %s -> %s:%s user=%s" % (host_name, route, addr, port, user))
        c = _paramiko_connect(addr, port, user, cfg, host=host)
        return c, route, addr, port, None
    except Unreachable as e:
        _log(str(e))
    except paramiko.AuthenticationException:
        raise
    except Exception as e:
        _log("direct connect failed for %s: %r" % (host_name, e))
        if temp_only:
            raise

    # 2) 兜底：临时 SSH 通道（中间服务发放，5 分钟 / 500MB）
    return temp_connect()


def _charge_bytes(sess, n):
    if not sess:
        return
    sess["used"] += int(n)
    if sess["used"] >= sess["bytes_limit"]:
        _log("temp channel quota reached (%d/%d bytes)" % (sess["used"], sess["bytes_limit"]))


# ---------------------------------------------------------------------------
# 数据通道：节点内置 HTTP 文件服务（只绑 ZT 网卡；SSH 仅维护用）
# ---------------------------------------------------------------------------

def file_service(cfg, host_name):
    host = (cfg.get("hosts") or {}).get(host_name) or {}
    port = int(host.get("file_port") or cfg.get("file_port") or 0)
    token = host.get("file_token") or cfg.get("file_token") or ""
    if not port or not token:
        return None
    addrs = []
    for k in ("zt", "lan", "public"):
        if host.get(k):
            addrs.append(host[k])
    if not addrs:
        return None
    return {"port": port, "token": token, "addrs": addrs}


def _http_put(fs, local, remote, timeout=120):
    import http.client
    from urllib.parse import quote
    size = os.path.getsize(local)
    last_err = ""
    for addr in fs["addrs"]:
        try:
            c = http.client.HTTPConnection(addr, fs["port"], timeout=timeout)
            c.putrequest("PUT", "/file?path=" + quote(remote, safe=""))
            c.putheader("X-Atom-Token", fs["token"])
            c.putheader("Content-Length", str(size))
            c.endheaders()
            sent = 0
            with open(local, "rb") as f:
                while True:
                    chunk = f.read(256 * 1024)
                    if not chunk:
                        break
                    c.send(chunk)
                    sent += len(chunk)
            r = c.getresponse()
            body = r.read().decode("utf-8", "replace")
            c.close()
            if r.status == 200:
                return True, {"route": "http-zt", "addr": "%s:%d" % (addr, fs["port"]),
                              "bytes": sent, "resp": body[:200]}
            last_err = "HTTP %d %s" % (r.status, body[:120])
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, str(e)[:100])
    return False, {"error": last_err}


def _http_get(fs, remote, local, timeout=120):
    import http.client
    from urllib.parse import quote
    os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
    last_err = ""
    for addr in fs["addrs"]:
        try:
            c = http.client.HTTPConnection(addr, fs["port"], timeout=timeout)
            c.request("GET", "/file?path=" + quote(remote, safe=""),
                      headers={"X-Atom-Token": fs["token"]})
            r = c.getresponse()
            if r.status != 200:
                body = r.read().decode("utf-8", "replace")
                c.close()
                last_err = "HTTP %d %s" % (r.status, body[:120])
                continue
            got = 0
            with open(local, "wb") as f:
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
            c.close()
            return True, {"route": "http-zt", "addr": "%s:%d" % (addr, fs["port"]), "bytes": got}
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, str(e)[:100])
    return False, {"error": last_err}


def _http_ls(fs, path, timeout=20):
    import http.client
    from urllib.parse import quote
    last_err = ""
    for addr in fs["addrs"]:
        try:
            c = http.client.HTTPConnection(addr, fs["port"], timeout=timeout)
            c.request("GET", "/ls?path=" + quote(path, safe=""),
                      headers={"X-Atom-Token": fs["token"]})
            r = c.getresponse()
            raw = r.read().decode("utf-8", "replace")
            c.close()
            try:
                data = json.loads(raw)
            except Exception:
                data = {"error": raw[:200]}
            if r.status == 200:
                return True, data
            # HTTP 响应已拿到：换地址也不会改善（路径问题），直接返回
            return False, {"error": "HTTP %d %s" % (r.status, str(data.get("error") or data)[:160]),
                           "status": r.status}
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, str(e)[:100])
    return False, {"error": last_err}


# ---------------------------------------------------------------------------
# 项目协作板（存项目机器上）：<root>/_collab/entries/<id>.md
#   一条记录一个文件，避免多人同时追加时互相覆盖。
#   文件格式：第 1 行 JSON 元数据，空行，后面是 Markdown 正文。
# ---------------------------------------------------------------------------

BOARD_DIR = "_collab"
BOARD_ENTRIES = "entries"
BOARD_MAX_TITLE = 200
BOARD_MAX_BODY = 200 * 1024
BOARD_MAX_PATHS = 100
BOARD_MAX_TECH = 20000
BOARD_MAX_LIST = 60
BOARD_MAX_LINE = 500
BOARD_KINDS = ("progress", "plan", "profile", "file", "handoff",
               "decision", "issue", "deliverable")


def _board_root(root):
    root = (root or "").strip().replace("\\", "/").rstrip("/")
    if not root or not re.match(r"^[A-Za-z]:/", root):
        raise ValueError("root 必须是目标机器上的绝对路径，例如 E:/projects/demo")
    if "\x00" in root or ".." in [p for p in root.split("/")]:
        raise ValueError("root 不合法")
    return root


def _board_entries_dir(root):
    return _board_root(root) + "/" + BOARD_DIR + "/" + BOARD_ENTRIES


def _board_entry_id(eid):
    eid = (eid or "").strip()
    if eid.endswith(".md"):
        eid = eid[:-3]
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$", eid):
        raise ValueError("id 不合法（应为时间戳样式，如 20261215-184012-a1b2c3）")
    return eid


_MS_STATUS = {
    "done": "done", "已完成": "done", "完成": "done", "已交付": "done", "ok": "done",
    "doing": "doing", "进行中": "doing", "进行": "doing", "run": "doing", "当前": "doing",
    "blocked": "blocked", "阻塞": "blocked", "卡住": "blocked",
    "todo": "todo", "待办": "todo", "未开始": "todo", "计划": "todo",
}


def _board_lines(v):
    out = []
    for ln in (v or "").splitlines():
        s = ln.strip()
        s = re.sub(r"^[-*\u2022\u00b7]\s*", "", s)
        s = re.sub(r"^\d+[.)]\s*", "", s)
        if s:
            out.append(s[:BOARD_MAX_LINE])
    return out[:BOARD_MAX_LIST]


def _board_split(line, n):
    parts = [p.strip() for p in line.split("|")]
    parts += [""] * (n - len(parts))
    return parts[:n]


_STEP_STATUS = {
    "done": "done", "已完成": "done", "完成": "done",
    "doing": "doing", "进行中": "doing", "进行": "doing", "执行中": "doing", "run": "doing",
    "todo": "todo", "待办": "todo", "待执行": "todo", "未开始": "todo", "计划": "todo",
}
_RISK_STATUS = {
    "open": "open", "未解决": "open", "打开": "open",
    "mitigated": "mitigated", "已规避": "mitigated", "缓解": "mitigated",
    "done": "done", "closed": "closed", "已关闭": "closed", "已解决": "done",
}
_PEOPLE_KIND = {
    "human": "human", "人": "human", "人员": "human", "人": "human",
    "agent": "agent", "ai": "agent", "智能体": "agent", "代理": "agent",
    "worker": "worker", "计算": "worker", "计算节点": "worker",
}


def _norm_step_status(s, done_flag=False):
    raw = (s or "").strip()
    st = _STEP_STATUS.get(raw.lower()) or _STEP_STATUS.get(raw)
    if st:
        return st
    return "done" if done_flag else "todo"


def _board_steps(v):
    """next_steps：每行 `任务|负责人|期限|状态|依赖`（后四项可省）。
    状态 done/doing/todo 或中文；也支持 `[x] 已完成项` / `- 待办项`。"""
    out = []
    for ln in _board_lines(v):
        done = False
        m = re.match(r"^\[( |x|X)\]\s*", ln)
        if m:
            done = m.group(1).lower() == "x"
            ln = ln[m.end():].strip()
        if not ln:
            continue
        text, owner, due, status, dep = _board_split(ln, 5)
        st = _norm_step_status(status, done)
        item = {"text": text, "done": st == "done", "status": st}
        if owner:
            item["owner"] = owner
        if due:
            item["due"] = due
        if dep:
            item["depends_on"] = dep
        out.append(item)
    return out


def _board_risks(v):
    """risks：每行 `风险|等级|应对|状态`（后三项可省）。"""
    out = []
    for ln in _board_lines(v):
        text, level, mitigation, status = _board_split(ln, 4)
        st = (status or "").strip()
        norm = _RISK_STATUS.get(st.lower()) or _RISK_STATUS.get(st) or "open"
        if text:
            out.append({"text": text, "level": level, "mitigation": mitigation, "status": norm})
    return out


def _board_milestones(v):
    """milestones：每行 `名称|状态|日期|说明`；状态 done/doing/blocked/todo 或中文。"""
    out = []
    for ln in _board_lines(v):
        name, st, date, note = _board_split(ln, 4)
        if not name:
            continue
        raw = st.strip()
        status = _MS_STATUS.get(raw.lower()) or _MS_STATUS.get(raw) or "todo"
        out.append({"name": name, "status": status, "date": date, "note": note})
    return out


def _board_metrics(v):
    """metrics：每行 `指标|值|单位|说明`。"""
    out = []
    for ln in _board_lines(v):
        label, value, unit, note = _board_split(ln, 4)
        if label:
            out.append({"label": label, "value": value, "unit": unit, "note": note})
    return out


def _board_people(v):
    """participants：每行 `名字|角色|类型`（类型可省：human/agent/worker，或按角色推断）。"""
    out = []
    for ln in _board_lines(v):
        name, role, kind = _board_split(ln, 3)
        if not name:
            continue
        raw = (kind or "").strip()
        k = _PEOPLE_KIND.get(raw.lower()) or _PEOPLE_KIND.get(raw)
        if not k:
            low = role.lower()
            if "agent" in low or "代理" in role or "智能" in role:
                k = "agent"
            elif "worker" in low or "计算" in role:
                k = "worker"
            else:
                k = "human"
        out.append({"name": name, "role": role, "kind": k})
    return out


def _board_author(cfg, args):
    v = (args.get("author") or "").strip()
    if v:
        return v
    return (os.environ.get("MODELATOM_MCP_OWNER") or os.environ.get("USERNAME")
            or os.environ.get("USER") or "unknown").strip() or "unknown"


def _board_parse(fname, text):
    head, _, body = text.partition("\n\n")
    try:
        meta = json.loads(head)
        if not isinstance(meta, dict):
            return None
    except Exception:
        return None
    entry = dict(meta)
    entry["body"] = body
    entry["file"] = fname
    return entry


def _fs_text_get(fs, remote, timeout=30):
    import http.client
    from urllib.parse import quote
    last_err = ""
    for addr in fs["addrs"]:
        try:
            c = http.client.HTTPConnection(addr, fs["port"], timeout=timeout)
            c.request("GET", "/file?path=" + quote(remote, safe=""),
                      headers={"X-Atom-Token": fs["token"]})
            r = c.getresponse()
            data = r.read()
            c.close()
            if r.status == 200:
                return True, data.decode("utf-8", "replace")
            return False, {"error": "HTTP %d %s" % (r.status, data[:160].decode("utf-8", "replace")),
                           "status": r.status}
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, str(e)[:100])
    return False, {"error": last_err}


def _fs_text_put(fs, remote, text, timeout=60):
    import http.client
    from urllib.parse import quote
    data = text.encode("utf-8")
    last_err = ""
    for addr in fs["addrs"]:
        try:
            c = http.client.HTTPConnection(addr, fs["port"], timeout=timeout)
            c.putrequest("PUT", "/file?path=" + quote(remote, safe=""))
            c.putheader("X-Atom-Token", fs["token"])
            c.putheader("Content-Length", str(len(data)))
            c.endheaders()
            c.send(data)
            r = c.getresponse()
            body = r.read().decode("utf-8", "replace")
            c.close()
            if r.status == 200:
                return True, {"route": "http-zt", "addr": "%s:%d" % (addr, fs["port"]),
                              "bytes": len(data)}
            last_err = "HTTP %d %s" % (r.status, body[:160])
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, str(e)[:100])
    return False, {"error": last_err}


def _board_ls(fs, path):
    ok, info = _http_ls(fs, path)
    if ok:
        return True, info
    err = str((info or {}).get("error") or "")
    missing = (info or {}).get("status") == 400 and (
        "FileNotFoundError" in err or "WinError 3" in err
        or "No such file" in err or "cannot find" in err.lower()
        or "NotADirectoryError" in err or "WinError 267" in err)
    if missing:
        return True, {"entries": [], "missing": True}
    return False, {"error": err[:200]}


def _board_fs(cfg, host):
    fs = file_service(cfg, host)
    if not fs:
        return None, {"ok": False,
                      "error": "host %s 未配置文件服务（file_port/file_token），无法读写项目协作板" % host}
    return fs, None


def tool_project_submit(cfg, args):
    """提交一条进展/规划/文件说明：写入 <root>/_collab/entries/<id>.md。"""
    pid = (args.get("project") or "").strip()
    if not pid and (args.get("project_id") or "").strip():
        pid, perr = _board_resolve_project(cfg, args)
        if perr:
            return perr
    host = args.get("host") or ""
    root = args.get("root") or ""
    title = (args.get("title") or "").strip()
    body = (args.get("body") or "").strip()
    if not title:
        return {"ok": False, "error": "title 必填"}
    if len(title) > BOARD_MAX_TITLE:
        return {"ok": False, "error": "title 过长（最多 %d 字）" % BOARD_MAX_TITLE}
    if len(body.encode("utf-8")) > BOARD_MAX_BODY:
        return {"ok": False, "error": "body 过长（最多 %d KB），长文档请放到项目里、记录里写路径" % (BOARD_MAX_BODY // 1024)}
    fs, err = (_board_fs(cfg, host) if (host and root)
               else (None, {"ok": False, "error": "missing host/root"}))
    if err:
        # 没配节点 file_token（或没给 host/root）时，改走中间服务 HTTPS 网关
        if pid:
            return _submit_via_gateway(cfg, args, pid, title, body)
        return {"ok": False,
                "error": "需要 project / project_id（走网关）或 host+root（直连节点）"}

    kind = (args.get("kind") or "progress").strip() or "progress"
    if kind not in BOARD_KINDS:
        return {"ok": False, "error": "kind 只能是 %s" % "/".join(BOARD_KINDS)}
    paths = [ln.strip() for ln in (args.get("paths") or "").splitlines() if ln.strip()]
    if len(paths) > BOARD_MAX_PATHS:
        return {"ok": False, "error": "paths 行数过多（最多 %d 行）" % BOARD_MAX_PATHS}
    tags = [t.strip() for t in (args.get("tags") or "").split(",") if t.strip()]
    author = _board_author(cfg, args)
    stack = [x.strip() for x in re.split(r"[,，\n]", args.get("tech_stack") or "") if x.strip()]
    stack = [x[:60] for x in stack][:20]

    extra = {}
    tech = (args.get("tech") or "").strip()
    if tech:
        if len(tech) > BOARD_MAX_TECH:
            return {"ok": False, "error": "tech 过长（最多 %d 字）" % BOARD_MAX_TECH}
        extra["tech"] = tech
    if stack:
        extra["tech_stack"] = stack
    for key in ("owner", "phase"):
        v = (args.get(key) or "").strip()
        if v:
            extra[key] = v[:160]
    prog = args.get("progress")
    if prog not in (None, ""):
        try:
            extra["progress"] = max(0, min(100, int(prog)))
        except Exception:
            return {"ok": False, "error": "progress 必须是 0-100 的整数"}
    for key, parser in (("next_steps", _board_steps), ("milestones", _board_milestones),
                        ("metrics", _board_metrics), ("participants", _board_people),
                        ("risks", _board_risks)):
        v = args.get(key)
        if v:
            parsed = parser(v)
            if parsed:
                extra[key] = parsed

    now = datetime.datetime.now().astimezone()
    eid = now.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    meta = {"schema_version": 2, "id": eid, "created_at": now.isoformat(timespec="seconds"),
            "author": author, "host": host, "kind": kind, "title": title,
            "status": (args.get("status") or "").strip(),
            "paths": paths, "tags": tags}
    meta.update(extra)
    text = json.dumps(meta, ensure_ascii=False) + "\n\n" + body + "\n"
    remote = _board_entries_dir(root) + "/" + eid + ".md"
    ok, info = _fs_text_put(fs, remote, text)
    if not ok:
        return {"ok": False, "error": "写入失败: %s" % info.get("error", info)}
    out = {"ok": True, "id": eid, "host": host, "file": remote,
           "bytes": info.get("bytes"), "author": author, "created_at": meta["created_at"],
           "kind": kind, "title": title, "status": meta["status"],
           "paths": paths, "tags": tags}
    out.update(extra)
    return out


def _req(args, *keys):
    """REQ-ARG-20261225：必填参数结构化校验。

    旧实现用 args["host"] 直取，缺参抛 KeyError，handle() 只能回
    `ERROR: KeyError: 'host'` 这种文本，与其它工具的 JSON 错误契约不一致
    （实测：temp_channel 不传 host 就炸在这里）。
    返回 None=参数齐全；否则返回可直接上抛的结构化错误。
    """
    missing = [k for k in keys if not str(args.get(k) or "").strip()]
    if missing:
        return {"ok": False, "error": "missing_required_argument",
                "missing": missing,
                "message": "缺少必填参数：%s" % "、".join(missing)}
    return None


def tool_project_pull(cfg, args):
    """拉取项目记录（时间倒序；可按 since 只取更新的；默认带正文）。"""
    bad = _req(args, "host")
    if bad:
        return bad
    host = args["host"]
    bad = _req(args, "root")
    if bad:
        return bad
    root = args["root"]
    since = (args.get("since") or "").strip()
    if since.endswith(".md"):
        since = since[:-3]
    try:
        limit = int(args.get("limit") or 10)
    except Exception:
        return {"ok": False, "error": "limit 必须是整数"}
    limit = max(1, min(limit, 50))
    fs, err = _board_fs(cfg, host)
    if err:
        return err
    ok, info = _board_ls(fs, _board_entries_dir(root))
    if not ok:
        return {"ok": False, "error": "列目录失败: %s" % info.get("error", info)}
    names = sorted((e.get("name") or "") for e in (info.get("entries") or [])
                   if not e.get("dir") and (e.get("name") or "").endswith(".md"))
    if since:
        names = [n for n in names if n[:-3] > since]
    newer = len(names)
    names = list(reversed(names))[:limit]
    entries = []
    for n in names:
        eid = n[:-3]
        ok, text = _fs_text_get(fs, _board_entries_dir(root) + "/" + n)
        if not ok:
            entries.append({"id": eid, "file": n, "error": "读取失败: %s" % text.get("error", text)})
            continue
        entry = _board_parse(n, text)
        if entry is None:
            entries.append({"id": eid, "file": n, "error": "条目格式无法解析"})
            continue
        entries.append(entry)
    latest_id = names[0][:-3] if names else (since or "")
    return {"ok": True, "host": host, "root": _board_root(root),
            "entries": entries, "count": len(entries), "newer": newer,
            "more": newer > len(names), "latest_id": latest_id,
            "note": "首次使用无记录时 entries 为空；用 project_submit 提交第一条" if info.get("missing") else ""}


def tool_project_view(cfg, args):
    """查看一条项目记录的完整 Markdown 正文。"""
    bad = _req(args, "host")
    if bad:
        return bad
    host = args["host"]
    bad = _req(args, "root")
    if bad:
        return bad
    root = args["root"]
    fs, err = _board_fs(cfg, host)
    if err:
        return err
    try:
        eid = _board_entry_id(args.get("id") or "")
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    fname = eid + ".md"
    ok, text = _fs_text_get(fs, _board_entries_dir(root) + "/" + fname)
    if not ok:
        return {"ok": False, "error": "读取失败（id 不存在或路径错误）: %s" % text.get("error", text)}
    entry = _board_parse(fname, text)
    if entry is None:
        return {"ok": False, "error": "条目格式无法解析"}
    return {"ok": True, "host": host, "root": _board_root(root), "entry": entry}


# ---------------------------------------------------------------------------
# COS 直传（2026-12-13）：大文件不经过阿里云
# ---------------------------------------------------------------------------

def cos_svc(cfg):
    c = cfg.get("cos_svc") or {}
    url = (c.get("url") or "").rstrip("/")
    tok = c.get("token") or ""
    if not url or not tok:
        return None
    return {"url": url, "token": tok, "insecure_tls": bool(c.get("insecure_tls", True))}


def _cos_call(cfg, path, body, timeout=20):
    svc = cos_svc(cfg)
    if not svc:
        raise RuntimeError("未配置 cos_svc（url/token）")
    return _http_json(svc["url"] + path, svc["token"], body,
                      timeout=timeout, insecure_tls=svc["insecure_tls"])


def _put_presigned(url, local, timeout=600):
    import http.client
    from urllib.parse import urlparse
    u = urlparse(url)
    size = os.path.getsize(local)
    conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout)
    conn.putrequest("PUT", u.path + (("?" + u.query) if u.query else ""))
    conn.putheader("Content-Length", str(size))
    conn.endheaders()
    with open(local, "rb") as f:
        while True:
            chunk = f.read(256 * 1024)
            if not chunk:
                break
            conn.send(chunk)
    r = conn.getresponse()
    body = r.read()[:200].decode("utf-8", "replace")
    conn.close()
    return r.status, body, size


def _get_presigned(url, local, timeout=600):
    import http.client
    from urllib.parse import urlparse
    u = urlparse(url)
    os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
    conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout)
    conn.request("GET", u.path + (("?" + u.query) if u.query else ""))
    r = conn.getresponse()
    if r.status != 200:
        body = r.read()[:200].decode("utf-8", "replace")
        conn.close()
        return r.status, 0, body
    got = 0
    with open(local, "wb") as f:
        while True:
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
    conn.close()
    return r.status, got, ""


def tool_cos_upload(cfg, args):
    bad = _req(args, "local")
    if bad:
        return bad
    local = args["local"]
    key = args.get("key") or ("upload/" + os.path.basename(local))
    if not os.path.isfile(local):
        return {"ok": False, "error": "local file not found: %s" % local}
    st, j = _cos_call(cfg, "/presign/upload", {"key": key, "expires": 900})
    if st != 200 or not j.get("url"):
        return {"ok": False, "error": "presign failed: %s %s" % (st, str(j)[:120])}
    t0 = time.time()
    status, body, size = _put_presigned(j["url"], local)
    dt = max(time.time() - t0, 0.001)
    return {"ok": status == 200, "route": "cos-direct", "key": key, "bytes": size,
            "seconds": round(dt, 2), "mbps": round(size * 8 / dt / 1e6, 1),
            "status": status, "resp": body[:120]}


def tool_cos_download(cfg, args):
    bad = _req(args, "key")
    if bad:
        return bad
    key = args["key"]
    bad = _req(args, "local")
    if bad:
        return bad
    local = args["local"]
    st, j = _cos_call(cfg, "/presign/download", {"key": key, "expires": 600})
    if st != 200 or not j.get("url"):
        return {"ok": False, "error": "presign failed: %s %s" % (st, str(j)[:120])}
    t0 = time.time()
    status, got, err = _get_presigned(j["url"], local)
    dt = max(time.time() - t0, 0.001)
    return {"ok": status == 200, "route": "cos-direct", "key": key, "bytes": got,
            "seconds": round(dt, 2),
            "mbps": round(got * 8 / dt / 1e6, 1) if got else 0, "status": status, "resp": err[:120]}


def tool_cos_list(cfg, args):
    from urllib.parse import quote
    prefix = args.get("prefix") or ""
    st, j = _cos_call(cfg, "/list?prefix=" + quote(prefix, safe=""), None)
    out = {"ok": st == 200, "prefix": prefix,
           "files": (j or {}).get("files", [])[:200]}
    if st != 200:
        # COS-LIST-20261225：旧实现把失败原因吞了（ok=false 却没有 error），
        # 连接被拒/401/服务没起全都看不出来，排障只能靠猜。
        out["http"] = st
        out["error"] = str((j or {}).get("error") or (j or {}).get("message")
                           or "cos_list failed")[:300]
    return out


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def tool_status(cfg, args):
    """MCP 自检：ZeroTier / 密钥 / 机器列表 / 临时通道。"""
    if not _ready:
        ensure_ready(cfg)
    zt = _ready.get("zerotier") or {}
    api = cfg.get("temp_api") or {}
    return {"ok": True,
            "zerotier": zt,
            "key": _ready.get("key"),
            "hosts": _ready.get("hosts"),
            "temp_channel": {"configured": bool(api.get("base") and api.get("token")),
                             "ttl_s": int(api.get("ttl_s") or TEMP_DEFAULT_TTL),
                             "bytes_limit": int(api.get("bytes_limit") or TEMP_DEFAULT_BYTES)}}


def tool_list_hosts(cfg, args):
    out = []
    for name, h in (cfg.get("hosts") or {}).items():
        out.append({"host": name, "lan": h.get("lan") or "", "zt": h.get("zt") or "",
                    "public": h.get("public") or "", "user": h.get("user") or cfg.get("default_user", "")})
    api = cfg.get("temp_api") or {}
    return {"ok": True, "hosts": out,
            "temp_channel": {"configured": bool(api.get("base") and api.get("token")),
                             "ttl_s": int(api.get("ttl_s") or TEMP_DEFAULT_TTL),
                             "bytes_limit": int(api.get("bytes_limit") or TEMP_DEFAULT_BYTES)}}


def tool_route_probe(cfg, args):
    bad = _req(args, "host")
    if bad:
        return bad
    name = args["host"]
    _route_cache.pop(name, None)
    try:
        route, addr, port = resolve_direct(cfg, name, use_cache=False)
        return {"ok": True, "host": name, "route": route, "addr": "%s:%d" % (addr, port)}
    except Unreachable as e:
        api = cfg.get("temp_api") or {}
        return {"ok": False, "host": name, "route": "none", "detail": str(e),
                "temp_channel_configured": bool(api.get("base") and api.get("token"))}


def tool_temp_channel(cfg, args):
    bad = _req(args, "host")
    if bad:
        return bad
    name = args["host"]
    sess = _temp_cache.get(name)
    now = time.time()
    if sess and now < sess["expires_at"]:
        return {"ok": True, "active": True, "host": name, "endpoint": "%s:%d" % (sess["host"], sess["port"]),
                "expires_in_s": int(sess["expires_at"] - now),
                "used_bytes": sess["used"], "bytes_limit": sess["bytes_limit"]}
    try:
        sess = request_temp(cfg, name, reason=args.get("reason") or "manual")
        return {"ok": True, "active": True, "host": name, "endpoint": "%s:%d" % (sess["host"], sess["port"]),
                "expires_in_s": int(sess["expires_at"] - time.time()),
                "used_bytes": 0, "bytes_limit": sess["bytes_limit"]}
    except Exception as e:
        return {"ok": False, "active": False, "host": name, "error": "%s: %s" % (type(e).__name__, e)}


def tool_ssh_exec(cfg, args):
    bad = _req(args, "host")
    if bad:
        return bad
    name = args["host"]
    bad = _req(args, "command")
    if bad:
        return bad
    cmd = args["command"]
    timeout_s = int(args.get("timeout_s") or 60)
    c, route, addr, port, sess = _connect(cfg, name)
    try:
        stdin, stdout, stderr = c.exec_command(cmd, timeout=timeout_s)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        code = stdout.channel.recv_exit_status()
        _charge_bytes(sess, len(out) + len(err))
        return {"ok": code == 0, "route": route, "addr": "%s:%d" % (addr, port),
                "exit_code": code, "stdout": out[-20000:], "stderr": err[-8000:]}
    finally:
        c.close()


def _file_policy_decisions(cfg, host):
    """PERM-CENTER-20261219：zt/ssh 通道策略判定（B：无行=approval；平台不可达=放行降级）。"""
    out = {}
    try:
        import quark_transfer as _qt
        for dim in ("zt", "ssh"):
            try:
                st, j = _qt._platform(cfg, "/plat/quark/policy",
                                      {"resource": host, "dimension": dim})
                if st == 200 and isinstance(j, dict) and j.get("ok"):
                    out[dim] = j
            except Exception as e:
                _log("policy check %s failed: %s" % (dim, str(e)[:120]))
    except Exception as e:
        _log("policy helper unavailable: %s" % str(e)[:120])
    return out


def tool_put_file(cfg, args):
    bad = _req(args, "host")
    if bad:
        return bad
    name = args["host"]
    bad = _req(args, "local")
    if bad:
        return bad
    local = args["local"]
    bad = _req(args, "remote")
    if bad:
        return bad
    remote = args["remote"]
    if not os.path.isfile(local):
        return {"ok": False, "error": "local file not found: %s" % local}
    size = os.path.getsize(local)

    # PERM-CENTER-20261219：文件传输按通道策略判定（B 默认 approval）
    _dec = _file_policy_decisions(cfg, name)
    _zt_ok = (_dec.get("zt") or {}).get("decision", "allow") == "allow"
    _ssh_ok = (_dec.get("ssh") or {}).get("decision", "allow") == "allow"
    if not _zt_ok and not _ssh_ok:
        _d0, _d1 = _dec.get("zt") or {}, _dec.get("ssh") or {}
        if _d0.get("decision") == "deny" and _d1.get("decision") == "deny":
            return {"ok": False, "error": "POLICY_DENY",
                    "message": "文件传输被策略拒绝（zt/ssh 均为 deny）"}
        return {"ok": False, "error": "NEEDS_APPROVAL",
                "request_ids": [x for x in (_d0.get("request_id"), _d1.get("request_id")) if x],
                "message": "文件传输待审批：权限中心批准 zt 或 ssh 任一通道后重试"}

    # 1) 优先：节点 HTTP 文件服务（只绑 ZT，走直连）
    fs = file_service(cfg, name)
    if fs and _zt_ok:
        t0 = time.time()
        ok, info = _http_put(fs, local, remote)
        if ok:
            dt = max(time.time() - t0, 0.001)
            out = dict(info)
            out.update({"ok": True, "bytes": size, "seconds": round(dt, 2),
                        "mbps": round(size * 8 / dt / 1e6, 1)})
            return out
        _log("http put failed for %s (%s), fallback to SSH" % (name, info.get("error")))

    # 2) 兜底：SSH（临时通道）
    c, route, addr, port, sess = _connect(cfg, name)
    if route == "temp" and size > DIRECT_ONLY_MAX:
        try:
            c.close()
        except Exception:
            pass
        return {"ok": False, "error": "FILE_TOO_LARGE_FOR_RELAY",
                "message": "%d MB 超过100MB，不允许走中继/临时通道（MIO/中间服务中继）；"
                           "请修复该节点的 ZT 文件服务（file_port/file_token）"
                           "或直连 SSH 后重试" % (size // (1024 * 1024))}
    if not _ssh_ok:
        try:
            c.close()
        except Exception:
            pass
        return {"ok": False, "error": "NEEDS_APPROVAL",
                "message": "文件传输待审批：权限中心批准 ssh 通道后重试（zt 通道不可用）"}
    t0 = time.time()
    try:
        sf = c.open_sftp()
        try:
            sf.put(local, remote)
        finally:
            sf.close()
    finally:
        c.close()
    _charge_bytes(sess, size)
    dt = max(time.time() - t0, 0.001)
    return {"ok": True, "route": route, "addr": "%s:%d" % (addr, port),
            "bytes": size, "seconds": round(dt, 2), "mbps": round(size * 8 / dt / 1e6, 1),
            "temp_used": (sess or {}).get("used")}


def tool_get_file(cfg, args):
    bad = _req(args, "host")
    if bad:
        return bad
    name = args["host"]
    bad = _req(args, "remote")
    if bad:
        return bad
    remote = args["remote"]
    bad = _req(args, "local")
    if bad:
        return bad
    local = args["local"]
    os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)

    # PERM-CENTER-20261219：文件传输按通道策略判定（B 默认 approval）
    _dec = _file_policy_decisions(cfg, name)
    _zt_ok = (_dec.get("zt") or {}).get("decision", "allow") == "allow"
    _ssh_ok = (_dec.get("ssh") or {}).get("decision", "allow") == "allow"
    if not _zt_ok and not _ssh_ok:
        _d0, _d1 = _dec.get("zt") or {}, _dec.get("ssh") or {}
        if _d0.get("decision") == "deny" and _d1.get("decision") == "deny":
            return {"ok": False, "error": "POLICY_DENY",
                    "message": "文件传输被策略拒绝（zt/ssh 均为 deny）"}
        return {"ok": False, "error": "NEEDS_APPROVAL",
                "request_ids": [x for x in (_d0.get("request_id"), _d1.get("request_id")) if x],
                "message": "文件传输待审批：权限中心批准 zt 或 ssh 任一通道后重试"}

    # 1) 优先：节点 HTTP 文件服务
    fs = file_service(cfg, name)
    if fs and _zt_ok:
        t0 = time.time()
        ok, info = _http_get(fs, remote, local)
        if ok:
            dt = max(time.time() - t0, 0.001)
            size = os.path.getsize(local)
            out = dict(info)
            out.update({"ok": True, "bytes": size, "seconds": round(dt, 2),
                        "mbps": round(size * 8 / dt / 1e6, 1)})
            return out
        _log("http get failed for %s (%s), fallback to SSH" % (name, info.get("error")))

    # 2) 兜底：SSH（临时通道）
    c, route, addr, port, sess = _connect(cfg, name)
    if route == "temp":
        rsize = 0
        try:
            sf0 = c.open_sftp()
            try:
                rsize = int(sf0.stat(remote).st_size or 0)
            finally:
                sf0.close()
        except Exception:
            rsize = 0
        if rsize > DIRECT_ONLY_MAX:
            try:
                c.close()
            except Exception:
                pass
            return {"ok": False, "error": "FILE_TOO_LARGE_FOR_RELAY",
                    "message": "远端文件 %d MB 超过100MB，不允许走中继/临时通道"
                               "（MIO/中间服务中继）；请用 ZT 文件服务或直连 SSH"
                               % (rsize // (1024 * 1024))}
    if not _ssh_ok:
        try:
            c.close()
        except Exception:
            pass
        return {"ok": False, "error": "NEEDS_APPROVAL",
                "message": "文件传输待审批：权限中心批准 ssh 通道后重试（zt 通道不可用）"}
    t0 = time.time()
    try:
        sf = c.open_sftp()
        try:
            sf.get(remote, local)
        finally:
            sf.close()
    finally:
        c.close()
    size = os.path.getsize(local)
    _charge_bytes(sess, size)
    dt = max(time.time() - t0, 0.001)
    return {"ok": True, "route": route, "addr": "%s:%d" % (addr, port),
            "bytes": size, "seconds": round(dt, 2), "mbps": round(size * 8 / dt / 1e6, 1),
            "temp_used": (sess or {}).get("used")}


def tool_ls(cfg, args):
    bad = _req(args, "host")
    if bad:
        return bad
    name = args["host"]
    path = args.get("path") or "."

    # 1) 优先：节点 HTTP 文件服务
    fs = file_service(cfg, name)
    if fs:
        ok, info = _http_ls(fs, path)
        if ok:
            entries = []
            for e in info.get("entries") or []:
                entries.append({"name": e["name"], "size": e["size"],
                                "dir": 1 if e.get("dir") else 0, "mtime": e.get("mtime", 0)})
            return {"ok": True, "route": "http-zt", "path": path, "entries": entries[:500]}
        _log("http ls failed for %s (%s), fallback to SSH" % (name, info.get("error")))

    # 2) 兜底：SSH
    c, route, addr, port, sess = _connect(cfg, name)
    try:
        sf = c.open_sftp()
        try:
            rows = []
            for a in sf.listdir_attr(path):
                rows.append({"name": a.filename, "size": a.st_size,
                             "dir": 1 if (a.st_mode & 0o040000) else 0,
                             "mtime": int(a.st_mtime)})
            rows.sort(key=lambda r: (not r["dir"], r["name"].lower()))
            return {"ok": True, "route": route, "addr": "%s:%d" % (addr, port),
                    "path": path, "entries": rows[:500]}
        finally:
            sf.close()
    finally:
        c.close()


# ---------------------------------------------------------------------------
# 项目板 HTTPS 网关（PROJECT-TOKEN-20261217）
#   中间服务(8453) 分发项目 token；MCP 走 HTTPS 读写项目板，
#   不再要求本地 config.json 配节点 file_token（节点直连仍保留、优先）。
#   BOARD-TOKEN-AUTH-20261224：/board/token 必须带登录令牌（中间服务或平台会话），
#   本 MCP 用 login 会话的 mid_token 换取 board token；默认地址改走正式域名。
# ---------------------------------------------------------------------------
_BOARD_URL_DEFAULT = "https://console.modelatom.cn"
_board_tok = {"tok": None, "exp": 0.0}
_board_ssl_ctx = None


def _board_base(cfg):
    return str((cfg or {}).get("board_url") or _BOARD_URL_DEFAULT).rstrip("/")


def _board_ssl():
    global _board_ssl_ctx
    if _board_ssl_ctx is None:
        # 站点证书由 OutcomeOS 内部 CA 签发；客户端通常未装该 CA，故不校验链
        _board_ssl_ctx = ssl._create_unverified_context()
    return _board_ssl_ctx


def _board_http(cfg, method, path, body=None, token=None, timeout=30):
    """token=None 表示自动取；token="" 表示不带鉴权头。"""
    url = _board_base(cfg) + path
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    tok = _board_token(cfg) if token is None else token
    if tok:
        headers["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_board_ssl()) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return r.status, json.loads(raw)
            except Exception:
                return r.status, {"raw": raw[:400]}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw[:400]}
    except Exception as e:
        return 0, {"error": "%s: %s" % (type(e).__name__, str(e)[:200])}


def _board_token(cfg, force=False):
    tok = str((cfg or {}).get("board_token") or "").strip()
    if tok and not force:
        return tok
    now = time.time()
    if _board_tok["tok"] and now < _board_tok["exp"] - 60:
        return _board_tok["tok"]
    # BOARD-TOKEN-AUTH-20261224：站点 /board/token 现在要求带中间服务令牌。
    # 用 login 会话（auth_session.json）里的 mid_token；无人值守可配 auth.username/password。
    _mid = ""
    try:
        _s = _load_session() or {}
        _mid = str(_s.get("mid_token") or "")
        if not _mid:
            _a = (cfg or {}).get("auth") or {}
            if _a.get("username") and _a.get("password"):
                _s2, _e = _do_login(cfg, _a["username"], _a["password"])
                _mid = str((_s2 or {}).get("mid_token") or "")
    except Exception:
        _mid = ""
    st, data = _board_http(cfg, "GET", "/board/token", token=_mid, timeout=20)
    if st != 200 or not (data or {}).get("token"):
        raise RuntimeError("获取项目 token 失败: HTTP %s %s" % (st, str(data)[:200]))
    _board_tok["tok"] = data["token"]
    _board_tok["exp"] = now + float(data.get("expires_in") or 3600)
    return _board_tok["tok"]


def _board_resolve_project(cfg, args):
    """支持 project=<slug> 或 project_id=<16位>；返回 (slug, err)。"""
    args = args or {}
    pid = str(args.get("project") or "").strip()
    code = str(args.get("project_id") or "").strip()
    if pid:
        return pid, None
    if not code:
        return None, {"ok": False, "error": "project 或 project_id 必须给一个"}
    st, data = _board_http(cfg, "GET", "/board/projects", token=args.get("token"))
    if st != 200 or not (data or {}).get("ok"):
        return None, {"ok": False,
                      "error": "解析 project_id 失败: HTTP %s %s" % (st, str(data)[:200])}
    up = code.upper()
    for p in data.get("projects") or []:
        if str(p.get("project_id") or "").upper() == up:
            return p.get("id"), None
    return None, {"ok": False, "error": "未找到项目 ID: %s" % code,
                  "hint": "调用 project_list 查看全部 project_id"}




_BOARD_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg")


def _board_parse_paths(v):
    out = []

    def add(x):
        if isinstance(x, (list, tuple)):
            for y in x:
                add(y)
            return
        if not isinstance(x, str):
            return
        s = x.strip()
        if not s:
            return
        if (s.startswith("[") or s.startswith("(")) and (s.endswith("]") or s.endswith(")")):
            try:
                parsed = ast.literal_eval(s)
                if isinstance(parsed, (list, tuple)):
                    add(parsed)
                    return
            except Exception:
                pass
        for ln in s.splitlines():
            ln = ln.strip()
            if ln:
                out.append(ln)

    add(v)
    seen = set()
    res = []
    for p in out:
        if p not in seen:
            seen.add(p)
            res.append(p)
    return res


def _board_is_image(path):
    return str(path or "").lower().endswith(_BOARD_IMAGE_EXTS)


def _board_upload_image(cfg, project, local_path, token=None):
    """Upload a local image to the project board attachments; returns (status, json)."""
    url = (_board_base(cfg) + "/board/upload?project=" + urllib.parse.quote(project)
           + "&name=" + urllib.parse.quote(os.path.basename(local_path)))
    with open(local_path, "rb") as f:
        data = f.read()
    headers = {"Content-Type": "application/octet-stream",
               "Content-Length": str(len(data))}
    tok = _board_token(cfg) if token is None else token
    if tok:
        headers["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120, context=_board_ssl()) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return r.status, json.loads(raw)
            except Exception:
                return r.status, {"raw": raw[:400]}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw[:400]}
    except Exception as e:
        return 0, {"error": "%s: %s" % (type(e).__name__, str(e)[:200])}


def _submit_via_gateway(cfg, args, pid, title, body):
    args = args or {}
    paths = _board_parse_paths(args.get("paths"))
    uploaded = []
    upload_errors = []
    final_paths = []
    for p in paths:
        if _board_is_image(p) and os.path.isfile(p):
            try:
                st, up = _board_upload_image(cfg, pid, p, token=args.get("token"))
                if st == 401 and not args.get("token"):
                    _board_tok["tok"] = ""
                    st, up = _board_upload_image(cfg, pid, p, token=None)
                if st == 200 and (up or {}).get("ok") and up.get("path"):
                    remote = up["path"]
                    uploaded.append(remote)
                    final_paths.append(remote)
                else:
                    final_paths.append(p)
                    upload_errors.append({"path": p, "error": "HTTP %s %s" % (st, str(up)[:160])})
            except Exception as e:
                final_paths.append(p)
                upload_errors.append({"path": p, "error": str(e)[:160]})
        else:
            final_paths.append(p)
    payload = {
        "project": pid, "title": title, "body": body,
        "kind": (args.get("kind") or "progress").strip() or "progress",
        "author": args.get("author"), "status": args.get("status"),
        "progress": args.get("progress"), "owner": args.get("owner"),
        "phase": args.get("phase"), "tech": args.get("tech"),
        "paths": "\n".join(final_paths), "tags": args.get("tags"),
        "next_steps": args.get("next_steps"), "milestones": args.get("milestones"),
        "metrics": args.get("metrics"), "participants": args.get("participants"),
        "risks": args.get("risks"),
    }
    payload = {k: v for k, v in payload.items() if v not in (None, "")}
    st, data = _board_http(cfg, "POST", "/board/entries", body=payload,
                           token=args.get("token"))
    if st == 401 and not args.get("token"):
        _board_tok["tok"] = ""
        st, data = _board_http(cfg, "POST", "/board/entries", body=payload, token=None)
    if st != 200 or not (data or {}).get("ok"):
        return {"ok": False, "error": "gateway HTTP %s: %s" % (st, str(data)[:250]),
                "uploaded_images": uploaded, "image_errors": upload_errors}
    data["via"] = "https-gateway"
    if uploaded:
        data["uploaded_images"] = uploaded
    if upload_errors:
        data["image_errors"] = upload_errors
    return data


def tool_project_token(cfg, args):
    args = args or {}
    try:
        tok = _board_token(cfg, force=bool(args.get("refresh")))
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
    return {"ok": True, "token": tok, "base": _board_base(cfg),
            "expires_in": max(0, int(_board_tok["exp"] - time.time())),
            "note": "项目板 token（读写 /board/*）；当前默认开放，后续权限收紧会在此接口加认证"}


def tool_project_list(cfg, args):
    args = args or {}
    st, data = _board_http(cfg, "GET", "/board/projects", token=args.get("token"))
    if st != 200 or not (data or {}).get("ok"):
        return {"ok": False, "error": "HTTP %s: %s" % (st, str(data)[:250])}
    rows = []
    for p in data.get("projects") or []:
        rows.append({k: p.get(k) for k in
                     ("id", "project_id", "name", "host", "root", "desc",
                      "progress", "phase",
                      "status", "participants", "entries", "updated_at",
                      "latest", "error")})
    return {"ok": True, "count": len(rows), "projects": rows, "base": _board_base(cfg)}


def tool_project_records(cfg, args):
    args = args or {}
    pid, perr = _board_resolve_project(cfg, args)
    if perr:
        return perr
    try:
        limit = int(args.get("limit") or 50)
    except Exception:
        return {"ok": False, "error": "limit 必须是整数"}
    limit = max(1, min(limit, 200))
    st, data = _board_http(cfg, "GET",
                           "/board/entries?project=%s&limit=%d"
                           % (urllib.parse.quote(pid), limit),
                           token=args.get("token"))
    if st != 200 or not (data or {}).get("ok"):
        return {"ok": False, "error": "HTTP %s: %s" % (st, str(data)[:250])}
    return {"ok": True, "project": pid,
            "project_id": data.get("project_id") or (args or {}).get("project_id") or "",
            "host": data.get("host"),
            "root": data.get("root"), "count": data.get("count"),
            "latest_id": data.get("latest_id"), "entries": data.get("entries")}


def tool_project_create(cfg, args):
    args = args or {}
    body = {k: args.get(k) for k in ("id", "name", "host", "root", "desc")
            if args.get(k) not in (None, "")}
    for k in ("host", "root", "name"):
        if not body.get(k):
            return {"ok": False, "error": "%s 必填" % k}
    st, data = _board_http(cfg, "POST", "/board/projects",
                           body=body, token=args.get("token"))
    if st != 200 or not (data or {}).get("ok"):
        return {"ok": False, "error": "HTTP %s: %s" % (st, str(data)[:250])}
    data["via"] = "https-gateway"
    data["project_id"] = (data.get("project") or {}).get("project_id")
    return data


# ---------------------------------------------------------------------------
# 在线平台接入：启动Token → 线上授权Token（可被平台随时吊销）
# ---------------------------------------------------------------------------
_PLAT_TOK = {"v": "", "exp": 0.0}


def _plat_base_ctx(cfg):
    pa = cfg.get("platform") or {}
    base = str(pa.get("base") or "").rstrip("/")
    import ssl as _ssl
    ctx = _ssl.create_default_context()
    ca = str(pa.get("ca") or "")
    if ca:
        if os.path.isfile(ca):
            ctx.load_verify_locations(cafile=ca)
        else:
            ctx.load_verify_locations(cadata=ca)
    elif pa.get("insecure_tls", True):
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
    return base, ctx


def _plat_token(cfg, force=False):
    """启动Token换短期授权Token（线上换发；平台可吊销=立即失效）。"""
    pa = cfg.get("platform") or {}
    stok = str(pa.get("startup_token") or "")
    if not stok:
        raise RuntimeError("config.platform.startup_token 未配置（启动Token）")
    if (not force and _PLAT_TOK.get("v")
            and time.time() < float(_PLAT_TOK.get("exp") or 0) - 30):
        return _PLAT_TOK["v"]
    base, ctx = _plat_base_ctx(cfg)
    req = urllib.request.Request(
        base + "/plat/console/mcp/token",
        data=json.dumps({"startup_token": stok}).encode(),
        method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
        j = json.loads(r.read().decode("utf-8", "replace"))
    tok = (j or {}).get("access_token") or ""
    if not tok:
        raise RuntimeError("token exchange failed: %s" % json.dumps(j, ensure_ascii=False)[:200])
    _PLAT_TOK["v"] = tok
    _PLAT_TOK["exp"] = time.time() + int((j or {}).get("expires_in") or 3600)
    return tok


def _plat_json(cfg, method, path, body=None, timeout=60):
    """带授权Token访问平台；401/403 自动重换一次（吊销/过期场景）。"""
    base, ctx = _plat_base_ctx(cfg)
    last = (0, {"error": "unreachable"})
    for attempt in (0, 1):
        try:
            tok = _plat_token(cfg, force=bool(attempt))
        except Exception as e:
            return 0, {"error": "token_failed", "message": str(e)[:200]}
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + tok})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as e:
            try:
                j = json.loads(e.read().decode("utf-8", "replace") or "{}")
            except Exception:
                j = {}
            last = (e.code, j)
            if e.code in (401, 403) and attempt == 0:
                continue
            return last
        except Exception as e:
            last = (0, {"error": "http_failed", "message": str(e)[:200]})
            break
    return last


def _tool_mid_catalog(cfg, args):
    import urllib.parse as _up
    args = args or {}
    path = "/plat/console/mcp/catalog?detail=" + _up.quote(str(args.get("detail") or "brief"))
    if args.get("mcp"):
        path += "&mcp=" + _up.quote(str(args.get("mcp")))
    st, j = _plat_json(cfg, "GET", path, timeout=60)
    cat = (j or {}).get("catalog") or j
    return {"ok": st == 200 and bool((j or {}).get("ok")), "http": st,
            "catalog": cat, "error": (j or {}).get("error")}


def _tool_mid_exec(cfg, args):
    args = args or {}
    mcp = str(args.get("mcp") or "").strip()
    tool = str(args.get("tool") or "").strip()
    if not mcp or not tool:
        return {"ok": False, "error": "mcp_tool_required"}
    raw = args.get("args")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except Exception as e:
            return {"ok": False, "error": "bad_args_json", "message": str(e)[:160]}
    st, j = _plat_json(cfg, "POST", "/plat/console/mcp/exec",
                       {"mcp": mcp, "tool": tool, "args": raw or {}}, timeout=120)
    return {"ok": st == 200 and bool((j or {}).get("ok")), "http": st,
            "mcp": mcp, "tool": tool,
            "elapsed_ms": (j or {}).get("elapsed_ms"),
            "result": (j or {}).get("result"), "error": (j or {}).get("error") or
            (None if st == 200 else "http_%s" % st)}


def _tool_mid_approvals(cfg, args):
    st, j = _plat_json(cfg, "GET", "/plat/console/mcp/approvals", timeout=30)
    return {"ok": st == 200 and bool((j or {}).get("ok")), "http": st,
            "count": (j or {}).get("count"), "pending": (j or {}).get("pending"),
            "error": (j or {}).get("error")}


def _tool_mid_kg(cfg, args):
    import urllib.parse as _up
    args = args or {}
    qs = []
    for k in ("q", "dataset", "limit"):
        if args.get(k):
            qs.append(k + "=" + _up.quote(str(args.get(k))))
    st, j = _plat_json(cfg, "GET", "/plat/console/mcp/kg" + ("?" + "&".join(qs) if qs else ""),
                       timeout=30)
    return {"ok": st == 200 and bool((j or {}).get("ok")), "http": st,
            "kg": (j or {}).get("kg"), "error": (j or {}).get("error")}


# ---------------------------------------------------------------------------
# COLLAB-20261226 / CONSOLE-20261226（v1.9.0）
#   · collab_*：项目协作（30 个由 collab_tools.register 注册；另补 4 个：
#     算力审批、设备授权列表/撤销）。用登录账号的平台会话直接调 /plat/collab/*，
#     不再走独立客户端的设备授权。
#   · console_*：网页控制台（console-next / console.html）的动作，用登录账号的
#     平台会话(/plat/*) 或中间服务 JWT(/api/*) 原样转发；权限仍在服务端按账号判定；
#     所有写操作要求 confirm=true；不打印、不落盘 token。
# ---------------------------------------------------------------------------
_CONSOLE_BLOCKED = (
    "/plat/auth/login", "/plat/auth/register", "/plat/console/session/logout",
    "/plat/console/mcp/token", "/plat/console/events/stream",
    "/mid/api/login", "/mid/api/register", "/mid/api/logout", "/gate",
)


def _console_confirm(args):
    v = (args or {}).get("confirm")
    return v is True or str(v).strip().lower() in ("true", "1", "yes", "y")


def _console_obj(value, name):
    if value is None:
        return {}, None
    if isinstance(value, dict):
        return value, None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return {}, None
        try:
            v = json.loads(s)
        except Exception as e:
            return None, "%s 不是合法 JSON：%s" % (name, str(e)[:120])
        if not isinstance(v, dict):
            return None, "%s 必须是 JSON 对象" % name
        return v, None
    return None, "%s 必须是 JSON 对象" % name


def _console_http(cfg, method, path, body=None, timeout=60):
    """用当前登录账号调网页同类接口（/plat/* 用平台会话；/api/* 用中间 JWT）。"""
    method = str(method or "GET").upper()
    if method not in ("GET", "POST"):
        return 0, {"ok": False, "error": "METHOD_NOT_ALLOWED"}
    if not isinstance(path, str) or not path.startswith(("/plat/", "/mid/")) or "://" in path or ".." in path:
        return 0, {"ok": False, "error": "BAD_PATH",
                   "message": "path 必须是站内 /plat/...（平台控制台）或 /mid/api/...（旧运维控制台的中间服务接口）"}
    for bad in _CONSOLE_BLOCKED:
        if path == bad or path.startswith(bad + "/") or path.startswith(bad + "?"):
            return 0, {"ok": False, "error": "PATH_BLOCKED",
                       "message": "登录/注册/退出/换取服务令牌/事件流接口不允许经 MCP 调用"}
    s = cfg.get("_session") or {}
    tok = str(s.get("plat_token") if path.startswith("/plat/") else s.get("mid_token") or "")
    if not tok:
        return 0, {"ok": False, "error": "PERSONAL_PLATFORM_LOGIN_REQUIRED",
                   "message": "当前登录没有平台会话。请用注册邮箱作为 username 重新 login"
                              "（或用 platform_email 指定平台邮箱）；平台会话用于夸克、项目协作与网页控制台接口"}
    base, ctx = _plat_base_ctx(cfg)
    base = base or _plat_base_url(cfg)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method=method, headers={
        "Accept": "application/json, text/plain;q=0.9, */*;q=0.5",
        "Authorization": "Bearer " + tok,
        "Content-Type": "application/json",
    })
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                raw = r.read(4 * 1024 * 1024)
                st = r.status
        except urllib.error.HTTPError as e:
            raw = e.read(1024 * 1024)
            st = e.code
        text = raw.decode("utf-8", "replace")
        try:
            j = json.loads(text) if text.strip() else {}
        except Exception:
            j = {"ok": 200 <= st < 400, "text": text[:200000], "truncated": len(text) > 200000}
        if isinstance(j, dict):
            if "ok" not in j:
                j["ok"] = 200 <= st < 400
            j.setdefault("http", st)
            if j.get("password"):
                j.setdefault("_warning", "返回含临时 SSH 凭据，勿写入日志/聊天记录")
            return st, j
        return st, {"ok": 200 <= st < 400, "http": st, "data": j}
    except Exception as e:
        return 0, {"ok": False, "error": "CONSOLE_TRANSPORT_ERROR", "message": str(e)[:200]}


def _console_post_guard(args):
    if _console_confirm(args):
        return None
    return {"ok": False, "error": "CONFIRMATION_REQUIRED",
            "message": "写操作需用户明确同意后传 confirm=true；请先用查询确认对象与影响"}


def _console_int(value, name):
    try:
        return int(value), None
    except Exception:
        return None, "%s 需要整数" % name


_CONSOLE_CATALOG = {
    "账号": [
        "POST /plat/console/session — 当前会话(user/role)",
        "POST /plat/auth/profile — 资料/所在组/功能权限",
        "POST /plat/auth/password — 改密（需旧密码）",
    ],
    "组与网络": [
        "GET /plat/groups — 我负责的组",
        "POST /plat/groups/apply — 申请新组（管理员审批）",
        "GET /plat/console/groups — 全部组（管理员）",
        "GET /plat/console/mid/groups — 中间服务分组（证书/节点/MQTT 端口）",
        "POST /plat/console/mid/groups — 建资源组（管理员，{name}）",
        "POST /plat/console/mid/groups/<gid>/disable — 停用组（管理员）",
        "GET /plat/console/node/netcfg?group=<gid> — 组 ZT/ET 网络配置",
        "POST /plat/console/node/netcfg — 保存组 ZT/ET（{group,zt_network_id,et_config_cmd}）",
    ],
    "审批与权限": [
        "GET /plat/approvals — 申请单列表",
        "POST /plat/approvals/decide — 审批申请单（{id,approve,comment}）",
        "GET /plat/access/me — 我的权限/组/申请",
        "POST /plat/access/request — 申请功能（{kind,reason}）",
        "POST /plat/access/cancel — 取消申请（{id}）",
        "GET /plat/access/requests — 申请列表",
        "POST /plat/access/decide — 审批申请（{id,approve,comment}）",
        "GET /plat/access/accounts — 账号与权限矩阵（管理员/本组）",
        "POST /plat/access/grant — 直接授权/撤销（{key,feature,on}）",
        "GET /plat/console/approvals — 控制台待答复审批",
        "POST /plat/console/approvals/respond — 答复审批",
    ],
    "节点与 SSH": [
        "GET /plat/console/live/nodes — 实时节点/Agent（在线、能力）",
        "GET /plat/console/mid/nodes — 中间服务节点",
        "GET /plat/console/nodes/switch — Agent 接收任务开关",
        "POST /plat/console/nodes/switch — 关闭/打开 Agent 接单（{host,agent_id,enabled}）",
        "GET /plat/console/mid/ssh/requests — SSH 临时通道申请",
        "POST /plat/console/mid/ssh/requests — 发起 SSH 申请（{hostname,ttl_sec,requester,purpose}）",
        "GET /plat/console/mid/ssh/requests/<id> — 申请详情（批准后含临时凭据）",
        "POST /plat/console/mid/ssh/requests/<id>/<action> — approve/reject/revoke",
    ],
    "任务与调度": [
        "GET /plat/console/live/tasks?limit=80 — 实时任务",
        "GET /plat/console/tasks/queue — 排队任务",
        "GET /plat/console/tasks/detail?ref=<id> — 任务经过/事件",
        "POST /plat/console/tasks/preflight — 可派发 Agent 预检（{caps,group}）",
        "POST /plat/console/tasks/dispatch — 派发任务（{msg,caps,kind,group,target{host,agent_id},priority}）",
        "POST /plat/console/tasks/cancel — 取消任务（{task_id}）",
        "POST /plat/console/tasks/retry — 重试任务（{task_id}）",
        "GET /plat/console/schedules — 定时任务",
        "POST /plat/console/schedules — 新增定时任务",
        "POST /plat/console/schedules/remove — 删除定时任务（{job_id}）",
    ],
    "实时概览": [
        "GET /plat/console/live/summary — 运行总览（健康/节点/MCP/KG）",
        "GET /plat/console/live/keys — 密钥/Key 服务状态",
        "GET /plat/console/live/mcp — MCP 网关状态",
        "GET /plat/console/v2/fleet?environment=production&window=1&group= — 节点池",
        "GET /plat/console/v2/resources?environment=production&days=1&group= — 资源用量",
        "GET /plat/console/v2/projects/<slug> — 项目进度",
        "GET /plat/console/live/usage — 用量",
        "GET /plat/console/metrics — 指标",
        "GET /plat/console/alerts — 告警",
    ],
    "会话/审计/配额": [
        "GET /plat/console/sessions — 登录会话",
        "POST /plat/console/sessions/revoke_one — 撤销某会话（{jti}）",
        "POST /plat/console/sessions/cleanup — 清理过期会话",
        "POST /plat/console/sessions/revoke — 撤销全部会话",
        "GET /plat/console/live/audit?limit=120 — 审计流水",
        "GET /plat/console/audit/unified — 统一事件",
        "POST /plat/console/audit/prune — 清理审计（{days}）",
        "GET /plat/console/budgets — 配额",
        "POST /plat/console/budgets — 设置配额",
        "GET /plat/console/billing?month= — 计费",
        "GET /plat/console/shares — 分享链接",
        "POST /plat/console/shares — 新建分享（{project_key,expires_days,watermark}）",
        "POST /plat/console/shares/revoke — 撤销分享（{id}）",
    ],
    "文件与网盘": [
        "GET /plat/console/quark/projects — 夸克项目绑定（quark_* 工具更全）",
        "GET /plat/console/quark/summary|nodes|links|leases|settings|schedules — 夸克运行状态",
        "POST /plat/console/quark/projects/bind — 绑定夸克项目",
        "POST /plat/console/quark/settings — 夸克设置",
        "POST /plat/console/quark/nodes — 夸克节点",
        "GET /plat/console/admin/registry?group= — 项目登记",
    ],
    "项目协作/算力": [
        "项目协作全部接口由 collab_* 工具覆盖（30 个 + collab_compute_requests/collab_compute_decide 等）",
        "GET/POST /plat/collab/<route> — 也可用 console_api 直接调",
    ],
    "旧运维控制台（/mid/api）": [
        "GET /mid/api/alert/list?limit=50 — 告警",
        "GET /mid/api/approval/pending?limit=50 — 待办审批",
        "GET /mid/api/registry/hosts — 主机注册表（?include_offline=1）",
        "GET /mid/api/registry/dispatch_switch — 派单开关",
        "GET /mid/api/agents/matrix — Agent 矩阵（能力/空闲）",
        "GET /mid/api/console/tasks?limit=8 — 运行控制台任务",
        "GET /mid/api/console/tasks/<uid>?events=1 — 任务与事件",
        "POST /mid/api/registry/dispatch — 派发任务（{task_id,msg,...}，中间服务口径）",
        "（这些与 console.html 运维控制台登录后调的同一组接口，用中间服务会话调用）",
    ],
}


def _tool_console_api(cfg, args):
    args = args or {}
    method = str(args.get("method") or "GET").upper()
    if method not in ("GET", "POST"):
        return {"ok": False, "error": "METHOD_NOT_ALLOWED", "message": "只支持 GET/POST"}
    path = str(args.get("path") or "").strip()
    if not path.startswith(("/plat/", "/mid/")):
        return {"ok": False, "error": "BAD_PATH",
                "message": "path 必须以 /plat/（平台控制台）或 /mid/api/（旧运维控制台）开头（同一站点内）"}
    query, err = _console_obj(args.get("query"), "query")
    if err:
        return {"ok": False, "error": "BAD_ARGS", "message": err}
    body, err = _console_obj(args.get("body"), "body")
    if err:
        return {"ok": False, "error": "BAD_ARGS", "message": err}
    if query:
        path += ("&" if "?" in path else "?") + urllib.parse.urlencode(query, doseq=True)
    if method == "POST":
        g = _console_post_guard(args)
        if g:
            return g
    timeout = 60
    try:
        if args.get("timeout"):
            timeout = max(5, min(180, int(args["timeout"])))
    except Exception:
        timeout = 60
    st, j = _console_http(cfg, method, path, body if method == "POST" else None, timeout=timeout)
    return j


def _tool_console_catalog(cfg, args):
    args = args or {}
    cat = str(args.get("category") or "").strip()
    data = _CONSOLE_CATALOG
    if cat:
        data = {k: v for k, v in _CONSOLE_CATALOG.items() if cat in k} or _CONSOLE_CATALOG
    return {"ok": True,
            "note": "这是 console-next / console.html 网页实际调用的接口清单（配合 console_api 用）；"
                    "写操作需 confirm=true。项目协作优先用 collab_*；MCP 网关用 mid_mcp_catalog/mid_mcp_exec；"
                    "知识图谱用 mid_kg；夸克用 quark_*。"
                    "/plat/* 走平台会话；旧运维控制台 console.html 的中间服务接口是 /mid/api/*（用中间服务会话）。",
            "web": "https://console.modelatom.cn/console-next/ 或 console.html（运维控制台）",
            "categories": data}


def _tool_console_me(cfg, args):
    out = {}
    st1, j1 = _console_http(cfg, "POST", "/plat/console/session", {}, timeout=20)
    out["session"] = j1
    st2, j2 = _console_http(cfg, "POST", "/plat/auth/profile", {}, timeout=20)
    out["profile"] = j2
    out["ok"] = bool(j1.get("ok")) and bool(j2.get("ok", True))
    if not out["ok"]:
        out["error"] = j1.get("error") or j2.get("error") or "CONSOLE_ME_FAILED"
    return out


def _tool_console_approvals(cfg, args):
    args = args or {}
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        return _console_http(cfg, "GET", "/plat/approvals")[1]
    if action == "decide":
        g = _console_post_guard(args)
        if g:
            return g
        iid, err = _console_int(args.get("id"), "id")
        if err:
            return {"ok": False, "error": "BAD_ARGS", "message": err}
        approve = args.get("approve")
        if isinstance(approve, str):
            approve = approve.strip().lower() in ("true", "1", "yes", "y")
        if approve is None:
            return {"ok": False, "error": "BAD_ARGS", "message": "decide 需要 approve（true/false）"}
        return _console_http(cfg, "POST", "/plat/approvals/decide",
                             {"id": iid, "approve": bool(approve),
                              "comment": str(args.get("comment") or "")})[1]
    return {"ok": False, "error": "BAD_ACTION", "message": "action 支持 list | decide"}


def _tool_console_access(cfg, args):
    args = args or {}
    action = str(args.get("action") or "me").strip().lower()
    if action == "me":
        return _console_http(cfg, "GET", "/plat/access/me")[1]
    if action == "requests":
        return _console_http(cfg, "GET", "/plat/access/requests")[1]
    if action == "accounts":
        return _console_http(cfg, "GET", "/plat/access/accounts")[1]
    g = _console_post_guard(args)
    if g:
        return g
    if action == "request":
        kind = str(args.get("kind") or "").strip()
        if not kind:
            return {"ok": False, "error": "BAD_ARGS", "message": "request 需要 kind（kg/compute/agent）"}
        return _console_http(cfg, "POST", "/plat/access/request",
                             {"kind": kind, "reason": str(args.get("reason") or "")})[1]
    if action == "cancel":
        iid, err = _console_int(args.get("id"), "id")
        if err:
            return {"ok": False, "error": "BAD_ARGS", "message": err}
        return _console_http(cfg, "POST", "/plat/access/cancel", {"id": iid})[1]
    if action == "decide":
        iid, err = _console_int(args.get("id"), "id")
        if err:
            return {"ok": False, "error": "BAD_ARGS", "message": err}
        approve = args.get("approve")
        if isinstance(approve, str):
            approve = approve.strip().lower() in ("true", "1", "yes", "y")
        if approve is None:
            return {"ok": False, "error": "BAD_ARGS", "message": "decide 需要 approve（true/false）"}
        return _console_http(cfg, "POST", "/plat/access/decide",
                             {"id": iid, "approve": bool(approve),
                              "comment": str(args.get("comment") or "")})[1]
    if action == "grant":
        key = str(args.get("key") or "").strip()
        feature = str(args.get("feature") or "").strip()
        if not key or not feature:
            return {"ok": False, "error": "BAD_ARGS", "message": "grant 需要 key（账号）与 feature"}
        on = args.get("on")
        if isinstance(on, str):
            on = on.strip().lower() in ("true", "1", "yes", "y")
        return _console_http(cfg, "POST", "/plat/access/grant",
                             {"key": key, "feature": feature, "on": bool(on)})[1]
    return {"ok": False, "error": "BAD_ACTION",
            "message": "action 支持 me | request | cancel | requests | decide | accounts | grant"}


def _tool_console_groups(cfg, args):
    args = args or {}
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        return _console_http(cfg, "GET", "/plat/groups")[1]
    if action == "all":
        return _console_http(cfg, "GET", "/plat/console/groups")[1]
    if action == "mid":
        return _console_http(cfg, "GET", "/plat/console/mid/groups")[1]
    if action == "netcfg":
        gid = str(args.get("group") or "").strip()
        if not gid:
            return {"ok": False, "error": "BAD_ARGS", "message": "netcfg 需要 group"}
        return _console_http(cfg, "GET", "/plat/console/node/netcfg?group=" + urllib.parse.quote(gid))[1]
    g = _console_post_guard(args)
    if g:
        return g
    if action == "apply":
        gid = str(args.get("group") or "").strip().lower()
        if not gid:
            return {"ok": False, "error": "BAD_ARGS", "message": "apply 需要 group（如 g-cfdteam）"}
        return _console_http(cfg, "POST", "/plat/groups/apply",
                             {"group_id": gid, "note": str(args.get("note") or "")})[1]
    if action == "create":
        name = str(args.get("name") or "").strip().lower()
        if not name:
            return {"ok": False, "error": "BAD_ARGS", "message": "create 需要 name（资源组名，如 g-cfdteam）"}
        return _console_http(cfg, "POST", "/plat/console/mid/groups", {"name": name})[1]
    if action == "disable":
        gid = str(args.get("group") or "").strip()
        if not gid:
            return {"ok": False, "error": "BAD_ARGS", "message": "disable 需要 group"}
        return _console_http(cfg, "POST", "/plat/console/mid/groups/"
                             + urllib.parse.quote(gid, safe="") + "/disable", {"actor": "admin"})[1]
    if action == "netcfg_set":
        gid = str(args.get("group") or "").strip()
        if not gid:
            return {"ok": False, "error": "BAD_ARGS", "message": "netcfg_set 需要 group"}
        return _console_http(cfg, "POST", "/plat/console/node/netcfg",
                             {"group": gid,
                              "zt_network_id": str(args.get("zt_network_id") or ""),
                              "et_config_cmd": str(args.get("et_config_cmd") or "")})[1]
    return {"ok": False, "error": "BAD_ACTION",
            "message": "action 支持 list | apply | all | mid | create | disable | netcfg | netcfg_set"}


def _tool_console_nodes(cfg, args):
    args = args or {}
    action = str(args.get("action") or "live").strip().lower()
    if action == "live":
        path = "/plat/console/live/nodes"
        inc = args.get("include_test")
        if inc is True or str(inc).strip().lower() in ("true", "1", "yes"):
            path += "?include_test=1"
        return _console_http(cfg, "GET", path)[1]
    if action == "mid":
        return _console_http(cfg, "GET", "/plat/console/mid/nodes")[1]
    if action == "switch_list":
        return _console_http(cfg, "GET", "/plat/console/nodes/switch")[1]
    if action == "ssh_list":
        return _console_http(cfg, "GET", "/plat/console/mid/ssh/requests")[1]
    if action == "ssh_get":
        iid = str(args.get("id") or "").strip()
        if not iid:
            return {"ok": False, "error": "BAD_ARGS", "message": "ssh_get 需要 id"}
        return _console_http(cfg, "GET", "/plat/console/mid/ssh/requests/" + urllib.parse.quote(iid, safe=""))[1]
    g = _console_post_guard(args)
    if g:
        return g
    if action == "switch_set":
        body = {"host": str(args.get("host") or ""), "agent_id": str(args.get("agent_id") or ""),
                "enabled": bool(args.get("enabled"))}
        if not body["host"]:
            return {"ok": False, "error": "BAD_ARGS", "message": "switch_set 需要 host、agent_id、enabled"}
        return _console_http(cfg, "POST", "/plat/console/nodes/switch", body)[1]
    if action == "ssh_create":
        host = str(args.get("host") or args.get("hostname") or "").strip()
        if not host:
            return {"ok": False, "error": "BAD_ARGS", "message": "ssh_create 需要 host（目标主机名）"}
        ttl, err = _console_int(args.get("ttl_sec") or 3600, "ttl_sec")
        if err:
            return {"ok": False, "error": "BAD_ARGS", "message": err}
        return _console_http(cfg, "POST", "/plat/console/mid/ssh/requests",
                             {"hostname": host, "ttl_sec": ttl,
                              "requester": str(args.get("requester") or "mcp"),
                              "purpose": str(args.get("purpose") or "MCP 申请")})[1]
    if action == "ssh_action":
        iid = str(args.get("id") or "").strip()
        act = str(args.get("act") or "").strip().lower()
        if not iid or act not in ("approve", "reject", "revoke"):
            return {"ok": False, "error": "BAD_ARGS",
                    "message": "ssh_action 需要 id 与 act=approve|reject|revoke"}
        body = {"actor": "admin", "force": True} if act == "revoke" else {"approver": "admin"}
        return _console_http(cfg, "POST", "/plat/console/mid/ssh/requests/"
                             + urllib.parse.quote(iid, safe="") + "/" + act, body)[1]
    return {"ok": False, "error": "BAD_ACTION",
            "message": "action 支持 live | mid | switch_list | switch_set | ssh_list | ssh_get | ssh_create | ssh_action"}


def _tool_console_tasks(cfg, args):
    args = args or {}
    action = str(args.get("action") or "live").strip().lower()
    if action == "live":
        limit, err = _console_int(args.get("limit") or 80, "limit")
        if err:
            return {"ok": False, "error": "BAD_ARGS", "message": err}
        return _console_http(cfg, "GET", "/plat/console/live/tasks?limit=%d" % max(1, min(500, limit)))[1]
    if action == "queue":
        return _console_http(cfg, "GET", "/plat/console/tasks/queue")[1]
    if action == "detail":
        ref = str(args.get("ref") or args.get("task_id") or "").strip()
        if not ref:
            return {"ok": False, "error": "BAD_ARGS", "message": "detail 需要 ref 或 task_id"}
        return _console_http(cfg, "GET", "/plat/console/tasks/detail?ref=" + urllib.parse.quote(ref, safe=""))[1]
    if action == "preflight":
        caps = [x.strip() for x in str(args.get("caps") or "").split(",") if x.strip()]
        return _console_http(cfg, "POST", "/plat/console/tasks/preflight",
                             {"caps": caps, "group": str(args.get("group") or "全部节点")})[1]
    g = _console_post_guard(args)
    if g:
        return g
    if action == "dispatch":
        msg = str(args.get("msg") or "").strip()
        host = str(args.get("host") or "").strip()
        agent_id = str(args.get("agent_id") or "").strip()
        if not msg or not host or not agent_id:
            return {"ok": False, "error": "BAD_ARGS",
                    "message": "dispatch 需要 msg、host、agent_id（可先 preflight 看候选）"}
        caps = [x.strip() for x in str(args.get("caps") or "").split(",") if x.strip()]
        prio, err = _console_int(args.get("priority") or 5, "priority")
        if err:
            return {"ok": False, "error": "BAD_ARGS", "message": err}
        return _console_http(cfg, "POST", "/plat/console/tasks/dispatch",
                             {"msg": msg, "caps": caps, "kind": "interactive",
                              "group": str(args.get("group") or "全部节点"),
                              "target": {"host": host, "agent_id": agent_id},
                              "priority": prio}, timeout=90)[1]
    if action in ("cancel", "retry"):
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            return {"ok": False, "error": "BAD_ARGS", "message": "%s 需要 task_id" % action}
        return _console_http(cfg, "POST", "/plat/console/tasks/" + action, {"task_id": task_id})[1]
    return {"ok": False, "error": "BAD_ACTION",
            "message": "action 支持 live | queue | detail | preflight | dispatch | cancel | retry"}


def _tool_console_sessions(cfg, args):
    args = args or {}
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        return _console_http(cfg, "GET", "/plat/console/sessions")[1]
    g = _console_post_guard(args)
    if g:
        return g
    if action == "revoke_one":
        jti = str(args.get("jti") or "").strip()
        if not jti:
            return {"ok": False, "error": "BAD_ARGS", "message": "revoke_one 需要 jti"}
        return _console_http(cfg, "POST", "/plat/console/sessions/revoke_one", {"jti": jti})[1]
    if action == "cleanup":
        return _console_http(cfg, "POST", "/plat/console/sessions/cleanup", {})[1]
    if action == "revoke_all":
        return _console_http(cfg, "POST", "/plat/console/sessions/revoke", {})[1]
    return {"ok": False, "error": "BAD_ACTION", "message": "action 支持 list | revoke_one | cleanup | revoke_all"}


def _tool_console_live(cfg, args):
    args = args or {}
    action = str(args.get("action") or "summary").strip().lower()
    env = str(args.get("environment") or "production")
    group = str(args.get("group") or "")
    if action == "summary":
        return _console_http(cfg, "GET", "/plat/console/live/summary")[1]
    if action == "keys":
        return _console_http(cfg, "GET", "/plat/console/live/keys")[1]
    if action == "mcp":
        return _console_http(cfg, "GET", "/plat/console/live/mcp")[1]
    if action == "usage":
        return _console_http(cfg, "GET", "/plat/console/live/usage")[1]
    if action == "alerts":
        return _console_http(cfg, "GET", "/plat/console/alerts")[1]
    if action == "metrics":
        return _console_http(cfg, "GET", "/plat/console/metrics")[1]
    if action == "fleet":
        q = urllib.parse.urlencode({"environment": env, "window": str(args.get("window") or "1"),
                                    "group": group})
        return _console_http(cfg, "GET", "/plat/console/v2/fleet?" + q)[1]
    if action == "resources":
        q = urllib.parse.urlencode({"environment": env, "days": str(args.get("days") or "1"),
                                    "group": group})
        return _console_http(cfg, "GET", "/plat/console/v2/resources?" + q)[1]
    if action == "project":
        slug = str(args.get("slug") or "").strip()
        if not slug:
            return {"ok": False, "error": "BAD_ARGS", "message": "project 需要 slug（项目标识）"}
        return _console_http(cfg, "GET", "/plat/console/v2/projects/" + urllib.parse.quote(slug, safe=""))[1]
    if action == "audit":
        limit, err = _console_int(args.get("limit") or 120, "limit")
        if err:
            return {"ok": False, "error": "BAD_ARGS", "message": err}
        return _console_http(cfg, "GET", "/plat/console/live/audit?limit=%d" % max(1, min(500, limit)))[1]
    return {"ok": False, "error": "BAD_ACTION",
            "message": "action 支持 summary | keys | mcp | usage | alerts | metrics | fleet | resources | project | audit"}


# ---------------------------- collab 补充工具 ------------------------------
def _collab_extra(cfg, method, route, query=None, body=None, timeout=45):
    """直接调 /plat/collab/<route>（个人平台会话）。"""
    path = "/plat/collab/" + route
    if method == "GET":
        qs = [(k, v) for k, v in (query or {}).items() if v not in (None, "")]
        if qs:
            path += "?" + urllib.parse.urlencode(qs)
        return _console_http(cfg, "GET", path, timeout=timeout)[1]
    return _console_http(cfg, "POST", path, body if body is not None else {}, timeout=timeout)[1]


def _tool_collab_compute_requests(cfg, args):
    args = args or {}
    q = {"after": args.get("after")} if args.get("after") not in (None, "") else {}
    return _collab_extra(cfg, "GET", "compute/requests", query=q)


def _tool_collab_compute_decide(cfg, args):
    args = args or {}
    g = _console_post_guard(args)
    if g:
        return g
    gid, err = _console_int(args.get("grant_id"), "grant_id")
    if err:
        return {"ok": False, "error": "BAD_ARGS", "message": err}
    decision = str(args.get("decision") or "").strip().lower()
    if decision not in ("grant", "decline"):
        return {"ok": False, "error": "BAD_ARGS", "message": "decision 需为 grant 或 decline"}
    body = {"grant_id": gid, "decision": decision}
    if decision == "grant":
        host = str(args.get("host") or "").strip()
        cores, err = _console_int(args.get("cores"), "cores")
        if err or not host:
            return {"ok": False, "error": "BAD_ARGS", "message": "grant 需要 host、cores；minutes 可选"}
        body["host"] = host
        body["cores"] = cores
        if args.get("minutes") not in (None, ""):
            minutes, err = _console_int(args.get("minutes"), "minutes")
            if err:
                return {"ok": False, "error": "BAD_ARGS", "message": err}
            body["minutes"] = minutes
    return _collab_extra(cfg, "POST", "compute/decide", body=body)


def _tool_collab_agent_list(cfg, args):
    args = args or {}
    q = {"after": args.get("after")} if args.get("after") not in (None, "") else {}
    return _collab_extra(cfg, "GET", "agent/list", query=q)


def _tool_collab_agent_revoke(cfg, args):
    args = args or {}
    g = _console_post_guard(args)
    if g:
        return g
    aid, err = _console_int(args.get("agent_id"), "agent_id")
    if err:
        return {"ok": False, "error": "BAD_ARGS", "message": err}
    return _collab_extra(cfg, "POST", "agent/revoke", body={"agent_id": aid})


# ---------------------------------------------------------------------------
# AUTH-20261224：MCP 登录（用户名+密码；账号在中间服务 register 注册）
#   · 除 login/register/logout 外，所有工具必须先登录（没有账号不能用）
#   · 会话写 config 同目录 auth_session.json（中间 JWT 7 天；平台 JWT 用于夸克权限）
#   · 无人值守：config.json 可选 auth.username / auth.password 自动登录
# ---------------------------------------------------------------------------
AUTH_PUBLIC_TOOLS = ("login", "register", "logout")
# LOGOUT-20261225：显式 logout 后不再用 config.auth 自动登录（否则 logout 会被
#   立刻顶掉、形同虚设）；下一次显式 login/register 恢复。进程重启也会恢复。
_auth_auto_off = False
SESSION_FILE = "auth_session.json"


def _cfg_path():
    return os.environ.get("MODELATOM_MCP_CONFIG") or DEFAULT_CONFIG


def _session_path():
    return os.path.join(os.path.dirname(os.path.abspath(_cfg_path())), SESSION_FILE)


def _mid_base(cfg):
    a = cfg.get("auth") or {}
    return str(a.get("mid_base") or "https://ai.modelatom.cn").rstrip("/")


def _plat_base_url(cfg):
    return str((cfg.get("platform") or {}).get("base") or "https://console.modelatom.cn").rstrip("/")


def _post_json(url, body, timeout=15):
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    ctx = ssl._create_unverified_context() if url.startswith("https") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read(500).decode("utf-8", "replace"))
        except Exception:
            return e.code, {"error": "http_%d" % e.code}
    except Exception as e:
        return 0, {"error": str(e)[:200]}


def _jwt_exp(tok):
    try:
        parts = str(tok or "").split(".")
        if len(parts) < 2:
            return 0
        import base64 as _b64
        p = parts[1] + "=" * (-len(parts[1]) % 4)
        d = json.loads(_b64.urlsafe_b64decode(p.encode()).decode("utf-8"))
        return int(d.get("exp") or 0)
    except Exception:
        return 0


def _load_session():
    try:
        with open(_session_path(), encoding="utf-8") as f:
            s = json.load(f)
        if not isinstance(s, dict) or not s.get("mid_token"):
            return None
        now = time.time()
        if s.get("mid_exp") and now >= int(s["mid_exp"]) - 60:
            return None
        if s.get("plat_exp") and now >= int(s["plat_exp"]) - 60:
            s["plat_token"] = ""
        return s
    except Exception:
        return None


def _save_session(s):
    try:
        p = _session_path()
        with open(p, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(p, 0o600)
        except Exception:
            pass
        return True
    except Exception:
        return False


def _clear_session():
    try:
        os.remove(_session_path())
        return True
    except Exception:
        return False


def _do_login(cfg, username, password, platform_email=""):
    """中间服务登录（必须）+ 平台登录（夸克权限需要）。返回 (session|None, err)。"""
    st, j = _post_json(_mid_base(cfg) + "/api/login",
                       {"username": username, "password": password})
    if not (st == 200 and (j.get("success") or j.get("access_token"))):
        return None, "用户名或密码错误（中间服务 /api/login http=%s）" % st
    mid_tok = j.get("access_token") or ""
    sess = {"username": str(j.get("username") or username),
            "user_id": j.get("user_id"), "role": j.get("role") or "",
            "group_name": j.get("group_name") or "default",
            "mid_token": mid_tok, "mid_exp": _jwt_exp(mid_tok),
            "plat_token": "", "plat_exp": 0, "saved_at": int(time.time())}
    stp, jp = _post_json(_plat_base_url(cfg) + "/plat/auth/login",
                         {"email": platform_email or username, "password": password})
    if stp == 200 and jp.get("token"):
        sess["plat_token"] = jp.get("token")
        sess["plat_exp"] = _jwt_exp(jp.get("token")) or int(time.time()) + 7 * 86400
    _save_session(sess)
    return sess, ""


def tool_login(cfg, args):
    """登录（用户名+密码）：中间服务身份 + 平台会话（夸克/协作/控制台）。"""
    username = str(args.get("username") or "").strip()
    password = str(args.get("password") or "")
    platform_email = str(args.get("platform_email") or "").strip()
    if not username or not password:
        return {"ok": False, "error": "MISSING_CREDENTIALS",
                "message": "需要 username 和 password；没有账号先用 register 注册"}
    global _auth_auto_off
    _auth_auto_off = False
    sess, err = _do_login(cfg, username, password, platform_email=platform_email)
    if not sess:
        return {"ok": False, "error": "LOGIN_FAILED", "message": err}
    out = {"ok": True, "username": sess["username"], "role": sess["role"],
           "group_name": sess["group_name"],
           "platform_session": bool(sess.get("plat_token")),
           "mid_expires_at": sess.get("mid_exp")}
    if not sess.get("plat_token"):
        out["warning"] = ("平台会话未建立（平台无同名账号或密码不一致；"
                          "可在 login 用 platform_email 指定平台邮箱）："
                          "夸克文件、项目协作(collab_*)、网页控制台(console_*)不可用")
    return out


def tool_logout(cfg, args):
    global _auth_auto_off
    _auth_auto_off = True
    return {"ok": True, "logged_out": _clear_session()}


def tool_register(cfg, args):
    """在中间服务注册账号（并尽力创建同名平台账号），成功后自动登录。"""
    username = str(args.get("username") or "").strip()
    password = str(args.get("password") or "")
    display = str(args.get("display_name") or "").strip() or username
    if not username or not password:
        return {"ok": False, "error": "MISSING_CREDENTIALS",
                "message": "username/password 不能为空"}
    # 缓解：中间服务 /api/register 未做用户名唯一校验（会建重复用户名）——
    # 先用同名同密登录，能成功说明账号已存在 → 不重复创建，直接登录。
    st0, j0 = _post_json(_mid_base(cfg) + "/api/login",
                         {"username": username, "password": password})
    if st0 == 200 and (j0.get("success") or j0.get("access_token")):
        out = tool_login(cfg, {"username": username, "password": password})
        out["message"] = "账号已存在且密码一致，已直接登录（未重复创建）"
        return out
    st, j = _post_json(_mid_base(cfg) + "/api/register",
                       {"username": username, "password": password,
                        "display_name": display})
    if st != 200 or not (j.get("success") or j.get("user_id")):
        return {"ok": False, "error": "REGISTER_FAILED", "http": st,
                "message": str(j.get("error") or j)[:300]}
    # 平台账号（夸克权限按平台账号分组）——尽力而为
    plat_ok = False
    plat_err = ""
    stp, jp = _post_json(_plat_base_url(cfg) + "/plat/auth/register",
                         {"email": username, "password": password,
                          "display_name": display})
    if stp == 200 and not jp.get("error"):
        plat_ok = True
    else:
        plat_err = str(jp.get("error") or jp.get("detail") or ("http_%s" % stp))[:160]
    out = tool_login(cfg, {"username": username, "password": password})
    if not out.get("ok"):
        return out
    out["registered"] = True
    out["platform_account"] = plat_ok
    if not plat_ok:
        out["warning"] = ("中间服务账号已创建；平台账号创建失败（%s）。"
                          "无平台账号时夸克文件夹/拉取/上传不可用" % plat_err)
    return out


TOOLS = {
    "status": {"fn": tool_status, "desc": "MCP 自检：ZeroTier 是否就绪/已入网/IP、密钥、机器列表、临时通道"},
    "cos_upload": {"fn": tool_cos_upload, "desc": "直传文件到腾讯 COS（预签名，不经过阿里云）",
                   "schema": {"local": "string", "key": "string"}},
    "cos_download": {"fn": tool_cos_download, "desc": "从腾讯 COS 直链下载（预签名，不经过阿里云）",
                     "schema": {"key": "string", "local": "string"}},
    "cos_list": {"fn": tool_cos_list, "desc": "列出 COS 对象", "schema": {"prefix": "string"}},
    "list_hosts": {"fn": tool_list_hosts, "desc": "列出机器、候选路径，以及临时通道是否已配置"},
    "route_probe": {"fn": tool_route_probe, "desc": "探测直连路径（lan/zt/public）；都不通时提示临时通道状态",
                    "schema": {"host": "string"}},
    "temp_channel": {"fn": tool_temp_channel, "desc": "查看/申请临时 SSH 通道（5 分钟、500MB，由中间服务发放）",
                     "schema": {"host": "string", "reason": "string"}},
    "ssh_exec": {"fn": tool_ssh_exec, "desc": "在目标机器执行命令（自动选路：LAN→ZT→临时通道）",
                 "schema": {"host": "string", "command": "string", "timeout_s": "integer"}},
    "put_file": {"fn": tool_put_file, "desc": "上传文件到目标机器（SFTP，自动选路，返回速度）",
                 "schema": {"host": "string", "local": "string", "remote": "string"}},
    "get_file": {"fn": tool_get_file, "desc": "从目标机器下载文件（SFTP，自动选路，返回速度）",
                 "schema": {"host": "string", "remote": "string", "local": "string"}},
    "ls": {"fn": tool_ls, "desc": "列目标机器目录", "schema": {"host": "string", "path": "string"}},
    "project_submit": {
        "fn": tool_project_submit,
        "desc": "提交一条项目记录（进展/规划/项目档案/文件说明/交接/决策/问题/交付物）；用 project_id=16位 或 project=slug 定位项目（走 HTTPS 网关），或 host+root 直连节点；正文为 Markdown。结构化字段均为可选：tech=核心技术（Markdown）；tech_stack=技术栈标签（逗号或换行分隔）；next_steps=下一步（每行 任务|负责人|期限|状态|依赖，状态 done/doing/todo 或 已完成/执行中/待执行，后四项可省）；milestones=节点（每行 名称|状态|日期|说明，状态 done/doing/blocked/todo）；metrics=数量指标（每行 指标|值|单位|说明）；participants=参与人（每行 名字|角色|类型，类型 human/agent/worker）；risks=风险/阻塞（每行 风险|等级|应对|状态）。走网关的 project/project_id 提交时，paths 里的本机图片文件（png/jpg/jpeg/gif/webp/bmp/svg）会先上传到项目板 `_collab/attachments`，记录里改存远端路径；网页项目记录会显示缩略图/大图。",
        "schema": {"host": "string", "root": "string", "title": "string", "body": "string",
                   "author?": "string", "kind?": "string", "status?": "string",
                   "paths?": "string", "tags?": "string", "owner?": "string", "phase?": "string",
                   "progress?": "integer", "tech?": "string", "tech_stack?": "string",
                   "next_steps?": "string", "milestones?": "string", "metrics?": "string",
                   "participants?": "string", "risks?": "string",
                   "project?": "string", "project_id?": "string",
                   "token?" : "string"}},
    "project_pull": {
        "fn": tool_project_pull,
        "desc": "拉取项目记录（时间倒序，默认带 Markdown 正文；可按 since 只取新增）",
        "schema": {"host": "string", "root": "string", "since?": "string", "limit?": "integer"}},
    "project_view": {
        "fn": tool_project_view,
        "desc": "查看一条项目记录的完整 Markdown 正文",
        "schema": {"host": "string", "root": "string", "id": "string"}},
    "project_token": {
        "fn": tool_project_token,
        "desc": "从中间服务 HTTPS 拉取项目板 token（当前默认开放，12 小时有效）；其它 project_* 工具缺 token 时会自动调用它",
        "schema": {"refresh?": "boolean"}},
    "project_list": {
        "fn": tool_project_list,
        "desc": "列出控制台全部项目：id/名称/所在节点/root/进度/阶段/状态/参与人/记录数",
        "schema": {"token?": "string"}},
    "project_records": {
        "fn": tool_project_records,
        "desc": "拉取项目全部记录（含 Markdown 正文与结构化字段）；用 project_id=16位 或 project=slug 二选一，等价于控制台「项目进展板」",
        "schema": {"project?": "string", "project_id?": "string",
                   "limit?": "integer", "token?": "string"}},
    "project_create": {
        "fn": tool_project_create,
        "desc": "新建项目并登记到控制台「项目空间」（写云端 board.json，自动先备份）；16 位 project_id 自动生成并在返回里给出",
        "schema": {"name": "string", "host": "string", "root": "string",
                   "id?": "string", "desc?": "string", "token?": "string"}},
    "quark_enroll": {
        "fn": quark_transfer.tool_quark_enroll,
        "desc": "用共享入网密钥让本机 MCP 向中间服务自助申请独立的节点 token。成功后自动写入本机 config.json 的 quark_api.node_id/node_token，后续 request_link 使用本机身份；token 不返回给调用方。enroll_key 可在查询参数传入，或预先写在 config 的 quark_api.enroll_key。",
        "schema": {"enroll_key?": "string", "name?": "string", "host?": "string", "force?": "boolean"}},
    "quark_request_link": {
        "fn": quark_transfer.tool_quark_request_link,
        "desc": "向中间服务申请项目夸克的临时传输权限/链接。project=项目名（对应夸克 project_bck/<project>），action=read|write。返回 pending 表示等待管理员在中间服务批准（默认 1 天）；批准后重新调用返回 1 天有效的带权限链接。链接可交给另一台电脑的 MCP/下载器使用，是 bearer 凭证，不要外传。本机缺少 node_token 但 config 有 quark_api.enroll_key 时会先自动自助入网并把本机节点 token 写入配置；P7 项目对所有已入网节点自动放行 read/write 7 天。",
        "schema": {"project": "string", "action?": "string", "agent?": "string", "reason?": "string"}},
    "quark_download": {
        "fn": quark_transfer.tool_quark_download,
        "desc": "消费一条中间服务下发的夸克链接，把项目文件直连下载到 local_dir（不经过阿里云）。**默认异步**：dry_run=false 立即返回 {async:true, task_id}，用 quark_task(action=status) 轮询进展；dry_run 计划与 async=false 为同步执行（计划任务内部使用）。默认只下载云端有而本地没有的；本地已有但内容不同列为 conflict，不覆盖（安全）；overwrite=true 才覆盖。paths 可限定相对路径/前缀/通配符。执行中有逐文件与大文件字节进度日志；单个文件失败只记 failed 不中断整轮（结果含 failed 计数，ok=false 时重跑即可补齐）。超过 50MiB 的大文件自动走中间服务的夸克网页会话换临时直链（需要云端已完成一次网页扫码登录，会话过期时返回 WEB_SESSION_* 错误）。",
        "schema": {"link": "string", "local_dir": "string", "paths?": "string",
                   "dry_run?": "boolean", "overwrite?": "boolean",
                   "async?": "boolean"}},
    "quark_upload": {
        "fn": quark_transfer.tool_quark_upload,
        "desc": "消费一条 write 权限的夸克链接，把 local_dir 直连上传/覆盖到项目（不经过阿里云）。**默认异步**：dry_run=false 立即返回 {async:true, task_id}，用 quark_task(action=status) 轮询进展（同步多 GB 会阻塞调用直至超时）；dry_run 计划与 async=false 为同步执行（计划任务内部使用）。执行时同名不同内容先暂存→旧文件移到统一 _待删 目录→新文件移到原路径，项目目录不会出现同名两份。_待删 由用户以后手动删除到回收站。paths 可限定相对路径/前缀/通配符。>8MB 文件有传输进度心跳，单个文件失败只记 failed 不中断整轮（结果含 failed 计数，重跑自动跳过已传文件）。首次全量会调用中间服务的内容哈希索引（夸克官方 list 无 hash；>50MB 文件无法下载哈希，按大小/manifest/l_shot_at 判断）。无法证明内容变化的旧文件默认跳过并标记 unverified，不会被批量替换；确认要覆盖时传 allow_unverified=true。",
        "schema": {"link": "string", "local_dir": "string", "paths?": "string",
                   "dry_run?": "boolean", "allow_unverified?": "boolean",
                   "async?": "boolean"}},
    "quark_project_bind": {
        "fn": quark_transfer.tool_quark_project_bind,
        "desc": "把平台项目绑定到夸克目录（每个项目页/管理页也可操作）。三种来源：mode=existing + folder_path 或 folder_fid 复用已有目录；mode=share + share_url（可选 share_passcode）由平台网页会话服务端转存到账号并绑定；mode=create + create_path（默认 project_bck/<project>）新建目录。新建绑定默认对所有已入网节点自动放行 read,write 7 天（auto_node_id='*'，可改成具体节点）。share 导入是异步的：返回 source_status=importing 时再次调用本工具查询，ready 后生效；source_status=failed 时看 source_error。本机没有 node_token 时会先自动入网。",
        "schema": {"project": "string", "mode?": "string", "folder_path?": "string",
                   "folder_fid?": "string", "share_url?": "string",
                   "share_passcode?": "string", "create_path?": "string",
                   "name?": "string", "local_host?": "string", "local_root?": "string",
                   "auto_node_id?": "string", "auto_action?": "string",
                   "auto_lease_s?": "number", "auto_enabled?": "boolean",
                   "reimport?": "boolean"}},
    "quark_projects": {
        "fn": quark_transfer.tool_quark_projects,
        "desc": "列出本节点可用的夸克项目绑定（项目键、夸克目录、本地源、自动放行规则、来源与二维码状态），用于新电脑入网后自助发现可申请链接的项目。只返回安全字段，不含任何 token/Cookie；缺 node_token 时会先自动入网。",
        "schema": {},
    },
    "quark_task": {
        "fn": quark_transfer.tool_quark_task,
        "desc": "轮询异步夸克传输任务（quark_upload/quark_download 默认异步，立即返回 task_id 后用本工具轮询）。action=status（默认，需 task_id）：返回 status/elapsed_s/log_tail（带时间戳的阶段日志 upload_pre→sha1_states→get_upload_urls→parts→finish 与传输心跳），完成后附 result（uploaded/replaced/skip/failed 等计数）；action=list：最近任务列表。任务运行在 MCP 进程内，进程重启会丢失。",
        "schema": {
            "action": {"type": "string", "description": "status（默认）或 list"},
            "task_id": {"type": "string", "description": "任务 id（action=status 必填）"},
            "tail": {"type": "integer", "description": "日志尾部行数，默认 40，最大 400"},
        },
    },
    "mid_mcp_catalog": {
        "fn": _tool_mid_catalog,
        "desc": "拉取线上 MCP 工具目录（中间服务 MCP 网关：Adams / Abaqus / StarCCM / Ansys / HyperWorks / matlab 等约21个服务器、500+工具）。detail=brief|full；mcp=按服务器名过滤。凭据由平台在线下发（本地只放启动Token，授权Token线上换取、可随时吊销）。",
        "schema": {"detail?": "string", "mcp?": "string"}},
    "mid_mcp_exec": {
        "fn": _tool_mid_exec,
        "desc": "执行线上 MCP 服务器的工具（经平台代理：带策略校验与审计）。mcp=服务器名（先用 mid_mcp_catalog 查），tool=工具名，args=JSON对象或JSON字符串。",
        "schema": {"mcp": "string", "tool": "string", "args?": "string"}},
    "mid_approvals": {
        "fn": _tool_mid_approvals,
        "desc": "查看待审批列表（只读）。MCP 只能提交申请/查看状态，不能审批——审批必须由人在控制台完成。",
        "schema": {}},
    "mid_kg": {
        "fn": _tool_mid_kg,
        "desc": "知识图谱查询（经平台→中间服务 /api/knowledge/graph：实体/关系图）。q=关键词、limit=条数可选。",
        "schema": {"q?": "string", "limit?": "string"}},
    "quark_schedule": {
        "fn": quark_transfer.tool_quark_schedule,
        "desc": "管理本机项目的定时同步（节点本地 Windows 任务计划，平台记录状态）。action=set 注册/更新：project、local_dir 必填，direction=upload|download|both，默认 upload；周期 interval_s（秒，最少 300）或 daily_time=HH:MM 每天定时；paths 限定范围；overwrite 仅下载方向（用云端覆盖本地旧文件）；enabled=false 暂停。set 会同时创建本机计划任务（QuarkSync_<project>，日志 quark_sync_<project>.log）。action=remove 删除平台记录与本机任务；action=list 查询；action=run 立即执行一次并把结果回报平台。每次运行自带瞬态重试（链接申请、传输各 1 次），单文件失败不中断，结果与失败明细回报 last_status/last_error。",
        "schema": {"action?": "string", "project?": "string", "direction?": "string",
                   "local_dir?": "string", "interval_s?": "number",
                   "daily_time?": "string", "paths?": "string",
                   "overwrite?": "boolean", "enabled?": "boolean",
                   "register_task?": "boolean"}},
    "login": {
        "fn": tool_login,
        "desc": "登录（username+password 必填；账号用 register 注册）。同时拿中间服务 JWT 与平台会话（平台登录用注册邮箱，默认 username；不一致时用 platform_email）。除 login/register/logout 外所有工具必须先登录；成功后写本机会话 auth_session.json",
        "schema": {"username": "string", "password": "string", "platform_email?": "string"}},
    "register": {
        "fn": tool_register,
        "desc": "注册新账号：中间服务必建，平台账号尽力同建（夸克权限需要平台账号），成功后自动登录",
        "schema": {"username": "string", "password": "string", "display_name?": "string"}},
    "logout": {"fn": tool_logout, "desc": "退出登录（删除本机会话 auth_session.json）",
               "schema": {}},
    "quark_my_folders": {
        "fn": quark_transfer.tool_quark_my_folders,
        "desc": "列出当前登录账号【有权限】的夸克文件夹（平台按账号分组授权）；拉取/上传只能针对这些项目",
        "schema": {}},
    "quark_ls": {
        "fn": quark_transfer.tool_quark_ls,
        "desc": "列出有权限项目里的夸克目录内容。project 必填；path 相对项目根（如 sub/dir）；recursive=true 递归；size 默认单层200/递归500，上限1000",
        "schema": {"project": "string", "path?": "string",
                   "recursive?": "boolean", "size?": "integer"}},
    # -------------------- COLLAB-20261226：协作补充工具 --------------------
    "collab_compute_requests": {
        "fn": _tool_collab_compute_requests,
        "desc": "【算力审批】资源组负责人查看向本组申请算力的待批单（grant_id、申请人、核数/分钟、状态、job 状态）。只返回安全字段；审批用 collab_compute_decide。",
        "schema": {"after?": "string"},
    },
    "collab_compute_decide": {
        "fn": _tool_collab_compute_decide,
        "desc": "【算力审批】资源组负责人批准/拒绝算力申请。decision=grant 需 host、cores（minutes 可选，默认按申请）；decision=decline 只需 grant_id。写操作需 confirm=true。",
        "schema": {"grant_id": "integer", "decision": "string", "host?": "string",
                   "cores?": "integer", "minutes?": "integer", "confirm?": "boolean"},
    },
    "collab_agent_list": {
        "fn": _tool_collab_agent_list,
        "desc": "查看本人项目协作 Agent 设备授权（agent_id、标签、到期、撤销）。用账号密码登录的 MCP 通常不用设备授权；此项对应网页“连接 Agent”的设备清单。",
        "schema": {"after?": "string"},
    },
    "collab_agent_revoke": {
        "fn": _tool_collab_agent_revoke,
        "desc": "撤销本人某个项目协作设备（独立 mid_collab 客户端）的授权。agent_id 必填；写操作需 confirm=true。",
        "schema": {"agent_id": "integer", "confirm?": "boolean"},
    },
    # -------------------- CONSOLE-20261226：网页控制台动作 --------------------
    "console_api": {
        "fn": _tool_console_api,
        "desc": "【网页同款接口】用登录账号直接调 console-next / console.html 的站内接口（/plat/* 用平台会话；/mid/api/* 用中间服务会话）。先用 console_catalog 看清单；GET 直接调，POST 需 confirm=true。权限由服务端按账号判定（非管理员会 403）。",
        "schema": {"path": "string", "method?": "string", "query?": "string",
                   "body?": "string", "confirm?": "boolean", "timeout?": "integer"},
    },
    "console_catalog": {
        "fn": _tool_console_catalog,
        "desc": "列出网页控制台可调接口（分组清单 + 方法 + 用途），配合 console_api 使用；category 可按“组/审批/节点/任务/概览/会话/文件”过滤。",
        "schema": {"category?": "string"},
    },
    "console_me": {
        "fn": _tool_console_me,
        "desc": "查看当前登录账号的网页控制台会话与资料：角色、邮箱、所在组、功能权限（kg/compute/agent）、是否管理员。",
        "schema": {},
    },
    "console_approvals": {
        "fn": _tool_console_approvals,
        "desc": "审批（账号加入/建组等申请单）。action=list 查看待批；action=decide + id + approve(true/false) + comment 审批（需 confirm=true）。",
        "schema": {"action?": "string", "id?": "integer", "approve?": "boolean",
                   "comment?": "string", "confirm?": "boolean"},
    },
    "console_access": {
        "fn": _tool_console_access,
        "desc": "权限与治理。action=me（我的权限/申请）、request（kind=kg/compute/agent + reason）、cancel（id）、requests（申请列表）、decide（id+approve+comment）、accounts（账号与权限矩阵）、grant（key+feature+on）。写操作需 confirm=true。",
        "schema": {"action?": "string", "kind?": "string", "reason?": "string",
                   "id?": "integer", "approve?": "boolean", "comment?": "string",
                   "key?": "string", "feature?": "string", "on?": "boolean",
                   "confirm?": "boolean"},
    },
    "console_groups": {
        "fn": _tool_console_groups,
        "desc": "组与网络。action=list（我的组）、apply（group 申请新组）、all（全部组，管理员）、mid（中间服务分组/证书节点/MQTT）、create（name 建资源组，管理员）、disable（group 停用）、netcfg（group 查 ZT/ET）、netcfg_set（group+zt_network_id+et_config_cmd）。写操作需 confirm=true。纯协作组用 collab_create_group。",
        "schema": {"action?": "string", "group?": "string", "note?": "string",
                   "name?": "string", "zt_network_id?": "string",
                   "et_config_cmd?": "string", "confirm?": "boolean"},
    },
    "console_nodes": {
        "fn": _tool_console_nodes,
        "desc": "节点与 SSH。action=live（实时节点/Agent）、mid（中间服务节点）、switch_list、switch_set（host+agent_id+enabled 接单开关）、ssh_list、ssh_get（id，批准后含临时凭据）、ssh_create（host+ttl_sec+purpose）、ssh_action（id+act=approve/reject/revoke）。写操作需 confirm=true。",
        "schema": {"action?": "string", "include_test?": "boolean", "host?": "string",
                   "agent_id?": "string", "enabled?": "boolean", "id?": "integer",
                   "act?": "string", "ttl_sec?": "integer", "requester?": "string",
                   "purpose?": "string", "confirm?": "boolean"},
    },
    "console_tasks": {
        "fn": _tool_console_tasks,
        "desc": "任务与调度。action=live（实时任务）、queue、detail（ref/task_id）、preflight（caps,group 可派发 Agent）、dispatch（msg+host+agent_id+group+caps,priority 派任务）、cancel/retry（task_id）。派发/取消/重试是写操作，需 confirm=true。",
        "schema": {"action?": "string", "limit?": "integer", "ref?": "string",
                   "task_id?": "string", "msg?": "string", "caps?": "string",
                   "group?": "string", "host?": "string", "agent_id?": "string",
                   "priority?": "integer", "confirm?": "boolean"},
    },
    "console_sessions": {
        "fn": _tool_console_sessions,
        "desc": "登录会话管理。action=list、revoke_one（jti）、cleanup、revoke_all（撤销全部会话，所有人需重新登录）。写操作需 confirm=true。",
        "schema": {"action?": "string", "jti?": "string", "confirm?": "boolean"},
    },
    "console_live": {
        "fn": _tool_console_live,
        "desc": "运行概览。action=summary、keys、mcp、usage、alerts、metrics、fleet（节点池）、resources（资源用量）、project（slug 项目进度）、audit（limit 审计流水）。",
        "schema": {"action?": "string", "environment?": "string", "window?": "string",
                   "days?": "string", "group?": "string", "slug?": "string",
                   "limit?": "integer"},
    },

}


if _collab_bridge is not None:
    try:
        _collab_bridge.register(TOOLS, lambda c: _plat_base_url(c))
    except Exception as _e:
        _log("collab tools register failed: %s" % _e)


def tool_specs():
    specs = []
    for name, t in TOOLS.items():
        props, required = {}, []
        for k, typ in (t.get("schema") or {}).items():
            opt = k.endswith("?")
            key = k[:-1] if opt else k
            props[key] = typ if isinstance(typ, dict) else {"type": typ}
            if not opt:
                required.append(key)
        specs.append({"name": name, "description": t["desc"],
                      "inputSchema": {"type": "object", "properties": props, "required": required}})
    return specs


# ---------------------------------------------------------------------------
# MCP stdio
# ---------------------------------------------------------------------------

def _reply(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(req):
    method = req.get("method")
    rid = req.get("id")

    if method == "initialize":
        try:
            ensure_ready(load_config())
        except Exception as e:
            _log("ensure_ready failed: %s" % e)
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "bib-mcp", "version": "1.9.1"},
        }}
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": tool_specs()}}
    if method == "tools/call":
        params = req.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            cfg = load_config()
            # AUTH-GATE-20261224：除 login/register/logout 外必须先登录（用户名+密码）
            if name not in AUTH_PUBLIC_TOOLS:
                sess = _load_session()
                if not sess and not _auth_auto_off:
                    a = cfg.get("auth") or {}
                    if a.get("username") and a.get("password"):
                        sess, _e = _do_login(cfg, a["username"], a["password"])
                if not sess:
                    return {"jsonrpc": "2.0", "id": rid, "result": {
                        "content": [{"type": "text", "text":
                                     "未登录：MCP 必须先用 login 工具提供用户名和密码才能使用"
                                     "（没有账号先用 register 在中间服务注册；"
                                     "无人值守可在 config.json 配 auth.username/auth.password 自动登录）"}],
                        "isError": True}}
                cfg["_session"] = sess
                if sess.get("plat_token"):
                    # COLLAB-20261226：collab_tools 需要显式平台会话标记与来源
                    sess["explicit_collab_login"] = True
                    sess["collab_origin"] = _plat_base_url(cfg)
            result = TOOLS[name]["fn"](cfg, args)
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                "isError": not result.get("ok", True)}}
        except Exception as e:
            _log("tool %s failed: %s\n%s" % (name, e, traceback.format_exc()[:1200]))
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "ERROR: %s: %s" % (type(e).__name__, e)}],
                "isError": True}}
    if rid is None:
        return None
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found: %s" % method}}


def main():
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    _log("started v1.9.1 (collab37+console+reqarg+logout+cos+board-domain), config=%s" % (os.environ.get("MODELATOM_MCP_CONFIG") or DEFAULT_CONFIG))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        resp = handle(req)
        if resp is not None:
            _reply(resp)


if __name__ == "__main__":
    main()
