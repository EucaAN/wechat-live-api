# -*- coding: utf-8 -*-
"""MCP Server 与第二版后端新接口测试（全程不连接真实微信、不占用正式 data 目录）。"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as mod  # noqa: E402
import mcp_server as mcp  # noqa: E402


def call_tool(bridge: mcp.MCPBridge, name: str, args: dict | None = None) -> dict:
    resp = bridge.handle_message({
        "jsonrpc": "2.0", "id": 99, "method": "tools/call",
        "params": {"name": name, "arguments": args or {}},
    })
    assert resp and "result" in resp
    return resp["result"]


class MCPProtocolTests(unittest.TestCase):
    def setUp(self):
        self.bridge = mcp.MCPBridge("http://127.0.0.1:8765")

    def test_initialize_negotiation(self):
        r = self.bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", r["result"]["capabilities"])
        self.assertEqual(r["result"]["serverInfo"]["version"], "1.1.0")
        r2 = self.bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}})
        self.assertEqual(r2["result"]["protocolVersion"], "2024-11-05")

    def test_notifications_ping_and_unknown(self):
        self.assertIsNone(self.bridge.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(self.bridge.handle_message({"jsonrpc": "2.0", "method": "unknown/notify"}))
        self.assertEqual(self.bridge.handle_message({"jsonrpc": "2.0", "id": 5, "method": "ping"})["result"], {})
        err = self.bridge.handle_message({"jsonrpc": "2.0", "id": 6, "method": "bogus/method"})
        self.assertEqual(err["error"]["code"], -32601)

    def test_tools_list_schema(self):
        r = self.bridge.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tools = r["result"]["tools"]
        self.assertEqual(len(tools), 5)
        names = {t["name"] for t in tools}
        self.assertEqual(names, {
            "wechat_status", "wechat_list_chats", "wechat_pull_history",
            "wechat_search_messages", "wechat_recent_messages",
        })
        for t in tools:
            self.assertTrue(t["description"])
            self.assertEqual(t["inputSchema"]["type"], "object")

    def test_unknown_tool_returns_is_error_not_crash(self):
        res = call_tool(self.bridge, "not_a_tool")
        self.assertTrue(res["isError"])
        self.assertIn("未知工具", res["content"][0]["text"])

    def test_stdio_framing_multiline(self):
        bridge = mcp.MCPBridge()
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            "",
            "not json",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]
        stdin_b = io.BytesIO(("\n".join(lines) + "\n").encode("utf-8"))
        stdout_b = io.BytesIO()
        stderr_backup = sys.stderr
        sys.stderr = io.StringIO()
        try:
            bridge.serve_stdio(stdin_b, stdout_b)
        finally:
            sys.stderr = stderr_backup
        out_lines = stdout_b.getvalue().decode("utf-8").strip().split("\n")
        self.assertEqual(len(out_lines), 2)  # 只有 ping 和 tools/list 有响应
        self.assertEqual(json.loads(out_lines[0])["id"], 1)
        self.assertIn("tools", json.loads(out_lines[1])["result"])


class MCPToolLogicTests(unittest.TestCase):
    def test_status_online_and_offline(self):
        b = mcp.MCPBridge("http://127.0.0.1:8765")

        def fake_ok(method, path, body=None, timeout=15.0):
            if path == "/api/status":
                return {"wechat_connected": True, "account": "测试昵称", "last_error": ""}
            return {"config": {"running": True, "scope": "all"}}

        b.http_client = fake_ok
        res = call_tool(b, "wechat_status")
        self.assertFalse(res["isError"])
        self.assertIn("测试昵称", res["content"][0]["text"])

        def fake_down(*a, **kw):
            raise OSError("connection refused")

        b.http_client = fake_down
        res2 = call_tool(b, "wechat_status")
        self.assertTrue(res2["isError"])
        self.assertIn("WeChatLive.exe", res2["content"][0]["text"])

    def test_list_chats_ranking_and_limit(self):
        b = mcp.MCPBridge()
        b.http_client = lambda m, p, **kw: {"ok": True, "sessions": [
            {"name": "产品讨论大群", "username": "a@chatroom", "is_group": True},
            {"name": "产品", "username": "u1", "is_group": False},
            {"name": "产品对接群", "username": "b@chatroom", "is_group": True},
            {"name": "闲聊群", "username": "c@chatroom", "is_group": True},
        ]}
        res = call_tool(b, "wechat_list_chats", {"keyword": "产品", "limit": 2})
        txt = res["content"][0]["text"]
        lines = [l for l in txt.splitlines() if l.startswith("- ")]
        self.assertEqual(len(lines), 2)
        self.assertIn("[单聊] 产品", lines[0])  # 精确匹配排最前

    def test_pull_history_success_and_error(self):
        b = mcp.MCPBridge()
        seen = {}

        def fake(method, path, body=None, timeout=15.0):
            seen.update(method=method, path=path, body=body)
            return {
                "ok": True,
                "matched_chats": [{"chat_id": "g@chatroom", "chat": "研发测试群"}],
                "messages": [
                    {"time": "2026-12-25 10:01:00", "sender": "我", "content": "第一行\n第二行"},
                    {"time": "2026-12-25 10:02:00", "sender": "张三", "content": "收到"},
                ],
            }

        b.http_client = fake
        res = call_tool(b, "wechat_pull_history", {"chat": "研发测试群", "limit": 20})
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["path"], "/api/pull_history")
        self.assertEqual(seen["body"], {"chat": "研发测试群", "limit": 20})
        txt = res["content"][0]["text"]
        self.assertIn("研发测试群", txt)
        self.assertIn("我: 第一行 第二行", txt)
        self.assertLess(txt.index("10:01:00"), txt.index("10:02:00"))

        b.http_client = lambda *a, **kw: {"ok": False, "error": "未找到匹配会话"}
        res_err = call_tool(b, "wechat_pull_history", {"chat": "不存在的人"})
        self.assertTrue(res_err["isError"])
        self.assertIn("未找到匹配会话", res_err["content"][0]["text"])

        res_empty = call_tool(b, "wechat_pull_history", {"chat": "  "})
        self.assertTrue(res_empty["isError"])

    def test_search_messages_query_build_and_empty_tip(self):
        b = mcp.MCPBridge()
        captured = {}

        def fake(method, path, body=None, timeout=15.0):
            captured["path"] = path
            return {"ok": True, "messages": [{"time": "t", "sender": "s", "content": "报价单是 100"}]}

        b.http_client = fake
        res = call_tool(b, "wechat_search_messages", {"query": "报价 单", "chat": "商务群", "limit": 10, "since_ts": 1700000000})
        self.assertFalse(res["isError"])
        self.assertIn("100", res["content"][0]["text"])
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(captured["path"]).query)
        self.assertEqual(qs["q"], ["报价 单"])
        self.assertEqual(qs["chat"], ["商务群"])
        self.assertEqual(qs["order"], ["desc"])
        self.assertEqual(qs["since_ts"], ["1700000000"])

        b.http_client = lambda *a, **kw: {"ok": True, "messages": []}
        empty = call_tool(b, "wechat_search_messages", {"query": "火星词"})
        self.assertFalse(empty["isError"])
        self.assertIn("wechat_pull_history", empty["content"][0]["text"])

        self.assertTrue(call_tool(b, "wechat_search_messages", {})["isError"])

    def test_recent_messages_sync_toggle(self):
        b = mcp.MCPBridge()
        paths = []

        def fake(method, path, body=None, timeout=15.0):
            paths.append(path)
            return {"ok": True, "messages": [{"time": "t", "sender": "a", "content": "hi"}]}

        b.http_client = fake
        call_tool(b, "wechat_recent_messages", {"limit": 5})
        self.assertEqual(paths[-1], "/api/fetch_recent")
        call_tool(b, "wechat_recent_messages", {"limit": 5, "sync": False})
        self.assertIn("/api/messages", paths[-1])

    def test_format_messages_truncation(self):
        rows = [{"time": f"t{i}", "sender": "s", "content": "长" * 900} for i in range(100)]
        txt = mcp.format_messages(rows, header="H", max_chars=18000)
        self.assertLessEqual(len(txt), 18000 + 80)
        self.assertIn("已截断", txt)


class BackendIntegrationTests(unittest.TestCase):
    """用 Flask test_client 在内存/临时库中验证新 HTTP 接口与 MCP 桥端到端协作（不绑定端口）。"""

    def test_query_and_mcp_over_flask_client(self):
        tmp = Path(tempfile.mkdtemp(prefix="wcl_mcp_test_"))
        old = (mod.DATA_DIR, mod.CACHE_DIR, mod.CONFIG_FILE, mod.DB_FILE, mod.WM_FILE)
        old_engine = mod.engine
        try:
            mod.DATA_DIR = tmp
            mod.CACHE_DIR = tmp / "cache"
            mod.CONFIG_FILE = tmp / "config.json"
            mod.DB_FILE = tmp / "messages.db"
            mod.WM_FILE = tmp / "watermark.json"
            mod.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            mod.init_db()
            mod._cfg = dict(mod.DEFAULT_CONFIG)
            mod.engine = mod.ListenerEngine()

            now = int(time.time())
            mod.insert_messages([
                {"msg_key": "k1", "chat": "产品对接群", "chat_id": "wx_group_1", "is_group": 1,
                 "sender": "老王", "sender_id": "wx_lw", "is_self": 0, "type": 1,
                 "content": "下午三点开会", "sort_seq": 1, "timestamp": now - 300, "time": "10:00:00", "ingested_at": "10:00:01"},
                {"msg_key": "k2", "chat": "产品对接群", "chat_id": "wx_group_1", "is_group": 1,
                 "sender": "我", "sender_id": "me", "is_self": 1, "type": 1,
                 "content": "收到，报价单我来发", "sort_seq": 2, "timestamp": now - 200, "time": "10:01:00", "ingested_at": "10:01:01"},
                {"msg_key": "k3", "chat": "闲聊群", "chat_id": "wx_group_2", "is_group": 1,
                 "sender": "小李", "sender_id": "wx_xl", "is_self": 0, "type": 1,
                 "content": "晚上吃啥", "sort_seq": 1, "timestamp": now - 100, "time": "10:02:00", "ingested_at": "10:02:01"},
            ])
            client = mod.app.test_client()

            # 1. 按中文群名搜索，而非必须传 chat_id
            r1 = client.get("/api/messages?chat=" + urllib.parse.quote("产品对接") + "&limit=1&order=desc").get_json()
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["count"], 1)
            self.assertEqual(r1["messages"][0]["content"], "收到，报价单我来发")  # desc 取最新 1 条

            # 2. MCP 桥接真实 Flask 路由端到端搜索
            def flask_http(method, path, body=None, timeout=15.0):
                if method == "GET":
                    return client.get(path).get_json()
                return client.post(path, json=body or {}).get_json()

            bridge = mcp.MCPBridge()
            bridge.http_client = flask_http
            res = call_tool(bridge, "wechat_search_messages", {"chat": "产品对接群", "query": "报价"})
            self.assertFalse(res["isError"])
            self.assertIn("报价单我来发", res["content"][0]["text"])

            # 3. 验证 MCP 桥调用真实 /api/pull_history 路由，并正确透传后端错误/结果
            with mock.patch.object(mod.engine, "pull_chat_history", return_value={
                "ok": True,
                "matched_chats": [{"chat_id": "wx_group_1", "chat": "产品对接群"}],
                "messages": [{"time": "t", "sender": "老王", "content": "历史内容"}],
            }) as m_ph:
                res2 = call_tool(bridge, "wechat_pull_history", {"chat": "产品对接群", "limit": 30})
                m_ph.assert_called_once_with(chat_query="产品对接群", limit=30)
                self.assertIn("历史内容", res2["content"][0]["text"])

            # 参数限幅与空参数保护
            r_bad = client.post("/api/pull_history", json={"chat": ""}).get_json()
            self.assertFalse(r_bad["ok"])
        finally:
            mod.DATA_DIR, mod.CACHE_DIR, mod.CONFIG_FILE, mod.DB_FILE, mod.WM_FILE = old
            mod.engine = old_engine


if __name__ == "__main__":
    unittest.main(verbosity=2)
