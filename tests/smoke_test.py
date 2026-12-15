"""冒烟测试：闭环 + 多项目 + Agent 认领/队列/分页/看板门禁，共 19 步。

前提：服务已启动。用法：

    python tests/smoke_test.py --base https://bug.161808.xyz \
        --dev-key dev_xxx --agent-key agt_xxx \
        [--basic-auth user:pass] [--project lengong-905050]

API 层只依赖 X-API-Key（不需要 Basic Auth）；--basic-auth 仅用于第 19 步的看板门禁检查
（生产 Caddy 对 / 有 Basic Auth，本地直跑 uvicorn 无门禁时该步自动降级为仅验 API）。
注意：会创建 smoke-second 测试项目与 smoke-worker-2 测试 Key，并在主项目留下
fingerprint 前缀为 smoke- 的测试 Bug（预期残留）。

清理残留必须用精确匹配（deploy/cleanup_smoke.py），**严禁无差别 DELETE**——
2026-12-15 曾因此误删真实数据（详见 deploy/forensic_wal_scan.py 头注）。
仅用标准库（urllib），无第三方依赖。
"""

import argparse
import base64
import json
import time
import urllib.error
import urllib.request


def call(method: str, url: str, key: str | None = None, payload=None, expect: int | None = 200,
         basic_auth: str | None = None):
    """发起请求并断言状态码；网络级错误（非 HTTP 状态错误）自动重试 3 次——
    走代理链路时偶发 TLS 抖动 / 读超时 / 连接重置，重试可自愈。
    注意 OSError 覆盖 socket.timeout(TimeoutError) 与 ConnectionResetError；
    HTTPError 属 URLError 子类，已在 _call_once 内部处理，不会进到这里。"""
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            return _call_once(method, url, key, payload, expect, basic_auth)
        except (urllib.error.URLError, OSError) as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    raise SystemExit(f"网络错误（已重试 3 次）: {method} {url} -> {last_err}")


