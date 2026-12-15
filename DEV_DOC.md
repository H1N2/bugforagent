# AI Agent 游戏 Bug 与回归测试管理系统（MVP）开发文档与代码

## 一、 MVP 开发文档（`DEV_DOC.md`）

### 1. 系统定位与核心闭环

本系统是一个面向 AI Test Agent（如多个 Meta Muse 实例）与开发者的轻量级 Bug & 回归测试管理系统，按 `project_id` 隔离项目与缺陷数据（默认项目为 `lengong-905050`，对应目标 `https://lengong.905050.xyz`）。

* **状态流转**：

  * `open`（待修复）→ `in_progress`（修复中）→ `fixed`（已修复上线，系统自动转为 `pending_verify` 待复测）

  * `pending_verify`（待 Agent 复测）→ `verified`（复测通过，闭环）或 `reopened`（复测未通过，打回待修复，`reopen_count + 1`）

  * 任意状态可由开发者置为 `closed`（如非 Bug / 暂不修）。

### 2. 鉴权与 Key 设计

请求头统一携带 `X-API-Key`：

* **Developer Key（前缀 `dev_`）**：管理 Agent Key、创建项目、查看/筛选/导出 Bug、认领 Bug、标记已修复并上线、关闭 Bug。

* **Agent Key（前缀 `agt_`）**：支持多个并行实例（如 `muse-worker-1`、`muse-worker-2`），全局可用（通过请求路径或参数指定 `project_id`）；用于上传截图、提交 Bug、拉取 `pending_verify` 复测清单、提交复测结果。每次调用自动更新 `last_used_at` 并在 Bug/复测记录中留下 `agent_name`。

### 3. 数据表结构（SQLite：`bug_mvp.db`）

1. **`projects`**：`project_id`（PK）、`name`、`target_url`、`current_version`、`created_at`

2. **`api_keys`**：`id`（PK）、`key_value`（唯一）、`role`（`developer` / `agent`）、`name`、`is_active`、`created_at`、`last_used_at`

3. **`bugs`**：`id`（PK，如 `BUG-000001`）、`project_id`（FK）、`title`、`severity`（`blocker` / `major` / `minor`）、`status`、`fingerprint`、`description`、`repro_steps_json`、`expected`、`actual`、`screenshots_json`、`logs_json`、`found_version`、`fixed_in_version`、`fix_note`、`reporter_agent`、`verifier_agent`、`verify_note`、`occurrence_count`、`reopen_count`、`created_at`、`updated_at`

### 4. API 接口清单

| 方法 | 路径 | 鉴权 | 说明 | 
| ----- | ----- | ----- | ----- | 
| `GET` | `/api/agent-guide?project_id=xxx&api_key=agt_...` | 可选 | 返回给 Muse 的接入说明、状态机与 JSON 示例 | 
| `GET` | `/api/projects` | Dev / Agent | 列出所有项目 | 
| `POST` | `/api/projects` | Developer | 创建新项目 | 
| `POST` | `/api/upload` | Agent | 上传截图/附件，返回 `{"url": "/uploads/..."}` | 
| `POST` | `/api/projects/{project_id}/bugs` | Agent | 提交 Bug；若存在同 `project_id` 且状态为 `open`/`reopened`/`pending_verify` 的相同 `fingerprint`，则合并计次并追加证据 | 
| `GET` | `/api/projects/{project_id}/bugs` | Dev / Agent | 查询 Bug 列表（支持 `status`、`severity`、`q`、\`format=json | 
| `GET` | `/api/bugs/{bug_id}` | Dev / Agent | 查看单条 Bug 详情 | 
| `PATCH` | `/api/bugs/{bug_id}` | Developer | 更新状态（`in_progress` / `fixed` / `closed`）、`fixed_in_version`、`fix_note` | 
| `POST` | `/api/bugs/{bug_id}/verify` | Agent | 提交复测结果（`passed: bool`、`verify_note`、`screenshots`） | 
| `GET` | `/api/keys` | Developer | 查询所有 Key 列表 | 
| `POST` | `/api/keys/agent` | Developer | 新建一个 Agent Key | 
| `PATCH` | `/api/keys/{key_id}/toggle` | Developer | 启用/禁用指定 Agent Key | 

### 5. 本地启动与联调步骤

```
mkdir agent-bug-mvp && cd agent-bug-mvp
# 将下方 requirements.txt 与 main.py 保存到当前目录
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000 --reload

