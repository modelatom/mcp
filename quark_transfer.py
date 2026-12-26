# -*- coding: utf-8 -*-
"""Quark transfer tools for the MCP Atom (B download path).

The middle-service platform issues short-lived, project-scoped links.  A link
returns the Quark account access token and the project folder FID; bytes are
transferred directly between this machine and Quark (never through the cloud
middle service).

Files are mirrored by relative path:
- identical content is skipped;
- a changed file is uploaded to a staging folder, the old cloud file is moved
  to `_待删/<project>/<run>/...`, then the new file is moved into the project
  path (no same-name duplicates);
- downloads default to dry-run and do not overwrite differing local files
  unless overwrite=true.
"""
import fnmatch
import hashlib
import json
import os
import secrets
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from quark_client import QuarkClient

DEFAULT_BASE = "https://console.modelatom.cn"
MANIFEST_NAME = ".quark_sync.json"


def _progress(msg):
    line = "[quark-sync] %s" % msg
    try:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    except Exception:
        pass
    sink = getattr(_TASK_LOCAL, "sink", None)
    if sink is not None:
        try:
            sink(line)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# async transfer tasks: start in background, poll with quark_task
# ---------------------------------------------------------------------------
_TASK_LOCAL = threading.local()
_TASKS = {}
_TASKS_LOCK = threading.Lock()
_TASK_LOG_MAX = 400


def _start_task(kind, body):
    """Run body() in a background thread; return a task_id for polling.

    The calling MCP tool returns immediately instead of blocking for the
    whole multi-GB transfer (blocking calls time out and look like a hang).
    Stage messages (upload_pre / sha1_states / get_upload_urls / parts /
    finish) and every progress line land in the task log with timestamps,
    so `quark_task(action=status)` shows exactly where a transfer is.
    """
    tid = "%s-%s-%s" % (kind, time.strftime("%Y%m%d-%H%M%S"),
                        os.urandom(3).hex())
    state = {"task_id": tid, "kind": kind, "status": "running",
             "started_at": time.time(), "updated_at": time.time(),
             "log": [], "error": None, "result": None}
    with _TASKS_LOCK:
        _TASKS[tid] = state

    def sink(line):
        stamped = "%s %s" % (time.strftime("%H:%M:%S"), line)
        with _TASKS_LOCK:
            state["log"].append(stamped)
            if len(state["log"]) > _TASK_LOG_MAX:
                del state["log"][:-_TASK_LOG_MAX]
            state["updated_at"] = time.time()

    def run():
        _TASK_LOCAL.sink = sink
        try:
            import quark_client as _qc
            _qc.set_stage_sink(lambda m: sink("[stage] " + m))
        except Exception:
            pass
        try:
            res = body()
            state["result"] = res if isinstance(res, dict) else {"ok": True}
            if state["result"].get("ok"):
                state["status"] = "ok"
            else:
                state["status"] = "failed"
                state["error"] = str(state["result"].get("message")
                                     or state["result"].get("error")
                                     or "task failed")[:300]
        except Exception as e:
            state["status"] = "failed"
            state["error"] = ("%s: %s" % (type(e).__name__, e))[:300]
            sink("[stage] FATAL %s" % state["error"])
        finally:
            with _TASKS_LOCK:
                state["updated_at"] = time.time()
                state["finished_at"] = time.time()
            _TASK_LOCAL.sink = None
            try:
                import quark_client as _qc
                _qc.set_stage_sink(None)
            except Exception:
                pass

    threading.Thread(target=run, daemon=True, name=tid).start()
    return tid


def tool_quark_task(cfg, args):
    """Poll status of an async quark_upload / quark_download task.

    action=status (default): needs task_id; returns status/elapsed/log_tail
    and the final result once finished.  action=list: recent tasks.
    Tasks live inside the MCP process — a restart loses them (the transfer
    itself stops too; rerun the tool).
    """
    action = str(args.get("action") or "status").strip().lower()
    with _TASKS_LOCK:
        tasks = dict(_TASKS)
    if action == "list":
        rows = sorted(tasks.values(), key=lambda t: -t.get("started_at", 0))[:20]
        return {"ok": True, "tasks": [
            {"task_id": t["task_id"], "kind": t["kind"], "status": t["status"],
             "started_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                         time.localtime(t["started_at"])),
             "elapsed_s": round(time.time() - t["started_at"], 1),
             "error": t.get("error")}
            for t in rows]}
    tid = str(args.get("task_id") or "").strip()
    if not tid:
        return {"ok": False, "error": "task_id required"}
    t = tasks.get(tid)
    if not t:
        return {"ok": False, "error": "TASK_NOT_FOUND",
                "message": "task_id 不存在（任务在 MCP 进程内，进程重启会丢失）"}
    tail = int(args.get("tail") or 40)
    with _TASKS_LOCK:
        out = {"ok": True, "task_id": tid, "kind": t["kind"],
               "status": t["status"],
               "elapsed_s": round(time.time() - t["started_at"], 1),
               "log_tail": list(t["log"][-max(1, min(tail, 400)):]),
               "error": t.get("error")}
        if t["status"] in ("ok", "failed"):
            out["result"] = t.get("result")
    return out


# ---------------------------------------------------------------------------
# platform / link HTTP
# ---------------------------------------------------------------------------
def _api(cfg):
    q = (cfg or {}).get("quark_api") or {}
    return q


def _http(url, token=None, body=None, timeout=25, insecure_tls=True):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    ctx = ssl._create_unverified_context() if (insecure_tls and url.startswith("https")) else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(1000).decode("utf-8", "replace")
            return e.code, (json.loads(raw) if raw else {"error": "http_%d" % e.code})
        except Exception:
            return e.code, {"error": "http_%d" % e.code}
    except Exception as e:
        return 0, {"error": str(e)[:200]}


def _platform(cfg, path, body=None):
    q = _api(cfg)
    base = (q.get("base") or DEFAULT_BASE).rstrip("/")
    token = q.get("node_token") or ""
    insecure = bool(q.get("insecure_tls", True))
    return _http(base + path, token, body, insecure_tls=insecure)


def _config_path(cfg):
    path = (cfg or {}).get("_config_path") or os.environ.get("MODELATOM_MCP_CONFIG")
    return os.path.abspath(path) if path else ""


def _save_node_config(cfg, node_id, node_token, enroll_key=None):
    """Persist the node token locally so later MCP calls use this machine's identity."""
    path = _config_path(cfg)
    if not path:
        return False, "config path unavailable"
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        q = data.setdefault("quark_api", {})
        q["node_id"] = node_id
        q["node_token"] = node_token
        if enroll_key:
            q["enroll_key"] = enroll_key
        tmp = "%s.tmp.%d" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True, path
    except Exception as e:
        return False, str(e)[:200]


def _do_enroll(cfg, enroll_key, name=None, host=None):
    """Call the platform self-enrollment endpoint and return its raw response."""
    q = _api(cfg)
    base = (q.get("base") or DEFAULT_BASE).rstrip("/")
    key = str(enroll_key or "").strip()
    if not key:
        return 0, {"ok": False, "error": "enroll_key_required",
                   "message": "缺少共享入网密钥；请在 MCP config 的 quark_api.enroll_key 配置，或通过参数传入"}
    node_name = str(name or os.environ.get("COMPUTERNAME") or "MCP").strip()[:120]
    node_host = str(host or os.environ.get("COMPUTERNAME") or "").strip()[:120]
    st, j = _http(base + "/plat/quark/enroll", None,
                  {"enroll_key": key, "name": node_name, "host": node_host},
                  insecure_tls=bool(q.get("insecure_tls", True)))
    if st == 200 and j.get("ok"):
        node = j.get("node") or {}
        token = j.get("token")
        if not token or not node.get("node_id"):
            return 500, {"ok": False, "error": "bad_enroll_response"}
        q["node_id"] = node.get("node_id")
        q["node_token"] = token
        if enroll_key:
            q["enroll_key"] = key
        saved, detail = _save_node_config(cfg, node.get("node_id"), token, enroll_key=key)
        j["_saved"] = saved
        j["_saved_detail"] = detail
        j["_node"] = node
        j["_token"] = token
    return st, j


def _enroll_or_error(cfg, args=None):
    args = args or {}
    q = _api(cfg)
    key = args.get("enroll_key") or q.get("enroll_key") or ""
    if (q.get("node_token") or "").strip() and not bool(args.get("force")):
        return {"ok": True, "status": "already_enrolled",
                "node_id": q.get("node_id") or "", "config": _config_path(cfg)}
    st, j = _do_enroll(cfg, key, name=args.get("name"), host=args.get("host"))
    if st != 200 or not j.get("ok"):
        out = {"ok": False, "error": j.get("error") or "enroll_failed", "http": st,
               "message": str(j.get("message") or "")[:300]}
        if j.get("pending"):
            out["pending"] = True
        return out
    node = j.get("_node") or {}
    out = {"ok": bool(j.get("_saved")), "status": "enrolled" if j.get("_saved") else "enrolled_not_saved",
           "node_id": node.get("node_id"), "name": node.get("name"), "host": node.get("host"),
           "config": j.get("_saved_detail") or ""}
    if not j.get("_saved"):
        out["error"] = "config_write_failed"
        out["message"] = "节点已创建，但 MCP 配置写入失败：%s" % (j.get("_saved_detail") or "")
        out["node_token"] = j.get("_token")
        out["note"] = "请把 node_token 手动写入 MCP config 后重试；token 只显示这一次"
    return out


