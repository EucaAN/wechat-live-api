"""
WeChat Live 系统性场景测试

在隔离临时目录 + 独立端口（默认 8766）上启动一个完整的应用实例测试，
不会读取或修改你正式运行的 data/ 与 config.json。

运行：
    python tests/run_tests.py
"""
from __future__ import annotations

import http.client
import json
import queue
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import app as mod  # noqa: E402

PORT = 8766
BASE = f"http://127.0.0.1:{PORT}"

results = []  # (name, ok, detail)


def check(name: str, cond: bool, detail: str = ""):
    results.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""), flush=True)


def req(path: str, method: str = "GET", body=None, timeout: float = 90, headers: dict | None = None):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if not isinstance(body, (bytes, str)) else (body.encode("utf-8") if isinstance(body, str) else body)
        hdrs.setdefault("Content-Type", "application/json")
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            parsed = json.loads(raw.decode("utf-8")) if "application/json" in ctype else raw.decode("utf-8")
            return resp.status, parsed, dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore"), dict(e.headers or {})


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wechat_live_test_"))
    mod.DATA_DIR = tmp
    mod.CACHE_DIR = tmp / "cache"
    mod.CONFIG_FILE = tmp / "config.json"
    mod.DB_FILE = tmp / "messages.db"
    mod.WM_FILE = tmp / "watermark.json"
    mod.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    mod.init_db()
    mod._cfg = dict(mod.DEFAULT_CONFIG)
    mod.engine = mod.ListenerEngine()

    srv = make_server("127.0.0.1", PORT, mod.app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    run_thread = threading.Thread(target=mod.engine.run, daemon=True)
    run_thread.start()
    time.sleep(1.0)

    saved_hook_srv = None
    try:
        # ---------- 1. 页面、文案、静态资源 ----------
        st, html, hdrs = req("/")
        check("页面可访问且禁用缓存", st == 200 and hdrs.get("Cache-Control") == "no-store")
        check("界面文案已全部改为「同步」（无「监听」字样）", "监听" not in html and "实时同步" in html and "同步中" in html)
        check("界面包含真实连接与拉取按钮", "connectWechat()" in html and "fetchRecent()" in html)

        # ---------- 2. CORS 跨域 ----------
        st, _, hdrs = req("/api/status", headers={"Origin": "https://example.com"})
        allow = hdrs.get("Access-Control-Allow-Origin", "")
        check("跨域 GET 返回 CORS 头（外部网页可接）", st == 200 and allow in ("*", "https://example.com"), f"Allow-Origin={allow}")
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
        conn.request("OPTIONS", "/api/config", headers={"Origin": "https://example.com", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "Content-Type"})
        resp = conn.getresponse(); resp.read()
        acam = resp.getheader("Access-Control-Allow-Methods") or ""
        check("跨域 OPTIONS 预检通过", resp.status in (200, 204) and ("POST" in acam or "*" in acam), f"status={resp.status}")
        conn.close()

        # ---------- 3. 状态与真实连接 ----------
        st, s0, _ = req("/api/status")
        check("状态接口字段完整", all(k in s0 for k in ("wechat_running", "wechat_connected", "config", "stored_count")))
        if not s0["wechat_running"]:
            print("!! 本机微信未运行，真实连接测试将验证「未开微信提示」分支", flush=True)

        st, c, _ = req("/api/connect", "POST", {"enable_listen": True})
        if s0["wechat_running"]:
            check("真实连接微信成功并返回真实凭证", st == 200 and c.get("ok") and c.get("account") and c.get("session_count", 0) > 0 and c.get("table_count", 0) > 0,
                  f"account={c.get('account')}, sessions={c.get('session_count')}, tables={c.get('table_count')}")
        else:
            check("未开微信时连接接口返回明确中文提示", c.get("ok") is False and "微信" in c.get("error", ""), str(c.get("error")))

        # ---------- 4. 未开微信的模拟提示（保证别人没开微信时体验清晰） ----------
        orig_running = mod.is_wechat_running
        mod.is_wechat_running = lambda: False
        _, c_nowx, _ = req("/api/connect", "POST", {})
        _, f_nowx, _ = req("/api/fetch_recent", "POST", {})
        check("模拟微信未运行：连接与拉取都明确提示打开微信",
              c_nowx.get("ok") is False and "打开电脑微信" in c_nowx.get("error", "")
              and f_nowx.get("ok") is False and "微信" in f_nowx.get("error", ""))
        mod.is_wechat_running = orig_running

        e1 = mod.friendly_error(Exception("未找到微信数据库目录，请通过 db_dir 参数手动指定"))
        e2 = mod.friendly_error(Exception("数据库无可用密钥: message/message_0.db"))
        check("典型报错转译成人话（微信3.x/版本不符、权限与管理员提示）",
              "4.x" in e1 and "3.x" in e1 and "管理员" in e2)

        if s0["wechat_running"]:
            # 稳态增量轮询耗时测试
            mod.engine.poll_once()  # 预热建立镜像
            tp0 = time.time()
            mod.engine.poll_once()
            dt_poll = time.time() - tp0
            check("稳态增量同步单轮耗时 < 1 秒（不卡后台）", dt_poll < 1.0, f"单轮 {dt_poll*1000:.0f}ms")

            # 水位前进驱动的端到端同步测试（回退一个真实会话的水位 5 条，验证抓回正文且推进水位）
            sess_tmp = mod.engine.list_sessions()
            t_target = next((s for s in sess_tmp if s["is_group"]), sess_tmp[0] if sess_tmp else None)
            if t_target:
                tn = mod.table_of(t_target["username"])
                found_key = next((k for k in mod.engine.wm if k.endswith("|" + tn)), None)
                if found_key and mod.engine.wm[found_key] > 0:
                    old_wm = mod.engine.wm[found_key]
                    mod.engine.wm[found_key] = max(0, old_wm - 1)
                    n_got = mod.engine.poll_once()
                    new_wm = mod.engine.wm.get(found_key, 0)
                    check("水位前进触发正文抓取并推进水位（端到端同步链路）",
                          new_wm >= old_wm and n_got >= 1, f"watermark {old_wm}->{new_wm}, 本轮入库 {n_got} 条")

            # ---------- 5. 会话列表性能与数据 ----------
            t0 = time.time()
            st, sess, _ = req("/api/sessions")
            dt = time.time() - t0
            check("会话列表可读取且耗时合理（<10s）", st == 200 and sess.get("count", 0) > 0 and dt < 10, f"{sess.get('count')} 个会话，耗时 {dt:.2f}s")

            # ---------- 6. 拉取最近真实消息与幂等去重 ----------
            st, f1, _ = req("/api/fetch_recent", "POST", {"limit": 15})
            msgs = f1.get("messages", [])
            fields_ok = all(all(k in m for k in ("id", "chat", "chat_id", "sender", "content", "time", "is_group")) for m in msgs)
            check("拉取最近消息返回真实且字段完整的记录", st == 200 and f1.get("ok") and len(msgs) >= 1 and fields_ok, f"拉到 {f1.get('found')} 条")

            _, f2, _ = req("/api/fetch_recent", "POST", {"limit": 15})
            check("重复拉取相同消息自动去重（new_saved=0）", f2.get("new_saved") == 0, f"第二次 new_saved={f2.get('new_saved')}")

            # ---------- 7. 白名单过滤（按群名解析） ----------
            groups = [x for x in sess.get("sessions", []) if x.get("is_group")]
            target = groups[0] if groups else None
            if target:
                mod.engine.chat_cache.clear()
                resolved = mod.engine._resolve_whitelist(mod.engine.db, [target["name"]]) if target["name"] != target["username"] else {target["username"]: target["name"]}
                check("白名单支持按群名解析出真实会话 ID", target["username"] in resolved or len(resolved) > 0, f"{target['name']} -> {list(resolved.keys())[:1]}")

                req("/api/config", "POST", {"scope": "whitelist", "whitelist": [target["username"]], "include_self": True})
                _, fw, _ = req("/api/fetch_recent", "POST", {"limit": 10})
                wm_msgs = fw.get("messages", [])
                check("白名单模式下只返回指定会话消息",
                      fw.get("ok") and all(m["chat_id"] == target["username"] for m in wm_msgs),
                      f"返回 {len(wm_msgs)} 条，会话ID集合={set(m['chat_id'] for m in wm_msgs)}")
                req("/api/config", "POST", {"scope": "all", "whitelist": []})
            else:
                check("白名单会话过滤（本机无群跳过）", True)

            # 通过 chat_id 参数过滤本地已存消息
            st_all, allm, _ = req("/api/messages?limit=50")
            if allm.get("messages"):
                cid = allm["messages"][0]["chat_id"]
                _, fc, _ = req(f"/api/messages?chat={urllib.parse.quote(cid)}")
                check("按会话 ID 精确筛选接口可用", all(m["chat_id"] == cid for m in fc["messages"]))

        # ---------- 8. include_self 开关逻辑 ----------
        row_self = {"local_type": 1, "message_content": "自己发的测试内容", "real_sender_id": 1, "create_time": 1700000000, "sort_seq": 100, "local_id": 1}
        it_yes = mod.engine._row_to_item(None, "k", "t", "chat1", "测试会话", row_self, {1: "my_wxid"}, "my_wxid", {"include_self": True})
        it_no = mod.engine._row_to_item(None, "k", "t", "chat1", "测试会话", row_self, {1: "my_wxid"}, "my_wxid", {"include_self": False})
        check("「包含自己发送的消息」开关逻辑正确", it_yes is not None and it_yes["is_self"] == 1 and it_no is None)

        # ---------- 9. 配置异常输入容错（不能把后台线程搞挂） ----------
        bad_patches = [
            {"interval": "abc"}, {"interval": None}, {"interval": []},
            {"interval": -100}, {"interval": 99999}, {"scope": "weird_scope"},
            {"whitelist": "not-a-list"}, {"whitelist": [" ok ", "", 123, None]},
            {"webhook_urls": "bad-url"}, {"running": "yes"},
        ]
        all_200 = True
        for p in bad_patches:
            code, d, _ = req("/api/config", "POST", p)
            cfg = d.get("config", {}) if isinstance(d, dict) else {}
            iv = cfg.get("interval", 0)
            if code != 200 or not (1.0 <= iv <= 60.0) or not isinstance(cfg.get("whitelist"), list):
                all_200 = False
        check("连续 10 组畸形配置全部安全处理（200 且参数范围合法）", all_200)
        _, cm, _ = req("/api/messages?limit=abc&since_id=xyz&chat=&q=%20")
        _, fm, _ = req("/api/fetch_recent", "POST", {"limit": "bad"})
        check("查询/拉取接口对非法数字参数不崩（不报 500）", isinstance(cm, dict) and cm.get("ok") and isinstance(fm, dict))

        # ---------- 10. 暂停与恢复实时同步（引擎级验证，不是只改 UI） ----------
        req("/api/config", "POST", {"running": False, "interval": 1})
        time.sleep(1.5)  # 等可能在途的一轮扫描结束，再记录基线
        _, s_a, _ = req("/api/status")
        time.sleep(2.2)
        _, s_b, _ = req("/api/status")
        paused_ok = s_b["rounds"] == s_a["rounds"] and s_b["config"]["running"] is False

        req("/api/config", "POST", {"running": True, "interval": 1})
        time.sleep(2.5)
        _, s_c, _ = req("/api/status")
        resumed_ok = s_c["rounds"] > s_b["rounds"] and run_thread.is_alive()
        check("暂停时后台停止轮询、恢复时立即继续轮询且线程健康", paused_ok and resumed_ok,
              f"rounds: {s_a['rounds']} -> {s_b['rounds']} -> {s_c['rounds']}")
        req("/api/config", "POST", {"interval": 3})

        # ---------- 11. 清空数据不回灌历史、水位不丢 ----------
        req("/api/clear", "POST")
        time.sleep(2.0)
        _, sc, _ = req("/api/status")
        check("清空本地消息后水位保留，不会把历史消息重新倒灌（已存数保持极小）",
              sc["stored_count"] <= 5 and len(mod.engine.wm) > 0, f"清空后2秒 stored_count={sc['stored_count']}")

        # ---------- 12. 增量游标、关键词搜索、唯一键去重（合成消息写入隔离库） ----------
        base_ts = 1700000100
        sample_items = []
        for i in range(3):
            sample_items.append({
                "msg_key": f"synthetic|{i}", "chat": "测试合成群", "chat_id": "synthetic_group",
                "is_group": 1, "sender": "测试员", "sender_id": "tester", "is_self": 0,
                "type": 1, "content": f"独特关键词麒麟臂 第{i}条",
                "timestamp": base_ts + i,
                "time": "2023-11-14 22:15:00", "ingested_at": "2023-11-14 22:15:00",
            })
        saved1 = mod.insert_messages(sample_items)
        saved_dup = mod.insert_messages(sample_items)
        check("消息唯一键去重：同一批消息第二次插入为 0", len(saved1) == 3 and len(saved_dup) == 0)

        max_saved_id = max(m["id"] for m in saved1)
        _, inc, _ = req(f"/api/messages?since_id={max_saved_id - 2}&limit=50")
        _, sq, _ = req("/api/messages?q=" + urllib.parse.quote("麒麟臂") + "&limit=50")
        check("增量游标 since_id 与关键词 q 检索正确",
              [m["msg_key"] for m in inc["messages"]] == ["synthetic|1", "synthetic|2"] and len(sq["messages"]) == 3)

        # ---------- 13. SSE 多客户端并发实时推送 ----------
        sse_q = [queue.Queue(), queue.Queue(), queue.Queue()]
        stop_sse = threading.Event()

        def sse_reader(q_out):
            try:
                r = urllib.request.urlopen(BASE + "/api/stream", timeout=15)
                while not stop_sse.is_set():
                    line = r.readline()
                    if not line:
                        break
                    line = line.decode("utf-8", "ignore").strip()
                    if line.startswith("data:") and "sse-test-unique" in line:
                        payload = json.loads(line[5:].strip())
                        if payload.get("msg_key") == "sse-test-unique":
                            q_out.put(payload)
                            break
                r.close()
            except Exception as e:
                q_out.put({"error": str(e)})

        threads = [threading.Thread(target=sse_reader, args=(q,), daemon=True) for q in sse_q]
        for t in threads:
            t.start()
        time.sleep(1.2)
        _, st_sse, _ = req("/api/status")
        sse_msg = dict(sample_items[0], msg_key="sse-test-unique", content="SSE 并发实时推送验证")
        saved_sse = mod.insert_messages([sse_msg])
        for m in saved_sse:
            mod.broadcast(m)
        got_all = True
        for q in sse_q:
            try:
                m = q.get(timeout=8)
                if m.get("msg_key") != "sse-test-unique":
                    got_all = False
            except queue.Empty:
                got_all = False
        stop_sse.set()
        check("3 个并发 SSE 客户端连接数被统计且同时实时收到同一条消息",
              st_sse["sse_clients"] >= 3 and got_all, f"sse_clients={st_sse['sse_clients']}")

        # ---------- 14. Webhook 真实回调与坏地址容错 ----------
        hook_bodies = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                hook_bodies.append(json.loads(self.rfile.read(n).decode("utf-8")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *a):
                pass

        hook_srv = HTTPServer(("127.0.0.1", 0), H)
        hook_port = hook_srv.server_address[1]
        threading.Thread(target=hook_srv.serve_forever, daemon=True).start()

        req("/api/config", "POST", {"webhook_enabled": True, "webhook_urls": [f"http://127.0.0.1:{hook_port}/hook"]})
        hook_item = dict(sample_items[0], msg_key="webhook-test-1", content="Webhook 回调验证内容")
        saved_wh = mod.insert_messages([hook_item])
        for m in saved_wh:
            mod.broadcast(m)
        t0 = time.time()
        while not hook_bodies and time.time() - t0 < 5:
            time.sleep(0.1)
        check("Webhook 开关开启后真实消息自动 POST 到接收方",
              len(hook_bodies) >= 1 and hook_bodies[0].get("event") == "new_message" and hook_bodies[0]["data"]["content"] == "Webhook 回调验证内容")

        # 坏地址：测试接口与正式推送都不能崩
        _, wt, _ = req("/api/webhook/test", "POST", {"urls": [f"http://127.0.0.1:{hook_port}/ok", "http://127.0.0.1:1/bad"]})
        r_ok = [x for x in wt.get("results", []) if x.get("ok")]
        r_bad = [x for x in wt.get("results", []) if not x.get("ok")]
        req("/api/config", "POST", {"webhook_enabled": True, "webhook_urls": ["http://127.0.0.1:1/bad"]})
        bad_wh_item = dict(sample_items[0], msg_key="webhook-bad-1")
        for m in mod.insert_messages([bad_wh_item]):
            mod.broadcast(m)
        time.sleep(1.5)
        _, st_after_bad, _ = req("/api/status")
        check("部分 Webhook 失败如实返回结果、推送线程异常不影响主服务",
              len(r_ok) == 1 and len(r_bad) == 1 and st_after_bad.get("ok") and run_thread.is_alive())
        req("/api/config", "POST", {"webhook_enabled": False, "webhook_urls": []})
        hook_srv.shutdown()

    finally:
        stop_sse.set()
        srv.shutdown()

    total = len(results)
    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 56)
    print(f"测试汇总：{passed}/{total} 通过")
    failed = [(n, d) for n, ok, d in results if not ok]
    for n, d in failed:
        print(f"  未通过：{n} | {d}")
    print("=" * 56)
    # 清理临时目录（Windows 下句柄已关闭，忽略偶发清理失败）
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    import urllib.parse  # noqa
    main()
