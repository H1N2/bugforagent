"""向本地/指定环境注入演示数据：覆盖流水线各状态的样例 Bug（含截图与复测历史）。

用法（服务已启动）：
    python tests/seed_demo.py --base http://127.0.0.1:8000 --dev-key dev_xxx --agent-key agt_xxx
    [--basic-auth user:pass] [--project lengong-905050] [--with-screenshot]

演示数据仅用于 UI 预览/演示，生产环境慎用。
"""

import argparse
import json
import struct
import urllib.error
import urllib.request
import zlib


def call(method, url, key=None, payload=None, expect=200, basic_auth=None):
    req = urllib.request.Request(url, method=method)
    if basic_auth:
        token = __import__("base64").b64encode(basic_auth.encode()).decode("ascii")
        req.add_header("Authorization", f"Basic {token}")
    if key:
        req.add_header("X-API-Key", key)
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {url} -> HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")


def make_png(path, w, h, rgb):
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    data = (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(data)


def upload(base, key, filepath, basic_auth=None):
    boundary = "----seeddemo1234"
    with open(filepath, "rb") as f:
        body = (f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{filepath}"\r\n'
                f"Content-Type: image/png\r\n\r\n").encode() + open(filepath, "rb").read() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{base}/api/upload", method="POST", data=body)
    req.add_header("X-API-Key", key)
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    if basic_auth:
        import base64
        req.add_header("Authorization", "Basic " + base64.b64encode(basic_auth.encode()).decode("ascii"))
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--dev-key", required=True)
    ap.add_argument("--agent-key", required=True)
    ap.add_argument("--basic-auth", default=None)
    ap.add_argument("--project", default="lengong-905050")
    ap.add_argument("--with-screenshot", action="store_true")
    args = ap.parse_args()
    base, dev, agt, pid, auth = args.base.rstrip("/"), args.dev_key, args.agent_key, args.project, args.basic_auth

    bugs_url = f"{base}/api/projects/{pid}/bugs"

    def post_bug(payload, project=None):
        _, r = call("POST", f"{base}/api/projects/{project or pid}/bugs", key=agt,
                    payload=payload, expect=201, basic_auth=auth)
        return r["bug"]

    def patch(bug_id, payload):
        call("PATCH", f"{base}/api/bugs/{bug_id}", key=dev, payload=payload, expect=200, basic_auth=auth)

    def verify(bug_id, passed, note):
        call("POST", f"{base}/api/bugs/{bug_id}/verify", key=agt,
             payload={"passed": passed, "verify_note": note}, expect=200, basic_auth=auth)

    shot_url = None
    if args.with_screenshot:
        make_png("_demo_shot.png", 160, 100, (233, 196, 106))
        r = upload(base, agt, "_demo_shot.png", basic_auth=auth)
        shot_url = f"{base}{r['url']}"
        import os
        os.remove("_demo_shot.png")

    base_payload = {
        "description": "在商城页选择商品后点击结算按钮，页面变为空白。",
        "repro_steps": ["打开商城页", "任选一件商品加入购物车", "点击右上角结算按钮"],
        "expected": "跳转到结算确认页",
        "logs": ["TypeError: Cannot read properties of undefined (reading 'total')",
                 "Uncaught RangeError: Invalid cart state"],
        "found_version": "v1.0.0",
    }
    shots = [shot_url] if shot_url else []

    a = post_bug(dict(base_payload,
        title="[商城] 结算按钮点击后整页白屏", severity="blocker",
        fingerprint="shop-checkout-blank", screenshots=shots))
    b = post_bug(dict(base_payload,
        title="[关卡一] 敌人被击杀后尸体不消失", severity="major",
        fingerprint="stage1-corpse-persist",
        description="敌人死亡动画播完后，尸体模型停留在场景中，直到离开关卡。",
        repro_steps=["进入关卡一", "击杀任意一名敌人", "等待死亡动画结束"],
        expected="尸体 3 秒内淡出", actual="尸体永久停留", logs=["WARN: entity cleanup skipped (id=1042)"]))
    c = post_bug(dict(base_payload,
        title="[存档] 手动存档后进度回退一关", severity="blocker",
        fingerprint="save-progress-rollback",
        description="通过关卡二后手动存档，重新载入后回到关卡一开头。",
        repro_steps=["通关关卡二", "打开菜单点手动存档", "回到主界面载入该存档"],
        expected="从关卡三开始", actual="从关卡一重新开始", logs=[]))
    d = post_bug(dict(base_payload,
        title="[设置] 音量滑块拖动时文字抖动", severity="minor",
        fingerprint="settings-volume-jitter",
        description="拖动音量滑块时旁边的百分比数字上下抖动 1px。",
        repro_steps=["打开设置", "拖动音量滑块"], expected="数字稳定", actual="数字抖动", logs=[]))
    e = post_bug(dict(base_payload,
        title="[登录] 连续输错密码 5 次后未锁定", severity="major",
        fingerprint="login-no-lockout",
        description="连续输错密码 5 次仍可继续尝试，未触发锁定提示。",
        repro_steps=["打开登录页", "连续输入错误密码 5 次"], expected="第 5 次后锁定 10 分钟",
        actual="仍可继续尝试", logs=["POST /api/login 401 x5"]))

    patch(b["id"], {"status": "in_progress"})
    patch(c["id"], {"status": "fixed", "fixed_in_version": "v1.0.1", "fix_note": "存档写入时补关卡索引字段"})
    verify(c["id"], False, "载入存档仍回退到关卡一，修复未生效，已按原步骤复现 2 轮")
    patch(d["id"], {"status": "fixed", "fixed_in_version": "v1.0.1", "fix_note": "数字用等宽字体避免抖动"})
    patch(e["id"], {"status": "fixed", "fixed_in_version": "v1.0.1", "fix_note": "增加失败计数与锁定逻辑"})
    verify(e["id"], True, "连续输错 5 次正确触发锁定提示，复测 3 轮通过")

    # 第二个项目（演示多项目切换；已存在则跳过）
    try:
        call("POST", f"{base}/api/projects", key=dev,
             payload={"project_id": "demo-second", "name": "演示第二项目",
                      "target_url": "https://demo2.example.com", "current_version": "v0.1.0"},
             expect=201, basic_auth=auth)
    except SystemExit:
        print("demo-second 已存在，跳过创建")
    f = post_bug(dict(base_payload,
        title="[演示二] 排行榜分数不同步", severity="major",
        fingerprint="demo2-leaderboard-sync",
        description="提交分数后排行榜延迟数分钟才更新。",
        repro_steps=["打开排行榜", "完成一局提交分数", "返回排行榜查看"],
        expected="分数即时更新", actual="延迟数分钟", logs=[]), project="demo-second")
    patch(f["id"], {"status": "fixed", "fixed_in_version": "v0.1.1", "fix_note": "改为写后即读"})

    print("演示数据已注入：", {k: v["id"] for k, v in
          dict(open=a, wip=b, reopened=c, verify=d, done=e).items()},
          "| 第二项目:", f["id"])


if __name__ == "__main__":
    main()