def tool_quark_enroll(cfg, args):
    """Enroll this MCP machine with the platform's shared enrollment key."""
    return _enroll_or_error(cfg, args or {})


def _redeem(cfg, link):
    link = str(link or "").strip()
    if not link:
        return 0, {"error": "missing_link"}
    if not link.startswith("http"):
        q = _api(cfg)
        link = (q.get("base") or DEFAULT_BASE).rstrip("/") + "/" + link.lstrip("/")
    return _http(link, None, None, insecure_tls=bool(_api(cfg).get("insecure_tls", True)))


MAX_OPEN_DOWNLOAD_SIZE = 50 * 1024 * 1024


def _web_download_url(cfg, link, rel_path, size):
    """Ask the platform for a large-file PC-web download URL and minimal CDN cookie."""
    st, j = _platform(cfg, "/plat/quark/web/download-url",
                      {"link": link, "rel_path": rel_path, "size": size})
    if st == 200 and j.get("ok") and j.get("url"):
        headers = {"Referer": "https://pan.quark.cn/"}
        if j.get("user_agent"):
            headers["User-Agent"] = j["user_agent"]
        if j.get("cookie"):
            headers["Cookie"] = j["cookie"]
        return j.get("url"), headers, None
    return None, None, {"http": st, "error": j.get("error") or "",
                        "message": (j.get("message") or j.get("hint") or "")[:300]}


def _ensure_cloud_hashes(cfg, project):
    """Ask the middle service to build/return the project's cloud hash index.

    Quark's open API does not expose file hashes.  The platform downloads each
    cloud file once, caches SHA1/MD5 in Postgres, and returns the map keyed by
    project-relative path.  This is what lets a first full sync distinguish
    unchanged existing backups from changed files without moving them all.
    """
    if not project:
        return None
    try:
        st, j = _platform(cfg, "/plat/quark/hash/index", {"project": project})
    except Exception:
        st, j = 0, {}
    if st not in (200, 202):
        _progress("hash index start failed: http=%s %s" % (st, str((j or {}).get("error") or "")[:120]))
        return None
    started_full = False
    last = 0.0
    while True:
        st, j = _platform(cfg, "/plat/quark/hash/index?project=" + urllib.parse.quote(str(project)))
        if st != 200 or not isinstance(j, dict):
            _progress("hash index poll failed: http=%s" % st)
            return None
        status = str(j.get("status") or "")
        partial = bool(j.get("partial"))
        if status == "error":
            _progress("hash index error: %s" % str(j.get("error") or "")[:160])
            return None
        if status == "done" and not partial:
            hashes = j.get("hashes")
            if isinstance(hashes, dict):
                _progress("hash index ready: %d entries" % len(hashes))
                return hashes
            return None
        if status == "done" and partial and not started_full:
            started_full = True
            _platform(cfg, "/plat/quark/hash/index", {"project": project})
        elif status == "idle" and not started_full:
            _platform(cfg, "/plat/quark/hash/index", {"project": project})
        now = time.time()
        if now - last >= 15:
            _progress("hash index %s: %s/%s failed=%s" % (
                status or "?", j.get("done"), j.get("total"), j.get("failed")))
            last = now
        time.sleep(5)


# ---------------------------------------------------------------------------
# manifest / local helpers
# ---------------------------------------------------------------------------
def _manifest_path(local_dir):
    return os.path.join(local_dir, MANIFEST_NAME)


def _load_manifest(local_dir):
    p = _manifest_path(local_dir)
    try:
        with open(p, "r", encoding="utf-8") as f:
            m = json.load(f)
        if not isinstance(m, dict) or not isinstance(m.get("files"), dict):
            raise ValueError("bad manifest")
        return m
    except Exception:
        return {"files": {}}


def _save_manifest(local_dir, m):
    p = _manifest_path(local_dir)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _file_hashes(path):
    h1, h2 = hashlib.sha1(), hashlib.md5()
    st = os.stat(path)
    big = st.st_size >= 200 * 1024 * 1024
    if big:
        _progress("hash start %s (%.1f MB)" % (path, st.st_size / 1048576.0))
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h1.update(b)
            h2.update(b)
    if big:
        _progress("hash done  %s" % path)
    return {"sha1": h1.hexdigest(), "md5": h2.hexdigest(), "size": st.st_size}


def _is_dir(item):
    if item.get("is_dir") is not None:
        return bool(item.get("is_dir"))
    return str(item.get("file_type")) == "0" or item.get("category") == 0


def _resolve_folder_path(client, folder_path, attempts=3):
    """Resolve a project folder by path with THIS client's token/device.

    The Quark folder FID prefix changes asynchronously and can differ between
    callers; resolving with the node's own client avoids stale FIDs from the
    platform link (file/list 400/53000). The suffix is not enough for every API.
    A transient list failure restarts the walk from the cloud root; a missing
    folder is a normal None result and is not retried.
    """
    parts = [p for p in str(folder_path or "").replace("\\", "/").split("/") if p]
    if not parts:
        return None
    for attempt in range(max(1, int(attempts or 1))):
        parent = "0"
        try:
            for part in parts:
                children = client.list_all(parent, recursive=False)
                found = None
                for it in children or []:
                    name = it.get("filename") or it.get("file_name") or ""
                    if name == part and _is_dir(it):
                        found = it
                        break
                if not found:
                    return None
                parent = found.get("fid")
            return parent
        except Exception:
            if attempt + 1 >= max(1, int(attempts or 1)):
                raise
            _progress("folder path retry %d: %s" % (attempt + 1, str(folder_path)[:120]))
            time.sleep(1.0 if attempt == 0 else 3.0)
    return None


def _content_equal(hashes, item):
    ch = str(item.get("content_hash") or "").strip().lower()
    if not ch:
        return False
    if len(ch) == 32 and hashes.get("md5") and hashes["md5"] == ch:
        return True
    if len(ch) == 40 and hashes.get("sha1") and hashes["sha1"] == ch:
        return True
    return False


def _fid_key(fid):
    """Quark fid prefix changes after move/list; the part after '|' is the file version key."""
    s = str(fid or "")
    return s.rsplit("|", 1)[1] if "|" in s else s


def _same_cloud(man, item):
    """Cloud file version identity.

    The Quark fid prefix/suffix can change asynchronously after a move.  The
    item's ``updated_at`` (ms) is the stable cloud version.  Old manifests
    without it fall back to the file-version key after '|'.
    """
    if not (man and item):
        return False
    if int(man.get("size") or -1) != int(item.get("size") or -2):
        return False
    mu = man.get("cloud_updated_at")
    iu = item.get("updated_at")
    if mu and iu:
        return str(mu) == str(iu)
    return _fid_key(man.get("fid")) == _fid_key(item.get("fid"))


def _same_manifest(man, item, st):
    return bool(man and item and _same_cloud(man, item)
                and int(man.get("size") or -1) == st.st_size
                and int(man.get("mtime_ns") or -1) == st.st_mtime_ns)


def _same_lshot(item, st):
    """Cloud items uploaded by this tool carry the local mtime (ms) in l_shot_at."""
    lshot = (item or {}).get("l_shot_at")
    if lshot in (None, ""):
        return False
    try:
        return (int(lshot) == st.st_mtime_ns // 1000000
                and int((item or {}).get("size") or -1) == st.st_size)
    except Exception:
        return False


def _apply_cloud_hash(item, h):
    """Attach a platform-computed content_hash when size/updated_at still match."""
    if not item or not isinstance(h, dict):
        return item
    try:
        if int(h.get("size") or -1) != int(item.get("size") or -2):
            return item
        if str(h.get("updated_at")) != str(item.get("updated_at")):
            return item
    except Exception:
        return item
    digest = h.get("sha1") or h.get("md5") or ""
    if not digest:
        return item
    out = dict(item)
    out["content_hash"] = digest
    return out


def _matches(paths, rel):
    if not paths:
        return True
    if isinstance(paths, (list, tuple)):
        pats = [str(x) for x in paths]
    else:
        pats = [x.strip() for x in str(paths).replace("\n", ",").split(",") if x.strip()]
    if not pats:
        return True
    rel2 = rel.replace("\\", "/")
    for pat in pats:
        p = pat.replace("\\", "/")
        if rel2 == p or rel2.startswith(p.rstrip("/") + "/") or fnmatch.fnmatch(rel2, p):
            return True
    return False


def _local_files(local_dir, paths=None):
    out = []
    for base, dirs, files in os.walk(local_dir):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for fn in files:
            if fn == MANIFEST_NAME:
                continue
            p = os.path.join(base, fn)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            rel = os.path.relpath(p, local_dir).replace("\\", "/")
            if not _matches(paths, rel):
                continue
            out.append(rel)
    return sorted(out)


def _cloud_files(client, folder_fid):
    items = client.list_all(folder_fid, recursive=True)
    out = {}
    for it in items or []:
        if _is_dir(it):
            continue
        rel = (it.get("rel_path") or "").replace("\\", "/").lstrip("/")
        if not rel:
            rel = (it.get("filename") or it.get("file_name") or "")
        if rel:
            out[rel] = it
    return out