```

* 首次启动会在终端打印自动生成的 `Developer Key` 和两个 `Agent Key`，并默认创建项目 `lengong-905050`（`https://lengong.905050.xyz`）。

* 浏览器访问 `http://127.0.0.1:8000` 打开开发者看板，填入 `Developer Key` 即可管理 Bug 与多 Agent Key，并一键复制 Muse 接入指令。

## 二、 依赖清单（`requirements.txt`）

```
fastapi>=0.115.0
uvicorn>=0.30.0
python-multipart>=0.0.9

```

## 三、 服务端与单页看板完整代码（`main.py`）

````
import hashlib
import json
import os
import secrets
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("BUG_MVP_DB", BASE_DIR / "bug_mvp.db"))
UPLOAD_DIR = Path(os.environ.get("BUG_MVP_UPLOAD_DIR", BASE_DIR / "uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="AI Agent Game Bug & Regression MVP", version="0.1.0")
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                project_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                target_url TEXT NOT NULL,
                current_version TEXT NOT NULL DEFAULT 'v0.1.0',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS api_keys (
                id TEXT PRIMARY KEY,
                key_value TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL CHECK (role IN ('developer', 'agent')),
                name TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_used_at TEXT
            );

            CREATE TABLE IF NOT EXISTS bugs (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                title TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'major' CHECK (severity IN ('blocker', 'major', 'minor')),
                status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_progress', 'pending_verify', 'verified', 'reopened', 'closed')),
                fingerprint TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                repro_steps_json TEXT NOT NULL DEFAULT '[]',
                expected TEXT NOT NULL DEFAULT '',
                actual TEXT NOT NULL DEFAULT '',
                screenshots_json TEXT NOT NULL DEFAULT '[]',
                logs_json TEXT NOT NULL DEFAULT '[]',
                found_version TEXT NOT NULL DEFAULT '',
                fixed_in_version TEXT NOT NULL DEFAULT '',
                fix_note TEXT NOT NULL DEFAULT '',
                reporter_agent TEXT NOT NULL DEFAULT '',
                verifier_agent TEXT NOT NULL DEFAULT '',
                verify_note TEXT NOT NULL DEFAULT '',
                occurrence_count INTEGER NOT NULL DEFAULT 1,
                reopen_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_bugs_project_status ON bugs(project_id, status);
            CREATE INDEX IF NOT EXISTS idx_bugs_fingerprint ON bugs(project_id, fingerprint);
            """
        )

        # 默认项目：lengong.905050.xyz
        conn.execute(
            """
            INSERT OR IGNORE INTO projects (project_id, name, target_url, current_version, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("lengong-905050", "冷宫小游戏 (lengong)", "https://lengong.905050.xyz", "v1.0.0", now_iso()),
        )

        # 首次启动若无 Key，自动生成 1 个 Developer Key 与 2 个 Agent Key
        existing_keys = conn.execute("SELECT COUNT(*) AS cnt FROM api_keys").fetchone()["cnt"]
        if existing_keys == 0:
            seed_keys = [
                ("key_dev_default", f"dev_{secrets.token_urlsafe(18)}", "developer", "dev-main"),
                ("key_agt_1", f"agt_{secrets.token_urlsafe(18)}", "agent", "muse-worker-1"),
                ("key_agt_2", f"agt_{secrets.token_urlsafe(18)}", "agent", "muse-worker-2"),
            ]
            ts = now_iso()
            for kid, kval, role, kname in seed_keys:
                conn.execute(
                    """
                    INSERT INTO api_keys (id, key_value, role, name, is_active, created_at, last_used_at)
                    VALUES (?, ?, ?, ?, 1, ?, NULL)
                    """,
                    (kid, kval, role, kname, ts),
                )
            print("\n" + "=" * 64)
            print("[MVP 初始化完成] 已自动生成初始 API Keys（请妥善保存）：")
            for _, kval, role, kname in seed_keys:
                print(f"  - [{role:9s}] {kname:15s}: {kval}")
            print("  - 默认项目: lengong-905050 -> https://lengong.905050.xyz")
            print("=" * 64 + "\n")


@app.on_event("startup")
def on_startup() -> None:
    init_db()


# ==================== 鉴权依赖 ====================

class AuthPrincipal(BaseModel):
    id: str
    role: str
    name: str
    key_value: str


def get_principal(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> AuthPrincipal:
    token = x_api_key
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header")

    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, key_value, role, name, is_active FROM api_keys WHERE key_value = ?",
            (token,),
        ).fetchone()
        if not row or not row["is_active"]:
            raise HTTPException(status_code=403, detail="Invalid or inactive API Key")
        conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now_iso(), row["id"]))

    return AuthPrincipal(
        id=row["id"],
        role=row["role"],
        name=row["name"],
        key_value=row["key_value"],
    )


def require_developer(principal: AuthPrincipal = Depends(get_principal)) -> AuthPrincipal:
    if principal.role != "developer":
        raise HTTPException(status_code=403, detail="Developer API Key required")
    return principal


def require_agent(principal: AuthPrincipal = Depends(get_principal)) -> AuthPrincipal:
    if principal.role != "agent":
        raise HTTPException(status_code=403, detail="Agent API Key required")
    return principal


# ==================== 数据模型 ====================

class ProjectCreate(BaseModel):
    project_id: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(..., min_length=1, max_length=120)
    target_url: str = Field(..., min_length=4, max_length=300)
    current_version: str = Field(default="v1.0.0", max_length=64)


class BugCreate(BaseModel):
    title: str = Field(..., min_length=2, max_length=200)
    severity: str = Field(default="major", pattern=r"^(blocker|major|minor)$")
    fingerprint: Optional[str] = Field(default=None, max_length=128)
    description: str = Field(default="", max_length=5000)
    repro_steps: List[str] = Field(default_factory=list)
    expected: str = Field(default="", max_length=2000)
    actual: str = Field(default="", max_length=2000)
    screenshots: List[str] = Field(default_factory=list)
    logs: List[str] = Field(default_factory=list)
    found_version: str = Field(default="", max_length=64)


class BugPatch(BaseModel):
    status: Optional[str] = Field(default=None, pattern=r"^(open|in_progress|fixed|closed)$")
    fixed_in_version: Optional[str] = Field(default=None, max_length=64)
    fix_note: Optional[str] = Field(default=None, max_length=3000)


class BugVerify(BaseModel):
    passed: bool
    verify_note: str = Field(default="", max_length=3000)
    screenshots: List[str] = Field(default_factory=list)


class AgentKeyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)


