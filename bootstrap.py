"""
WeChat Live 启动引导器（纯标准库，可由任意 Python 3.9+ 版本执行）。

职责：
1. 在本机寻找满足「64 位 且 Python 3.9–3.12」的解释器（上游 wechatauto 内存读取密钥需要）。
2. 优先挑选已安装好依赖的解释器（直接秒开，不往无关 Python 环境里乱装包）；
   若都没有依赖，则挑第一个合规解释器自动安装 requirements.txt（默认源失败自动换清华镜像）。
3. 仅向 stdout 输出一行最终要启动的 pythonw.exe 路径，供 start.bat 读取。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
DEPS_OK = "import flask, flask_cors, wechatauto, psutil"
VER_CHECK = (
    "import sys, struct; "
    "sys.exit(0 if (struct.calcsize('P')==8 and (3,9)<=sys.version_info[:2]<=(3,12)) else 1)"
)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run_out(cmd: list[str]) -> str | None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except Exception:
        return None


def valid_python(exe: str) -> bool:
    if not exe or not Path(exe).exists():
        return False
    try:
        r = subprocess.run([exe, "-c", VER_CHECK], capture_output=True, timeout=15)
        return r.returncode == 0
    except Exception:
        return False


def has_deps(exe: str) -> bool:
    if not exe or not Path(exe).exists():
        return False
    try:
        r = subprocess.run([exe, "-c", DEPS_OK], capture_output=True, timeout=30)
        return r.returncode == 0
    except Exception:
        return False


def collect_candidates() -> list[str]:
    cands: list[str] = []
    venv_py = BASE / ".venv" / "Scripts" / "python.exe"
    if venv_py.exists():
        cands.append(str(venv_py))

    py_launcher = shutil.which("py")
    if py_launcher:
        for v in ("3.12", "3.11", "3.10", "3.9"):
            out = run_out([py_launcher, f"-{v}", "-c", "import sys; print(sys.executable)"])
            if out and os.path.exists(out):
                cands.append(out)

    py_on_path = shutil.which("python")
    if py_on_path and "WindowsApps" not in py_on_path:
        cands.append(py_on_path)

    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    for v in ("312", "311", "310", "39"):
        p = local_app / "Programs" / "Python" / f"Python{v}" / "python.exe"
        if p.exists():
            cands.append(str(p))

    # 兼容本机自解压/便携 Python 目录（不存在时自动跳过）
    cands.append(sys.executable)

    # 去重并过滤为 64 位 3.9–3.12
    seen = set()
    valid = []
    for c in cands:
        c_norm = os.path.normcase(os.path.abspath(c))
        if c_norm not in seen and valid_python(c):
            seen.add(c_norm)
            valid.append(c)
    return valid


def ensure_deps(exe: str) -> bool:
    log("[初始化] 首次运行，正在自动安装依赖（含 wechatauto-replica，包较大请稍候）...")
    pip_base = [exe, "-m", "pip", "install"]
    subprocess.run([exe, "-m", "pip", "install", "-U", "pip", "setuptools", "wheel"], stdout=sys.stderr, stderr=sys.stderr)

    log("正在使用默认源安装依赖…")
    r = subprocess.run(pip_base + ["-r", str(BASE / "requirements.txt")], stdout=sys.stderr, stderr=sys.stderr)
    if r.returncode != 0:
        log("默认源失败或较慢，切换国内清华镜像源重试…")
        r = subprocess.run(
            pip_base + ["-r", str(BASE / "requirements.txt"), "-i", "https://pypi.tuna.tsinghua.edu.cn/simple"],
            stdout=sys.stderr, stderr=sys.stderr,
        )
    return r.returncode == 0 and has_deps(exe)


def main() -> int:
    cands = collect_candidates()
    if not cands:
        log("[错误] 未找到符合要求的 Python：需要 64 位 Python 3.9 - 3.12（3.13 暂不支持）。")
        log("请前往 https://www.python.org/downloads/release/python-31210/ 下载 64 位安装包后重试。")
        return 1

    chosen = None
    for c in cands:
        if has_deps(c):
            chosen = c
            break

    if chosen is None:
        chosen = cands[0]
        log(f"已选择 Python 解释器：{chosen}")
        if not ensure_deps(chosen):
            log("[错误] 依赖自动安装失败，请检查网络连接后重新双击 start.bat。")
            return 2

    pyw = Path(chosen).with_name("pythonw.exe")
    final_exe = str(pyw if pyw.exists() else Path(chosen))
    log(f"[就绪] 使用解释器：{chosen}")
    print(final_exe, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
