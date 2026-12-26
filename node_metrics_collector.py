# -*- coding: utf-8 -*-
"""节点遥测采集器（权限中心 OBS-20261219 · 平台主动拉取 B 方案的执行端）。

对 config.json 里 hosts 逐台 SSH 采集 CPU / 内存 / 磁盘 / Top 进程，
POST 到中间服务的平台接口 /plat/console/nodes/metrics/ingest（节点令牌鉴权），
由平台写 platform.node_metrics，总览/节点页读取展示。

- 不改任何 AtomNode（用户约束：NODE-A/WIN 的 AtomNode 不动；本脚本只用既有 SSH）
- 认证：每台主机依次尝试 keys/mcp_id_ed25519 → 默认密钥（NODE-A=ww，NODE-B/WIN=atomops）
- 采集命令只用无权限要求的 API（kernel32 GlobalMemoryStatusEx / DriveInfo / Get-Process），
  规避 NODE-B/WIN 上 atomops 的 WMI PermissionDenied
- CPU% 由两次采集的进程 CPU 秒数差值计算（无 perf counter 权限要求）
- 运行：schtasks 每 2 分钟（CLMidNodeMetrics）；手动 python node_metrics_collector.py [--loop]
"""
import argparse
import json
import os
import sys
import time

MID = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, MID)

import paramiko  # noqa: E402
import quark_transfer as qt  # noqa: E402

STATE_FILE = os.path.join(MID, "node_metrics_state.json")

# 无权限要求的统一采集命令（PowerShell5.1 单行）
PS_CMD = (
    '$ErrorActionPreference="SilentlyContinue"; '
    '$sig=\'[DllImport("kernel32.dll")] public static extern bool GlobalMemoryStatusEx(ref MEMORYSTATUSEX lpBuffer); '
    '[StructLayout(LayoutKind.Sequential)] public struct MEMORYSTATUSEX { public int dwLength; public int dwMemoryLoad; '
    'public long ullTotalPhys; public long ullAvailPhys; public long ullTotalPageFile; public long ullAvailPageFile; '
    'public long ullTotalVirtual; public long ullAvailVirtual; public long ullAvailExtendedVirtual; }\'; '
    '$t=Add-Type -MemberDefinition $sig -Name MS3 -Namespace W32 -PassThru; '
    '$m=New-Object W32.MS3+MEMORYSTATUSEX; $m.dwLength=[Runtime.InteropServices.Marshal]::SizeOf($m); '
    '$ok=[W32.MS3]::GlobalMemoryStatusEx([ref]$m); '
    '$d=New-Object System.IO.DriveInfo("C"); '
    '$tp=(Get-Process | Sort-Object WS -Descending | Select-Object -First 1); '
    '$cpu=(Get-Process | Measure-Object CPU -Sum).Sum; '
    '@{ok=[int]$ok;hostname=$env:COMPUTERNAME;mem_total=[int]($m.ullTotalPhys/1MB);mem_free=[int]($m.ullAvailPhys/1MB);'
    'mem_load=$m.dwMemoryLoad;disk_free=[int]($d.AvailableFreeSpace/1GB);'
    'disk_total=[int]($d.TotalSize/1GB);top=$tp.Name;top_mb=[int]($tp.WS/1MB);'
    'cpu_busy=[double]$cpu;cores=[Environment]::ProcessorCount}|ConvertTo-Json -Compress'
)


def _load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(st):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f)
    except Exception:
        pass


def _decode(b):
    for enc in ("utf-8", "gbk"):
        try:
            return b.decode(enc)
        except Exception:
            pass
    return b.decode("utf-8", "replace")


def collect_host(cfg, name, h, state):
    """→ (payload dict, None) 或 (None, error str)。"""
    addrs = [a for a in (h.get("zt"), h.get("lan"), h.get("public")) if a]
    user = h.get("user") or cfg.get("default_user") or "atomops"
    key_mid = os.path.join(MID, "keys", "mcp_id_ed25519")
    key_cands = ([key_mid] if os.path.exists(key_mid) else []) + [None]
    # ssh 默认 shell 是 cmd：PowerShell 片段必须显式包一层 powershell -Command
    cmd = 'powershell -NoProfile -Command "' + PS_CMD.replace('"', '\\"') + '"'
    last_err = "no address"
    for addr in addrs:
        for key in key_cands:
            tag = "%s@%s[%s]" % (user, addr, "midkey" if key else "default")
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            try:
                c.connect(hostname=addr, port=22, username=user, timeout=8,
                          banner_timeout=15, auth_timeout=15, allow_agent=False,
                          look_for_keys=(key is None),
                          **({"key_filename": key} if key else {}))
            except Exception as e:
                last_err = "%s: %s" % (tag, str(e)[:110])
                print("  attempt fail %s -> %s" % (tag, str(e)[:110]))
                try:
                    c.close()
                except Exception:
                    pass
                continue
            try:
                _, out, err = c.exec_command(cmd, timeout=40)
                raw = out.read()
                txt = _decode(raw).strip()
                data = json.loads(txt)
                # CPU%：两次 cpu_busy 差值 / 墙钟 / 核数
                now = time.time()
                cpu_pct = _cpu_pct(state, name.lower(), data.get("cpu_busy"),
                                   data.get("cores"), now)
                return {
                    # 用目标机真实主机名入库（fleet 侧按 hostname/-_归一匹配）
                    "host": str(data.get("hostname") or name),
                    "cpu_pct": cpu_pct,
                    "mem_pct": data.get("mem_load"),
                    "mem_free_mb": data.get("mem_free"),
                    "mem_total_mb": data.get("mem_total"),
                    "disk_free_gb": data.get("disk_free"),
                    "disk_total_gb": data.get("disk_total"),
                    "top_process": data.get("top"),
                    "top_mb": data.get("top_mb"),
                    "cores": data.get("cores"),
                    "error": None,
                }, None
            except Exception as e:
                last_err = "%s@%s exec: %s" % (user, addr, str(e)[:110])
            finally:
                try:
                    c.close()
                except Exception:
                    pass
    return None, last_err


