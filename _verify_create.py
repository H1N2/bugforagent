import os, tempfile, shutil, subprocess, time, urllib.request
from playwright.sync_api import sync_playwright
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
profile = tempfile.mkdtemp(prefix="edge-create-")
proc = subprocess.Popen([EDGE, "--remote-debugging-port=9230", f"--user-data-dir={profile}",
                         "--headless=new", "--no-first-run", "about:blank"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
for _ in range(25):
    try:
        urllib.request.urlopen("http://127.0.0.1:9230/json/version", timeout=1); break
    except Exception: time.sleep(0.4)
try:
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp("http://127.0.0.1:9230")
        page = browser.contexts[0].new_page()
        page.add_init_script("localStorage.setItem('mvp_dev_key', 'dev_VrZ4L2HaavjNXY_eMnL4Twc7')")
        page.goto("http://127.0.0.1:8000/manage", wait_until="load")
        page.wait_for_timeout(1200)
        # 场景1：非法项目 ID（中文）→ 前端拦截，人话提示
        page.fill("#newProjectId", "测试项目01")
        page.fill("#newProjectName", "测试")
        page.fill("#newProjectUrl", "https://t.example.com")
        page.click("text=新建项目")
        page.wait_for_timeout(400)
        t1 = page.evaluate("document.getElementById('toast').textContent")
        # 场景2：合法 ID → 创建成功
        page.fill("#newProjectId", "create-ok-test")
        page.click("text=新建项目")
        page.wait_for_timeout(1200)
        t2 = page.evaluate("document.getElementById('toast').textContent")
        in_list = page.evaluate("(currentProjects || []).some(p => p.project_id === 'create-ok-test')")
        # 场景3：重复 ID → 409 字符串 detail
        page.fill("#newProjectId", "create-ok-test")
        page.click("text=新建项目")
        page.wait_for_timeout(600)
        t3 = page.evaluate("document.getElementById('toast').textContent")
        browser.close()
    assert "不能用中文" in t1, "非法 ID 提示不对: " + t1
    assert "已创建" in t2 and in_list, "合法创建失败: " + t2
    assert "already exists" in t3, "重复 ID 提示不对: " + t3
    print("[验证1] 中文 ID 被拦截，人话提示 OK:", t1[:30] + "…")
    print("[验证2] 合法创建成功并进入列表      OK")
    print("[验证3] 重复 ID 显示后端 409 文案   OK:", t3)
finally:
    proc.terminate(); shutil.rmtree(profile, ignore_errors=True)
