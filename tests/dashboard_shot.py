"""看板截图工具：CDP 驱动本机 Edge，对运行中的看板截取亮/暗两版全页截图（UI 自检用）。

前提：服务已启动、库中有 dev key。用法：

    python tests/dashboard_shot.py --base http://127.0.0.1:8000 --dev-key dev_xxx [--out shots]

依赖 playwright（仅 pip install playwright，无需 playwright install chromium）：
自动以独立临时用户目录启动本机 Edge（--remote-debugging-port 暴露 CDP），
走 CDP 控制，结束后关闭该 Edge 进程并清理临时目录，不影响日常浏览器使用。
"""

import argparse
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def find_edge() -> str:
    for c in EDGE_CANDIDATES:
        if os.path.exists(c):
            return c
    import shutil
    which = shutil.which("msedge")
    if which:
        return which
    raise SystemExit("找不到 msedge.exe，请手动指定路径")


def wait_cdp(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1)
            return True
        except Exception:
            time.sleep(0.4)
    return False


def launch_edge(edge: str, port: int, profile: str, headless: bool) -> subprocess.Popen:
    cmd = [edge, f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
           "--no-first-run", "--disable-extensions", "--window-size=1440,950"]
    if headless:
        cmd.insert(1, "--headless=new")
    cmd.append("about:blank")
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--dev-key", required=True)
    ap.add_argument("--out", default="shots")
    ap.add_argument("--cdp-port", type=int, default=9222)
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(exist_ok=True)

    edge = find_edge()
    profile = tempfile.mkdtemp(prefix="edge-shot-")
    proc = launch_edge(edge, args.cdp_port, profile, headless=True)

    try:
        if not wait_cdp(args.cdp_port):
            # 个别旧版 Edge 不支持 --headless=new，回退有头模式重试
            proc.terminate()
            proc = launch_edge(edge, args.cdp_port, profile, headless=False)
            if not wait_cdp(args.cdp_port):
                raise SystemExit("Edge CDP 端口未就绪")

        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{args.cdp_port}")
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            for scheme in ("light", "dark"):
                page = ctx.new_page()
                page.on("console", lambda m: print(f"[console.error] {m.text}") if m.type == "error" else None)
                page.on("pageerror", lambda e: print("[pageerror]", e))
                page.add_init_script(f"localStorage.setItem('mvp_dev_key', '{args.dev_key}')")
                page.emulate_media(color_scheme=scheme)
                page.set_viewport_size({"width": 1440, "height": 950})
                page.goto(args.base + "/", wait_until="load")
                try:
                    page.wait_for_selector(".bug", timeout=5000)
                except Exception:
                    pass
                page.wait_for_timeout(1200)
                # 展开第一个 Bug 的证据面板，便于检查折叠内容排版
                page.evaluate("() => { const d = document.querySelector('details.evd'); if (d) d.open = true; }")
                page.wait_for_timeout(300)
                page.screenshot(path=str(out / f"dashboard-{scheme}.png"), full_page=True)
                # 手机宽度检查
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(500)
                page.screenshot(path=str(out / f"dashboard-{scheme}-mobile.png"), full_page=True)
                page.close()
            browser.close()
    finally:
        proc.terminate()
        shutil.rmtree(profile, ignore_errors=True)

    print("saved:", ", ".join(sorted(p.name for p in out.glob("dashboard-*.png"))))


if __name__ == "__main__":
    main()
