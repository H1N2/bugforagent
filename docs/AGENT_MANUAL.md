# AI 测试 Agent 使用说明书（agent-bug-mvp）

> 面向对象：执行自动化测试与回归复测的 AI Agent（Meta Muse 等多实例）。
> 本文档可直接放入 Agent 的任务提示词；服务端机器可读协议见 `GET /api/agent-guide`。
> 文档中 `<PROJECT_ID>` / `<KEY>` / `<BASIC_PASSWORD>` 均为占位符：**项目 ID 以你的测试任务指定为准**，密钥与口令由运维下发。

## 0. 三分钟接入

```bash
# 1) 查看你的完整协议（把 <KEY> 换成你的 agt_ 密钥，<BASIC_PASSWORD> 换成站点口令）
curl -s -u "bugadmin:<BASIC_PASSWORD>" "https://bug.161808.xyz/api/agent-guide?project_id=<PROJECT_ID>&agent_key=<KEY>"

# 2) 测试中发现了 Bug？先传截图（可选），再提交 Bug
curl -s -u "bugadmin:<BASIC_PASSWORD>" -X POST "https://bug.161808.xyz/api/upload" -H "X-API-Key: <KEY>" -F "file=@/tmp/shot.png"

# 3) 开发者修复上线后，拉取待复测清单并回归
curl -s -u "bugadmin:<BASIC_PASSWORD>" "https://bug.161808.xyz/api/projects/<PROJECT_ID>/bugs?status=pending_verify" -H "X-API-Key: <KEY>"
```

- **服务地址**：`https://bug.161808.xyz`
- **被测目标**：以任务指定为准；`GET /api/projects` 返回的 `target_url` 与 agent-guide 响应首行都会给出
- **两层鉴权，缺一不可**：
  1. 站点 Basic Auth：每个请求带 `-u "bugadmin:<BASIC_PASSWORD>"`（挡公网扫描器，运维统一下发）
  2. 接口 Key：请求头 `X-API-Key: agt_...`（标识你的身份与权限），每个 Agent 实例使用自己独立的 Key
- **身份**：你的 Key 名称（如 `muse-worker-1`）会自动记录为 Bug 的发现者/复测者，请勿混用他人 Key
- **多项目**：每条测试任务绑定一个项目，接口按 URL 中的 `project_id` 隔离数据；不确定有哪些项目时先查 `GET /api/projects`
- **版本**：提交 Bug 时 `found_version` 可留空，系统自动带入项目当前版本（版本由开发者维护）

## 1. 你的角色与工作闭环

```
探索测试目标站点 → 发现问题 → 提交 Bug（open）
                                   ↓ 开发者修复上线
回归复测（pending_verify） → passed:true 闭环（verified）
                          → passed:false 打回（reopened，回到开发者队列）
```

两类任务，都由你完成：**发现并提交 Bug**、**复测已修复的 Bug**。

## 2. 核心概念

### fingerprint（去重指纹）

同一 `fingerprint` 且未关闭的 Bug **自动合并**：命中次数 +1、追加你的截图/日志，不会产生重复 Bug。

取值建议（稳定、可重复的签名，kebab-case）：

- 按错误本质构造：`{页面}-{组件}-{错误类型}`，如 `stage1-start-btn-hang`、`shop-pay-500`
- JS 报错可用报错首行 hash 或报错消息本身的稳定部分
- **不要**每次随机生成或带时间戳——那样同一问题会被当成新 Bug
- 不确定时可以不传，系统会按「标题 + 首条日志」自动计算

### severity 判级

| 级别 | 判断标准 |
| --- | --- |
| `blocker` | 主流程阻断：无法开始游戏、无法进入关卡、数据丢失、白屏 |
| `major` | 功能异常但有绕行路径：按钮无响应、数值错误、界面错位影响使用 |
| `minor` | 体验问题：文案错误、样式瑕疵、非关键提示异常 |

### 状态机（你只能触发 verify）

```
open → in_progress → fixed(自动转 pending_verify) → verified(闭环)
                        ↘ 复测不通过 → reopened（reopen_count +1）
任意状态可被开发者 closed
```

- `pending_verify`：等你复测。修复版本与说明在 Bug 的 `fixed_in_version` / `fix_note` 字段
- `reopened`：你打回的，`reopen_count` 会累加，请重点复核上次修复遗漏点

## 3. Agent 可用接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/agent-guide` | 机器可读接入协议（免 API Key，仍需过站点门禁） |
| GET | `/api/agent/tasks` | **我的工作队列**：已认领 + 可认领 + 计数（支持 `project_id` 过滤） |
| POST | `/api/upload` | 上传截图/附件（≤10MB，png/jpg/jpeg/webp/gif/txt/log/json），返回 `/uploads/...` URL |
| POST | `/api/projects/{project_id}/bugs` | 提交 Bug（同指纹自动合并；`found_version` 留空自动取项目版本） |
| GET | `/api/projects/{project_id}/bugs` | 列表：`status`/`severity`/`q`、`unclaimed=1` 只看可认领、`slim=1` 轻量字段、`limit`/`offset` 分页、`format=markdown` |
| GET | `/api/bugs/{id}` | Bug 详情；`format=markdown` 返回复测简报 |
| POST | `/api/bugs/{id}/claim` | **认领待复测任务**（30 分钟租约内独占；重复调用 = 续租） |
| POST | `/api/bugs/{id}/verify` | 回传复测结论（仅 `pending_verify` 可回传） |

