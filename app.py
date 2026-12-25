"""
WeChat Live · 本地微信实时消息桥

只做一件事：读取本机已登录微信的新消息，实时开放给外部程序（AI、网页、脚本等）。

对外接口：
  POST /api/connect       真实连接本地微信（读取账号、会话、消息表验证连接）
  GET  /api/status        运行与连接状态
  GET  /api/messages      拉取已存消息（支持 since_id 增量游标、chat 筛选、q 关键词）
  POST /api/fetch_recent  立即从本地微信拉取最近 N 条真实消息（用于连接验证）
  GET  /api/stream        SSE 实时推送流（Server-Sent Events）
  POST  /api/webhook/test 测试 Webhook 连通性
  GET  /api/config        读取配置
  POST  /api/config       更新配置（立即生效）
  GET  /api/sessions      本地会话列表（供挑选白名单）
  POST  /api/clear        清空本地已存消息

说明：
  微信数据库访问依赖第三方开源库 wechatauto（Apache-2.0），本程序不包含任何解密实现。
  所有解密缓存写入本程序自己的 data/cache 目录，并确保查询后关闭连接，
  避免 Windows 下文件占用导致的「拒绝访问」或读到过期快照。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory
from flask_cors import CORS

if sys.stdout is None:  # pythonw 无控制台运行时保护 print
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# 打包成 exe 时：数据写在 exe 同级目录（方便备份/迁移），页面资源从程序包内读取
if getattr(sys, "frozen", False):
    BASE = Path(sys.executable).resolve().parent
    RES_DIR = Path(getattr(sys, "_MEIPASS", BASE))
else:
    BASE = Path(__file__).resolve().parent
    RES_DIR = BASE
DATA_DIR = BASE / "data"
CACHE_DIR = DATA_DIR / "cache"          # 私有解密缓存目录（不与其他工具共享）
CONFIG_FILE = BASE / "config.json"
DB_FILE = DATA_DIR / "messages.db"
WM_FILE = DATA_DIR / "watermark.json"
MIRROR_STATE_FILE = DATA_DIR / "mirror_state.json"

DATA_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_CONFIG = {
    "running": True,            # 实时同步总开关
    "scope": "all",             # all = 全部会话 | whitelist = 仅白名单
    "whitelist": [],            # 白名单：群名、备注名、昵称或原始 username
    "include_self": True,       # 是否包含自己发出的消息
    "interval": 3.0,            # 轮询间隔（秒）
    "webhook_enabled": False,   # Webhook 推送开关
    "webhook_urls": [],         # 接收 POST 回调的地址列表
}

WANTED_COLS = [
    "local_id", "local_type", "server_id", "real_sender_id",
    "create_time", "message_content", "compress_content",
    "sort_seq",
]


# ------------------------------------------------------------------
# 配置（线程安全）
# ------------------------------------------------------------------
_cfg_lock = threading.Lock()
_cfg = dict(DEFAULT_CONFIG)
if CONFIG_FILE.exists():
    try:
        loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            _cfg.update({k: v for k, v in loaded.items() if k in DEFAULT_CONFIG})
    except Exception:
        pass


def get_config() -> dict:
    with _cfg_lock:
        return dict(_cfg)


def update_config(patch: dict) -> dict:
    if not isinstance(patch, dict):
        patch = {}
    with _cfg_lock:
        for k in ("running", "include_self", "webhook_enabled"):
            if k in patch:
                _cfg[k] = bool(patch[k])
        if "interval" in patch:
            try:
                _cfg["interval"] = max(1.0, min(60.0, float(patch["interval"])))
            except (TypeError, ValueError):
                pass  # 非法间隔忽略，保持原值
        if "whitelist" in patch and isinstance(patch["whitelist"], list):
            _cfg["whitelist"] = [x.strip() for x in patch["whitelist"] if isinstance(x, str) and x.strip()][:500]
        if "webhook_urls" in patch and isinstance(patch["webhook_urls"], list):
            _cfg["webhook_urls"] = [x.strip() for x in patch["webhook_urls"] if isinstance(x, str) and x.strip()][:50]
        if "scope" in patch and patch["scope"] in ("all", "whitelist"):
            _cfg["scope"] = patch["scope"]
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CONFIG_FILE)
        return dict(_cfg)


def _safe_int(v, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------
# 本地 SQLite 存储
# ------------------------------------------------------------------
_db_lock = threading.Lock()


def _db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_FILE), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _db_lock, _db_conn() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_key TEXT UNIQUE,
                chat TEXT, chat_id TEXT, is_group INTEGER,
                sender TEXT, sender_id TEXT, is_self INTEGER,
                type INTEGER, content TEXT,
                timestamp INTEGER, time TEXT, ingested_at TEXT
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_msg_ts ON messages(timestamp)")


def insert_messages(items: list[dict]) -> list[dict]:
    inserted = []
    with _db_lock, _db_conn() as c:
        for it in items:
            cur = c.execute(
                """INSERT OR IGNORE INTO messages
                (msg_key, chat, chat_id, is_group, sender, sender_id, is_self,
                 type, content, timestamp, time, ingested_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (it["msg_key"], it["chat"], it["chat_id"], it["is_group"],
                 it["sender"], it["sender_id"], it["is_self"], it["type"],
                 it["content"], it["timestamp"], it["time"], it["ingested_at"]),
            )
            if cur.rowcount == 1:
                row = c.execute("SELECT * FROM messages WHERE id=?", (cur.lastrowid,)).fetchone()
                inserted.append(dict(row))
    return inserted


def query_messages(since_id: int = 0, limit: int = 100, chat: str = "", q: str = "",
                   since_ts: int = 0, order: str = "asc") -> list[dict]:
    sql = "SELECT * FROM messages WHERE id > ?"
    args: list = [since_id]
    if chat:
        sql += " AND (chat_id = ? OR chat = ? OR chat LIKE ?)"
        args += [chat, chat, f"%{chat}%"]
    if q:
        sql += " AND (content LIKE ? OR sender LIKE ? OR chat LIKE ?)"
        like = f"%{q}%"
        args += [like, like, like]
    if since_ts:
        sql += " AND timestamp >= ?"
        args.append(since_ts)
    desc = str(order).lower() == "desc"
    sql += f" ORDER BY id {'DESC' if desc else 'ASC'} LIMIT ?"
    args.append(max(1, min(2000, limit)))
    with _db_lock, _db_conn() as c:
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
    if desc:
        rows.reverse()  # 取最新 N 条后按时间正序排列，方便阅读对话上下文
    return rows