def _safe_rel(rel):
    r = str(rel or "").replace("\\", "/")
    if not r or r.startswith("/") or ".." in r.split("/"):
        raise ValueError("unsafe path")
    return r


def _wait_file_item(client, parent_fid, name, attempts=8):
    """After move, list the destination entry (fid + updated_at) until visible."""
    for _ in range(attempts):
        try:
            items = client.list_all(parent_fid, recursive=False)
        except Exception:
            items = []
        for it in (items or []):
            if (not _is_dir(it)) and (it.get("filename") or it.get("file_name")) == name and it.get("fid"):
                return it, True
        time.sleep(0.5)
    return None, False


def _ensure_folder(client, parent_fid, name):
    name = str(name or "")
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError("unsafe folder name")
    items = client.list_all(parent_fid, recursive=False)
    for it in (items or []):
        if _is_dir(it) and (it.get("filename") or it.get("file_name")) == name and it.get("fid"):
            return it["fid"]
    fid = client.mkdir(parent_fid, name)
    if not fid:
        raise RuntimeError("mkdir failed: " + name)
    return fid


def _ensure_path(client, root_fid, rel_dir, cache=None):
    cache = cache if cache is not None else {}
    fid = root_fid
    for part in [x for x in str(rel_dir or "").replace("\\", "/").split("/") if x]:
        key = (fid, part)
        if key not in cache:
            cache[key] = _ensure_folder(client, fid, part)
        fid = cache[key]
    return fid


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# USER-SCOPE-20261224：登录用户有权限的夸克文件夹（平台按账号分组授权）
#   MCP tools/call 注入 cfg["_session"] 时生效；定时同步/CLI 不带会话，
#   沿用节点级权限（原行为不变）。
# ---------------------------------------------------------------------------
def _plat_base(cfg):
    p = cfg.get("platform") or {}
    return str(p.get("base") or "https://console.modelatom.cn").rstrip("/")


def _sess(cfg):
    s = cfg.get("_session")
    return s if isinstance(s, dict) else None


def _platform_user(cfg, path, plat_token, body=None, timeout=20):
    """平台【用户会话】调用（Bearer 平台 token）；与节点 token 的 _platform 分开。"""
    url = _plat_base(cfg) + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data,
                                 method="POST" if data is not None else "GET")
    req.add_header("Authorization", "Bearer " + str(plat_token or ""))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    insecure = bool((cfg.get("platform") or {}).get("insecure_tls", True))
    ctx = ssl._create_unverified_context() if (insecure and url.startswith("https")) else None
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


_PERM_CACHE = {"key": "", "ts": 0.0, "allowed": None}


def user_quark_projects(cfg):
    """当前登录账号有权限的夸克项目（平台按账号分组授权，含 group_id/folder_path）。"""
    s = _sess(cfg)
    if not s:
        return {"ok": False, "error": "NOT_LOGGED_IN",
                "message": "需要先 login（本接口只在 MCP 登录会话下可用）"}
    pt = str(s.get("plat_token") or "")
    if not pt:
        return {"ok": False, "error": "NO_PLATFORM_SESSION",
                "message": "当前账号没有平台会话（中间服务注册的账号需与平台同名同密），"
                           "无法获取夸克文件夹权限"}
    st, j = _platform_user(cfg, "/plat/console/quark/projects", pt)
    if st == 200 and j.get("ok"):
        return {"ok": True, "projects": j.get("projects") or [],
                "username": s.get("username"), "group_name": s.get("group_name")}
    return {"ok": False, "error": "QUARK_PROJECTS_FAILED", "http": st,
            "message": str(j.get("error") or j.get("message") or j)[:300]}


def project_permitted(cfg, project):
    """登录会话下：项目是否属于该账号有权限的夸克文件夹。

    返回 (allowed, why)。非 MCP 会话（定时同步/CLI）返回 (True, "")——
    沿用节点级权限（链接签发仍受平台租约/审批控制）。
    """
    s = _sess(cfg)
    if not s:
        return True, ""
    project = str(project or "")
    key = str(s.get("plat_token") or "") + "|" + str(s.get("username") or "")
    now = time.time()
    if _PERM_CACHE["allowed"] is not None and _PERM_CACHE["key"] == key \
            and now - _PERM_CACHE["ts"] < 60:
        allowed = _PERM_CACHE["allowed"]
    else:
        r = user_quark_projects(cfg)
        if not r.get("ok"):
            return False, r.get("message") or r.get("error") or "permission query failed"
        allowed = {str(p.get("project_key") or p.get("project") or "")
                   for p in (r.get("projects") or [])}
        _PERM_CACHE.update({"key": key, "ts": now, "allowed": allowed})
    if project in allowed:
        return True, ""
    return False, ("当前账号（%s / 组 %s）无权访问项目「%s」；只能操作自己有权限的夸克文件夹，"
                   "用 quark_my_folders 查看" % (
                       s.get("username"), s.get("group_name") or "-", project or "?"))


def tool_quark_request_link(cfg, args):
    """Request a project link. Pending means the admin still has to approve."""
    q = _api(cfg)
    if not (q.get("node_token") or "").strip():
        enrolled = _enroll_or_error(cfg, {})
        if not enrolled.get("ok"):
            return enrolled
        q = _api(cfg)
    project = str(args.get("project") or "").strip()
    if not project:
        return {"ok": False, "error": "project required"}
    action = str(args.get("action") or "read").strip().lower()
    if action not in ("read", "write"):
        return {"ok": False, "error": "action must be read or write"}
    agent = str(args.get("agent") or q.get("node_id") or "mcp")[:120]
    reason = str(args.get("reason") or "")[:400]
    if _sess(cfg):
        _ok, _why = project_permitted(cfg, project)
        if not _ok:
            return {"ok": False, "error": "QUARK_NO_PERMISSION", "message": _why}
    st, j = _platform(cfg, "/plat/quark/links",
                      {"project": project, "action": action, "agent": agent, "reason": reason})
    if st == 200 and j.get("ok"):
        return {"ok": True, "status": "issued", "link": j.get("link"),
                "project": j.get("project"), "folder_fid": j.get("folder_fid"),
                "action": j.get("action"), "expires_at": j.get("expires_at"),
                "lease_expires_at": j.get("lease_expires_at"),
                "note": "链接是 bearer 权限，普通项目默认 1 天；项目级自动签发最长 7 天。可交给另一台电脑的下载器/MCP 使用，不要外传"}
    if st == 200 and str(j.get("status") or "") == "pending":
        # PERM-CENTER-20261219：策略审批挂起（权限中心 approval_requests）
        return {"ok": False, "status": "pending", "pending": True,
                "approval_id": j.get("approval_id"),
                "project": j.get("project") or project,
                "action": j.get("action") or action,
                "message": j.get("message") or
                           "夸克访问待审批（权限中心），管理员批准后重试"}
    if st == 202 or j.get("pending"):
        lease = j.get("lease") or {}
        return {"ok": True, "status": "pending", "pending": True,
                "lease_id": j.get("lease_id") or lease.get("id"),
                "message": j.get("message") or "等待管理员在中间服务批准（默认 1 天）；批准后请重新调用",
                "lease": lease}
    if st == 401:
        return {"ok": False, "error": "NODE_TOKEN_INVALID", "message": "节点 token 无效，请管理员在中间服务检查节点"}
    return {"ok": False, "error": "QUARK_LINK_REQUEST_FAILED", "http": st,
            "message": (j.get("message") or j.get("error") or str(j))[:300]}


# ---------------------------------------------------------------------------
# link client
# ---------------------------------------------------------------------------
def _device_name():
    raw = os.environ.get("COMPUTERNAME") or "MCPAtom"
    # Quark upload_pre: <=20 chars, Chinese/letters/digits/underscore only.
    s = "".join(ch for ch in raw if ch.isalnum() or ch == "_" or "\u4e00" <= ch <= "\u9fff")
    return s[:20] or "MCPAtom"


def _client_from_link(cfg, link, expected_action):
    st, j = _redeem(cfg, link)
    if st != 200 or not j.get("ok"):
        return None, None, {"ok": False, "error": "LINK_INVALID", "http": st,
                            "message": (j.get("message") or j.get("error") or str(j))[:300]}
    if expected_action and j.get("action") and j.get("action") != expected_action:
        return None, None, {"ok": False, "error": "LINK_ACTION_MISMATCH",
                            "message": "此链接是 %s 权限，需要 %s 链接" % (j.get("action"), expected_action)}
    q = j.get("quark") or {}
    if not q.get("access_token"):
        return None, None, {"ok": False, "error": "LINK_WITHOUT_TOKEN"}
    tokens = {
        "access_token": q.get("access_token"),
        "user_id": q.get("user_id"),
        "device_id": q.get("device_id"),
        "server_device_id": q.get("server_device_id") or q.get("device_id"),
        "access_token_expires_at": q.get("access_token_expires_at") or 0,
        "agent_id": "openclaw",
    }
    client = QuarkClient(tokens=tokens, token_file=None, agent_id="openclaw",
                         device_name=_device_name())
    return client, j, None