def compute_fingerprint(project_id: str, payload: BugCreate) -> str:
    if payload.fingerprint and payload.fingerprint.strip():
        raw = f"{project_id}:{payload.fingerprint.strip()}"
    else:
        norm_title = " ".join(payload.title.strip().lower().split())
        first_log = payload.logs[0].strip().lower() if payload.logs else ""
        raw = f"{project_id}:{norm_title}:{first_log[:120]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def serialize_bug(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "title": row["title"],
        "severity": row["severity"],
        "status": row["status"],
        "fingerprint": row["fingerprint"],
        "description": row["description"],
        "repro_steps": json.loads(row["repro_steps_json"] or "[]"),
        "expected": row["expected"],
        "actual": row["actual"],
        "screenshots": json.loads(row["screenshots_json"] or "[]"),
        "logs": json.loads(row["logs_json"] or "[]"),
        "found_version": row["found_version"],
        "fixed_in_version": row["fixed_in_version"],
        "fix_note": row["fix_note"],
        "reporter_agent": row["reporter_agent"],
        "verifier_agent": row["verifier_agent"],
        "verify_note": row["verify_note"],
        "occurrence_count": row["occurrence_count"],
        "reopen_count": row["reopen_count"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def next_bug_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT COUNT(*) AS cnt FROM bugs").fetchone()
    seq = int(row["cnt"]) + 1
    while True:
        candidate = f"BUG-{seq:06d}"
        exists = conn.execute("SELECT 1 FROM bugs WHERE id = ?", (candidate,)).fetchone()
        if not exists:
            return candidate
        seq += 1


# ==================== Agent 接入指南 ====================

@app.get("/api/agent-guide", response_class=PlainTextResponse)
def agent_guide(
    request: Request,
    project_id: str = Query(default="lengong-905050"),
    agent_key: str = Query(default="<YOUR_AGENT_KEY>"),
) -> str:
    base_url = str(request.base_url).rstrip("/")
    with get_conn() as conn:
        proj = conn.execute(
            "SELECT project_id, name, target_url, current_version FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    target_url = proj["target_url"] if proj else "https://lengong.905050.xyz"
    proj_name = proj["name"] if proj else project_id

    return f"""# AI Test Agent 接入协议（项目：{proj_name} / `{project_id}`）

- 被测目标地址：`{target_url}`
- 服务端基址：`{base_url}`
- 鉴权请求头：`X-API-Key: {agent_key}`

## 1. 发现问题并提交 Bug
先可选上传截图（如有）：
```bash
curl -s -X POST "{base_url}/api/upload" \\
  -H "X-API-Key: {agent_key}" \\
  -F "file=@/path/to/screen.png"

````

再提交 Bug（相同 `fingerprint` 且未关闭的 Bug 会自动合并计次）：

```
curl -s -X POST "{base_url}/api/projects/{project_id}/bugs" \\
  -H "X-API-Key: {agent_key}" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "title": "进入关卡后点击按钮无响应",
    "severity": "major",
    "fingerprint": "stage1-start-btn-hang",
    "description": "在主界面点击开始游戏进入第一关后，点击操作按钮界面无变化。",
    "repro_steps": ["打开 {target_url}", "点击开始游戏", "点击主操作按钮"],
    "expected": "角色执行动作或进入下一状态",
    "actual": "画面无变化，控制台出现 TypeError",
    "screenshots": ["{base_url}/uploads/example.png"],
    "logs": ["TypeError: Cannot read properties of undefined"],
    "found_version": "v1.0.0"
  }}'

```

## 2. 拉取待回归验证任务（`status=pending_verify`）

当开发者修复并上线后，Bug 会进入 `pending_verify`。请定期拉取并复测：

```
curl -s "{base_url}/api/projects/{project_id}/bugs?status=pending_verify" \\
  -H "X-API-Key: {agent_key}"

```

## 3. 回传复测结论

复测完成后调用：

```
curl -s -X POST "{base_url}/api/bugs/<BUG_ID>/verify" \\
  -H "X-API-Key: {agent_key}" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "passed": true,
    "verify_note": "已按复现步骤连续测试 3 轮，问题不再出现",
    "screenshots": []
  }}'

```

* `passed: true` -> 状态变为 `verified`

* `passed: false` -> 状态变为 `reopened`，重新回到开发者待修复队列
  """

# ==================== 项目与 Key 管理 ====================

@app.get("/api/projects")
def list_projects(\_: AuthPrincipal = Depends(get_principal)) -> dict\[str, Any\]:
with get_conn() as conn:
rows = conn.execute(
"SELECT project_id, name, target_url, current_version, created_at FROM projects ORDER BY created_at DESC"
).fetchall()
return {"projects": \[dict(r) for r in rows\]}

@app.post("/api/projects", status_code=201)
def create_project(payload: ProjectCreate, \_: AuthPrincipal = Depends(require_developer)) -> dict\[str, Any\]:
with get_conn() as conn:
exists = conn.execute("SELECT 1 FROM projects WHERE project_id = ?", (payload.project_id,)).fetchone()
if exists:
raise HTTPException(status_code=409, detail="project_id already exists")
item = {
"project_id": payload.project_id,
"name": payload.name,
"target_url": payload.target_url,
"current_version": payload.current_version,
"created_at": now_iso(),
}
conn.execute(
"""
INSERT INTO projects (project_id, name, target_url, current_version, created_at)
VALUES (:project_id, :name, :target_url, :current_version, :created_at)
""",
item,
)
return {"project": item}

@app.get("/api/keys")
def list_keys(\_: AuthPrincipal = Depends(require_developer)) -> dict\[str, Any\]:
with get_conn() as conn:
rows = conn.execute(
"SELECT id, key_value, role, name, is_active, created_at, last_used_at FROM api_keys ORDER BY role ASC, created_at ASC"
).fetchall()
return {"keys": \[dict(r) for r in rows\]}

@app.post("/api/keys/agent", status_code=201)
def create_agent_key(payload: AgentKeyCreate, *: AuthPrincipal = Depends(require_developer)) -> dict\[str, Any\]:
item = {
"id": f"key_agt*{uuid.uuid4().hex\[:10\]}",
"key_value": f"agt\_{secrets.token_urlsafe(18)}",
"role": "agent",
"name": payload.name.strip(),
"is_active": 1,
"created_at": now_iso(),
"last_used_at": None,
}
with get_conn() as conn:
conn.execute(
"""
INSERT INTO api_keys (id, key_value, role, name, is_active, created_at, last_used_at)
VALUES (:id, :key_value, :role, :name, :is_active, :created_at, :last_used_at)
""",
item,
)
return {"key": item}

@app.patch("/api/keys/{key_id}/toggle")
def toggle_key(key_id: str, \_: AuthPrincipal = Depends(require_developer)) -> dict\[str, Any\]:
with get_conn() as conn:
row = conn.execute("SELECT id, role, is_active FROM api_keys WHERE id = ?", (key_id,)).fetchone()
if not row:
raise HTTPException(status_code=404, detail="Key not found")
if row\["role"\] == "developer":
raise HTTPException(status_code=400, detail="Developer key cannot be disabled via this endpoint")
new_active = 0 if row\["is_active"\] else 1
conn.execute("UPDATE api_keys SET is_active = ? WHERE id = ?", (new_active, key_id))
updated = conn.execute(
"SELECT id, key_value, role, name, is_active, created_at, last_used_at FROM api_keys WHERE id = ?",
(key_id,),
).fetchone()
return {"key": dict(updated)}

# ==================== 截图上传与 Bug 流转 ====================

@app.post("/api/upload", status_code=201)
async def upload_file(
request: Request,
file: UploadFile = File(...),
\_: AuthPrincipal = Depends(require_agent),
) -> dict\[str, str\]:
ext = Path(file.filename or "shot.png").suffix.lower()
if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".txt", ".log", ".json"}:
ext = ".png"
filename = f"{uuid.uuid4().hex}{ext}"
dest = UPLOAD_DIR / filename
content = await file.read()
dest.write_bytes(content)
rel_url = f"/uploads/{filename}"
full_url = f"{str(request.base_url).rstrip('/')}{rel_url}"
return {"filename": filename, "url": rel_url, "full_url": full_url}

@app.post("/api/projects/{project_id}/bugs", status_code=201)
def report_bug(
project_id: str,
payload: BugCreate,
agent: AuthPrincipal = Depends(require_agent),
) -> dict\[str, Any\]:
fp = compute_fingerprint(project_id, payload)
ts = now_iso()

```
with get_conn() as conn:
    proj = conn.execute("SELECT project_id FROM projects WHERE project_id = ?", (project_id,)).fetchone()
    if not proj:
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")

    # 相同 project_id + fingerprint 且处于活跃/待测状态的 Bug 自动合并
    dup = conn.execute(
        """
        SELECT * FROM bugs
        WHERE project_id = ? AND fingerprint = ?
          AND status IN ('open', 'in_progress', 'pending_verify', 'reopened')
        ORDER BY created_at DESC LIMIT 1
        """,
        (project_id, fp),
    ).fetchone()

    if dup:
        existing_shots = json.loads(dup["screenshots_json"] or "[]")
        merged_shots = list(dict.fromkeys(existing_shots + payload.screenshots))
        existing_logs = json.loads(dup["logs_json"] or "[]")
        merged_logs = list(dict.fromkeys(existing_logs + payload.logs))[-50:]
        extra_note = f"\n\n[重复命中 by {agent.name} @ {ts}] {payload.actual or payload.description}".strip()
        new_actual = (dup["actual"] + extra_note).strip()
        new_count = int(dup["occurrence_count"]) + 1

        conn.execute(
            """
            UPDATE bugs
            SET actual = ?, screenshots_json = ?, logs_json = ?,
                occurrence_count = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                new_actual,
                json.dumps(merged_shots, ensure_ascii=False),
                json.dumps(merged_logs, ensure_ascii=False),
                new_count,
                ts,
                dup["id"],
            ),
        )
        row = conn.execute("SELECT * FROM bugs WHERE id = ?", (dup["id"],)).fetchone()
        return {"deduplicated": True, "bug": serialize_bug(row)}

    bug_id = next_bug_id(conn)
    conn.execute(
        """
        INSERT INTO bugs (
            id, project_id, title, severity, status, fingerprint,
            description, repro_steps_json, expected, actual,
            screenshots_json, logs_json, found_version, fixed_in_version,
            fix_note, reporter_agent, verifier_agent, verify_note,
            occurrence_count, reopen_count, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, '', '', 1, 0, ?, ?)
        """,
        (
            bug_id,
            project_id,
            payload.title.strip(),
            payload.severity,
            fp,
            payload.description.strip(),
            json.dumps(payload.repro_steps, ensure_ascii=False),
            payload.expected.strip(),
            payload.actual.strip(),
            json.dumps(payload.screenshots, ensure_ascii=False),
            json.dumps(payload.logs, ensure_ascii=False),
            payload.found_version.strip(),
            agent.name,
            ts,
            ts,
        ),
    )
    row = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
return {"deduplicated": False, "bug": serialize_bug(row)}

```

@app.get("/api/projects/{project_id}/bugs")
def list_bugs(
project_id: str,
status: Optional\[str\] = Query(default=None, description="逗号分隔，如 open,reopened 或 pending_verify"),
severity: Optional\[str\] = Query(default=None),
q: Optional\[str\] = Query(default=None),
fmt: str = Query(default="json", alias="format"),
\_: AuthPrincipal = Depends(get_principal),
):
sql = "SELECT \* FROM bugs WHERE project_id = ?"
params: list\[Any\] = \[project_id\]

```
if status:
    statuses = [s.strip() for s in status.split(",") if s.strip()]
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        sql += f" AND status IN ({placeholders})"
        params.extend(statuses)

if severity:
    sql += " AND severity = ?"
    params.append(severity.strip())

if q and q.strip():
    like = f"%{q.strip()}%"
    sql += " AND (id LIKE ? OR title LIKE ? OR description LIKE ? OR actual LIKE ?)"
    params.extend([like, like, like, like])

sql += " ORDER BY CASE severity WHEN 'blocker' THEN 1 WHEN 'major' THEN 2 ELSE 3 END, updated_at DESC"

with get_conn() as conn:
    rows = conn.execute(sql, params).fetchall()

bugs = [serialize_bug(r) for r in rows]

if fmt.lower() == "markdown":
    lines = [f"# 项目 `{project_id}` Bug 清单（共 {len(bugs)} 条）\n"]
    for b in bugs:
        steps = "\n".join(f"  {i+1}. {s}" for i, s in enumerate(b["repro_steps"])) or "  （未提供）"
        logs = "\n".join(f"  - `{l}`" for l in b["logs"]) or "  （无）"
        lines.append(
            f"## [{b['id']}] [{b['severity'].upper()}] ({b['status']}) {b['title']}\n"
            f"- 发现 Agent：`{b['reporter_agent']}` | 命中次数：`{b['occurrence_count']}` | 打回次数：`{b['reopen_count']}`\n"
            f"- 复现步骤：\n{steps}\n"
            f"- 预期：{b['expected'] or '（未填）'}\n"
            f"- 实际：{b['actual'] or b['description'] or '（未填）'}\n"
            f"- 日志：\n{logs}\n"
        )
    return PlainTextResponse("\n".join(lines), media_type="text/markdown; charset=utf-8")

return {"project_id": project_id, "count": len(bugs), "bugs": bugs}

```

@app.get("/api/bugs/{bug_id}")
def get_bug(bug_id: str, \_: AuthPrincipal = Depends(get_principal)) -> dict\[str, Any\]:
with get_conn() as conn:
row = conn.execute("SELECT \* FROM bugs WHERE id = ?", (bug_id,)).fetchone()
if not row:
raise HTTPException(status_code=404, detail="Bug not found")
return {"bug": serialize_bug(row)}

@app.patch("/api/bugs/{bug_id}")
def update_bug(
bug_id: str,
payload: BugPatch,
\_: AuthPrincipal = Depends(require_developer),
) -> dict\[str, Any\]:
with get_conn() as conn:
row = conn.execute("SELECT \* FROM bugs WHERE id = ?", (bug_id,)).fetchone()
if not row:
raise HTTPException(status_code=404, detail="Bug not found")

```
    next_status = payload.status if payload.status else row["status"]
    # 开发者标记 fixed（已修复上线）后，自动流转为 pending_verify 等待 AI Agent 复测
    if next_status == "fixed":
        next_status = "pending_verify"

    fixed_ver = payload.fixed_in_version if payload.fixed_in_version is not None else row["fixed_in_version"]
    fix_note = payload.fix_note if payload.fix_note is not None else row["fix_note"]
    ts = now_iso()

    conn.execute(
        """
        UPDATE bugs
        SET status = ?, fixed_in_version = ?, fix_note = ?, updated_at = ?
        WHERE id = ?
        """,
        (next_status, fixed_ver, fix_note, ts, bug_id),
    )
    updated = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
return {"bug": serialize_bug(updated)}

```

@app.post("/api/bugs/{bug_id}/verify")
def verify_bug(
bug_id: str,
payload: BugVerify,
agent: AuthPrincipal = Depends(require_agent),
) -> dict\[str, Any\]:
with get_conn() as conn:
row = conn.execute("SELECT \* FROM bugs WHERE id = ?", (bug_id,)).fetchone()
if not row:
raise HTTPException(status_code=404, detail="Bug not found")

```
    ts = now_iso()
    existing_shots = json.loads(row["screenshots_json"] or "[]")
    merged_shots = list(dict.fromkeys(existing_shots + payload.screenshots))

    if payload.passed:
        new_status = "verified"
        new_reopen = int(row["reopen_count"])
    else:
        new_status = "reopened"
        new_reopen = int(row["reopen_count"]) + 1

    conn.execute(
        """
        UPDATE bugs
        SET status = ?, verifier_agent = ?, verify_note = ?,
            screenshots_json = ?, reopen_count = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            new_status,
            agent.name,
            payload.verify_note.strip(),
            json.dumps(merged_shots, ensure_ascii=False),
            new_reopen,
            ts,
            bug_id,
        ),
    )
    updated = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
return {"bug": serialize_bug(updated)}

```

# ==================== 单页开发者看板 ====================

DASHBOARD_HTML = """

```
<div class="card row" style="justify-content:space-between">
  <div class="row">
    <select id="statusFilter" onchange="loadBugs()">
      <option value="">全部状态</option>
      <option value="open,reopened">待修复 (open / reopened)</option>
      <option value="open">open</option>
      <option value="in_progress">in_progress</option>
      <option value="pending_verify">pending_verify (待复测)</option>
      <option value="reopened">reopened (复测打回)</option>
      <option value="verified">verified (已通过)</option>
      <option value="closed">closed</option>
    </select>
    <select id="severityFilter" onchange="loadBugs()">
      <option value="">全部级别</option>
      <option value="blocker">blocker</option>
      <option value="major">major</option>
      <option value="minor">minor</option>
    </select>
    <input id="searchInput" placeholder="搜索 ID / 标题 / 报错..." onkeydown="if(event.key==='Enter')loadBugs()" />
    <button onclick="loadBugs()">查询</button>
  </div>
  <div class="row">
    <button class="secondary" onclick="copyMarkdownList()">复制 Markdown 清单</button>
    <button class="success" onclick="copyAgentPrompt()">复制 Muse 接入指令</button>
  </div>
</div>

<div class="grid-2">
  <div id="bugList"></div>

  <div>
    <div class="card">
      <h3 style="margin:0 0 10px 0;font-size:14px">Agent API Keys 管理</h3>
      <div class="row" style="margin-bottom:10px">
        <input id="newAgentName" placeholder="如 muse-worker-3" style="flex:1" />
        <button onclick="createAgentKey()">生成 Key</button>
      </div>
      <div id="agentKeysBox" class="muted">需填入有效 Developer Key 查看/管理</div>
    </div>

    <div class="card">
      <h3 style="margin:0 0 8px 0;font-size:14px">Muse 接入提示词预览</h3>
      <pre id="promptPreview" style="max-height:280px"></pre>
    </div>
  </div>
</div>

```

```
  ${b.screenshots?.length ? `<div class="shots" style="margin-top:8px">${b.screenshots.map(u=>`<a href="${u}" target="_blank"><img src="${u}" /></a>`).join('')}</div>` : ''}
  ${b.fix_note || b.fixed_in_version ? `<div class="muted" style="margin-top:8px">修复记录: 版本 ${esc(b.fixed_in_version || '-')} | ${esc(b.fix_note || '')}</div>` : ''}
  ${b.verify_note ? `<div class="muted" style="margin-top:4px">复测记录 (${esc(b.verifier_agent || '')}): ${esc(b.verify_note)}</div>` : ''}
  <div class="row" style="margin-top:10px">
    <button class="secondary" onclick="patchBug('${b.id}', 'in_progress')">开始修复</button>
    <button class="success" onclick="markFixed('${b.id}')">已修复并上线（送复测）</button>
    <button class="secondary" onclick="patchBug('${b.id}', 'closed')">关闭</button>
  </div>
</div>

```

\`).join('');
}

async function patchBug(bugId, status, extra = {}) {
const res = await fetch(`${API}/api/bugs/${encodeURIComponent(bugId)}`, {
method: 'PATCH',
headers: authHeaders(),
body: JSON.stringify({ status, ...extra })
});
if (!res.ok) return alert('更新失败，请检查 Developer Key');
loadBugs();
}

function markFixed(bugId) {
const fixed_in_version = prompt('输入已上线的版本号（如 v1.0.1）:', 'v1.0.1') || '';
const fix_note = prompt('输入修复说明（可选）:', '') || '';
patchBug(bugId, 'fixed', { fixed_in_version, fix_note });
}

async function loadKeys() {
const box = document.getElementById('agentKeysBox');
const res = await fetch(`${API}/api/keys`, { headers: authHeaders() });
if (!res.ok) {
box.innerHTML = '需填入有效 Developer Key 管理 Agent Key';
return;
}
const data = await res.json();
const agents = (data.keys || \[\]).filter(k => k.role === 'agent');
box.innerHTML = agents.map(k => `<div style="padding:6px 0;border-top:1px solid var(--border)"> <div><strong>${esc(k.name)}</strong> <span class="muted">(${k.is_active ? '启用' : '已停用'})</span></div> <div style="font-family:monospace;font-size:12px;word-break:break-all;margin:3px 0">${k.key_value}</div> <button class="secondary" style="padding:3px 8px;font-size:11px" onclick="toggleKey('${k.id}')">${k.is_active ? '禁用' : '启用'}</button> </div>`).join('') || '暂无 Agent Key';
updatePromptPreview(agents\[0\]?.key_value);
}

async function createAgentKey() {
const name = document.getElementById('newAgentName').value.trim();
if (!name) return alert('请输入 Agent 名称');
const res = await fetch(`${API}/api/keys/agent`, {
method: 'POST',
headers: authHeaders(),
body: JSON.stringify({ name })
});
if (!res.ok) return alert('创建失败');
document.getElementById('newAgentName').value = '';
loadKeys();
}

async function toggleKey(keyId) {
await fetch(`${API}/api/keys/${encodeURIComponent(keyId)}/toggle`, {
method: 'PATCH',
headers: authHeaders()
});
loadKeys();
}

function buildAgentPrompt(sampleKey) {
const pid = document.getElementById('projectSelect').value || 'lengong-905050';
const k = sampleKey || '<你的\_AGENT_KEY>';
return \`你是测试 Agent（Meta Muse），请测试项目 ${pid} 并对接 Bug 管理服务（${location.origin}）。

1. 首次调用 GET ${location.origin}/api/agent-guide?project_id=${pid}&agent_key=\${k} 获取完整接口规范。

2. 测试目标站点时，若发现 Bug，先调 POST \${location.origin}/api/upload 上传截图，再调 POST ${location.origin}/api/projects/${pid}/bugs 提交结构化 Bug（Header: X-API-Key: \${k}）。

3. 定期调 GET ${location.origin}/api/projects/${pid}/bugs?status=pending_verify 拉取开发者已修复上线的 Bug 进行回归复测，并通过 POST \${location.origin}/api/bugs/<BUG_ID>/verify 回传 passed: true/false。\`;
   }

function updatePromptPreview(sampleKey) {
document.getElementById('promptPreview').textContent = buildAgentPrompt(sampleKey);
}

function copyAgentPrompt() {
navigator.clipboard.writeText(document.getElementById('promptPreview').textContent);
alert('已复制 Muse 接入指令');
}

function copyMarkdownList() {
const pid = document.getElementById('projectSelect').value || 'lengong-905050';
const lines = currentBugs.map(b => `- **[${b.id}]** (${b.severity}/${b.status}) ${b.title} — ${b.actual || b.description || ''}`);
navigator.clipboard.writeText(`# ${pid} Bug 清单\n\n` + lines.join('\\n'));
alert('已复制当前 Bug 清单');
}

function esc(s) {
return String(s ?? '').replace(/\[&<>"'\]/g, c => ({'&':'&','<':'<','>':'>','"':'"',"'":'''}\[c\]));
}

async function refreshAll() {
await loadProjects();
await Promise.all(\[loadBugs(), loadKeys()\]);
}

(() => {
const saved = localStorage.getItem('mvp_dev_key') || '';
if (saved) document.getElementById('devKeyInput').value = saved;
refreshAll();
})();

@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
return DASHBOARD_HTML

```

---

## 四、 后续可迭代方向

MVP 跑通后，建议按你的实际使用痛点逐步增强：
1. **Webhook / 消息推送**：当 Muse 提交 `blocker` Bug 或开发者标记 `fixed` 进入 `pending_verify` 时，推送到企业微信/Discord/Telegram 或回调外部调度器唤醒 Muse。
2. **修复任务打包**：把单条 Bug + 截图 + 复现步骤 + 历史打回记录一键打包为结构化修复上下文，方便喂给编码 Agent。
3. **审计日志（`bug_events` 表）**：记录每次状态变更、重复命中、复测打回的时间线，便于多 Agent 并发时的责任与版本溯源。

```