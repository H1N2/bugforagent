# AI Agent Bug & 回归测试管理系统（MVP）

面向 AI Test Agent（Meta Muse 等多实例）与开发者的轻量级 Bug 管理系统。
Agent 自动测试目标站点并提交结构化 Bug；开发者修复上线后，Bug 自动进入待复测队列；
Agent 回归复测并回传结果，形成闭环：

```
Agent 提交 Bug → 开发者修复上线 (fixed) → pending_verify
    ↑                                    ↓
reopened (复测打回)  ←  Agent 复测 → verified (闭环)
```

设计与需求溯源见 `DEV_DOC.md`（原始开发文档）。

## 快速启动

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

- 浏览器打开 `http://127.0.0.1:8000` 进入开发者看板。
- **首次启动自动建库**（SQLite `bug_mvp.db`），并在终端打印 1 个 Developer Key（`dev_`）和 2 个 Agent Key（`agt_`），请妥善保存。
- 默认项目 `lengong-905050`（`https://lengong.905050.xyz`），可用 `POST /api/projects` 增加新项目。

## 看板功能

- Developer Key 登录（保存在浏览器 localStorage），多项目切换
- Bug 列表：按状态 / 级别筛选、关键词搜索、统计概览
- 操作：开始修复（`in_progress`）、已修复并上线（`fixed` → 自动转 `pending_verify`）、关闭（`closed`）
- Agent Key 管理：生成 / 启用 / 禁用
- 一键复制 Muse 接入指令（提示词）与 Markdown 格式 Bug 清单

## Agent 接入

把看板上的"Muse 接入指令"提示词发给测试 Agent 即可；Agent 也可自行拉取完整协议：

```
GET {base_url}/api/agent-guide?project_id=<你的项目ID>&agent_key=agt_xxx
```

核心流程：`POST /api/upload` 上传截图 → `POST /api/projects/{id}/bugs` 提交 Bug →
定期 `GET .../bugs?status=pending_verify` 拉复测清单 → `POST /api/bugs/{id}/verify` 回传结果。

相同 `fingerprint`（显式指定，或按标题 + 首条日志自动计算）且未关闭的 Bug 会自动合并计次，并追加证据。

## API 速览

| 方法 | 路径 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/agent-guide` | 无 | Agent 接入协议（纯文本） |
| GET | `/api/projects` | 任意 Key | 项目列表（含各项目 Bug 统计） |
| POST | `/api/projects` | Developer | 创建项目 |
| PATCH | `/api/projects/{id}` | Developer | 更新名称 / 目标地址 / 当前版本 |
| GET | `/api/projects/{id}/summary` | 任意 Key | 状态统计 |
| POST | `/api/upload` | Agent | 上传截图/附件 |
| POST | `/api/projects/{id}/bugs` | Agent | 提交 Bug（自动去重合并） |
| GET | `/api/projects/{id}/bugs` | 任意 Key | 列表（`status`/`severity`/`q`/`format=markdown`；`limit`/`offset` 分页、`slim=1` 轻字段、`unclaimed=1`） |
| GET | `/api/bugs/{id}` | 任意 Key | Bug 详情（`format=markdown` 返回复测简报） |
| POST | `/api/bugs/{id}/claim` | Agent | 认领待复测任务（30 分钟租约，防多 Agent 重复复测） |
| PATCH | `/api/bugs/{id}` | Developer | 改状态 / 修复版本 / 修复说明 |
| POST | `/api/bugs/{id}/verify` | Agent | 复测结论（passed → verified/reopened） |
| GET | `/api/agent/tasks` | Agent | 我的工作队列（已认领 + 可认领 + 计数） |
| GET | `/api/keys` | Developer | Key 列表 |
| POST | `/api/keys/agent` | Developer | 生成 Agent Key |
| PATCH | `/api/keys/{id}/toggle` | Developer | 启用/禁用 Agent Key |

鉴权：请求头 `X-API-Key`（也接受 `Authorization: Bearer <key>`）。

## 角色文档

- **测试 Agent**（Muse 实例，`agt_` Key）：`docs/AGENT_MANUAL.md`——报 Bug、复测闭环
- **开发 Agent**（编码/运维代理，`dev_` Key）：`docs/DEV_AGENT_MANUAL.md`——修复工作流、项目与 Key 管理
- 两份均为可直接粘贴的占位符模板（`<PROJECT_ID>` / `<KEY>` / `<DEV_KEY>`）

## 多项目

所有数据按 `project_id` 隔离。看板右侧「项目」面板可新建项目、维护当前版本与目标地址；
Agent 提交 Bug 时若不填 `found_version`，自动带入项目 `current_version`（版本只由开发者维护）。
Agent Key 为全局身份，通过请求 URL 中的 `project_id` 决定写入哪个项目。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `BUG_MVP_DB` | `<目录>/bug_mvp.db` | SQLite 数据库路径 |
| `BUG_MVP_UPLOAD_DIR` | `<目录>/uploads` | 截图/附件目录 |

## 部署

已部署到 RackNerd VPS：**https://bug.161808.xyz**（systemd 常驻 + nginx SNI 分流 + Caddy TLS 终结），
部署架构与运维命令见 `deploy/README.md`。本地开发运行方式：

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

## 开发与测试

```powershell
# 端到端冒烟测试（提交/去重/修复/复测闭环，10 项断言）
.venv\Scripts\python tests\smoke_test.py --base http://127.0.0.1:8000 --dev-key <DEV> --agent-key <AGT>

# 注入演示数据（覆盖各状态，用于 UI 预览/演示）
.venv\Scripts\python tests\seed_demo.py --dev-key <DEV> --agent-key <AGT> --with-screenshot

# 看板截图自检（亮/暗 + 移动端宽度，需 playwright）
.venv\Scripts\python tests\dashboard_shot.py --dev-key <DEV>
```

## 后续迭代方向

见 `DEV_DOC.md` 第四节：Webhook 推送、修复任务打包、`bug_events` 审计日志。