# ---------------------------------------------------------------------------
# download
# ---------------------------------------------------------------------------
def _exact_cloud_targets(paths):
    if not paths:
        return []
    if isinstance(paths, (list, tuple)):
        pats = [str(x) for x in paths]
    else:
        pats = [x.strip() for x in str(paths).replace("\n", ",").split(",") if x.strip()]
    out = []
    for pat in pats:
        p = pat.replace("\\", "/").strip().strip("/")
        if not p or p.endswith("/") or any(ch in p for ch in "*?["):
            return []
        out.append(p)
    return out


def _cloud_files_targeted(client, folder_fid, folder_path, rels):
    """Fetch only the parent folders of exact relative file paths.

    A full recursive file/list over the P7 tree takes several minutes; a
    targeted single-file download should not wait for it.  Any missing path
    falls back to the full listing in the caller.
    """
    by_parent = {}
    for rel in rels:
        p = _safe_rel(rel)
        by_parent.setdefault(os.path.dirname(p).replace("\\", "/"), []).append(p)
    out = {}
    for parent_rel, wanted in by_parent.items():
        if folder_path:
            full = str(folder_path).replace("\\", "/").strip("/")
            if parent_rel:
                full = full + "/" + parent_rel
            try:
                fid = _resolve_folder_path(client, full)
            except Exception:
                fid = None
        else:
            fid = folder_fid
            for part in [x for x in parent_rel.split("/") if x]:
                found = None
                try:
                    items = client.list_all(fid, recursive=False) or []
                except Exception:
                    found = None
                    items = []
                for it in items:
                    if _is_dir(it) and (it.get("filename") or it.get("file_name")) == part:
                        found = it
                        break
                fid = (found or {}).get("fid") if found else None
                if not fid:
                    break
        if not fid:
            return None
        try:
            items = client.list_all(fid, recursive=False) or []
        except Exception:
            return None
        by_name = {}
        for it in items:
            if _is_dir(it):
                continue
            name = it.get("filename") or it.get("file_name") or ""
            if name:
                by_name[name] = it
        for rel in wanted:
            it = by_name.get(os.path.basename(rel))
            if not it:
                return None
            out[rel] = it
    return out


def tool_quark_download(cfg, args):
    """Download project files from Quark via a read link.

    Async by default for real runs (dry_run stays inline): returns
    {async:true, task_id} — poll with quark_task(action=status, task_id=...).
    Pass async=false to run inline (schedules/CLI do).
    """
    dry_run = bool(args.get("dry_run", True))
    mode = str(args.get("async", "true")).strip().lower()
    if not dry_run and mode not in ("false", "0", "no", "off"):
        tid = _start_task("download", lambda: _download_body(cfg, args))
        return {"ok": True, "async": True, "task_id": tid, "status": "running",
                "message": "下载已在后台启动（不阻塞调用方）。"
                           "用 quark_task(action=status, task_id=...) 轮询进展；"
                           "需要同步执行请传 async=false。"}
    return _download_body(cfg, args)


def _download_body(cfg, args):
    link = args.get("link")
    local_dir = str(args.get("local_dir") or "").strip()
    if not local_dir:
        return {"ok": False, "error": "local_dir required"}
    dry_run = bool(args.get("dry_run", True))
    overwrite = bool(args.get("overwrite", False))
    paths = args.get("paths")
    client, meta, err = _client_from_link(cfg, link, "read")
    if err:
        return err
    try:
        os.makedirs(local_dir, exist_ok=True)
        folder_fid = meta.get("folder_fid")
        project = meta.get("project")
        _ok, _why = project_permitted(cfg, project)
        if not _ok:
            return {"ok": False, "error": "QUARK_NO_PERMISSION", "message": _why}
        if meta.get("folder_path"):
            try:
                resolved = _resolve_folder_path(client, meta.get("folder_path"))
                if resolved:
                    folder_fid = resolved
            except Exception:
                pass
        if not folder_fid:
            return {"ok": False, "error": "link has no folder_fid"}
        targets = _exact_cloud_targets(paths)
        cloud = None
        if targets:
            _progress("cloud lookup: targeted %d exact file(s)" % len(targets))
            cloud = _cloud_files_targeted(client, folder_fid, meta.get("folder_path"), targets)
        if cloud is None:
            _progress("cloud lookup: full recursive listing")
            cloud = _cloud_files(client, folder_fid)
        manifest = _load_manifest(local_dir)
        if not manifest.get("project"):
            manifest["project"] = project
        plan = []
        for rel in sorted(cloud.keys()):
            rel = _safe_rel(rel)
            if not _matches(paths, rel):
                continue
            item = cloud[rel]
            local = os.path.join(local_dir, rel)
            st = os.stat(local) if os.path.isfile(local) else None
            man = (manifest.get("files") or {}).get(rel)
            if st is not None and _same_manifest(man, item, st):
                plan.append({"rel": rel, "action": "skip", "reason": "manifest"})
                continue
            if st is not None:
                local_hashes = _file_hashes(local)
                if _content_equal(local_hashes, item):
                    plan.append({"rel": rel, "action": "skip", "reason": "content"})
                    manifest["files"][rel] = {
                        "fid": item.get("fid"), "size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                        "content_hash": item.get("content_hash") or "",
                        "cloud_updated_at": item.get("updated_at") or "",
                        "sha1": local_hashes.get("sha1"), "md5": local_hashes.get("md5"),
                        "updated_at": int(time.time()),
                    }
                elif overwrite:
                    plan.append({"rel": rel, "action": "download", "reason": "different-overwrite"})
                else:
                    plan.append({"rel": rel, "action": "conflict", "reason": "local-different"})
            else:
                plan.append({"rel": rel, "action": "download", "reason": "missing"})
        dl_failed = 0
        if not dry_run:
            dl_failed = 0
            for di, p in enumerate(plan, 1):
                if p["action"] != "download":
                    continue
                rel = p["rel"]
                item = cloud[rel]
                local = os.path.join(local_dir, rel)
                # One bad file must not abort a whole scheduled restore:
                # record it, keep going, surface the count in the result.
                try:
                    os.makedirs(os.path.dirname(local) or ".", exist_ok=True)
                    size = int(item.get("size") or 0)
                    _progress("download %d/%d %s (%.1f MB)" % (
                        di, len(plan), rel, size / 1048576.0))
                    last_tick = [0.0]

                    def _dl_prog(done, total, _rel=rel, _last=last_tick):
                        now = time.time()
                        if now - _last[0] >= 15 and total:
                            _last[0] = now
                            _progress("  %s %.1f/%.1f MB" % (
                                _rel, done / 1048576.0, total / 1048576.0))

                    if size > MAX_OPEN_DOWNLOAD_SIZE:
                        web_url, web_headers, werr = _web_download_url(cfg, link, rel, size)
                        if not web_url:
                            raise RuntimeError(
                                "大文件需要夸克网页会话: %s %s" % (
                                    (werr or {}).get("error"), (werr or {}).get("message")))
                        client.download_file(item["fid"], local, known_size=size,
                                             overwrite=True, download_url=web_url,
                                             extra_headers=web_headers,
                                             progress=_dl_prog)
                    else:
                        client.download_file(item["fid"], local, known_size=size,
                                             overwrite=True, progress=_dl_prog)
                    st = os.stat(local)
                    manifest["files"][rel] = {
                        "fid": item.get("fid"), "size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                        "content_hash": item.get("content_hash") or "",
                        "cloud_updated_at": item.get("updated_at") or "",
                        "updated_at": int(time.time()),
                    }
                    p["action"] = "downloaded"
                except Exception as e:
                    p["action"] = "failed"
                    p["error"] = str(e)[:200]
                    dl_failed += 1
                    _progress("download failed %s: %s" % (rel, str(e)[:140]))
                if di % 10 == 0:
                    try:
                        _save_manifest(local_dir, manifest)
                    except Exception as e:
                        _progress("manifest checkpoint failed: %s" % str(e)[:100])
            _save_manifest(local_dir, manifest)
            if dl_failed:
                _progress("download finished with %d failed file(s)" % dl_failed)
        elif any(p["action"] == "skip" and p.get("reason") == "content" for p in plan):
            _save_manifest(local_dir, manifest)
        return {"ok": dl_failed == 0, "dry_run": dry_run, "project": project,
                "folder_fid": folder_fid, "manifest": _manifest_path(local_dir),
                "total": len(plan),
                "download": sum(1 for p in plan if p["action"] in ("download", "downloaded")),
                "skip": sum(1 for p in plan if p["action"] == "skip"),
                "conflict": sum(1 for p in plan if p["action"] == "conflict"),
                "failed": dl_failed,
                "plan": plan}
    except Exception as e:
        return {"ok": False, "error": "QUARK_DOWNLOAD_FAILED", "message": str(e)[:300]}