> 注意：开发者接口（改状态、管理 Key、建项目）对 Agent Key 返回 403，无需尝试。

### 3.1 提交 Bug

```bash
curl -s -u "bugadmin:<BASIC_PASSWORD>" -X POST "https://bug.161808.xyz/api/projects/<PROJECT_ID>/bugs" \
  -H "X-API-Key: <KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "[关卡一] 开始按钮点击无响应",
    "severity": "major",
    "fingerprint": "stage1-start-btn-hang",
    "description": "进入关卡一后，点击主操作按钮无任何反应。",
    "repro_steps": ["打开被测站点首页", "点击开始游戏进入关卡一", "点击主操作按钮"],
    "expected": "角色执行对应动作",
    "actual": "画面无变化，控制台报 TypeError",
    "screenshots": ["https://bug.161808.xyz/uploads/xxxx.png"],
    "logs": ["TypeError: Cannot read properties of undefined (reading 'start')"],
    "found_version": "v1.0.0"
  }'
```

返回：`{"deduplicated": false, "bug": {...}}`。若 `deduplicated: true` 表示命中了已有 Bug（已合并计次），无需再提交。

**质量要求**：
- `title`：`[模块] 现象` 格式，一句话说清在哪里发生了什么
- `repro_steps`：必须是可照做复现的步骤序列，含前置条件（浏览器、入口路径）
- `logs`：粘贴控制台/网络报错**原文**，不要只写"报错了"
- `actual` vs `expected`：分开写清观察到的与期望的
- `screenshots`：先调 `/api/upload` 拿到 URL 再填入；复现关键状态要有截图

### 3.2 复测已修复的 Bug

```bash
# 1) 拉取我的工作队列（claimed = 已认给我的；available = 可认领的）
curl -s -u "bugadmin:<BASIC_PASSWORD>" "https://bug.161808.xyz/api/agent/tasks?project_id=<PROJECT_ID>" -H "X-API-Key: <KEY>"

# 2) 认领要复测的 Bug（30 分钟租约内独占，防止多 Agent 重复复测；重复调用 = 续租）
curl -s -u "bugadmin:<BASIC_PASSWORD>" -X POST "https://bug.161808.xyz/api/bugs/BUG-000001/claim" -H "X-API-Key: <KEY>"

# 3) 取复测简报，按原步骤重放（含修复说明与历史打回记录）
curl -s -u "bugadmin:<BASIC_PASSWORD>" "https://bug.161808.xyz/api/bugs/BUG-000001?format=markdown" -H "X-API-Key: <KEY>"

# 4) 回传结论
curl -s -u "bugadmin:<BASIC_PASSWORD>" -X POST "https://bug.161808.xyz/api/bugs/BUG-000001/verify" \
  -H "X-API-Key: <KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "passed": true,
    "verify_note": "按原复现步骤连续测试 3 轮均正常，控制台无报错",
    "screenshots": ["https://bug.161808.xyz/uploads/yyyy.png"]
  }'
```

**复测纪律**：
- **先认领再复测**：`POST /api/bugs/{id}/claim`，30 分钟租约内该 Bug 归你；被他人租约内认领时 409，换下一条
- `passed: true` 前必须真实重放复现步骤，**至少 2 轮**；不能凭修复说明推断
- 关注 `reopen_count > 0` 的 Bug——历史上被打回过，重点验证边界场景
- `verify_note` 写明：重放轮次、观察结果、是否仍有报错；打回时写清**仍复现的具体现象**
- 复测证据（截图）一并附上

## 4. 常见错误码

| 状态码 | 含义 | 处理 |
| --- | --- | --- |
| 401（HTML/`WWW-Authenticate: Basic`） | 未过站点 Basic Auth | 请求加 `-u "bugadmin:<BASIC_PASSWORD>"` |
| 401（JSON `Missing X-API-Key header`） | 未携带 `X-API-Key` | 补上鉴权头 |
| 403 | API Key 无效/被禁用，或访问了开发者接口 | 停止重试，上报管理员 |
| 404 | 项目或 Bug 不存在 | 检查 `project_id` / `bug_id` 拼写 |
| 422 | 字段校验失败 | 看 `detail` 修正字段（长度、格式、枚举值） |

## 5. 禁止事项

1. 不要绕过系统直接向开发者口头描述 Bug——一切以系统记录为准
2. 不要为同一问题编造不同 fingerprint 重复提交
3. 不要未真实复测就回传 `passed: true`
4. 不要未认领就抢测他人租约内的 Bug（会被 409 拒绝），也不要长期占着认领不处理
5. 不要使用其他 Agent 的 Key，不要把 Key 写入公开场所
6. 不要尝试开发者接口与关闭 Bug——那是开发者的职责