# ------------------------------------------------------------------
# SSE 实时推送 + Webhook 推送
# ------------------------------------------------------------------
_sub_lock = threading.Lock()
_subscribers: list[queue.Queue] = []


def broadcast(msg: dict) -> None:
    with _sub_lock:
        targets = list(_subscribers)
    for q in targets:
        try:
            q.put_nowait(msg)
        except queue.Full:
            pass

    cfg = get_config()
    if cfg["webhook_enabled"] and cfg["webhook_urls"]:
        threading.Thread(target=_push_webhook, args=(msg, list(cfg["webhook_urls"])), daemon=True).start()


def _post_json(url: str, payload: dict, timeout: float = 5.0):
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


def _push_webhook(msg: dict, urls: list[str]) -> None:
    payload = {"event": "new_message", "data": msg}
    ok = 0
    last_err = ""
    for u in urls:
        try:
            _post_json(u, payload)
            ok += 1
        except Exception as e:  # noqa: BLE001
            last_err = str(e)
    engine.set_webhook_stat(ok == len(urls), f"推送 {ok}/{len(urls)} 成功" if ok == len(urls) else (last_err or "部分失败"))


# ------------------------------------------------------------------
# 同步引擎（读本地微信数据库）
# ------------------------------------------------------------------
def table_of(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


_WX_PROC_CACHE = (0.0, False)


def is_wechat_running() -> bool:
    """检测电脑微信主进程（Weixin.exe / WeChat.exe）是否在运行，5 秒缓存。"""
    global _WX_PROC_CACHE
    now = time.time()
    if now - _WX_PROC_CACHE[0] < 5:
        return _WX_PROC_CACHE[1]
    alive = False
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            if (p.info["name"] or "").lower() in ("weixin.exe", "wechat.exe"):
                alive = True
                break
    except Exception:
        alive = True  # 检测失败时不误拦，交给数据库打开逻辑判断
    _WX_PROC_CACHE = (now, alive)
    return alive


def friendly_error(e: Exception) -> str:
    s = str(e) or type(e).__name__
    low = s.lower()
    if "未找到微信数据库目录" in s or "auto_detect" in low:
        return "未找到微信 4.x 数据目录（xwechat_files）。请确认安装并登录的是 Windows 电脑版微信 4.x（暂不支持 3.x 老版本微信）。"
    if "无可用密钥" in s or "密钥" in s or "permission" in low or "拒绝访问" in s or "openprocess" in low:
        return s + "（提示：请确认微信已登录；若微信是以管理员身份运行的，请右键本软件选择“以管理员身份运行”）"
    return s


class ListenerEngine:
    def __init__(self) -> None:
        self.lock = threading.Lock()        # 保护 state / wm
        self.io_lock = threading.RLock()    # 串行化所有微信库读写与打开关闭，避免文件占用冲突
        self.wake = threading.Event()
        self.db = None
        self.state = {
            "wechat_running": is_wechat_running(),
            "wechat_connected": False,
            "account": "",
            "account_id": "",
            "session_count": 0,
            "table_count": 0,
            "connected_at": "",
            "last_poll": "",
            "last_error": "",
            "rounds": 0,
        }
        self.wm: dict[str, int] = self._load_wm()
        self.mirror_state: dict = self._load_mirror_state()
        self.nick_cache: dict[str, str] = {}
        self.chat_cache: dict[str, tuple[str, float]] = {}
        self.sessions_cache: tuple[float, list] = (0.0, [])
        self._webhook_ok = True
        self._webhook_msg = ""
        self.table_map: dict[str, str] = {}   # 表名 -> username
        self.table_map_ts = 0.0

    def _load_wm(self) -> dict[str, int]:
        if WM_FILE.exists():
            try:
                d = json.loads(WM_FILE.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    return {str(k): int(v) for k, v in d.items()}
            except Exception:
                pass
        return {}

    def _save_wm(self) -> None:
        tmp = WM_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.wm, ensure_ascii=False), encoding="utf-8")
        tmp.replace(WM_FILE)

    def set_webhook_stat(self, ok: bool, msg: str) -> None:
        with self.lock:
            self._webhook_ok, self._webhook_msg = ok, msg

    def status(self) -> dict:
        with self.lock:
            s = dict(self.state)
            s["webhook_ok"] = self._webhook_ok
            s["webhook_msg"] = self._webhook_msg
        with _db_lock, _db_conn() as c:
            count = c.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            max_id = c.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
        with _sub_lock:
            sse_clients = len(_subscribers)
        s["wechat_running"] = is_wechat_running()
        return {
            "ok": True,
            "config": get_config(),
            "stored_count": count,
            "latest_id": max_id,
            "sse_clients": sse_clients,
            **s,
        }

    # ---------------- 微信数据库基础操作（全部确保关闭连接） ----------------
    def _new_db(self):
        from wechatauto.db import WeChatDB
        db = WeChatDB(workdir=str(CACHE_DIR))
        # 检查消息库是否都有可用密钥（多账号/权限不足时提前给出明确报错）
        unkeyed = getattr(db, "unkeyed", []) or []
        msg_unkeyed = [r for r in unkeyed if "message" in r.lower()]
        if msg_unkeyed and len(msg_unkeyed) >= len(db._message_dbs()):
            raise RuntimeError(
                f"微信消息数据库密钥校验未通过（{len(msg_unkeyed)} 个库无法解开）。"
                "请确认当前登录的微信已完全进入主界面，并尝试以管理员身份运行本软件。"
            )
        self._warm_nick_cache(db)
        return db

    # ---------------- 增量镜像（避免每轮全量重解密 160MB 主库） ----------------
    def _load_mirror_state(self) -> dict:
        if MIRROR_STATE_FILE.exists():
            try:
                d = json.loads(MIRROR_STATE_FILE.read_text(encoding="utf-8"))
                return d if isinstance(d, dict) else {}
            except Exception:
                pass
        return {}

    def _save_mirror_state(self) -> None:
        try:
            tmp = MIRROR_STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.mirror_state), encoding="utf-8")
            tmp.replace(MIRROR_STATE_FILE)
        except OSError:
            pass

    @staticmethod
    def _merge_wal_to_commit(db, mirror_path: str, wal_bytes: bytes, key: bytes, from_frame: int) -> int:
        """把 WAL 字节快照中 from_frame 之后、最后一个「已提交事务」之前的帧合并进镜像。
        截到 commit 边界可以避免合并到微信正在写入的半帧或未提交事务。"""
        import struct as _st
        hdr_sz = getattr(db, "WAL_HEADER_SZ", 32)
        page_sz = 4096
        fsz = hdr_sz + page_sz
        if len(wal_bytes) < hdr_sz + fsz:
            return from_frame
        n = (len(wal_bytes) - hdr_sz) // fsz
        cut = from_frame
        for i in range(max(from_frame, 0), n):
            off = hdr_sz + i * fsz
            commit_mark = _st.unpack(">I", wal_bytes[off + 4:off + 8])[0]
            if commit_mark > 0:
                cut = i + 1
        if cut <= from_frame:
            return from_frame
        wcopy = mirror_path + ".walpart"
        try:
            with open(wcopy, "wb") as f:
                f.write(wal_bytes[:hdr_sz + cut * fsz])
            db._merge_wal(mirror_path, wcopy, key, max(0, from_frame))
        finally:
            try:
                os.remove(wcopy)
            except OSError:
                pass
        return cut

    def _sync_mirrors(self, db) -> dict:
        """增量更新私有明文镜像（只在主库 checkpoint 或 WAL 重置时全量构建），
        返回本轮只读连接字典（调用方负责用完后关闭）。"""
        conns: dict = {}
        changed = False
        try:
            for rel in db._message_dbs():
                key = db._keys.get(rel)
                if not key:
                    continue
                src = db._db_path(rel)
                wal = db._wal_path(rel)
                mirror_path = os.path.join(
                    CACHE_DIR, "mirror_" + hashlib.md5(rel.encode()).hexdigest()[:10] + ".db"
                )
                st = os.stat(src)
                wal_bytes = b""
                salt_hex = ""
                if wal and os.path.exists(wal):
                    try:
                        with open(wal, "rb") as f:
                            head = f.read(32)
                            salt_hex = head[16:24].hex() if len(head) == 32 else ""
                    except OSError:
                        salt_hex = ""

                s = self.mirror_state.get(rel) or {}
                need_full = (
                    not s
                    or not os.path.exists(mirror_path)
                    or s.get("size") != st.st_size
                    or s.get("mtime") != st.st_mtime
                    or s.get("salt") != salt_hex
                )
                if need_full:
                    tmp_mirror = mirror_path + ".build"
                    try:
                        db._decrypt_file(src, tmp_mirror, key)
                        last = 0
                        if wal and salt_hex:
                            try:
                                with open(wal, "rb") as f:
                                    wb = f.read()
                                last = self._merge_wal_to_commit(db, tmp_mirror, wb, key, 0)
                            except OSError:
                                last = 0
                        os.replace(tmp_mirror, mirror_path)
                    finally:
                        try:
                            if os.path.exists(tmp_mirror):
                                os.remove(tmp_mirror)
                        except OSError:
                            pass
                    self.mirror_state[rel] = {
                        "mtime": st.st_mtime, "size": st.st_size, "salt": salt_hex, "last": last,
                    }
                    changed = True
                else:
                    last = int(s.get("last", 0))
                    if wal and salt_hex:
                        try:
                            with open(wal, "rb") as f:
                                wb = f.read()
                            new_last = self._merge_wal_to_commit(db, mirror_path, wb, key, last)
                            if new_last != last:
                                s["last"] = new_last
                                changed = True
                        except Exception:
                            # 增量合并异常时重建一次该分片镜像，保证一致性
                            tmp_mirror = mirror_path + ".build"
                            db._decrypt_file(src, tmp_mirror, key)
                            new_last = 0
                            if wb:
                                new_last = self._merge_wal_to_commit(db, tmp_mirror, wb, key, 0)
                            os.replace(tmp_mirror, mirror_path)
                            s["last"] = new_last
                            changed = True

            if changed:
                self._save_mirror_state()

            for rel in db._message_dbs():
                mirror_path = os.path.join(
                    CACHE_DIR, "mirror_" + hashlib.md5(rel.encode()).hexdigest()[:10] + ".db"
                )
                if os.path.exists(mirror_path):
                    c = sqlite3.connect(f"file:{mirror_path}?mode=ro", uri=True)
                    c.row_factory = sqlite3.Row
                    conns[rel] = c
            return conns
        except Exception:
            self._close_all(conns)
            raise

    def _warm_nick_cache(self, db) -> None:
        """一次性把联系人/群昵称批量读入内存缓存，避免逐个查询上千次。"""
        for rel, path, _ in db._db_files:
            if Path(path).name != "contact.db":
                continue
            conn = None
            try:
                conn = db._open(rel)
                for row in conn.execute("SELECT username, nick_name, remark FROM contact").fetchall():
                    u = row[0]
                    if u and u not in self.nick_cache:
                        self.nick_cache[u] = row[2] or row[1] or u
            except Exception:
                pass
            finally:
                if conn is not None:
                    conn.close()
            break

    @staticmethod
    def _close_all(conns: dict) -> None:
        for c in conns.values():
            try:
                c.close()
            except Exception:
                pass

    @staticmethod
    def _self_info(db) -> dict:
        """读取本人昵称与微信号；自行管理连接，避免 get_self_info 不关闭句柄。"""
        for rel, path, _ in db._db_files:
            if Path(path).name != "contact.db":
                continue
            conn = db._open(rel)
            try:
                row = conn.execute(
                    "SELECT username, nick_name, remark FROM contact WHERE username=? LIMIT 1",
                    (db.wxid,),
                ).fetchone()
                if row:
                    return {"username": row[0], "nick_name": row[1], "remark": row[2]}
            finally:
                conn.close()
        return {"username": getattr(db, "wxid", ""), "nick_name": "", "remark": ""}

    def _nick_of(self, db, u: str) -> str:
        if not u:
            return ""
        if u in self.nick_cache:
            return self.nick_cache[u]
        try:
            n = db.get_nickname(u) or u
        except Exception:
            n = u
        self.nick_cache[u] = n
        return n

    def _chat_name(self, db, username: str) -> str:
        if not username:
            return ""
        n = self._nick_of(db, username)
        return n or username

    def _resolve_whitelist(self, db, raw_list: list[str]) -> dict[str, str]:
        key = json.dumps(raw_list, ensure_ascii=False)
        cached = self.chat_cache.get(key)
        if cached and time.time() - cached[1] < 60:
            return json.loads(cached[0])
        resolved: dict[str, str] = {}
        for raw in raw_list:
            raw = raw.strip()
            if not raw:
                continue
            try:
                if raw.endswith("@chatroom"):
                    resolved[raw] = self._chat_name(db, raw)
                    continue
                if raw.startswith("wxid_"):
                    resolved[raw] = self._nick_of(db, raw)
                    continue
                gid = db.group_name_to_id(raw)
                if gid:
                    resolved[gid] = raw
                    continue
                hits = db.search_contact(raw)
                if hits:
                    resolved[hits[0]["username"]] = raw
            except Exception:
                continue
        self.chat_cache[key] = (json.dumps(resolved, ensure_ascii=False), time.time())
        return resolved

    def _decode(self, val, mtype, compress=None) -> str:
        from wechatauto.db import WeChatDB
        if isinstance(val, bytes):
            try:
                txt = WeChatDB._friendly_content(val, mtype)
            except Exception:
                txt = None
            if txt and not txt.startswith("["):
                return txt
            if isinstance(compress, bytes) and compress:
                try:
                    t2 = WeChatDB._friendly_content(compress, mtype)
                    if t2:
                        return t2
                except Exception:
                    pass
            return txt or f"[类型 {mtype}]"
        return val or ""

    @staticmethod
    def _sender_index(conn) -> dict:
        try:
            cols = {r[1].lower() for r in conn.execute("PRAGMA table_info(Name2Id)").fetchall()}
            if "user_name" not in cols:
                return {}
            return dict(conn.execute("SELECT rowid, user_name FROM Name2Id"))
        except Exception:
            return {}

    def _row_to_item(self, db, key: str, tname: str, chat_id: str, chat_name: str,
                     item: dict, sidx: dict, self_wxid: str, cfg: dict):
        mtype = item.get("local_type")
        content = self._decode(item.get("message_content"), mtype, item.get("compress_content"))
        if content:
            import re
            content = re.sub(r"^wxid_[a-z0-9_]+:\s*", "", content, flags=re.I)
            if mtype == 3 or content.lstrip().startswith("<") and "<img" in content[:300]:
                content = "[图片]"
            elif "<appmsg" in content[:500] or "<msg>" in content[:50]:
                t = re.search(r"<title>(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?</title>", content)
                title = t.group(1).strip() if t else ""
                if "<type>6</type>" in content[:1500] and title:
                    content = "[文件] " + title
                else:
                    content = "[卡片] " + title if title else "[卡片/引用消息]"
        if not content:
            return None
        sid = item.get("real_sender_id")
        su = sidx.get(sid) if sid is not None else None
        is_self = bool(su and su == self_wxid)
        if is_self and not cfg["include_self"]:
            return None
        ts = int(item.get("create_time") or 0)
        return {
            "msg_key": f"{key}|{item.get('local_id')}|{item.get('sort_seq')}",
            "chat": chat_name or chat_id or f"会话 {tname[4:12]}",
            "chat_id": chat_id or tname,
            "is_group": 1 if str(chat_id).endswith("@chatroom") else 0,
            "sender": "我" if is_self else (self._nick_of(db, su) if su else "未知"),
            "sender_id": su or "",
            "is_self": 1 if is_self else 0,
            "type": mtype,
            "content": content,
            "sort_seq": item.get("sort_seq") or 0,
            "timestamp": ts,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "",
            "ingested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _table_names(self, conn) -> list[str]:
        return [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
        ).fetchall()]

    def _rebase_watermarks(self, conns: dict) -> None:
        for rel, c in conns.items():
            for tname in self._table_names(c):
                try:
                    self.wm[f"{rel}|{tname}"] = c.execute(
                        f"SELECT MAX(sort_seq) FROM {tname}").fetchone()[0] or 0
                except Exception:
                    continue

    # ---------------- 对外真实操作 ----------------
    def connect_now(self, enable_listen: bool = True) -> dict:
        """用户点击「连接本地微信」时调用：当场真实连接、读账号、读会话、数消息表。"""
        with self.io_lock:
            try:
                if not is_wechat_running():
                    raise RuntimeError("未检测到正在运行的电脑微信（Weixin.exe），请先打开电脑微信并登录后再点击连接。")
                db = self._new_db()   # 真实实例化（提取/加载密钥）
                info = self._self_info(db)
                sessions = db.get_sessions(limit=3000)

                conns: dict = {}
                table_count = 0
                try:
                    conns = self._sync_mirrors(db)
                    for c in conns.values():
                        table_count += len(self._table_names(c))
                    # 水位为空时对齐到当前最新，避免首次启动灌入全部历史
                    if not self.wm:
                        self._rebase_watermarks(conns)
                        self._save_wm()
                finally:
                    self._close_all(conns)

                self.db = db
                self.sessions_cache = (0.0, [])
                self.table_map_ts = 0.0
                now_str = time.strftime("%Y-%m-%d %H:%M:%S")
                with self.lock:
                    self.state.update({
                        "wechat_connected": True,
                        "account": info.get("nick_name") or info.get("username") or "本地微信",
                        "account_id": info.get("username") or "",
                        "session_count": len(sessions),
                        "table_count": table_count,
                        "connected_at": now_str,
                        "last_error": "",
                    })
                if enable_listen and not get_config()["running"]:
                    update_config({"running": True})
                self.wake.set()
                return {
                    "ok": True,
                    "account": self.state["account"],
                    "account_id": self.state["account_id"],
                    "session_count": len(sessions),
                    "table_count": table_count,
                    "connected_at": now_str,
                    "running": get_config()["running"],
                }
            except Exception as e:  # noqa: BLE001
                # 不销毁旧的可用 db 对象，避免一次临时失败让后续会话列表/拉取失效
                msg = friendly_error(e)
                with self.lock:
                    self.state["wechat_connected"] = False
                    self.state["last_error"] = msg
                return {"ok": False, "error": msg}

    def poll_once(self) -> int:
        """执行一轮真实扫描（每次重新打开快照并在结束时关闭）。返回新入库条数。"""
        with self.io_lock:
            if not is_wechat_running():
                with self.lock:
                    self.state["wechat_connected"] = False
                    self.state["last_error"] = "未检测到电脑微信运行，请先打开并登录微信，软件会自动恢复同步。"
                return 0
            cfg = get_config()
            if self.db is None:
                self.db = self._new_db()
                info = self._self_info(self.db)
                with self.lock:
                    self.state.update({
                        "wechat_connected": True,
                        "account": info.get("nick_name") or info.get("username") or "本地微信",
                        "account_id": info.get("username") or "",
                        "connected_at": self.state["connected_at"] or time.strftime("%Y-%m-%d %H:%M:%S"),
                    })

            db = self.db
            conns: dict = {}
            try:
                conns = self._sync_mirrors(db)

                tcount = sum(len(self._table_names(c)) for c in conns.values())
                scount = self.state.get("session_count") or len(db.get_sessions(limit=3000))
                with self.lock:
                    self.state["session_count"] = scount
                    self.state["table_count"] = tcount
                    if not self.state.get("connected_at"):
                        self.state["connected_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

                if not self.wm:
                    self._rebase_watermarks(conns)
                    self._save_wm()

                whitelist = self._resolve_whitelist(db, cfg["whitelist"]) if cfg["scope"] == "whitelist" else {}
                want_tables = {table_of(u): (u, name) for u, name in whitelist.items()}
                if cfg["scope"] == "all" and time.time() - self.table_map_ts > 60:
                    self.table_map = {}
                    for s in db.get_sessions(limit=3000):
                        u = s.get("username", "")
                        if u:
                            self.table_map[table_of(u)] = u
                    self.table_map_ts = time.time()
                self_wxid = getattr(db, "wxid", "") or ""

                # 1) 扫所有表水位
                changed = []
                for rel, c in conns.items():
                    for tname in self._table_names(c):
                        try:
                            cur = c.execute(f"SELECT MAX(sort_seq) FROM {tname}").fetchone()[0] or 0
                        except Exception:
                            continue
                        key = f"{rel}|{tname}"
                        since = self.wm.get(key)
                        if since is None:
                            self.wm[key] = cur
                        elif cur > since:
                            changed.append((rel, tname, key, since, cur))

                # 2) 读取前进的水位表
                batch = []
                dirty_wm = False
                for rel, tname, key, since, cur in changed:
                    if cfg["scope"] == "whitelist" and tname not in want_tables:
                        self.wm[key] = cur
                        dirty_wm = True
                        continue
                    c = conns[rel]
                    try:
                        cols = {r[1] for r in c.execute(f"PRAGMA table_info({tname})").fetchall()}
                        sel = [x for x in WANTED_COLS if x in cols]
                        if "sort_seq" not in sel:
                            self.wm[key] = cur
                            dirty_wm = True
                            continue
                        rows = c.execute(
                            f"SELECT {', '.join(sel)} FROM {tname} WHERE sort_seq > ? ORDER BY sort_seq ASC LIMIT 2000",
                            (since,),
                        ).fetchall()
                        sidx = self._sender_index(c)
                    except Exception:
                        continue

                    if cfg["scope"] == "whitelist":
                        chat_id, chat_name = want_tables[tname]
                    else:
                        chat_id = self.table_map.get(tname, "")
                        chat_name = self._chat_name(db, chat_id) if chat_id else ""
                    for r in rows:
                        it = self._row_to_item(db, key, tname, chat_id, chat_name,
                                               dict(zip(sel, r)), sidx, self_wxid, cfg)
                        if it:
                            batch.append(it)
                    self.wm[key] = cur
                    dirty_wm = True

                saved = insert_messages(batch) if batch else []
                for msg in saved:
                    msg.pop("sort_seq", None)
                    broadcast(msg)
                if dirty_wm or batch:
                    self._save_wm()

                with self.lock:
                    self.state["wechat_connected"] = True
                    self.state["last_error"] = ""
                    self.state["rounds"] += 1
                    self.state["last_poll"] = time.strftime("%H:%M:%S")
                return len(saved)
            except Exception as e:  # noqa: BLE001
                with self.lock:
                    self.state["wechat_connected"] = False
                    self.state["last_error"] = friendly_error(e)
                self.db = None
                raise
            finally:
                self._close_all(conns)

    def fetch_recent(self, limit: int = 20) -> dict:
        """立即从本地微信真实读取最近 N 条消息并入库推送（供用户当场验证连接）。"""
        limit = _safe_int(limit, 20, 1, 100)
        if not is_wechat_running():
            return {"ok": False, "error": "未检测到电脑微信运行，请先打开电脑微信并登录。"}
        with self.io_lock:
            if self.db is None or not self.state.get("wechat_connected"):
                r = self.connect_now(enable_listen=False)
                if not r["ok"]:
                    return r
            db = self.db
            cfg = get_config()
            self_wxid = getattr(db, "wxid", "") or ""

            conns: dict = {}
            try:
                conns = self._sync_mirrors(db)
                # 表名 -> (rel, conn)
                table_loc = {}
                for rel, c in conns.items():
                    for t in self._table_names(c):
                        table_loc[t] = (rel, c, f"{rel}|{t}")

                # 决定从哪些会话取
                if cfg["scope"] == "whitelist" and cfg["whitelist"]:
                    resolved = self._resolve_whitelist(db, cfg["whitelist"])
                    candidates = [(u, name) for u, name in resolved.items()]
                else:
                    candidates = []
                    for s in db.get_sessions(limit=60):
                        u = s.get("username", "")
                        if u:
                            candidates.append((u, self._chat_name(db, u)))
                        if len(candidates) >= 30:
                            break

                found = []
                max_wm: dict[str, int] = {}
                for chat_id, chat_name in candidates:
                    tname = table_of(chat_id)
                    if tname not in table_loc:
                        continue
                    rel, c, key = table_loc[tname]
                    try:
                        cols = {r[1] for r in c.execute(f"PRAGMA table_info({tname})").fetchall()}
                        sel = [x for x in WANTED_COLS if x in cols]
                        if "sort_seq" not in sel:
                            continue
                        cur_max = c.execute(f"SELECT MAX(sort_seq) FROM {tname}").fetchone()[0] or 0
                        max_wm[key] = max(max_wm.get(key, 0), cur_max)
                        rows = c.execute(
                            f"SELECT {', '.join(sel)} FROM {tname} ORDER BY sort_seq DESC LIMIT ?",
                            (limit,),
                        ).fetchall()
                        sidx = self._sender_index(c)
                        for r in rows:
                            it = self._row_to_item(db, key, tname, chat_id, chat_name,
                                                   dict(zip(sel, r)), sidx, self_wxid, cfg)
                            if it:
                                found.append(it)
                    except Exception:
                        continue

                # 推进已读取会话的水位，防止下一轮重复抓取
                for k, v in max_wm.items():
                    self.wm[k] = max(self.wm.get(k, 0), v)
                if max_wm:
                    self._save_wm()

                # 按时间倒序取最新 limit 条，再按正序排列方便阅读
                found.sort(key=lambda x: (x.get("timestamp") or 0, x.get("sort_seq") or 0), reverse=True)
                chosen = list(reversed(found[:limit]))
                saved = insert_messages(chosen)
                for msg in saved:
                    m2 = dict(msg)
                    m2.pop("sort_seq", None)
                    broadcast(m2)

                # 统一返回带数据库 id 的完整消息记录（与 /api/messages、SSE 字段一致）
                out_rows = []
                keys = [m["msg_key"] for m in chosen]
                with _db_lock, _db_conn() as sc:
                    for i in range(0, len(keys), 200):
                        chunk = keys[i:i + 200]
                        ph = ",".join("?" * len(chunk))
                        for r in sc.execute(f"SELECT * FROM messages WHERE msg_key IN ({ph})", chunk).fetchall():
                            out_rows.append(dict(r))
                id_order = {m["msg_key"]: idx for idx, m in enumerate(chosen)}
                out_rows.sort(key=lambda r: id_order.get(r["msg_key"], 99999))

                return {
                    "ok": True,
                    "scanned_chats": len(candidates),
                    "found": len(out_rows),
                    "new_saved": len(saved),
                    "messages": out_rows,
                    "account": self.state.get("account"),
                }
            except Exception as e:  # noqa: BLE001
                # 不销毁旧的可用 db 对象，避免一次临时失败让后续会话列表/拉取失效
                msg = friendly_error(e)
                with self.lock:
                    self.state["wechat_connected"] = False
                    self.state["last_error"] = msg
                return {"ok": False, "error": msg}
            finally:
                self._close_all(conns)

    def pull_chat_history(self, chat_query: str, limit: int = 50) -> dict:
        """按需从本地微信拉取指定联系人/群聊的最近 N 条历史消息（含双方发言，无视白名单范围）。"""
        chat_query = (chat_query or "").strip()
        if not chat_query:
            return {"ok": False, "error": "请提供联系人昵称、备注或群聊名称。"}
        limit = _safe_int(limit, 50, 1, 200)
        if not is_wechat_running():
            return {"ok": False, "error": "未检测到电脑微信运行，请先打开电脑微信并登录。"}
        with self.io_lock:
            if self.db is None or not self.state.get("wechat_connected"):
                r = self.connect_now(enable_listen=False)
                if not r["ok"]:
                    return r
            db = self.db
            cfg = dict(get_config(), include_self=True)  # 明确拉历史时保留双方对话上下文
            self_wxid = getattr(db, "wxid", "") or ""
            conns: dict = {}
            try:
                conns = self._sync_mirrors(db)
                table_loc = {}
                for rel, c in conns.items():
                    for t in self._table_names(c):
                        table_loc[t] = (rel, c)

                # 汇总候选会话：原始会话列表 + 联系人/群名搜索解析
                pool: dict[str, str] = {}
                for s in db.get_sessions(limit=3000):
                    u = s.get("username", "")
                    if u and not u.startswith("gh_"):
                        pool[u] = self._chat_name(db, u) or u
                try:
                    for u, label in self._resolve_whitelist(db, [chat_query]).items():
                        pool[u] = label or pool.get(u) or u
                except Exception:
                    pass

                q_low = chat_query.lower()
                exact_u = [(u, n) for u, n in pool.items() if u.lower() == q_low]
                exact_n = [(u, n) for u, n in pool.items() if n and n.lower() == q_low]
                partial = [(u, n) for u, n in pool.items()
                           if (n and q_low in n.lower()) and (u, n) not in exact_u and (u, n) not in exact_n]
                targets = (exact_u + exact_n + partial)[:5]
                if not targets:
                    return {"ok": False, "error": (
                        f"未找到名称与「{chat_query}」匹配的联系人和群聊。"
                        "请确认名字是否正确（可先通过会话列表确认群名/备注），或确认对方近期有过会话。"
                    )}

                found: list[dict] = []
                matched_info = []
                for chat_id, chat_name in targets:
                    tname = table_of(chat_id)
                    if tname not in table_loc:
                        continue
                    rel, c = table_loc[tname]
                    try:
                        cols = {r[1] for r in c.execute(f"PRAGMA table_info({tname})").fetchall()}
                        sel = [x for x in WANTED_COLS if x in cols]
                        if "sort_seq" not in sel:
                            continue
                        rows = c.execute(
                            f"SELECT {', '.join(sel)} FROM {tname} ORDER BY sort_seq DESC LIMIT ?",
                            (limit,),
                        ).fetchall()
                        sidx = self._sender_index(c)
                        before_n = len(found)
                        for r in rows:
                            it = self._row_to_item(db, f"{rel}|{tname}", tname, chat_id, chat_name,
                                                   dict(zip(sel, r)), sidx, self_wxid, cfg)
                            if it:
                                found.append(it)
                        if len(found) > before_n:
                            matched_info.append({"chat_id": chat_id, "chat": chat_name, "is_group": chat_id.endswith("@chatroom")})
                    except Exception:
                        continue

                if not found:
                    return {"ok": False, "error": (
                        f"找到匹配会话（{', '.join(n for _, n in targets[:3])}），但本地消息表中未读到可解析的文字记录。"
                        "如果对方只发过图片/文件或记录尚未同步到电脑端，可能暂时为空。"
                    )}

                # 去重 + 按时间正序排列，取最新 limit 条
                uniq = {m["msg_key"]: m for m in found}
                chosen_all = sorted(uniq.values(), key=lambda x: (x.get("timestamp") or 0, x.get("sort_seq") or 0))
                chosen = chosen_all[-limit:]
                saved = insert_messages(chosen)
                for msg in saved:
                    m2 = dict(msg)
                    m2.pop("sort_seq", None)
                    broadcast(m2)

                keys = [m["msg_key"] for m in chosen]
                out_rows = []
                with _db_lock, _db_conn() as sc:
                    for i in range(0, len(keys), 200):
                        chunk = keys[i:i + 200]
                        ph = ",".join("?" * len(chunk))
                        for r in sc.execute(f"SELECT * FROM messages WHERE msg_key IN ({ph})", chunk).fetchall():
                            out_rows.append(dict(r))
                order_map = {m["msg_key"]: idx for idx, m in enumerate(chosen)}
                out_rows.sort(key=lambda r: order_map.get(r["msg_key"], 99999))

                return {
                    "ok": True,
                    "query": chat_query,
                    "matched_chats": matched_info,
                    "count": len(out_rows),
                    "new_saved": len(saved),
                    "messages": out_rows,
                }
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": friendly_error(e)}
            finally:
                self._close_all(conns)

    def list_sessions(self, refresh: bool = False) -> list:
        with self.io_lock:
            now = time.time()
            if not refresh and now - self.sessions_cache[0] < 30 and self.sessions_cache[1]:
                return self.sessions_cache[1]
            if self.db is None:
                if not is_wechat_running():
                    return self.sessions_cache[1]
                try:
                    self.db = self._new_db()
                except Exception:
                    return self.sessions_cache[1]
            try:
                out = []
                for s in self.db.get_sessions(limit=3000):
                    u = s.get("username", "")
                    if not u:
                        continue
                    out.append({
                        "username": u,
                        "name": self._chat_name(self.db, u) or u,
                        "is_group": u.endswith("@chatroom"),
                    })
                self.sessions_cache = (now, out)
                return out
            except Exception:
                return self.sessions_cache[1]

    def run(self) -> None:
        """后台主循环：持续轮询，任何异常都不能让线程退出。"""
        while True:
            try:
                cfg = get_config()
                if not cfg["running"]:
                    self.wake.wait(0.5)
                    self.wake.clear()
                    continue
                t0 = time.time()
                try:
                    self.poll_once()
                except Exception:
                    pass
                interval = max(0.2, float(cfg.get("interval", 3.0)) - (time.time() - t0))
                self.wake.wait(interval)
                self.wake.clear()
            except Exception:
                self.wake.wait(2.0)


engine = ListenerEngine()


# ------------------------------------------------------------------
# Flask HTTP 接口（全部开放 CORS，供任意网页/AI 跨域调用）
# ------------------------------------------------------------------
app = Flask(__name__, static_folder=None)
CORS(app, origins="*")


@app.route("/")
def index():
    resp = send_from_directory(RES_DIR, "index.html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/status")
def api_status():
    return jsonify(engine.status())


@app.route("/api/connect", methods=["POST"])
def api_connect():
    body = request.get_json(silent=True) or {}
    res = engine.connect_now(enable_listen=body.get("enable_listen", True))
    return jsonify(res), (200 if res.get("ok") else 200)


@app.route("/api/fetch_recent", methods=["POST"])
def api_fetch_recent():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    limit = _safe_int(body.get("limit", 20), 20, 1, 100)
    res = engine.fetch_recent(limit=limit)
    return jsonify(res)


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "GET":
        return jsonify({"ok": True, "config": get_config()})
    body = request.get_json(silent=True) or {}
    cfg = update_config(body)
    engine.wake.set()
    return jsonify({"ok": True, "config": cfg})


@app.route("/api/pull_history", methods=["POST"])
def api_pull_history():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    chat = str(body.get("chat") or "").strip()[:100]
    limit = _safe_int(body.get("limit", 50), 50, 1, 200)
    res = engine.pull_chat_history(chat_query=chat, limit=limit)
    return jsonify(res)


@app.route("/api/messages")
def api_messages():
    since_id = _safe_int(request.args.get("since_id"), 0, 0, 2**62)
    limit = _safe_int(request.args.get("limit"), 100, 1, 2000)
    chat = request.args.get("chat", "")
    q = request.args.get("q", "")
    since_ts = _safe_int(request.args.get("since_ts"), 0, 0, 2**62)
    order = request.args.get("order", "asc")
    rows = query_messages(since_id=since_id, limit=limit, chat=chat, q=q, since_ts=since_ts, order=order)
    return jsonify({"ok": True, "count": len(rows), "messages": rows})


@app.route("/api/stream")
def api_stream():
    q: queue.Queue = queue.Queue(maxsize=2000)
    with _sub_lock:
        _subscribers.append(q)

    def gen():
        try:
            yield f"event: ready\ndata: {json.dumps({'ok': True}, ensure_ascii=False)}\n\n"
            while True:
                try:
                    msg = q.get(timeout=15)
                    yield f"event: message\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    yield ": ping\n\n"
        finally:
            with _sub_lock:
                if q in _subscribers:
                    _subscribers.remove(q)

    return Response(gen(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive",
    })


@app.route("/api/sessions")
def api_sessions():
    refresh = request.args.get("refresh", "0") == "1"
    sessions = engine.list_sessions(refresh=refresh)
    return jsonify({"ok": True, "count": len(sessions), "sessions": sessions})


@app.route("/api/clear", methods=["POST"])
def api_clear():
    with _db_lock, _db_conn() as c:
        c.execute("DELETE FROM messages")
        c.execute("DELETE FROM sqlite_sequence WHERE name='messages'")
    return jsonify({"ok": True})


@app.route("/api/webhook/test", methods=["POST"])
def api_webhook_test():
    body = request.get_json(silent=True) or {}
    urls = body.get("urls") or get_config().get("webhook_urls") or []
    sample = {
        "id": 0, "msg_key": "test", "chat": "接口测试会话", "chat_id": "test",
        "is_group": 0, "sender": "测试发送人", "sender_id": "test", "is_self": 0,
        "type": 1, "content": "这是一条 Webhook 连通性测试消息",
        "timestamp": int(time.time()),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ingested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    results = []
    for u in urls:
        try:
            code = _post_json(u, {"event": "test", "data": sample}, timeout=6.0)
            results.append({"url": u, "ok": True, "status": code})
        except Exception as e:  # noqa: BLE001
            results.append({"url": u, "ok": False, "error": str(e)})
    return jsonify({"ok": True, "results": results})


def _open_edge_app(url: str) -> None:
    """兜底方案：若原生桌面组件不可用，用 Edge/Chrome 应用模式打开窄窗口。"""
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for exe in candidates:
        if Path(exe).exists():
            subprocess.Popen([exe, f"--app={url}", "--window-size=445,838"])
            return
    webbrowser.open(url)


def _server_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1.5) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _acquire_single_instance(port: int) -> bool:
    """Windows 命名互斥体：防止重复双击弹出多个窗口、多个后端互相抢数据库。"""
    if os.name != "nt":
        return True
    import ctypes
    ctypes.windll.kernel32.CreateMutexW(None, False, f"Local\\WeChatLive_Instance_{port}")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def _focus_existing_window() -> None:
    """把已打开的 WeChat Live 桌面窗口提到最前。"""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, lparam):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if buf.value.startswith("WeChat Live"):
                    found.append(hwnd)
        return True

    user32.EnumWindows(_cb, 0)
    if found:
        user32.ShowWindow(found[0], 9)  # SW_RESTORE
        user32.SetForegroundWindow(found[0])