# ---------------------------------------------------------------------------
# upload
# ---------------------------------------------------------------------------
def _cloud_files_for_local(client, folder_fid, local_rels, folder_path=None):
    """Look up cloud entries needed by local files with a pruned BFS.

    The Quark fid prefix rotates over time, so FIDs cached for minutes go stale
    (file/list 400/53000). Re-resolving every local parent from the root walks
    the same ancestors hundreds of times and is far too chatty for a 900-dir
    backup. Instead build the tree of local parent prefixes, walk that cloud
    tree once, and re-resolve a directory's path only when its listing fails.
    """
    by_parent = {}
    for rel in local_rels:
        rel = _safe_rel(rel)
        d = os.path.dirname(rel).replace("\\", "/")
        by_parent.setdefault(d, []).append((rel, os.path.basename(rel)))
    _progress("cloud lookup: %d local files in %d directories" % (len(local_rels), len(by_parent)))

    prefixes = {""}
    for d in by_parent:
        cur = ""
        for seg in [p for p in d.split("/") if p]:
            cur = (cur + "/" + seg) if cur else seg
            prefixes.add(cur)

    base_path = None
    if folder_path:
        base_path = str(folder_path).replace("\\", "/").rstrip("/")
        try:
            base_fid = _resolve_folder_path(client, base_path)
        except Exception:
            base_fid = None
        if not base_fid:
            base_fid = folder_fid
    else:
        base_fid = folder_fid
    if not base_fid:
        _progress("cloud lookup: no project folder fid")
        return {}

    def list_dir(rel_dir, fid):
        try:
            return client.list_all(fid, recursive=False)
        except Exception:
            if not base_path:
                raise
            full = base_path + (("/" + rel_dir) if rel_dir else "")
            nf = _resolve_folder_path(client, full)
            if not nf:
                raise
            return client.list_all(nf, recursive=False)

    out = {}
    stack = [("", base_fid)]
    listed = 0
    while stack:
        rel_dir, fid = stack.pop()
        try:
            kids = list_dir(rel_dir, fid)
        except Exception as e:
            _progress("cloud lookup abort %r: %s" % (rel_dir, str(e)[:160]))
            raise
        listed += 1
        if rel_dir in by_parent:
            by_name = {}
            for it in kids or []:
                name = it.get("filename") or it.get("file_name") or ""
                by_name[name] = it
            for rel, name in by_parent[rel_dir]:
                it = by_name.get(name)
                if it:
                    out[rel] = it
        if listed % 100 == 0:
            _progress("cloud lookup dir %d listed, matched=%d, stack=%d" % (listed, len(out), len(stack)))
        for it in kids or []:
            if not _is_dir(it):
                continue
            name = it.get("filename") or it.get("file_name") or ""
            cpath = (rel_dir + "/" + name) if rel_dir else name
            if cpath in prefixes:
                cfid = it.get("fid")
                if cfid:
                    stack.append((cpath, cfid))
    _progress("cloud lookup done: dirs=%d matched=%d/%d" % (listed, len(out), len(local_rels)))
    return out


def _upload_plan(client, local_dir, folder_fid, paths, manifest, folder_path=None,
                 cloud_hashes=None, allow_unverified=False):
    local_list = _local_files(local_dir, paths)
    cloud = _cloud_files_for_local(client, folder_fid, local_list, folder_path=folder_path)
    _progress("plan: %d local files, %d matched in cloud" % (len(local_list), len(cloud)))
    plan = []
    for idx, rel in enumerate(local_list, 1):
        if idx % 200 == 0:
            _progress("plan file %d/%d" % (idx, len(local_list)))
        rel = _safe_rel(rel)
        local = os.path.join(local_dir, rel)
        st = os.stat(local)
        item = cloud.get(rel)
        man = (manifest.get("files") or {}).get(rel)
        if item and _same_manifest(man, item, st):
            plan.append({"rel": rel, "action": "skip", "reason": "manifest"})
            continue
        if cloud_hashes and item:
            item = _apply_cloud_hash(item, cloud_hashes.get(rel))
        if item and _same_lshot(item, st):
            plan.append({"rel": rel, "action": "skip", "reason": "l_shot_at"})
            manifest["files"][rel] = {
                "fid": item.get("fid"), "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "content_hash": item.get("content_hash") or "",
                "cloud_updated_at": item.get("updated_at") or "",
                "sha1": "", "md5": "", "updated_at": int(time.time()),
            }
            continue
        hashes = _file_hashes(local)
        if item:
            man_same = bool(man and _same_cloud(man, item))
            man_digest = bool(man_same and man.get("sha1") and man.get("md5"))
            if man_digest and man.get("sha1") == hashes.get("sha1") and man.get("md5") == hashes.get("md5"):
                plan.append({"rel": rel, "action": "skip", "reason": "content"})
                manifest["files"][rel] = {
                    "fid": item.get("fid"), "size": st.st_size,
                    "mtime_ns": st.st_mtime_ns,
                    "content_hash": item.get("content_hash") or "",
                    "cloud_updated_at": item.get("updated_at") or "",
                    "sha1": hashes.get("sha1"), "md5": hashes.get("md5"),
                    "updated_at": int(time.time()),
                }
            elif _content_equal(hashes, item):
                plan.append({"rel": rel, "action": "skip", "reason": "content"})
                manifest["files"][rel] = {
                    "fid": item.get("fid"), "size": st.st_size,
                    "mtime_ns": st.st_mtime_ns,
                    "content_hash": item.get("content_hash") or "",
                    "cloud_updated_at": item.get("updated_at") or "",
                    "sha1": hashes.get("sha1"), "md5": hashes.get("md5"),
                    "updated_at": int(time.time()),
                }
            elif int(item.get("size") or -1) != st.st_size:
                # A size mismatch is proof the content changed even when the
                # cloud file is too large to download/hash (>50MB).
                plan.append({"rel": rel, "action": "replace", "hashes": hashes})
            elif item.get("content_hash") or man_digest or allow_unverified:
                plan.append({"rel": rel, "action": "replace", "hashes": hashes})
            else:
                # Never mass-overwrite an old cloud backup just because the
                # list API has no hash and there is no local manifest.  The
                # middle-service hash index or a manifest is required to prove
                # the file changed; otherwise keep the old backup and report it.
                plan.append({"rel": rel, "action": "skip", "reason": "unverified"})
        else:
            plan.append({"rel": rel, "action": "new", "hashes": hashes})
    _progress("plan done: new=%d replace=%d skip=%d unverified=%d" % (
        sum(1 for p in plan if p["action"] == "new"),
        sum(1 for p in plan if p["action"] == "replace"),
        sum(1 for p in plan if p["action"] == "skip"),
        sum(1 for p in plan if p["action"] == "skip" and p.get("reason") == "unverified")))
    return plan, cloud


def tool_quark_upload(cfg, args):
    """Upload local files to a Quark project via a write link.

    Async by default for real runs (dry_run stays inline): returns
    {async:true, task_id} immediately — poll with quark_task(action=status,
    task_id=...).  Pass async=false to run inline (schedules/CLI do).
    """
    dry_run = bool(args.get("dry_run", True))
    mode = str(args.get("async", "true")).strip().lower()
    if not dry_run and mode not in ("false", "0", "no", "off"):
        tid = _start_task("upload", lambda: _upload_body(cfg, args))
        return {"ok": True, "async": True, "task_id": tid, "status": "running",
                "message": "上传已在后台启动（不阻塞调用方）。"
                           "用 quark_task(action=status, task_id=...) 轮询进展；"
                           "需要同步执行请传 async=false。"}
    return _upload_body(cfg, args)


