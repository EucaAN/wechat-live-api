#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WeChat Live MCP Server (Model Context Protocol over stdio).

零第三方依赖（纯 Python 标准库），让 Claude Desktop / Cursor / WorkBuddy / Cherry Studio
等支持 MCP 的 AI 客户端直接查询你本机 WeChat Live 同步的微信消息。

工作原理：本进程只作为 stdio 桥接器，通过 HTTP 访问本机 127.0.0.1 上正在运行的
WeChat Live 桌面小窗服务，不直接读取微信数据库、不修改任何消息。
使用前请先启动 WeChat Live 并点击「连接本地微信」。

运行方式：
    python mcp_server.py                 # 默认连接 http://127.0.0.1:8765
    python mcp_server.py --port 8765     # 指定端口
    WeChatLiveMCP.exe --port 8765        # 免安装单文件版

注意：MCP stdio 协议使用换行符分隔 JSON（newline-delimited JSON-RPC 2.0），
stdout 仅输出协议报文，所有诊断日志一律写入 stderr。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

SERVER_NAME = "wechat-live-mcp"
SERVER_VERSION = "1.1.0"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2024-11-05"
MAX_RESULT_CHARS = 18000  # 单次工具返回字符上限，避免撑爆大模型上下文

# 直连本机回环地址，绝不走系统代理（防止 Clash/V2Ray 等全局代理把 127.0.0.1 请求劫走）
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SERVER_INSTRUCTIONS = (
    "WeChat Live 提供本机微信（电脑版微信 4.x）的只读聊天记录查询。"
    "当用户问微信聊天、群消息、某人最近说了什么时："
    "1) 若不确定服务是否可用，先调 wechat_status；若返回未连接，提示用户打开电脑微信并启动 WeChat Live 点击「连接本地微信」。"
    "2) 查某个群或某人的历史对话用 wechat_pull_history（会实时从本地微信读取该会话最近消息，包含双方发言）；"
    "3) 按关键词找消息（如报价、地址、文件）用 wechat_search_messages（在本地已同步库中全文检索，支持指定群名）；"
    "4) 问刚刚谁发消息了用 wechat_recent_messages。不确定准确群名时先用 wechat_list_chats 搜索确认。"
    "所有数据均来自用户本机，回答时注意保护他人隐私，不要未经用户同意把聊天原文外发。"
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "wechat_status",
        "description": "检查 WeChat Live 本地服务与电脑微信的连接状态（是否在线、当前微信昵称、已同步消息数）。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_list_chats",
        "description": "列出或按关键词搜索本地微信会话（群聊名称、联系人昵称/备注），用于在拉取历史前确认准确的群名或人名。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "可选，按群名/昵称模糊过滤的关键词；不填则返回最近活跃会话"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50, "description": "最多返回多少个会话"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_pull_history",
        "description": "实时从本地电脑微信读取指定联系人或群聊的最近 N 条历史消息（含对方和自己的发言），按时间正序返回。适合「看看某群刚才说了啥」「翻一下某人前几天发的内容」等场景。",
        "inputSchema": {
            "type": "object",
            "required": ["chat"],
            "properties": {
                "chat": {"type": "string", "description": "群名、联系人备注或昵称（支持模糊匹配，建议先用 wechat_list_chats 确认）"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50, "description": "拉取最近多少条消息，默认 50"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_search_messages",
        "description": "在本地已同步的消息库中按关键词搜索聊天内容/发送人，可同时指定群名过滤，并按时间范围筛选。返回最新匹配的消息。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词（匹配正文、发送人或群名），与 chat 至少填一个"},
                "chat": {"type": "string", "description": "可选，限定在某个群名/联系人昵称下搜索"},
                "since_ts": {"type": "integer", "minimum": 0, "description": "可选，只搜该 Unix 时间戳之后的消息（秒）"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30, "description": "最多返回多少条匹配消息，默认 30"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_recent_messages",
        "description": "获取本地微信刚刚收到的最新消息（默认先从微信实时同步一次再返回），适合「刚刚谁给我发消息了」「最新群动态」。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30, "description": "返回最近多少条，默认 30"},
                "sync": {"type": "boolean", "default": True, "description": "是否先从电脑微信实时拉取最新数据（默认 true）"},
            },
            "additionalProperties": False,
        },
    },
]


