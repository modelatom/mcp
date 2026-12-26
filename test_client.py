# -*- coding: utf-8 -*-
"""bib-mcp 测试客户端：spawn server.py，走完整 MCP 流程（initialize → tools/list → tools/call）。"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "server.py")


class McpClient:
    def __init__(self, server=SERVER):
        env = dict(os.environ)
        env["MODELATOM_MCP_CONFIG"] = os.path.join(HERE, "config.json")
        self.p = subprocess.Popen([sys.executable, server],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                  env=env)
        self._id = 0

    def call(self, method, params=None, notify=False):
        self._id += 1
        req = {"jsonrpc": "2.0", "method": method}
        if not notify:
            req["id"] = self._id
        if params is not None:
            req["params"] = params
        self.p.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        self.p.stdin.flush()
        if notify:
            return None
        line = self.p.stdout.readline()
        if not line:
            err = self.p.stderr.read()[-1500:]
            raise RuntimeError("no response; stderr=%s" % err)
        return json.loads(line)

    def tool(self, name, args):
        r = self.call("tools/call", {"name": name, "arguments": args})
        res = r.get("result") or {}
        text = ""
        for c in res.get("content") or []:
            text += c.get("text", "")
        return res.get("isError", False), text

    def close(self):
        try:
            self.p.stdin.close()
        except Exception:
            pass
        self.p.terminate()


def main():
    c = McpClient()
    try:
        r = c.call("initialize", {"protocolVersion": "2024-11-05",
                                  "capabilities": {},
                                  "clientInfo": {"name": "test", "version": "0"}})
        print("initialize:", r["result"]["serverInfo"])
        c.call("notifications/initialized", notify=True)

        r = c.call("tools/list")
        names = [t["name"] for t in r["result"]["tools"]]
        print("tools:", names)

        err, txt = c.tool("list_hosts", {})
        print("list_hosts:", err, txt[:300].replace("\n", " "))

        err, txt = c.tool("route_probe", {"host": "NODE-A"})
        print("route_probe NODE-A:", err, txt.replace("\n", " "))

        err, txt = c.tool("ssh_exec", {"host": "NODE-A", "command": "hostname & echo MCP_OK"})
        print("ssh_exec NODE-A:", err, txt[:400].replace("\n", " | "))

        # 传文件测速：10MB
        tmp = os.path.join(tempfile.gettempdir(), "mcp_test_10m.bin")
        with open(tmp, "wb") as f:
            f.write(os.urandom(10 * 1024 * 1024))
        err, txt = c.tool("put_file", {"host": "NODE-A", "local": tmp,
                                       "remote": "D:/mcp_test_10m.bin"})
        print("put_file:", err, txt.replace("\n", " "))

        err, txt = c.tool("get_file", {"host": "NODE-A", "remote": "D:/mcp_test_10m.bin",
                                       "local": tmp + ".back"})
        print("get_file:", err, txt.replace("\n", " "))

        err, txt = c.tool("ssh_exec", {"host": "NODE-A", "command": "del D:\\mcp_test_10m.bin"})
        print("cleanup:", err, txt[:120].replace("\n", " "))

        # 项目进展板自测（会真的写文件，默认不跑；设 MODELATOM_MCP_TEST_BOARD=1 开启）
        if os.environ.get("MODELATOM_MCP_TEST_BOARD"):
            root = os.environ.get("MODELATOM_MCP_TEST_ROOT") or "C:/Temp/mcp_selftest"
            err, txt = c.tool("project_submit", {
                "host": "NODE-A", "root": root, "title": "MCP 自测条目",
                "body": "## 做了什么\n- project_submit/pull/view 自测\n", "author": "mcp-selftest",
                "kind": "progress", "paths": "NODE-A: %s - 自测目录" % root})
            print("project_submit:", err, txt[:300].replace("\n", " "))
            err, txt = c.tool("project_pull", {"host": "NODE-A", "root": root, "limit": 3})
            print("project_pull:", err, txt[:400].replace("\n", " "))
    finally:
        c.close()


if __name__ == "__main__":
    main()