def _upload_body(cfg, args):
    link = args.get("link")
    local_dir = str(args.get("local_dir") or "").strip()
    if not local_dir:
        return {"ok": False, "error": "local_dir required"}
    # FILE-UPLOAD-20261224：文件、文件夹都要能传——传文件时取其父目录为根、
    # paths 限定为该文件名（manifest 记在父目录 .quark_sync.json，与同步语义一致）
    if os.path.isfile(local_dir):
        args = dict(args)
        args["paths"] = os.path.basename(local_dir)
        local_dir = os.path.dirname(os.path.abspath(local_dir)) or local_dir
    if not os.path.isdir(local_dir):
        return {"ok": False, "error": "local_dir not a directory"}
    dry_run = bool(args.get("dry_run", True))
    paths = args.get("paths")
    allow_unverified = bool(args.get("allow_unverified", False))
    client, meta, err = _client_from_link(cfg, link, "write")
    if err:
        return err
    try:
        project = meta.get("project")
        _ok, _why = project_permitted(cfg, project)
        if not _ok:
            return {"ok": False, "error": "QUARK_NO_PERMISSION", "message": _why}
        folder_fid = meta.get("folder_fid")
        if meta.get("folder_path"):
            try:
                resolved = _resolve_folder_path(client, meta.get("folder_path"))
                if resolved:
                    folder_fid = resolved
            except Exception:
                pass
        if not folder_fid:
            return {"ok": False, "error": "link has no folder_fid"}
        manifest = _load_manifest(local_dir)
        if not manifest.get("project"):
            manifest["project"] = project
        cloud_hashes = None
        if not paths and not allow_unverified:
            try:
                cloud_hashes = _ensure_cloud_hashes(cfg, project)
            except Exception as e:
                _progress("hash index unavailable: %s" % str(e)[:160])
                cloud_hashes = None
        plan, cloud = _upload_plan(client, local_dir, folder_fid, paths, manifest,
                                   folder_path=meta.get("folder_path"),
                                   cloud_hashes=cloud_hashes,
                                   allow_unverified=allow_unverified)
        if dry_run:
            return {"ok": True, "dry_run": True, "project": project,
                    "folder_fid": folder_fid,
                    "new": sum(1 for p in plan if p["action"] == "new"),
                    "replace": sum(1 for p in plan if p["action"] == "replace"),
                    "skip": sum(1 for p in plan if p["action"] == "skip"),
                    "plan": [{"rel": p["rel"], "action": p["action"],
                              "reason": p.get("reason", "")} for p in plan]}
        # The plan step can take minutes (cloud lookup + local hashing), so
        # refresh the project fid before touching staging/target.
        if meta.get("folder_path"):
            try:
                resolved = _resolve_folder_path(client, meta.get("folder_path"))
                if resolved:
                    folder_fid = resolved
            except Exception:
                pass
        run = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
        _progress("upload start: run=%s new=%d replace=%d skip=%d" % (
            run,
            sum(1 for p in plan if p["action"] == "new"),
            sum(1 for p in plan if p["action"] == "replace"),
            sum(1 for p in plan if p["action"] == "skip")))
        root0 = "0"
        staging_root = _ensure_folder(client, root0, "_staging")
        staging_proj = _ensure_folder(client, staging_root, _safe_rel(project))
        staging_run = _ensure_folder(client, staging_proj, run)
        trash_root = _ensure_folder(client, root0, "_待删")
        trash_proj = _ensure_folder(client, trash_root, _safe_rel(project))
        trash_run = _ensure_folder(client, trash_proj, run)
        cache = {}
        results = []
        last_refresh = time.time()

        def refresh_ctx():
            nonlocal folder_fid, staging_run, trash_run, cache, last_refresh
            fp = meta.get("folder_path")
            try:
                if fp:
                    r = _resolve_folder_path(client, fp)
                    if r:
                        folder_fid = r
            except Exception:
                pass
            # _staging/_待删 are temp roots; if they vanish mid-run (external
            # delete) rebuild them so one bad folder cannot stall the whole run.
            try:
                r = _resolve_folder_path(client, "_staging/%s/%s" % (project, run))
                if not r:
                    raise RuntimeError("staging run missing")
                staging_run = r
            except Exception as ex:
                _progress("refresh_ctx: rebuild staging root (%s)" % str(ex)[:100])
                try:
                    sr = _ensure_folder(client, root0, "_staging")
                    sp = _ensure_folder(client, sr, _safe_rel(project))
                    staging_run = _ensure_folder(client, sp, run)
                except Exception as ex2:
                    _progress("refresh_ctx: staging rebuild failed: %s" % str(ex2)[:100])
            try:
                r = _resolve_folder_path(client, "_待删/%s/%s" % (project, run))
                if not r:
                    raise RuntimeError("trash run missing")
                trash_run = r
            except Exception as ex:
                _progress("refresh_ctx: rebuild trash root (%s)" % str(ex)[:100])
                try:
                    tr = _ensure_folder(client, root0, "_待删")
                    tp = _ensure_folder(client, tr, _safe_rel(project))
                    trash_run = _ensure_folder(client, tp, run)
                except Exception as ex2:
                    _progress("refresh_ctx: trash rebuild failed: %s" % str(ex2)[:100])
            cache = {}
            last_refresh = time.time()

        def ensure_path_retry(kind, rel_dir):
            """Resolve an upload parent; refresh folder FIDs and retry on stale ids.

            Retries for ~12s: Quark needs a moment after directory creation or
            FID rotation; previously only 3 quick attempts were made and an
            external delete of _staging aborted the entire run.
            """
            delays = (1.0, 1.5, 2.0, 3.0, 5.0)
            for attempt in range(6):
                try:
                    if kind == "target":
                        root = folder_fid
                    elif kind == "staging":
                        root = staging_run
                    else:
                        root = trash_run
                    return _ensure_path(client, root, rel_dir, cache)
                except Exception as e:
                    if attempt == 5:
                        raise
                    _progress("upload path retry %s %d %s: %s" % (
                        kind, attempt + 1, rel_dir, str(e)[:120]))
                    refresh_ctx()
                    time.sleep(delays[attempt])
            raise RuntimeError("path retry exhausted")

        for idx, p in enumerate(plan, 1):
            if time.time() - last_refresh > 45:
                refresh_ctx()
                _progress("upload refresh at %d/%d" % (idx, len(plan)))
            if p["action"] == "skip":
                results.append({"rel": p["rel"], "action": "skip", "reason": p.get("reason", "")})
                continue
            rel = _safe_rel(p["rel"])
            local = os.path.join(local_dir, rel)
            st = os.stat(local)
            rel_dir = os.path.dirname(rel)
            old = cloud.get(rel)
            try:
                target_parent = ensure_path_retry("target", rel_dir)
                staging_parent = ensure_path_retry("staging", rel_dir)
                trash_parent = ensure_path_retry("trash", rel_dir) if old else None
            except Exception as e:
                # One stubborn path must not abort a 6000-file run; record the
                # failure and let a later run retry this single file.
                results.append({"rel": rel, "action": "failed",
                                "error": "path_retry: " + str(e)[:180]})
                _progress("upload path failed, file skipped: %s (%s)" % (
                    rel, str(e)[:110]))
                continue
            name = os.path.basename(rel)
            hashes = p.get("hashes") or _file_hashes(local)
            if old:
                # The plan was built before hashing (minutes earlier); refresh
                # the old file fid from the live target directory before moving.
                try:
                    for it in client.list_all(target_parent, recursive=False) or []:
                        if (not _is_dir(it)) and (it.get("filename") or it.get("file_name")) == name and it.get("fid"):
                            old = it
                            break
                except Exception:
                    pass
            try:
                # Heartbeat for long transfers: without it a multi-GB upload
                # looks hung in scheduled-sync logs for many minutes.
                if st.st_size > 8 * 1048576:
                    _progress("upload %s (%.1f MB)" % (rel, st.st_size / 1048576.0))
                last_tick = [0.0]

                def _up_prog(done, total, _last=last_tick, _rel=rel):
                    now = time.time()
                    if now - _last[0] >= 15 or (total and done >= total):
                        _last[0] = now
                        _progress("  %s %.1f/%.1f MB" % (
                            _rel, done / 1048576.0, total / 1048576.0))

                up = client.upload_file(local, staging_parent, file_name=name,
                                        hashes=hashes, progress=_up_prog)
                fid = (up or {}).get("fid")
                if not fid:
                    raise RuntimeError("upload returned no fid")
                if old:
                    if not client.move([old["fid"]], trash_parent):
                        raise RuntimeError("move old file to _待删 failed")
                    if not client.move([fid], target_parent):
                        try:
                            client.move([old["fid"]], target_parent)
                        except Exception:
                            pass
                        raise RuntimeError("move new file into project failed; tried rollback")
                else:
                    if not client.move([fid], target_parent):
                        raise RuntimeError("move new file into project failed")
                final_item, resolved = _wait_file_item(client, target_parent, name)
                final_fid = (final_item or {}).get("fid") or fid
                cloud_updated_at = (final_item or {}).get("updated_at") or ""
                manifest["files"][rel] = {
                    "fid": final_fid, "size": st.st_size,
                    "mtime_ns": st.st_mtime_ns,
                    "sha1": (up or {}).get("sha1") or hashes.get("sha1"),
                    "md5": (up or {}).get("md5") or hashes.get("md5"),
                    "content_hash": "", "cloud_updated_at": cloud_updated_at,
                    "updated_at": int(time.time()),
                }
                results.append({"rel": rel, "action": "replaced" if old else "uploaded",
                                "fid": final_fid, "size": st.st_size,
                                "instant": bool((up or {}).get("instant")),
                                "fid_resolved": resolved,
                                "cloud_updated_at": cloud_updated_at})
            except Exception as e:
                results.append({"rel": rel, "action": "failed", "error": str(e)[:200]})
                _detail = str(e)
                for _attr in ("agent_msg", "error_info"):
                    try:
                        _v = getattr(e, _attr, None)
                        if _v:
                            _detail += " | %s=%s" % (_attr, str(_v)[:300])
                    except Exception:
                        pass
                _progress("upload body failed %s: %s" % (rel, _detail[:700]))
            if idx % 10 == 0:
                # Persist completed entries while the long first full sync is
                # still running.  Previously the manifest was only written at
                # the very end, so a crash/restart would re-plan every already
                # uploaded file (and re-upload/replace it).
                try:
                    _save_manifest(local_dir, manifest)
                except Exception as e:
                    _progress("manifest checkpoint failed: %s" % str(e)[:120])
                _progress("upload file %d/%d" % (idx, len(plan)))
        _save_manifest(local_dir, manifest)
        failed = sum(1 for r in results if r["action"] == "failed")
        return {"ok": failed == 0, "dry_run": False, "project": project,
                "folder_fid": folder_fid, "run": run,
                "staging": "_staging/%s/%s" % (project, run),
                "trash": "_待删/%s/%s" % (project, run),
                "plan": results,
                "uploaded": sum(1 for r in results if r["action"] == "uploaded"),
                "replaced": sum(1 for r in results if r["action"] == "replaced"),
                "skip": sum(1 for r in results if r["action"] == "skip"),
                "failed": sum(1 for r in results if r["action"] == "failed")}
    except Exception as e:
        return {"ok": False, "error": "QUARK_UPLOAD_FAILED", "message": str(e)[:300]}