def _clamp_int(v: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def format_messages(rows: list[dict], header: str = "", max_chars: int = MAX_RESULT_CHARS) -> str:
    """把消息 JSON 格式化为对 LLM 友好的紧凑纯文本（一行一条，节省 token）。"""
    lines: list[str] = []
    if header:
        lines.append(header)
    for r in rows:
        t = r.get("time") or ""
        sender = r.get("sender") or "未知"
        content = str(r.get("content") or "").replace("\r", " ").replace("\n", " ").strip()
        if len(content) > 1000:
            content = content[:1000] + "…"
        lines.append(f"[{t}] {sender}: {content}")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…（结果较长已截断，可减小 limit 或指定更具体的群名/关键词继续查询）"
    return text


class MCPBridge:
    """MCP 协议处理 + 本地 HTTP 桥接逻辑（与 stdio 解耦，方便单元测试）。"""

    def __init__(self, base_url: str = "http://127.0.0.1:8765"):
        self.base_url = base_url.rstrip("/")
        # 可注入自定义 http_client(method, path, body=None, timeout=...) -> dict 便于测试
        self.http_client: Callable[..., dict] = self._http

    def _http(self, method: str, path: str, body: dict | None = None, timeout: float = 15.0) -> dict:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise RuntimeError("WeChat Live 返回了非预期格式数据")
        return obj

    @staticmethod
    def _offline_msg(base_url: str) -> str:
        return (
            f"无法连接到 WeChat Live 本地服务（{base_url}）。\n"
            "请先打开本机的 WeChat Live 桌面小窗（双击 WeChatLive.exe 或 start.bat），"
            "确认电脑版微信已登录，并点击界面上的「连接本地微信」后再试。"
        )

    def _text_result(self, text: str, is_error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}

    # ---------------- 五个工具的具体实现 ----------------
    def tool_wechat_status(self, args: dict) -> dict:
        try:
            st = self.http_client("GET", "/api/status", timeout=5.0)
        except Exception:
            return self._text_result(self._offline_msg(self.base_url), is_error=True)
        cfg_r = {}
        try:
            cfg_r = self.http_client("GET", "/api/config", timeout=5.0).get("config", {})
        except Exception:
            pass
        lines = [
            f"WeChat Live 本地服务：运行中（{self.base_url}）",
            f"微信连接状态：{'已连接' if st.get('wechat_connected') else '尚未连接（请打开软件点「连接本地微信」）'}",
            f"当前微信账号：{st.get('account') or '未知'}",
            f"实时同步开关：{'开启' if cfg_r.get('running', True) else '关闭'}（范围：{cfg_r.get('scope', 'all')}）",
        ]
        if st.get("last_error"):
            lines.append(f"最近提示/错误：{st.get('last_error')}")
        return self._text_result("\n".join(lines), is_error=not bool(st.get("wechat_connected")))

    def tool_wechat_list_chats(self, args: dict) -> dict:
        keyword = str(args.get("keyword") or "").strip()
        limit = _clamp_int(args.get("limit"), 50, 1, 200)
        try:
            r = self.http_client("GET", "/api/sessions", timeout=10.0)
        except Exception:
            return self._text_result(self._offline_msg(self.base_url), is_error=True)
        sessions = r.get("sessions") or []
        if keyword:
            kw = keyword.lower()
            exact = [s for s in sessions if str(s.get("name", "")).lower() == kw]
            partial = [s for s in sessions if kw in str(s.get("name", "")).lower() and s not in exact]
            sessions = exact + partial
        picked = sessions[:limit]
        if not picked:
            tip = f"没有找到名称包含「{keyword}」的会话。" if keyword else "暂未获取到会话列表（请先确认已连接微信）。"
            return self._text_result(tip, is_error=False)
        lines = [f"找到 {len(picked)} 个相关会话（可用准确名称调用 wechat_pull_history）："]
        for s in picked:
            kind = "群聊" if s.get("is_group") else "单聊"
            lines.append(f"- [{kind}] {s.get('name')}  (id: {s.get('username')})")
        return self._text_result("\n".join(lines))

    def tool_wechat_pull_history(self, args: dict) -> dict:
        chat = str(args.get("chat") or "").strip()
        if not chat:
            return self._text_result("参数 chat 不能为空，请提供群名或联系人昵称/备注。", is_error=True)
        limit = _clamp_int(args.get("limit"), 50, 1, 200)
        try:
            r = self.http_client("POST", "/api/pull_history", body={"chat": chat, "limit": limit}, timeout=60.0)
        except Exception as e:
            # 区分服务未启动与请求超时
            msg = str(e)
            if "timed out" in msg or "timeout" in msg.lower():
                return self._text_result("读取微信历史消息超时，可能是电脑微信正忙或数据量较大，请稍后重试或减小 limit。", is_error=True)
            return self._text_result(self._offline_msg(self.base_url) + f"\n（底层错误：{msg}）", is_error=True)
        if not r.get("ok"):
            return self._text_result(r.get("error") or "拉取历史消息失败。", is_error=True)
        rows = r.get("messages") or []
        chats_desc = "、".join(f"{c.get('chat')}" for c in (r.get("matched_chats") or [])) or chat
        header = f"会话「{chats_desc}」最近 {len(rows)} 条消息（按时间正序，含双方发言；数据仅来自本机）："
        return self._text_result(format_messages(rows, header=header))

    def tool_wechat_search_messages(self, args: dict) -> dict:
        q = str(args.get("query") or "").strip()
        chat = str(args.get("chat") or "").strip()
        if not q and not chat:
            return self._text_result("请至少提供 query（关键词）或 chat（群名/人名）中的一个参数。", is_error=True)
        limit = _clamp_int(args.get("limit"), 30, 1, 200)
        since_ts = _clamp_int(args.get("since_ts"), 0, 0, 2**62)
        params = {"limit": str(limit), "order": "desc"}
        if q:
            params["q"] = q
        if chat:
            params["chat"] = chat
        if since_ts:
            params["since_ts"] = str(since_ts)
        path = "/api/messages?" + urllib.parse.urlencode(params)
        try:
            r = self.http_client("GET", path, timeout=15.0)
        except Exception:
            return self._text_result(self._offline_msg(self.base_url), is_error=True)
        rows = r.get("messages") or []
        if not rows:
            scope = f"会话「{chat}」内" if chat else "已同步消息库中"
            return self._text_result(
                f"{scope}未搜到与「{q or chat}」相关的消息。\n"
                "提示：这里只检索已被本工具同步入库的消息；若想查某个群更早、还没同步过的历史，"
                "请先调用 wechat_pull_history 把该会话最近消息拉进来再搜。"
            )
        cond = "、".join(x for x in [f"关键词「{q}」" if q else "", f"会话「{chat}」" if chat else ""] if x)
        header = f"搜索 {cond} 命中 {len(rows)} 条（已按时间正序排列）："
        return self._text_result(format_messages(rows, header=header))

    def tool_wechat_recent_messages(self, args: dict) -> dict:
        limit = _clamp_int(args.get("limit"), 30, 1, 100)
        do_sync = args.get("sync", True)
        if isinstance(do_sync, str):
            do_sync = do_sync.lower() not in ("false", "0", "no")
        try:
            if do_sync:
                r = self.http_client("POST", "/api/fetch_recent", body={"limit": min(limit, 100)}, timeout=45.0)
                if not r.get("ok"):
                    return self._text_result(r.get("error") or "实时拉取失败，请检查微信是否在线。", is_error=True)
                rows = r.get("messages") or []
                header = f"刚从微信实时同步到的最近 {len(rows)} 条消息（跨多个近期活跃会话，按时间正序）："
                return self._text_result(format_messages(rows, header=header))
            r = self.http_client("GET", f"/api/messages?limit={limit}&order=desc", timeout=15.0)
            rows = r.get("messages") or []
            return self._text_result(format_messages(rows, header=f"本地已同步消息库中最近 {len(rows)} 条消息："))
        except Exception:
            return self._text_result(self._offline_msg(self.base_url), is_error=True)

    # ---------------- JSON-RPC 2.0 / MCP 协议分发 ----------------
    def handle_message(self, msg: dict) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return None
        method = msg.get("method", "")
        msg_id = msg.get("id")
        is_notification = "id" not in msg

        if method.startswith("notifications/"):
            return None  # 通知一律不回包

        if method == "initialize":
            params = msg.get("params") or {}
            req_ver = params.get("protocolVersion")
            proto = req_ver if req_ver in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": SERVER_INSTRUCTIONS,
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name", "")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            handler = getattr(self, f"tool_{name}", None)
            if not callable(handler):
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": self._text_result(f"未知工具：{name}", is_error=True),
                }
            try:
                result = handler(args)
            except Exception as e:  # noqa: BLE001 - 工具异常必须回 MCP 错误结果而非让进程崩溃
                result = self._text_result(f"调用工具 {name} 时发生内部错误：{e}", is_error=True)
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}
        if is_notification:
            return None
        if method in ("resources/list", "prompts/list"):
            key = "resources" if method == "resources/list" else "prompts"
            return {"jsonrpc": "2.0", "id": msg_id, "result": {key: []}}
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self, stdin_bin, stdout_bin) -> None:
        for raw_line in stdin_bin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8", "replace"))
            except Exception as e:
                print(f"[wechat-live-mcp] 忽略无法解析的输入行: {e}", file=sys.stderr, flush=True)
                continue
            resp = self.handle_message(msg)
            if resp is not None:
                out = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
                stdout_bin.write(out)
                stdout_bin.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WeChat Live MCP Server (stdio)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("WECHAT_LIVE_PORT", "8765")),
                        help="WeChat Live 本地服务端口（默认 8765，也可用环境变量 WECHAT_LIVE_PORT）")
    parser.add_argument("--url", default=os.environ.get("WECHAT_LIVE_URL", ""),
                        help="完整本地服务地址（默认 http://127.0.0.1:<port>）")
    args = parser.parse_args(argv)

    # 禁止 Windows 下 stdin/stdout 的换行转换，保证严格的换行分隔 JSON
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", newline="\n")
    base_url = (args.url or f"http://127.0.0.1:{args.port}").rstrip("/")
    bridge = MCPBridge(base_url=base_url)
    print(f"[wechat-live-mcp] stdio server started, bridge -> {base_url}", file=sys.stderr, flush=True)
    bridge.serve_stdio(sys.stdin.buffer, sys.stdout.buffer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