def _cpu_pct(state, key, busy, cores, now):
    """两次 cpu_busy 差值 → CPU%（首采样返回 None）。"""
    prev = (state.get(key) or {})
    cpu_pct = None
    busy = float(busy or 0)
    if prev.get("busy") is not None and prev.get("ts"):
        wall = max(1.0, now - float(prev["ts"]))
        cores = max(1, int(cores or 1))
        delta = max(0.0, busy - float(prev["busy"]))
        cpu_pct = round(min(100.0, delta / (wall * cores) * 100.0), 1)
    state[key] = {"busy": busy, "ts": now}
    return cpu_pct


def collect_local(state):
    """本机（MCP 宿主机）免 SSH 自采：同一段 PowerShell。"""
    import subprocess
    cmd = 'powershell -NoProfile -Command "' + PS_CMD.replace('"', '\\"') + '"'
    r = subprocess.run(cmd, capture_output=True, timeout=40, shell=True)
    data = json.loads(_decode(r.stdout).strip())
    now = time.time()
    return {
        "host": str(data.get("hostname") or "localhost"),
        "cpu_pct": _cpu_pct(state, "__local__", data.get("cpu_busy"),
                            data.get("cores"), now),
        "mem_pct": data.get("mem_load"),
        "mem_free_mb": data.get("mem_free"),
        "mem_total_mb": data.get("mem_total"),
        "disk_free_gb": data.get("disk_free"),
        "disk_total_gb": data.get("disk_total"),
        "top_process": data.get("top"),
        "top_mb": data.get("top_mb"),
        "cores": data.get("cores"),
        "error": None,
    }


def run_round():
    cfg = json.load(open(os.path.join(MID, "config.json"), encoding="utf-8-sig"))
    cfg["_config_path"] = os.path.join(MID, "config.json")
    hosts = cfg.get("hosts") or {}
    state = _load_state()
    ok = fail = 0
    # 本机自采（MCP 宿主机，无 SSH）
    try:
        payload = collect_local(state)
        st, j = qt._platform(cfg, "/plat/console/nodes/metrics/ingest", payload)
        print("[%s] local ingest http=%s ok=%s" % (
            time.strftime("%H:%M:%S"), st, (j or {}).get("ok")))
        ok += 1 if (j or {}).get("ok") else 0
    except Exception as e:
        print("[%s] local ingest EXC %s" % (time.strftime("%H:%M:%S"), str(e)[:150]))
        fail += 1
    for name, h in hosts.items():
        if name.upper() == "NODE-C" or not isinstance(h, dict):
            continue
        payload, err = collect_host(cfg, name, h, state)
        if payload is None:
            payload = {"host": name, "error": err or "collect failed"}
            fail += 1
        else:
            ok += 1
        try:
            st, j = qt._platform(cfg, "/plat/console/nodes/metrics/ingest", payload)
            print("[%s] ingest http=%s ok=%s err=%s" % (
                time.strftime("%H:%M:%S"), st,
                (j or {}).get("ok"), (j or {}).get("error") or payload.get("error") or "-"))
        except Exception as e:
            print("[%s] %s ingest EXC %s" % (time.strftime("%H:%M:%S"), name, str(e)[:150]))
            fail += 1
    _save_state(state)
    print("round done ok=%d fail=%d" % (ok, fail))
    return 0 if fail == 0 else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="常驻循环（默认单轮，交给计划任务）")
    ap.add_argument("--interval", type=int, default=120)
    a = ap.parse_args()
    if a.loop:
        while True:
            try:
                run_round()
            except Exception as e:
                print("round error:", str(e)[:200])
            time.sleep(a.interval)
    return run_round()


if __name__ == "__main__":
    sys.exit(main())