# ---------------------------------------------------------------------------
# project bind (existing folder / share link / create) + schedules
# ---------------------------------------------------------------------------
def tool_quark_project_bind(cfg, args):
    """Bind this (or another) project to a Quark folder through the platform.

    Sources: existing folder_path/folder_fid, a public share link (server-side
    转存 into the account), or create a new folder.  New bindings default to
    auto read+write for ALL enrolled nodes, 7 days.
    """
    _enroll_or_error(cfg, args)
    project = str(args.get("project") or "").strip()
    if not project:
        return {"ok": False, "error": "project required"}
    body = {"project": project}
    for key in ("mode", "folder_path", "folder_fid", "share_url", "share_passcode",
                "create_path", "name", "local_host", "local_root",
                "auto_node_id", "auto_action", "auto_lease_s", "auto_enabled",
                "reimport"):
        if args.get(key) is not None:
            body[key] = args[key]
    st, j = _platform(cfg, "/plat/quark/projects/bind", body)
    if st == 200 and j.get("ok"):
        p = j.get("project") or {}
        out = {"ok": True, "project_key": p.get("project_key"),
               "folder_path": p.get("folder_path"),
               "source_type": p.get("source_type"),
               "source_status": p.get("source_status"),
               "auto_enabled": p.get("auto_enabled"),
               "auto_node_id": p.get("auto_node_id"),
               "auto_action": p.get("auto_action"),
               "auto_lease_s": p.get("auto_lease_s"),
               "qr_status": p.get("qr_status") or ""}
        if p.get("source_error"):
            out["source_error"] = p.get("source_error")
        if p.get("source_status") == "importing":
            out["note"] = "share import running; poll with quark_project_bind again or check the admin page"
        return out
    return {"ok": False, "http": st, "error": j.get("error") or "",
            "message": str(j.get("message") or "")[:300]}


def tool_quark_projects(cfg, args):
    """List the Quark project bindings this node may use.

    Returns project_key, folder path, local source, auto-issue rule and QR
    status for every bound project — the discovery step for a freshly
    enrolled machine (no admin involvement needed). Safe fields only.
    """
    _enroll_or_error(cfg, args)
    st, j = _platform(cfg, "/plat/quark/projects")
    if st == 200 and j.get("ok"):
        projects = j.get("projects") or []
        if _sess(cfg):
            # 登录态：与 quark_my_folders 同源，只留该账号有权限的项目
            pr = user_quark_projects(cfg)
            if not pr.get("ok"):
                return pr
            allowed = {str(p.get("project_key") or p.get("project") or "")
                       for p in (pr.get("projects") or [])}
            projects = [p for p in projects
                        if str(p.get("project_key") or p.get("project") or "") in allowed]
        return {"ok": True, "node_id": j.get("node_id"),
                "projects": projects}
    return {"ok": False, "http": st, "error": j.get("error") or "",
            "message": str(j.get("message") or "")[:300]}


def tool_quark_my_folders(cfg, args):
    """列出当前登录账号【有权限】的夸克文件夹（平台按账号分组授权）。"""
    r = user_quark_projects(cfg)
    if not r.get("ok"):
        return r
    folders = []
    for p in r.get("projects") or []:
        folders.append({
            "project_key": p.get("project_key"),
            "name": p.get("name"),
            "folder_path": p.get("folder_path"),
            "group_id": p.get("group_id"),
            "local_root": p.get("local_root"),
            "auto_action": p.get("auto_action"),
            "auto_enabled": p.get("auto_enabled"),
            "qr_status": p.get("qr_status"),
            "updated_at": p.get("updated_at"),
        })
    return {"ok": True, "username": r.get("username"),
            "group_name": r.get("group_name"),
            "count": len(folders), "folders": folders,
            "note": "这是当前登录账号有权限的夸克文件夹（平台按账号分组授权）；"
                    "拉取/上传只能针对这些项目"}


def _ls_entry(it, recursive=False):
    size = it.get("size")
    if size is None:
        size = it.get("file_size")
    return {"name": it.get("filename") or it.get("file_name") or "",
            "fid": it.get("fid"), "dir": bool(_is_dir(it)), "size": size,
            "updated_at": it.get("updated_at") or "",
            "rel": (it.get("rel_path") or "") if recursive else ""}


def tool_quark_ls(cfg, args):
    """列出有权限项目里的夸克目录内容（拉取前先看这里）。"""
    project = str(args.get("project") or "").strip()
    if not project:
        return {"ok": False, "error": "project required"}
    ok, why = project_permitted(cfg, project)
    if not ok:
        return {"ok": False, "error": "QUARK_NO_PERMISSION", "message": why}
    rel = str(args.get("path") or "").replace("\\", "/").strip("/")
    recursive = bool(args.get("recursive", False))
    try:
        size = int(args.get("size") or (500 if recursive else 200))
    except Exception:
        size = 500 if recursive else 200
    size = max(1, min(size, 1000))
    lk = tool_quark_request_link(cfg, {"project": project, "action": "read",
                                       "reason": "quark_ls"})
    if not lk.get("ok"):
        return lk
    if lk.get("pending"):
        return {"ok": False, "status": "pending", "pending": True,
                "project": project,
                "message": lk.get("message") or "读权限待管理员批准，批准后重新调用"}
    client, meta, err = _client_from_link(cfg, lk.get("link"), "read")
    if err:
        return err
    try:
        root_path = str(meta.get("folder_path") or "").strip("/")
        full = (root_path + "/" + rel) if rel else root_path
        fid = _resolve_folder_path(client, full) if full else None
        if not fid:
            fid = meta.get("folder_fid")
        if not fid:
            return {"ok": False, "error": "folder_not_found",
                    "project": project, "path": rel}
        truncated = False
        entries = []
        if recursive:
            items = client.list_all(fid, recursive=True) or []
            if len(items) > size:
                truncated = True
                items = items[:size]
            entries = [_ls_entry(it, True) for it in items]
        else:
            got = []
            cursor = None
            while len(got) < size:
                page = client.list_children(fid,
                                            size=min(max(size - len(got), 1), 100),
                                            cursor=cursor)
                fl = page.get("file_list") or []
                got.extend(fl)
                if page.get("last_page") or not fl or not page.get("next_query_cursor"):
                    break
                cursor = page.get("next_query_cursor")
            if len(got) > size:
                got = got[:size]
                truncated = True
            entries = [_ls_entry(it) for it in got]
        dirs = sum(1 for e in entries if e["dir"])
        return {"ok": True, "project": project, "path": rel or "/",
                "recursive": recursive, "count": len(entries),
                "dirs": dirs, "files": len(entries) - dirs,
                "truncated": truncated, "entries": entries,
                "folder_path": root_path,
                "note": ("已达 size 上限（truncated=true）：增大 size 或用 path 缩小范围"
                         if truncated else "")}
    except Exception as e:
        return {"ok": False, "error": "QUARK_LS_FAILED", "message": str(e)[:300]}


def _schedule_task_name(project):
    import re
    return "QuarkSync_" + re.sub(r"[^A-Za-z0-9_]", "_", str(project))[:60]


def _register_sync_task(cfg, schedule):
    """Register a Windows Task Scheduler job for a platform schedule."""
    if os.name != "nt":
        return {"ok": False, "error": "task_scheduler_windows_only"}
    import subprocess
    project = str(schedule.get("project") or "")
    if not project:
        return {"ok": False, "error": "project required"}
    task = schedule.get("task_name") or _schedule_task_name(project)
    script = os.path.abspath(__file__)
    script_dir = os.path.dirname(script)
    safe = _schedule_task_name(project).replace("QuarkSync_", "")
    wrapper = os.path.join(script_dir, "quark_sync_%s.cmd" % safe)
    log = os.path.join(script_dir, "quark_sync_%s.log" % safe)
    py = sys.executable or "python"
    cfg_path = _config_path(cfg) or ""
    try:
        with open(wrapper, "w", encoding="utf-8", errors="replace", newline="\r\n") as f:
            f.write('@echo off\r\n"%s" "%s" --sync-schedule "%s"' % (py, script, project))
            if cfg_path:
                f.write(' --config "%s"' % cfg_path)
            f.write(' >> "%s" 2>&1\r\n' % log)
    except Exception as e:
        return {"ok": False, "error": "wrapper_write_failed", "message": str(e)[:200]}
    if schedule.get("daily_time"):
        trig = ["/sc", "daily", "/st", str(schedule["daily_time"])]
    else:
        n = max(5, int(round(int(schedule.get("interval_s") or 86400) / 60.0)))
        trig = ["/sc", "minute", "/mo", str(n)]
    try:
        r = subprocess.run(["schtasks", "/create", "/f", "/tn", task,
                            "/tr", wrapper] + trig,
                           capture_output=True, text=True, timeout=30)
    except Exception as e:
        return {"ok": False, "error": "schtasks_error", "message": str(e)[:200]}
    if r.returncode != 0:
        return {"ok": False, "error": "schtasks_create_failed",
                "message": ((r.stdout or "") + (r.stderr or ""))[:300]}
    return {"ok": True, "task": task, "trigger": " ".join(trig), "wrapper": wrapper}