def _find_app_hwnd():
    """找到标题以 WeChat Live 开头的桌面小窗口句柄（不依赖浏览器固定标题）。"""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def _cb(h, lparam):
        if user32.IsWindowVisible(h):
            n = user32.GetWindowTextLengthW(h)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(h, buf, n + 1)
                if buf.value.startswith("WeChat Live"):
                    found.append(h)
        return True

    user32.EnumWindows(_cb, 0)
    return found[0] if found else None


def _set_hwnd_icon(hwnd) -> None:
    """给窗口设置专属图标（标题栏与任务栏）。"""
    ico = RES_DIR / "icon.ico"
    if os.name != "nt" or not ico.exists() or not hwnd:
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        hicon = user32.LoadImageW(None, str(ico), 1, 0, 0, 0x0010)  # IMAGE_ICON + LR_LOADFROMFILE
        if hicon:
            user32.SendMessageW(hwnd, 0x0080, 1, hicon)  # WM_SETICON ICON_BIG
            user32.SendMessageW(hwnd, 0x0080, 0, hicon)  # WM_SETICON ICON_SMALL
    except Exception:  # noqa: BLE001
        pass


def _find_edge_exe():
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for p in candidates:
        if Path(p).exists():
            return p
    return None


def run_desktop_window(url: str, host: str, port: int, already_running: bool, use_browser: bool = False) -> None:
    """以独立应用窗口模式运行（无地址栏/标签栏/菜单栏、专属图标、固定尺寸、单实例、关窗自动退出）。

    直接使用 Windows 自带的 Edge/Chrome --app 内核窗口，不依赖额外嵌入式运行时（WebView2/Qt），
    兼容被安全软件限制第三方子进程的系统环境，且打包成 exe 体积小巧。
    """
    from werkzeug.serving import make_server

    srv = None
    if not already_running:
        srv = make_server(host, port, app, threaded=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    if use_browser:
        webbrowser.open(url)
        if srv is not None:
            try:
                while True:
                    time.sleep(3600)
            except KeyboardInterrupt:
                srv.shutdown()
        return

    exe = _find_edge_exe()
    if not exe:
        _open_edge_app(url)
        if srv is not None:
            try:
                while True:
                    time.sleep(3600)
            except KeyboardInterrupt:
                srv.shutdown()
        return

    profile_dir = DATA_DIR / "app_profile"  # 独立配置目录：不占用日常浏览器、任务栏独立分组
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-extensions",
        "--window-size=445,838",
        "--window-position=80,60",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # 等待窗口出现后设置专属图标
    hwnd = None
    for _ in range(60):
        hwnd = _find_app_hwnd()
        if hwnd:
            break
        time.sleep(0.5)
    if hwnd:
        for _ in range(3):
            _set_hwnd_icon(hwnd)
            time.sleep(0.8)

    # 监视窗口生命周期：用户点右上角 X 关闭窗口后，自动结束后端，不留后台残留进程
    try:
        while True:
            time.sleep(1.0)
            alive_hwnd = _find_app_hwnd()
            if not alive_hwnd:
                time.sleep(1.5)
                if not _find_app_hwnd():
                    break
    finally:
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:  # noqa: BLE001
                pass
        os._exit(0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="WeChat Live · 本地微信实时消息桥")
    parser.add_argument("--host", default="127.0.0.1", help="服务绑定地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765, help="端口号，默认 8765")
    parser.add_argument("--no-window", action="store_true", help="不自动打开窗口，仅后台运行服务")
    parser.add_argument("--browser", action="store_true", help="用普通浏览器标签页打开控制台，而不是独立小窗口")
    args = parser.parse_args()

    is_local = args.host in ("127.0.0.1", "localhost")

    if is_local and not _acquire_single_instance(args.port):
        # 已有实例在运行：聚焦已有窗口即可，不再起第二个后端/窗口
        if not args.no_window:
            _focus_existing_window()
        sys.exit(0)

    already_running = False
    if is_local and _server_alive(args.port):
        already_running = True

    if not already_running:
        init_db()
        threading.Thread(target=engine.run, daemon=True).start()

    url = f"http://127.0.0.1:{args.port}" if is_local else f"http://{args.host}:{args.port}"
    print("=" * 46)
    print(" WeChat Live 已启动")
    print(f" 地址：{url}")
    print(" 接口：/api/connect  /api/messages  /api/stream")
    print("=" * 46, flush=True)

    if args.no_window or not is_local:
        app.run(host=args.host, port=args.port, threaded=True, debug=False)
    else:
        run_desktop_window(url, args.host, args.port, already_running, use_browser=args.browser)
