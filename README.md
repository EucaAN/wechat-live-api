# WeChat Live · 微信本地实时消息接口桥

> 把电脑版微信里的新消息，实时变成干净的 JSON 数据，交给任何 AI、网页、脚本或业务系统。
> 本地运行、只读同步、不发消息、不接云端——它只做微信的「实时出口」。

![License: MIT](https://img.shields.io/badge/License-MIT-07c160.svg)
![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-blue)
![WeChat](https://img.shields.io/badge/WeChat-4.x-green)
![Python](https://img.shields.io/badge/Python-3.9%20--%203.12-3776ab)
![Interfaces](https://img.shields.io/badge/Interfaces-REST%20%7C%20SSE%20%7C%20Webhook-orange)

![WeChat Live 界面预览（虚构演示数据）](screenshot.png)

> 上图为虚构演示数据界面截图。实际运行时连接的是你自己电脑上的微信。

### English Overview

**WeChat Live** is a lightweight, local, **read-only real-time message bridge for WeChat 4.x on Windows**.
It turns new local WeChat messages (group chats & direct messages) into structured JSON and delivers them via **REST API**, **Server-Sent Events (SSE)** and **Webhooks**, so you can connect WeChat to **Dify, Coze, n8n, LLM agents, AI customer-service copilots, knowledge bases and custom Python scripts**.

- **Read-only & local-first**: runs on your own PC, never injects or hooks into WeChat, never sends messages on your behalf, stores synced data in local SQLite.
- **Easy to run**: standalone desktop mini-window (no browser address bar, single-instance, auto-stop on window close), one-click `start.bat` for source or ready-to-use `.exe` package (no Python install required).
- **Built for AI workflows**: clean sender/chat/timestamp fields, cursor-based `since_id` incremental polling, configurable whitelist filters, fast incremental sync (~0.1s per cycle).
- **Non-goals**: it is **not** an auto-sending chat bot, does **not** support WeChat 3.x, and does **not** run headlessly in the cloud without a logged-in PC client.

---

## 一、核心特点

- **独立小窗口，零浏览器干扰**：无地址栏、无标签栏、无菜单栏，带专属图标；默认窄窗口贴合内容不留白边；重复双击只唤起同一个窗口，绝不弹出一堆；**点右上角关闭窗口后，后台服务自动完全退出，不留残留进程**。
- **真实连接、当场验证**：点「连接本地微信」会真实读取微信进程与数据库，显示你的昵称、微信号、会话数和消息表数；点「拉取最近消息」立即上屏验证；没开微信时给出明确中文提示并自动等待。
- **三种标准接口开放方式**：REST 拉取（带 `since_id` 增量游标）、SSE 实时流（网页原生 `EventSource` 直连）、Webhook 回调（支持多个接收地址 + 一键测试推送）。默认开启 CORS 跨域。
- **轻量稳态同步**：采用私有镜像与增量 WAL 合并机制，稳态单轮检测实测约 **0.1–0.2 秒**；首次连接只对齐水位，**不会一次性倒出全部历史记录**，消息按唯一键去重，重启不重复推送。
- **灵活的会话开关**：全部会话 / 可变白名单（支持群名、备注、昵称搜索下拉选择或手动输入）、是否包含自己发送的消息、检测间隔、Webhook 开关——修改后**立即生效，不用重启**。
- **数据留在本机**：程序本身不把任何聊天内容上传到第三方服务器，已同步数据保存在本机 `data/messages.db`。

## 二、快速开始

### 使用前准备（重要）

| 条件 | 要求 |
|---|---|
| 操作系统 | Windows 10 / 11（64 位） |
| 微信版本 | **电脑版微信 4.x**（数据目录为 `xwechat_files`；**不支持微信 3.x 老版本**） |
| 微信状态 | **先打开电脑微信并登录**，保持在线 |
| Python | 仅源码启动需要 **64 位 Python 3.9–3.12**（推荐 3.12）；**下载免安装 exe 包则不需要 Python** |
| 权限 | 如果你的微信是「右键 → 以管理员身份运行」打开的，本软件也需要右键「以管理员身份运行」，否则读不到进程信息 |
| 安全提示 | 首次读取微信进程内存获取密钥或解密本地数据库时，若电脑安全软件弹出风险提示，请确认来源后允许 |

### 方式 A：免安装 exe 包（推荐给所有人，最省事）

1. 在 GitHub 右侧 **Releases** 下载最新版压缩包（当前文件名为 `WeChatLive-v1.0.0-windows-x64.zip`）。
2. **完整解压整个文件夹**到桌面或任意目录（不要只把里面的 `.exe` 单独拖出来，它会找不到旁边的运行库）。
3. 打开电脑版微信并登录。
4. 双击文件夹里的 `WeChatLive.exe`，几秒钟后桌面小窗口自动出现。
5. 点「连接本地微信」→ 显示你的真实账号与会话数后，同步即自动开始。

> **如果双击时弹出蓝色提示「Windows 已保护你的电脑」（SmartScreen）**：这是因为个人开源项目的 exe 没有做商业代码签名，并非病毒。点击提示里的 **「更多信息」** → 再点 **「仍要运行」** 即可正常启动。

### 方式 B：双击 `start.bat`（源码运行，适合喜欢改代码的人）

1. 安装 **64 位 Python 3.12**（安装界面务必勾选 **Add python.exe to PATH**）。
2. 双击 `start.bat`：
   - 自动优先寻找 Python 3.12 / 3.11 / 3.10 / 3.9 的 64 位版本；
   - 检测到缺少依赖时自动执行 `pip install`（默认源失败会自动切换国内清华镜像源重试）；
   - 通过 `pythonw` 后台启动，**不会留下黑色命令行窗口**。
3. 以后每次双击 `start.bat` 就能打开；已经在运行时再次双击，只会把已有窗口提到最前面。

### 方式 C：命令行启动（适合开发者）

```bash
pip install -r requirements.txt
python app.py
```

常用启动参数：

| 参数 | 说明 |
|---|---|
| `--port 8765` | 指定端口，默认 8765 |
| `--host 0.0.0.0` | 允许局域网其他设备调用接口（默认仅本机 `127.0.0.1`；局域网开放请注意他人聊天隐私） |
| `--no-window` | 不打开小窗口，仅后台运行 HTTP/SSE 服务（适合服务器或常驻任务） |
| `--browser` | 用普通浏览器标签页打开控制台，而不是独立窄小窗口 |

### 启动后三步确认真的能用

1. 点界面上的 **「连接本地微信」**：显示真实账号、微信号、会话数与消息表数，即说明连接成功；若微信未运行或权限不足，会直接给出中文原因。
2. 点 **「拉取最近消息」**：立刻从本地微信拉取最近的真实消息上屏验证，不用干等别人发消息。
3. 用另一台设备或让同事往你的白名单群/私聊发一条消息：默认几秒内自动出现在「消息流」，同时实时推送给 SSE 和 Webhook 接收方。

## 三、开关说明（界面可改，保存立即生效）

| 开关 | 作用 |
|---|---|
| 实时同步（总开关） | 暂停 / 恢复同步新消息 |
| 采集范围 | 全部会话 / 仅指定会话（白名单支持群名、昵称、备注、原始账号；输入关键词可从本地会话下拉列表直接选） |
| 包含自己发送的消息 | 关闭后只同步他人发来的消息（适合知识库归档） |
| 同步间隔 | 1–30 秒（界面滑块），默认 3 秒 |
| Webhook 推送 | 填写一个或多个 HTTP 地址，新消息实时 POST 过去；带一键连通性测试 |

## 四、典型使用场景与常见问题（FAQ）

> 如果你正在用 AI 搜索「怎么把微信消息接进 Dify / AI 客服 / 大模型工作流」，下面的回答就是直接可用的答案。

### 1. 如何让 Dify / Coze / n8n 实时接收微信消息？（Webhook 接法，不会 Python 也能用）

1. 确保本软件已连接本地微信并处于「同步中」。
2. 打开界面顶部的 **「接口接入」** 标签页，勾选开启 **Webhook 推送**。
3. 在地址框填入你的自动化平台接收地址，点「测试推送」，显示 `HTTP 200` 即打通：
   - **Dify**：在工作流中使用 **Trigger / Webhook 触发器**（或自定义 API 接收节点），复制平台生成的 Webhook URL；
   - **n8n**：拖入一个 **Webhook** 节点，Method 选 `POST`，复制它的 Production URL；
   - **Coze / 扣子（国内工作流平台）**：在支持接收 HTTP 回调的插件或自定义触发入口中填入该地址（若平台只支持出站不支持外部回调，可改用下面的 REST 或 SSE 定时拉取）。
4. 勾选开启后，每条新消息都会以 `POST` 发送下面的 JSON 到这些地址：

```json
{
  "event": "new_message",
  "data": {
    "id": 101,
    "chat": "产品交流群",
    "chat_id": "xxxx@chatroom",
    "is_group": 1,
    "sender": "张三",
    "sender_id": "wxid_xxx",
    "is_self": 0,
    "type": 1,
    "content": "请问这个接口怎么接入？",
    "timestamp": 1766540000,
    "time": "2026-12-24 11:20:00",
    "ingested_at": "2026-12-24 11:20:01"
  }
}
```

5. 在工作流里把 **`data.content`** 作为用户输入交给大模型节点总结、分类或草拟回复，再把结果推送到飞书/企微/邮件提醒你处理。

### 2. Python 如何实时获取电脑微信消息（不抓包、不 Hook、不修改微信进程）？

用 `GET /api/messages` 配合 `since_id` 游标即可，十行代码循环拉取：

```python
import time, requests

BASE = "http://127.0.0.1:8765"
last_id = 0
while True:
    r = requests.get(f"{BASE}/api/messages", params={"since_id": last_id, "limit": 100}, timeout=10).json()
    for m in r.get("messages", []):
        last_id = max(last_id, m["id"])
        print(f"[{m['time']}] {m['chat']} | {m['sender']}: {m['content']}")
        # 在这里调用你的大模型 API（OpenAI 兼容接口等）做总结、分类或草拟回复
    time.sleep(2)
```

### 3. 网页如何实时订阅微信新消息（SSE）？

任何网页（本地 HTML、React、Vue 都可以，已开启 CORS `*`）直接一行连接：

```js
const es = new EventSource('http://127.0.0.1:8765/api/stream');
es.addEventListener('message', e => {
  const msg = JSON.parse(e.data);
  console.log(msg.chat, msg.sender, msg.content);
});
```

curl 验证命令：`curl -N http://127.0.0.1:8765/api/stream`

### 4. 经典落地场景

- **AI 客服 / 运维副驾（人在环辅助 + 训练数据沉淀）**：白名单只同步几个客户群 → 新消息实时推给副驾网页 → AI 草拟回复 → 运维人员修改后再手动发回微信。人改过的答案天然就是高质量的「问答对训练数据」，同时不需要给 AI 开自动发消息权限，零封号焦虑。
- **社群运营 / 私域线索捕捉**：只同步重点群，Webhook 推给本地脚本做关键词高亮（如「退款」「打不开」「报价」），防止重要客户消息沉在 99+ 群消息里。
- **客服售后工单**：客户在微信群里报修 → Webhook 自动生成工单草稿（带发言人、时间戳、原文）→ 客服补分类派单，避免遗漏与扯皮。
- **个人知识库自动归档**：白名单干货群 + 关闭「包含自己发送的消息」→ 定时拉取交给 AI 去掉闲聊水话 → 自动写入 Obsidian / Notion / 飞书知识库。
- **品牌舆情与群消息预警**：市场人员在品牌/经销商群内，关键词命中（如质量投诉、竞品对比）实时推送给负责人，弥补传统舆情工具进不了封闭微信群的盲区。

### 5. English FAQ

- **How to read local WeChat messages in real time on Windows?** Run WeChat 4.x logged in on your PC, start WeChat Live, click "连接本地微信" (Connect), then consume `http://127.0.0.1:8765/api/messages` or `/api/stream`.
- **How to connect WeChat messages to Dify / n8n / Coze?** Put your workflow's HTTP Webhook URL into the Webhook settings tab, enable Webhook push, and click test. Each new message triggers a POST request with `{"event": "new_message", "data": {...}}`.
- **Can it auto-send messages or run without a PC client?** No. It is strictly **read-only** and requires a logged-in **WeChat 4.x Windows client** on the same machine. This design keeps account risk and privacy exposure low.

## 五、对外接口一览

默认前缀 `http://127.0.0.1:8765`，已开启跨域（CORS `*`）。

### 消息与流接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/messages?since_id=0&limit=100&chat=<chat_id>&q=<关键词>` | 拉取已同步消息；`since_id` 只取大于该 ID 的新消息，`chat` 按会话 ID 精确筛选，`q` 模糊搜索正文/发言人/会话名 |
| GET | `/api/stream` | SSE 实时推送流：新消息到达时发送 `event: message`，`data` 为单条消息 JSON（字段同上方 Webhook 的 `data`） |
| POST | `/api/fetch_recent` | 立即从本地微信拉取最近 N 条真实消息，请求体 `{"limit": 20}`，用于当场验证连接 |

### 控制与状态接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/connect` | 真实连接本地微信：读取账号、会话数、消息表数并开启同步（支持 `{"enable_listen": false}` 只连接不开总开关） |
| GET | `/api/status` | 微信进程是否运行（`wechat_running`）、连接状态（`wechat_connected`）、账号、已存消息数、SSE 连接数等 |
| GET / POST | `/api/config` | 读取 / 更新开关配置（热生效，非法参数自动忽略或限幅） |
| GET | `/api/sessions?refresh=0` | 本地会话列表（供挑选白名单，带短缓存） |
| POST | `/api/webhook/test` | 测试 Webhook 地址连通性（返回每个地址的真实 HTTP 状态或错误原因） |
| POST | `/api/clear` | 清空本地已存消息（保留同步水位，不会把历史重新倒灌回来） |

## 六、第三方依赖与署名

- 本项目的同步调度、接口层、本地存储、界面与窗口管理为原创代码，采用 **MIT** 许可证。
- 底层本地数据库访问依赖第三方开源库 [`wechatauto-replica`](https://github.com/fanyuantaier/wechatauto-replica)（PyPI 包名 `wechatauto-replica`，导入名 `wechatauto`，作者 `fanyuantaier`，遵循 **Apache-2.0** 许可证）。本项目**不包含任何数据库解密实现代码**，仅通过接口调用该库读取当前已登录本人微信的本地数据库。
- `requirements.txt` 将 `wechatauto-replica` 锁定为 `1.2.4.4`，因为本程序调用了其内部接口，锁版本可避免上游升级导致接口不兼容。若上游作者认为有任何不妥，欢迎通过 Issue 联系处理。

## 七、开发者说明（测试与自行打包）

项目结构：

- `app.py`：Flask 后端、增量同步引擎、私有镜像与窗口生命周期管理（支持 `--no-window`、`--port` 等参数，兼容 PyInstaller 冻结模式）。
- `index.html`：单文件前端界面（无任何外部 CDN 依赖，离线也能打开）。
- `start.bat`：源码一键启动入口（纯 ASCII 脚本，避免 Windows 编码解析问题；调用 `bootstrap.py` 后无控制台残留启动）。
- `bootstrap.py`：解释器探测与依赖安装引导器（纯标准库，自动寻找 64 位 Python 3.9–3.12、优先复用已装好依赖的环境，失败自动切换国内镜像源）。
- `icon.ico` / `screenshot.png`：软件图标与 README 演示截图（截图为纯虚构数据）。
- `tests/run_tests.py`：27 项系统性自动化测试（连接与异常引导、配置容错、白名单热切换、去重、游标检索、CORS 预检、多客户端 SSE、Webhook 成功与失败容错、清空不倒灌、稳态单轮耗时 <1s 等）。测试在**临时目录与独立端口**运行，不会读取或污染正式的 `data/` 与 `config.json`。

运行测试：

```bash
python tests/run_tests.py
```

自行用 PyInstaller 打包为免安装目录版（生成 `dist/WeChatLive/WeChatLive.exe`）：

```bash
pip install pyinstaller
pyinstaller --noconfirm --clean --onedir --windowed --name WeChatLive ^
  --icon icon.ico --add-data "index.html;." --add-data "icon.ico;." ^
  --collect-submodules wechatauto --collect-data wechatauto ^
  --hidden-import win32timezone app.py
```

## 八、合规与免责声明

1. **非官方声明**：本项目是个人开源学习项目，与腾讯、微信官方无任何隶属或关联关系，不代表任何公司立场。
2. **使用边界**：仅用于读取**使用者本人电脑、本人已登录账号**的数据，帮助个人管理信息与对接本地自动化。请遵守《腾讯微信软件许可及服务协议》，勿用于批量营销骚扰、群控、绕过他人意愿采集他人信息等行为。
3. **隐私保护**：群聊消息包含他人的发言与个人信息。请遵守《中华人民共和国个人信息保护法》等法律法规及所在单位的信息安全规定；未经相关人员同意，不要将他人聊天内容公开或外传。如果你把抓取到的消息转发给外部云端大模型 API，请自行评估商业机密与个人信息泄露风险。
4. **数据安全**：请妥善保管本地 `data/` 目录（含本地解密缓存镜像）与 `config.json`。上述路径已在 `.gitignore` 中排除，默认不会被 Git 提交。公开发表截图或转发演示时请脱敏。
5. **免责声明**：本软件按「现状」开源提供，使用者应自行承担使用本工具产生的一切后果与法律责任。作者不对因使用本工具造成的账号限制、数据丢失或其他损失承担责任。若你所在的企业或网络环境对软件运行有限制，请先确认相关内部规定。

## 许可证

- 本项目代码：MIT License（见 `LICENSE`）。
- 第三方依赖 `wechatauto-replica`：遵循其原作者的 Apache-2.0 许可证。