def _unregister_sync_task(project):
    if os.name != "nt":
        return {"ok": False, "error": "task_scheduler_windows_only"}
    import subprocess
    task = _schedule_task_name(project)
    try:
        r = subprocess.run(["schtasks", "/delete", "/f", "/tn", task],
                           capture_output=True, text=True, timeout=30)
    except Exception as e:
        return {"ok": False, "error": "schtasks_error", "message": str(e)[:200]}
    ok = r.returncode == 0 or "cannot find" in ((r.stdout or "") + (r.stderr or "")).lower() \
        or "找不到" in ((r.stdout or "") + (r.stderr or ""))
    safe = task.replace("QuarkSync_", "")
    wrapper = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "quark_sync_%s.cmd" % safe)
    try:
        if os.path.exists(wrapper):
            os.remove(wrapper)
    except Exception:
        pass
    return {"ok": bool(ok), "task": task,
            "message": ((r.stdout or "") + (r.stderr or ""))[:200]}


def tool_quark_schedule(cfg, args):
    """Manage a node-local scheduled sync (upload/download) for a project.

    action=set: register/refresh the schedule on the platform and create the
    local Windows scheduled task (interval_s or daily_time HH:MM).
    action=remove: delete both.  action=list: show schedules.  action=run:
    execute once immediately.
    """
    action = str(args.get("action") or "set").strip().lower()
    _enroll_or_error(cfg, args)
    project = str(args.get("project") or "").strip()
    if action == "list":
        path = "/plat/quark/schedules"
        if project:
            path += "?project=" + urllib.parse.quote(project)
        st, j = _platform(cfg, path)
        if st == 200 and j.get("ok"):
            return {"ok": True, "schedules": j.get("schedules") or []}
        return {"ok": False, "http": st, "error": j.get("error") or "",
                "message": str(j.get("message") or "")[:200]}
    if not project:
        return {"ok": False, "error": "project required"}
    if action == "remove":
        st, j = _platform(cfg, "/plat/quark/schedules",
                          {"action": "remove", "project": project})
        task = _unregister_sync_task(project)
        if st == 200 and j.get("ok"):
            return {"ok": True, "removed": project, "task": task}
        return {"ok": False, "http": st, "error": j.get("error") or "",
                "message": str(j.get("message") or "")[:200], "task": task}
    if action == "run":
        return run_sync_schedule(cfg, project)
    if action != "set":
        return {"ok": False, "error": "bad_action", "message": "set|remove|list|run"}
    body = {"project": project}
    for key in ("direction", "local_dir", "interval_s", "daily_time", "paths",
                "overwrite", "enabled"):
        if args.get(key) is not None:
            body[key] = args[key]
    if not body.get("local_dir"):
        return {"ok": False, "error": "local_dir required"}
    st, j = _platform(cfg, "/plat/quark/schedules", body)
    if not (st == 200 and j.get("ok")):
        return {"ok": False, "http": st, "error": j.get("error") or "",
                "message": str(j.get("message") or "")[:300]}
    sched = j.get("schedule") or {}
    task = None
    if sched.get("enabled") and args.get("register_task", True):
        task = _register_sync_task(cfg, sched)
    return {"ok": True, "schedule": sched, "task": task,
            "note": "task runs: " + (sched.get("task_name") or "")}


def _link_retry(cfg, project, action, attempts=2):
    """Request a project link with one retry on transient platform errors."""
    last = ""
    for i in range(attempts):
        lr = tool_quark_request_link(cfg, {"project": project, "action": action,
                                           "agent": "schedule",
                                           "reason": "定时同步"})
        link = lr.get("link")
        if link:
            return link
        last = str(lr.get("message") or lr.get("error") or "no link")
        if "pending" in last.lower() or "审批" in last:
            break  # waiting for an admin approval: retrying is pointless
        if i + 1 < attempts:
            time.sleep(3)
    raise RuntimeError("申请链接失败: " + last[:200])


def _run_with_retry(fn, label, attempts=2):
    """Run one sync direction; retry once on ok:false (transient API errors).

    Upload/download are idempotent (manifest + staging + overwrite), so an
    immediate retry is safe and absorbs flaky Quark 53000/21000 answers.
    """
    last = ""
    for i in range(attempts):
        r = fn()
        if r.get("ok"):
            return r
        last = str(r.get("message") or r.get("error") or (label + " failed"))
        if i + 1 < attempts:
            _progress("%s not ok, retrying in 5s: %s" % (label, last[:140]))
            time.sleep(5)
    raise RuntimeError("%s failed: %s" % (label, last[:300]))


_SYNC_RUN_LOCK = None


def _acquire_sync_lock(project):
    """QUARK-SYNC-LOCK-20261219：跨进程单实例锁（自动上传防并发）。

    进程退出即释放（OS 文件锁），无陈旧锁问题；拿不到锁返回 None，
    调用方按 skipped=locked 跳过本轮。
    """
    global _SYNC_RUN_LOCK
    import re as _re
    safe = _re.sub(r"[^A-Za-z0-9_]", "_", str(project))[:60]
    lockp = os.path.join(tempfile.gettempdir(), "quark_sync_%s.lock" % safe)
    try:
        f = open(lockp, "a+")
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _SYNC_RUN_LOCK = f
        return f
    except Exception:
        try:
            f.close()
        except Exception:
            pass
        return None


def _release_sync_lock():
    """QUARK-SYNC-LOCK-20261219：释放跨进程锁（进程退出也会自动释放）。"""
    global _SYNC_RUN_LOCK
    f = _SYNC_RUN_LOCK
    _SYNC_RUN_LOCK = None
    if not f:
        return
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        f.close()
    except Exception:
        pass


def run_sync_schedule(cfg, project):
    """Execute one scheduled sync run and report status to the platform."""
    if _acquire_sync_lock(project) is None:
        return {"ok": True, "project": project, "skipped": "locked"}
    st, j = _platform(cfg, "/plat/quark/schedules?project="
                      + urllib.parse.quote(str(project)))
    if st != 200 or not j.get("ok"):
        return {"ok": False, "project": project, "error": "schedule_fetch_failed",
                "message": str(j)[:200]}
    sched = j.get("schedule")
    if not sched:
        return {"ok": True, "project": project, "skipped": "not_found"}
    if not sched.get("enabled"):
        return {"ok": True, "project": project, "skipped": "disabled"}
    local_dir = str(sched.get("local_dir") or "")
    direction = str(sched.get("direction") or "upload").lower()
    paths = sched.get("paths") or None
    if not local_dir or not os.path.isdir(local_dir):
        msg = "local_dir missing: " + local_dir
        try:
            _platform(cfg, "/plat/quark/schedules/report",
                      {"project": project, "status": "failed", "error": msg})
        except Exception:
            pass
        return {"ok": False, "project": project, "error": "local_dir_missing",
                "message": msg}
    out = {"ok": True, "project": project, "direction": direction}
    try:
        if direction in ("upload", "both"):
            link = _link_retry(cfg, project, "write")
            r = _run_with_retry(lambda: tool_quark_upload(
                cfg, {"link": link, "local_dir": local_dir,
                      "dry_run": False, "paths": paths,
                      "async": False}), "upload")
            out["upload"] = {k: r.get(k) for k in
                             ("ok", "uploaded", "replaced", "skip", "failed")}
        if direction in ("download", "both"):
            link = _link_retry(cfg, project, "read")
            r = _run_with_retry(lambda: tool_quark_download(
                cfg, {"link": link, "local_dir": local_dir,
                      "dry_run": False, "paths": paths,
                      "overwrite": bool(sched.get("overwrite")),
                      "async": False}), "download")
            out["download"] = {k: r.get(k) for k in
                               ("ok", "total", "download", "skip", "conflict",
                                "failed")}
        try:
            _platform(cfg, "/plat/quark/schedules/report",
                      {"project": project, "status": "ok", "counts": out})
        except Exception as e:
            _progress("schedule report failed: %s" % str(e)[:120])
    except Exception as e:
        out = {"ok": False, "project": project, "error": str(e)[:300]}
        try:
            _platform(cfg, "/plat/quark/schedules/report",
                      {"project": project, "status": "failed",
                       "error": str(e)[:300]})
        except Exception:
            pass
    return out


def _cli_main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="quark_transfer")
    ap.add_argument("--sync-schedule", metavar="PROJECT",
                    help="run one scheduled sync for PROJECT and exit")
    ap.add_argument("--config", default=None, help="path to mid_mcp config.json")
    a = ap.parse_args(argv)
    if not a.sync_schedule:
        ap.error("--sync-schedule is required")
    cfg_path = a.config or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "config.json")
    with open(cfg_path, encoding="utf-8-sig") as f:
        cfg = json.load(f)
    cfg["_config_path"] = cfg_path
    res = run_sync_schedule(cfg, a.sync_schedule)
    keep = ("ok", "project", "direction", "skipped", "upload", "download",
            "error", "message")
    print(json.dumps({k: res.get(k) for k in keep if k in res},
                     ensure_ascii=False, default=str))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(_cli_main())