def _call_once(method: str, url: str, key: str | None, payload, expect: int | None,
               basic_auth: str | None):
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
        with urllib.request.urlopen(req, data=data, timeout=25) as resp:
            body = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        status = e.code
    if expect is None:  # 探测模式：不校验状态码，原样返回
        if body and body.strip().startswith(("{", "[")):
            return json.loads(body)
        return body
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
    assert "hint" in r2
    print("[4] 去重合并 OK: occurrence_count =", r2["bug"]["occurrence_count"], "| hint 已返回")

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

    # 11. 多项目：创建第二项目，Bug 隔离 + found_version 自动取项目版本
    call("POST", f"{base}/api/projects", key=dev,
         payload={"project_id": "smoke-second", "name": "冒烟第二项目",
                  "target_url": "https://second.example.com", "current_version": "v0.2.0"},
         expect=201, basic_auth=auth)
    bug3 = call("POST", f"{base}/api/projects/smoke-second/bugs", key=agt,
                payload=dict(payload, title="第二项目的 Bug", fingerprint="smoke-second-bug",
                             found_version=""),
                expect=201, basic_auth=auth)["bug"]
    assert bug3["found_version"] == "v0.2.0", f"期望自动带入项目版本 v0.2.0，实际 {bug3['found_version']}"
    lst1 = call("GET", f"{base}/api/projects/{pid}/bugs", key=dev, basic_auth=auth)
    lst2 = call("GET", f"{base}/api/projects/smoke-second/bugs", key=dev, basic_auth=auth)
    assert all(x["id"] != bug3["id"] for x in lst1["bugs"]), "第二项目的 Bug 泄漏进了第一项目"
    assert any(x["id"] == bug3["id"] for x in lst2["bugs"])
    print("[11] 多项目隔离 + 版本自动带入 OK:", bug3["id"], "->", bug3["found_version"])

    # 12. 项目更新与项目统计
    up = call("PATCH", f"{base}/api/projects/smoke-second", key=dev,
              payload={"current_version": "v0.3.0"}, expect=200, basic_auth=auth)
    assert up["project"]["current_version"] == "v0.3.0"
    pl = call("GET", f"{base}/api/projects", key=dev, basic_auth=auth)["projects"]
    stat = next(p for p in pl if p["project_id"] == "smoke-second")
    assert stat["bug_total"] == 1 and stat["to_fix"] == 1
    print("[12] 项目 PATCH + 统计 OK: smoke-second to_fix =", stat["to_fix"])

    # 13. 认领机制准备：新建待复测任务 + 第二个 Agent Key + 获取自己身份
    me = call("GET", f"{base}/api/agent/tasks", key=agt, basic_auth=auth)["agent"]
    bug4 = call("POST", f"{base}/api/projects/{pid}/bugs", key=agt,
                payload=dict(payload, title="认领机制测试", fingerprint="smoke-claim-test"),
                expect=201, basic_auth=auth)["bug"]
    call("PATCH", f"{base}/api/bugs/{bug4['id']}", key=dev, payload={"status": "fixed"}, expect=200, basic_auth=auth)
    agt2 = call("POST", f"{base}/api/keys/agent", key=dev,
                payload={"name": "smoke-worker-2"}, expect=201, basic_auth=auth)["key"]["key_value"]
    print("[13] 准备 OK: bug =", bug4["id"], "| me =", me, "| agt2 = smoke-worker-2")

    # 14. 认领互斥：他人租约内被拒，自己重复认领 = 续租
    c1 = call("POST", f"{base}/api/bugs/{bug4['id']}/claim", key=agt, expect=200, basic_auth=auth)
    assert c1["bug"]["claimed_by"] == me
    err = call("POST", f"{base}/api/bugs/{bug4['id']}/claim", key=agt2, expect=409, basic_auth=auth)
    assert me in err["detail"]
    c2 = call("POST", f"{base}/api/bugs/{bug4['id']}/claim", key=agt, expect=200, basic_auth=auth)
    assert c2["bug"]["claimed_by"] == me
    print("[14] 认领互斥 + 续租 OK")

    # 15. tasks 队列：claimed / available / 计数按 agent 区分
    tasks = call("GET", f"{base}/api/agent/tasks?project_id={pid}", key=agt, basic_auth=auth)
    assert tasks["counts"]["claimed_by_me"] >= 1
    assert any(b["id"] == bug4["id"] for b in tasks["claimed"])
    assert tasks["next_step"]
    tasks2 = call("GET", f"{base}/api/agent/tasks?project_id={pid}", key=agt2, basic_auth=auth)
    assert all(b["id"] != bug4["id"] for b in tasks2["claimed"])
    print("[15] tasks 队列 OK:", tasks["counts"])

    # 16. verify 归属校验 + 状态约束；复测通过后清空认领
    call("POST", f"{base}/api/bugs/{bug4['id']}/verify", key=agt2,
         payload={"passed": True, "verify_note": "他人认领中不应成功"}, expect=409, basic_auth=auth)
    r = call("POST", f"{base}/api/bugs/{bug4['id']}/verify", key=agt,
             payload={"passed": True, "verify_note": "认领人复测通过"}, expect=200, basic_auth=auth)
    assert r["bug"]["status"] == "verified" and not r["bug"]["claimed_by"]
    call("POST", f"{base}/api/bugs/{bug4['id']}/verify", key=agt,
         payload={"passed": True, "verify_note": "重复回传应被拒"}, expect=409, basic_auth=auth)
    print("[16] verify 归属校验 + 状态约束 + 认领清空 OK")

    # 17. 分页 / slim / unclaimed / 复测简报
    page = call("GET", f"{base}/api/projects/{pid}/bugs?limit=1&offset=0&slim=1", key=agt, basic_auth=auth)
    assert page["count"] == 1 and page["total"] >= 2 and "limit" in page
    assert "repro_steps" not in page["bugs"][0], "slim=1 仍返回全量字段"
    call("PATCH", f"{base}/api/bugs/{bug2['id']}", key=dev, payload={"status": "fixed"}, expect=200, basic_auth=auth)
    uncl = call("GET", f"{base}/api/projects/{pid}/bugs?unclaimed=1", key=agt, basic_auth=auth)
    assert any(b["id"] == bug2["id"] for b in uncl["bugs"])
    assert all(not b["claimed_by"] for b in uncl["bugs"])
    brief = call("GET", f"{base}/api/bugs/{bug2['id']}?format=markdown", key=agt, basic_auth=auth)
    assert "复测简报" in brief
    print("[17] 分页/slim/unclaimed/复测简报 OK: total =", page["total"])

    # 18. 站点门禁凭据配置（接入指令自动携带 Basic Auth）；测后还原原值
    orig = call("GET", f"{base}/api/config/site-gate", key=dev, basic_auth=auth)
    call("PUT", f"{base}/api/config/site-gate", key=dev,
         payload={"user": "smoke-gate", "password": "smoke-gate-pw"}, expect=200, basic_auth=auth)
    got = call("GET", f"{base}/api/config/site-gate", key=dev, basic_auth=auth)
    assert got["configured"] and got["user"] == "smoke-gate"
    call("GET", f"{base}/api/config/site-gate", key=agt, expect=403, basic_auth=auth)  # Agent 无权读写
    if orig["configured"]:
        call("PUT", f"{base}/api/config/site-gate", key=dev,
             payload={"user": orig["user"], "password": orig["password"]}, expect=200, basic_auth=auth)
    else:
        call("PUT", f"{base}/api/config/site-gate", key=dev,
             payload={"user": "", "password": ""}, expect=200, basic_auth=auth)
    back = call("GET", f"{base}/api/config/site-gate", key=dev, basic_auth=auth)
    assert back["configured"] == orig["configured"] and back["user"] == orig["user"]
    print("[18] 站点门禁凭据配置/权限/还原 OK")

    # 19. 鉴权边界：API 免 Basic（仅 X-API-Key）；看板页面有门禁（仅生产 Caddy 环境）
    call("GET", f"{base}/api/projects", key=dev, expect=200)  # 不带任何 Basic 凭据
    dash = call("GET", f"{base}/", expect=None)  # 探测：有无看板门禁
    if isinstance(dash, str) and "Bug 工作台" in dash:
        print("[19] 本地直跑（无门禁）：API 免 Basic OK；看板门禁检查跳过")
    else:
        call("GET", f"{base}/", expect=401)                       # 无凭据 → 门禁 401
        call("GET", f"{base}/", basic_auth=auth, expect=200)     # 门禁凭据 → 200
        call("GET", f"{base}/manage", expect=401)                # 管理页同样受门禁保护
        call("GET", f"{base}/manage", basic_auth=auth, expect=200)
        print("[19] 鉴权边界 OK：API 免 Basic / 看板与管理页门禁 401→200")

    print("\n全部通过：闭环 + 多项目 + 认领/队列/分页/门禁配置（19 步）")


if __name__ == "__main__":
    main()
