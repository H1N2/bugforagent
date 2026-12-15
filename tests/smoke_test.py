"""冒烟测试：验证「提交 → 去重 → 修复 → 复测 → 通过/打回」完整闭环。

前提：服务已启动。用法：

    python tests/smoke_test.py --base https://bug.161808.xyz \
        --dev-key dev_xxx --agent-key agt_xxx \
        [--basic-auth user:pass] [--project lengong-905050]

仅用标准库（urllib），无第三方依赖。生产站点启用了 Caddy Basic Auth 门禁时，
必须传 --basic-auth（格式 user:pass），否则所有请求被 401 挡在门外。
"""

import argparse
import base64
import json
import urllib.error
import urllib.request


def call(method: str, url: str, key: str | None = None, payload=None, expect: int = 200,
         basic_auth: str | None = None):
    req = urllib.request.Request(url, method=method)
    if basic_auth:
        token = base64.b64encode(basic_auth.encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {token}")
    if key:
        req.add_header("X-API-Key", key)
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=10) as resp:
            body = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        status = e.code
    assert status == expect, f"{method} {url} -> HTTP {status}（期望 {expect}）: {body[:300]}"
    if body and body.strip().startswith(("{", "[")):
        return json.loads(body)
    return body


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--dev-key", required=True)
    ap.add_argument("--agent-key", required=True)
    ap.add_argument("--basic-auth", default=None, help="站点 Basic Auth 门禁凭据，格式 user:pass")
    ap.add_argument("--project", default="lengong-905050")
    args = ap.parse_args()
    base, dev, agt, pid, auth = args.base.rstrip("/"), args.dev_key, args.agent_key, args.project, args.basic_auth

    # 1. Agent 接入指南（免 API Key，但仍过站点 Basic Auth）
    guide = call("GET", f"{base}/api/agent-guide?project_id={pid}&agent_key={agt}", basic_auth=auth)
    assert "AI Test Agent 接入协议" in guide
    print("[1] agent-guide OK")

    # 2. 项目列表（Developer Key）
    projects = call("GET", f"{base}/api/projects", key=dev, basic_auth=auth)
    assert any(p["project_id"] == pid for p in projects["projects"])
    print("[2] projects OK:", [p["project_id"] for p in projects["projects"]])

    # 3. Agent 提交 Bug
    payload = {
        "title": "开始按钮点击无响应",
        "severity": "major",
        "fingerprint": "smoke-start-btn-hang",
        "description": "点击开始游戏后，主操作按钮无响应。",
        "repro_steps": ["打开首页", "点击开始游戏", "点击主操作按钮"],
        "expected": "角色执行动作或进入下一状态",
        "actual": "画面无变化",
        "logs": ["TypeError: Cannot read properties of undefined"],
        "found_version": "v1.0.0",
    }
    r = call("POST", f"{base}/api/projects/{pid}/bugs", key=agt, payload=payload, expect=201, basic_auth=auth)
    bug1 = r["bug"]
    assert r["deduplicated"] is False and bug1["status"] == "open"
    print("[3] 提交 Bug OK:", bug1["id"])

    # 4. 相同 fingerprint 重复提交 → 合并计次，不新建
    r2 = call("POST", f"{base}/api/projects/{pid}/bugs", key=agt, payload=payload, expect=201, basic_auth=auth)
    assert r2["deduplicated"] is True
    assert r2["bug"]["id"] == bug1["id"]
    assert r2["bug"]["occurrence_count"] == 2
    print("[4] 去重合并 OK: occurrence_count =", r2["bug"]["occurrence_count"])

    # 5. 角色隔离：Agent Key 不能访问开发者接口
    call("GET", f"{base}/api/keys", key=agt, expect=403, basic_auth=auth)
    print("[5] 角色隔离 OK: agent 访问 /api/keys 被拒 403")

    # 6. 开发者标记已修复上线 → 自动进入 pending_verify
    r3 = call(
        "PATCH", f"{base}/api/bugs/{bug1['id']}", key=dev,
        payload={"status": "fixed", "fixed_in_version": "v1.0.1", "fix_note": "修复事件绑定"},
        expect=200, basic_auth=auth,
    )
    assert r3["bug"]["status"] == "pending_verify"
    print("[6] fixed -> pending_verify OK")

    # 7. Agent 拉取待复测清单
    pv = call("GET", f"{base}/api/projects/{pid}/bugs?status=pending_verify", key=agt, basic_auth=auth)
    assert pv["count"] >= 1 and any(b["id"] == bug1["id"] for b in pv["bugs"])
    print("[7] 拉取 pending_verify OK: 共", pv["count"], "条")

    # 8. 复测通过 → verified
    r4 = call(
        "POST", f"{base}/api/bugs/{bug1['id']}/verify", key=agt,
        payload={"passed": True, "verify_note": "连续 3 轮复测通过"},
        expect=200, basic_auth=auth,
    )
    assert r4["bug"]["status"] == "verified"
    assert r4["bug"]["verify_history"][-1]["passed"] is True
    print("[8] 复测通过 -> verified OK")

    # 9. 复测打回 → reopened，reopen_count +1
    bug2 = call(
        "POST", f"{base}/api/projects/{pid}/bugs", key=agt,
        payload=dict(payload, title="关卡二掉线", fingerprint="smoke-stage2-drop"),
        expect=201, basic_auth=auth,
    )["bug"]
    call("PATCH", f"{base}/api/bugs/{bug2['id']}", key=dev, payload={"status": "fixed"}, expect=200, basic_auth=auth)
    r5 = call(
        "POST", f"{base}/api/bugs/{bug2['id']}/verify", key=agt,
        payload={"passed": False, "verify_note": "复测仍可复现"},
        expect=200, basic_auth=auth,
    )
    assert r5["bug"]["status"] == "reopened"
    assert r5["bug"]["reopen_count"] == 1
    print("[9] 复测打回 -> reopened OK: reopen_count =", r5["bug"]["reopen_count"])

    # 10. 统计与 Markdown 导出
    summary = call("GET", f"{base}/api/projects/{pid}/summary", key=dev, basic_auth=auth)["summary"]
    assert summary["verified"] >= 1 and summary["reopened"] >= 1
    md = call("GET", f"{base}/api/projects/{pid}/bugs?format=markdown", key=dev, basic_auth=auth)
    assert bug1["id"] in md
    print("[10] summary + markdown 导出 OK:", summary)

    print("\n全部通过：闭环验证完成（提交 → 去重 → 修复 → 复测 → 通过/打回）")


if __name__ == "__main__":
    main()
