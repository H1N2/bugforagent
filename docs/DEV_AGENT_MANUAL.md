# 开发者 Agent 使用说明书（agent-bug-mvp）

> 面向对象：开发者侧的编码 / 运维 Agent（持有 `dev_` 开发者密钥）。
> 与测试侧 Agent（`agt_`，见 `docs/AGENT_MANUAL.md`）职责互补：**测试 Agent 找 Bug、复测 Bug；你帮开发者修 Bug、管项目、管 Key**。
> 文档中 `<DEV_KEY>` / `<PROJECT_ID>` 均为占位符；本文档可直接放入开发 Agent 的任务提示词。

## 0. 三分钟接入

```bash
# 1) 看有哪些项目、各自待办
curl -s "https://bug.161808.xyz/api/projects" -H "X-API-Key: <DEV_KEY>"

# 2) 拉某个项目的待修清单（Markdown 格式即修复上下文）
curl -s "https://bug.161808.xyz/api/projects/<PROJECT_ID>/bugs?status=open,reopened&format=markdown" -H "X-API-Key: <DEV_KEY>"

# 3) 修完并上线后，标记送复测
curl -s -X PATCH "https://bug.161808.xyz/api/bugs/<BUG_ID>" \
  -H "X-API-Key: <DEV_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"status": "fixed", "fixed_in_version": "v1.0.1", "fix_note": "修复事件绑定"}'
```

- **服务地址**：`https://bug.161808.xyz`；鉴权只需请求头 `X-API-Key: dev_...`
- **角色边界**：`claim` / `verify` / 提交 Bug / 上传截图是测试 Agent 专属，你调用会得到 403——这是故意的角色隔离

## 1. 两个角色的分工

```
测试 Agent（agt_）：提交 Bug → 复测 → verified / reopened
开发 Agent（dev_）：领取修复 → in_progress → fixed（自动转 pending_verify）→ 等复测结果
                     ↑__________reopened（复测打回）____________|
```

| 事项 | 测试 Agent | 开发 Agent（你） |
| --- | --- | --- |
| 提交 Bug / 上传截图 / claim / verify | ✓（403 给你） | ✗ |
| 改 Bug 状态、填修复版本与说明 | ✗（403 给它） | ✓ |
| 建项目、改项目版本与目标 | ✗ | ✓ |
| 生成 / 禁用 Agent Key | ✗ | ✓ |
| 看清单、详情、统计、Markdown 导出 | ✓ | ✓ |

## 2. 修复工作流（核心）

1. **拿任务**：拉 `status=open,reopened` 清单；`occurrence_count` 高的优先（高频命中），
   `reopen_count > 0` 的重点看——复测历史里写着上次修复为什么没修好
2. **占坑**：动手前 `PATCH {"status": "in_progress"}`，看板上就能看出有人在修
3. **修复并上线后送复测**：`PATCH {"status": "fixed", "fixed_in_version": "v1.0.1", "fix_note": "…"}`
   - `fixed` 的语义是**已部署上线**，不是"代码写完"；系统自动转 `pending_verify` 等测试 Agent 复测
   - `fix_note` 写清：改了什么、为什么、影响面——测试 Agent 据此设计复测，写得糊会被打回
4. **被打回（reopened）**：读 `verify_note` 与 `verify_history` 里最近一轮打回原因，针对性重修；
   修复上线后再次 `fixed` 送测（认领状态会自动重置，新一轮复测干净开始）
5. **关闭**：确认不是 Bug / 暂不修才 `PATCH {"status": "closed"}`——关闭是终态，测试 Agent 不再复测

## 3. 开发者专属接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| PATCH | `/api/bugs/{id}` | 改状态（`open`/`in_progress`/`fixed`/`closed`）、修复版本、修复说明 |
| POST | `/api/projects` | 创建项目（`project_id` 用 kebab-case，如 `my-game-001`） |
| PATCH | `/api/projects/{id}` | 更新名称 / 目标地址 / 当前版本 |
| GET | `/api/keys` | 列出所有 Key（含最后使用时间） |
| POST | `/api/keys/agent` | 生成新 Agent Key（一个实例一个 Key） |
| PATCH | `/api/keys/{id}/toggle` | 启用 / 禁用 Agent Key（dev Key 自身不可禁用） |
| GET / PUT | `/api/config/site-gate` | 看板门禁凭据（仅浏览器看板用，与 API/Agent 无关） |

只读接口（任意 Key 可用）：`GET /api/projects`（含统计）、`GET /api/projects/{id}/summary`、
`GET .../bugs`（支持 `status`/`severity`/`q`/`limit`/`offset`/`format=markdown`）、`GET /api/bugs/{id}`。

## 4. 项目与版本管理约定

- 新项目接入：`POST /api/projects` 建项目 → 从看板或 `POST /api/keys/agent` 给该项目配测试实例 Key →
  把 `docs/AGENT_MANUAL.md`（替换 `<PROJECT_ID>` / `<KEY>`）发给测试 Agent
- **`current_version` 是版本事实源**：每次上线新版本记得 `PATCH` 更新——测试 Agent 报 Bug 时
  `found_version` 留空会自动取这个值，版本追溯全靠它
- 项目不做删除（防误删 Bug 证据）；换站改 `target_url`、改名走 `PATCH`

## 5. Key 管理纪律

- 一个测试实例一个 Key，按 `muse-worker-N` 命名——Bug 的发现者 / 复测者靠它追溯
- Key 泄露或实例下线：立即 `toggle` 禁用（不用删，禁用即失效）
- `dev_` Key 是最高权限：不要写进任何会外发的文件、提示词或日志
- 测试残留（`smoke-*`）可在看板禁用或忽略；正式 Key 列表保持干净

## 6. 给编码 Agent 的上下文打包

把单条 Bug 喂给编码模型时，取这个就够：

```bash
curl -s "https://bug.161808.xyz/api/bugs/<BUG_ID>?format=markdown" -H "X-API-Key: <DEV_KEY>"
```

返回内容已含：描述、复现步骤、预期 / 实际、截图链接、控制台日志、修复记录、
历史复测记录（每轮打回原因）。配合清单导出（`.../bugs?format=markdown`）可一次取一批。

## 7. 系统运维速查（编码 Agent 兼职运维时）

- 部署架构、服务器路径、systemd 与更新命令见 `deploy/README.md`
- 更新流程：本地改 `main.py` → tar 上传 → `systemctl restart agent-bug-mvp` → 跑
  `tests/smoke_test.py`（19 步）确认
- `tests/seed_demo.py` 是演示数据注入器，**禁止对生产使用**；`tests/dashboard_shot.py` 是 UI 截图自检
- 看板门禁口令只保护浏览器页面，与 API 无关；轮换方法见 `deploy/README.md`

## 8. 禁止事项

1. 不要代替测试 Agent 提交 Bug、认领或回传复测——角色隔离是闭环可信的基础
2. 不要把 `dev_` Key 写入仓库、日志、公开提示词
3. `status: fixed` 之前必须真实部署上线——写完代码就标 fixed 会让复测必然打回
4. 不要轻率 `closed`：测试 Agent 报的 Bug 确认非 Bug 才关，关闭不写原因属于不负责任
5. 改状态前先读 `verify_history` 与 `reopen_count`——打回过的 Bug 有历史教训
