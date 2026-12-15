"""AI Agent 游戏 Bug 与回归测试管理系统（MVP）。

单文件 FastAPI 服务：SQLite 存储 + 单页开发者看板 + Agent HTTP 接口。
设计文档见 DEV_DOC.md；首次启动自动建库并打印 API Keys。

启动：
    uvicorn main:app --host 0.0.0.0 --port 8000 [--reload]
"""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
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

DEFAULT_PROJECT_ID = "lengong-905050"
MAX_VERIFY_HISTORY = 100
MAX_MERGED_LOGS = 50
CLAIM_LEASE_MINUTES = 30          # 复测认领租约：租约内他人不可认领/复测
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 200

app = FastAPI(title="AI Agent Game Bug & Regression MVP", version="0.2.0")
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    return conn


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition};")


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
                verify_history_json TEXT NOT NULL DEFAULT '[]',
                claimed_by TEXT NOT NULL DEFAULT '',
                claimed_at TEXT,
                occurrence_count INTEGER NOT NULL DEFAULT 1,
                reopen_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_bugs_project_status ON bugs(project_id, status);
            CREATE INDEX IF NOT EXISTS idx_bugs_fingerprint ON bugs(project_id, fingerprint);

            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

        # 兼容旧库自动补齐新增列
        ensure_column(conn, "bugs", "verify_history_json", "TEXT NOT NULL DEFAULT '[]'")
        ensure_column(conn, "bugs", "claimed_by", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "bugs", "claimed_at", "TEXT")

        # 默认项目：lengong.905050.xyz
        conn.execute(
            """
            INSERT OR IGNORE INTO projects (project_id, name, target_url, current_version, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (DEFAULT_PROJECT_ID, "冷宫小游戏 (lengong)", "https://lengong.905050.xyz", "v1.0.0", now_iso()),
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
            print(f"  - 默认项目: {DEFAULT_PROJECT_ID} -> https://lengong.905050.xyz")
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


class ProjectPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    target_url: Optional[str] = Field(default=None, min_length=4, max_length=300)
    current_version: Optional[str] = Field(default=None, max_length=64)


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


class SiteGateConfig(BaseModel):
    user: str = Field(default="", max_length=80)
    password: str = Field(default="", max_length=120)


def compute_fingerprint(project_id: str, payload: BugCreate) -> str:
    if payload.fingerprint and payload.fingerprint.strip():
        raw = f"{project_id}:{payload.fingerprint.strip()}"
    else:
        norm_title = " ".join(payload.title.strip().lower().split())
        first_log = payload.logs[0].strip().lower() if payload.logs else ""
        raw = f"{project_id}:{norm_title}:{first_log[:120]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def serialize_bug(row: sqlite3.Row) -> dict[str, Any]:
    raw_hist = row["verify_history_json"] if "verify_history_json" in row.keys() else "[]"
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
        "verify_history": json.loads(raw_hist or "[]"),
        "claimed_by": (row["claimed_by"] or "") if "claimed_by" in row.keys() else "",
        "claimed_at": row["claimed_at"] if "claimed_at" in row.keys() else None,
        "occurrence_count": row["occurrence_count"],
        "reopen_count": row["reopen_count"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def serialize_bug_slim(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "title": row["title"],
        "severity": row["severity"],
        "status": row["status"],
        "occurrence_count": row["occurrence_count"],
        "reopen_count": row["reopen_count"],
        "found_version": row["found_version"],
        "fixed_in_version": row["fixed_in_version"],
        "fix_note": row["fix_note"],
        "reporter_agent": row["reporter_agent"],
        "claimed_by": (row["claimed_by"] or "") if "claimed_by" in keys else "",
        "claimed_at": row["claimed_at"] if "claimed_at" in keys else None,
        "updated_at": row["updated_at"],
    }


def claim_is_active(claimed_at: Optional[str], now: datetime) -> bool:
    """认领租约是否仍有效。"""
    if not claimed_at:
        return False
    try:
        claimed_dt = datetime.fromisoformat(str(claimed_at))
    except ValueError:
        return False
    if claimed_dt.tzinfo is None:
        claimed_dt = claimed_dt.replace(tzinfo=timezone.utc)
    return (now - claimed_dt) <= timedelta(minutes=CLAIM_LEASE_MINUTES)


def next_bug_id(conn: sqlite3.Connection) -> str:
    rows = conn.execute("SELECT id FROM bugs").fetchall()
    max_num = 0
    for r in rows:
        m = re.fullmatch(r"BUG-(\d+)", r["id"] or "")
        if m:
            val = int(m.group(1))
            if val > max_num:
                max_num = val
    return f"BUG-{max_num + 1:06d}"


def build_summary(conn: sqlite3.Connection, project_id: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM bugs WHERE project_id = ? GROUP BY status",
        (project_id,),
    ).fetchall()
    counts = {r["status"]: int(r["cnt"]) for r in rows}
    to_fix = counts.get("open", 0) + counts.get("reopened", 0)
    return {
        "to_fix": to_fix,
        "open": counts.get("open", 0),
        "reopened": counts.get("reopened", 0),
        "in_progress": counts.get("in_progress", 0),
        "pending_verify": counts.get("pending_verify", 0),
        "verified": counts.get("verified", 0),
        "closed": counts.get("closed", 0),
        "total": sum(counts.values()),
    }


def format_bug_markdown(b: dict[str, Any]) -> str:
    steps = "\n".join(f"  {i+1}. {s}" for i, s in enumerate(b["repro_steps"])) or "  （未提供）"
    logs = "\n".join(f"  - `{l}`" for l in b["logs"]) or "  （无）"
    shots = "\n".join(f"  - {u}" for u in b["screenshots"]) or "  （无）"
    hist_lines = []
    for h in b.get("verify_history") or []:
        verdict = "通过" if h.get("passed") else "打回"
        hist_lines.append(f"  - [{h.get('at', '')}] {h.get('agent', '')} -> {verdict}：{h.get('note', '')}")
    hist_block = "\n".join(hist_lines) if hist_lines else "  （无）"

    reopen_alert = ""
    if int(b.get("reopen_count") or 0) > 0:
        reopen_alert = f"\n- **复测打回提醒**：已打回 `{b['reopen_count']}` 次，请重点排查上次修复遗漏或回归问题。"

    return (
        f"## [{b['id']}] [{b['severity'].upper()}] ({b['status']}) {b['title']}\n"
        f"- 发现 Agent：`{b['reporter_agent'] or '-'}` | 命中次数：`{b['occurrence_count']}` | 打回次数：`{b['reopen_count']}` | 上报版本：`{b['found_version'] or '-'}`{reopen_alert}\n"
        f"- 描述：{b['description'] or '（未填）'}\n"
        f"- 复现步骤：\n{steps}\n"
        f"- 预期表现：{b['expected'] or '（未填）'}\n"
        f"- 实际表现：{b['actual'] or '（未填）'}\n"
        f"- 截图链接：\n{shots}\n"
        f"- 控制台/网络日志：\n{logs}\n"
        f"- 历史复测记录：\n{hist_block}\n"
    )


# ==================== Agent 接入指南 ====================

def fetch_project(conn: sqlite3.Connection, project_id: Optional[str]) -> Optional[sqlite3.Row]:
    """显式指定 project_id 时按 ID 查（不存在返回 None）；未指定时回退到最早创建的项目。"""
    if project_id:
        return conn.execute(
            "SELECT project_id, name, target_url, current_version FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    return conn.execute(
        "SELECT project_id, name, target_url, current_version FROM projects ORDER BY created_at ASC LIMIT 1"
    ).fetchone()


@app.get("/api/agent-guide", response_class=PlainTextResponse)
def agent_guide(
    request: Request,
    project_id: Optional[str] = Query(default=None),
    agent_key: str = Query(default="<YOUR_AGENT_KEY>"),
) -> str:
    base_url = str(request.base_url).rstrip("/")
    with get_conn() as conn:
        proj = fetch_project(conn, project_id)
    if proj is None:
        if project_id:
            return f"# 项目 `{project_id}` 不存在\n\n请开发者先用 POST /api/projects 创建，或检查 project_id 拼写。\n"
        return "还没有任何项目。请开发者先用 POST /api/projects 创建项目，再把 project_id 传入本接口。\n"
    project_id = proj["project_id"]
    target_url = proj["target_url"]
    proj_name = proj["name"]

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
```

再提交 Bug（相同 `fingerprint` 且未关闭的 Bug 会自动合并计次）：

```bash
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
    "screenshots": [],
    "logs": ["TypeError: Cannot read properties of undefined"],
    "found_version": "v1.0.0"
  }}'
```

## 2. 拉取待回归验证任务并认领（多 Agent 防重复）

推荐用工作队列接口，一次拿到"已认给我的 + 可认领的"：

```bash
curl -s "{base_url}/api/agent/tasks?project_id={project_id}" \\
  -H "X-API-Key: {agent_key}"
```

也可按状态拉列表（支持 `limit`/`offset` 分页；`unclaimed=1` 只看可认领的；`slim=1` 轻量字段省上下文）：

```bash
curl -s "{base_url}/api/projects/{project_id}/bugs?status=pending_verify&unclaimed=1&limit=20" \\
  -H "X-API-Key: {agent_key}"
```

复测前先认领（30 分钟租约内独占，防止多个 Agent 重复复测同一条；重复调用 = 续租）：

```bash
curl -s -X POST "{base_url}/api/bugs/<BUG_ID>/claim" \\
  -H "X-API-Key: {agent_key}"
```

复测简报（复现步骤 + 修复说明 + 历史打回记录，Markdown 格式照做即可）：

```bash
curl -s "{base_url}/api/bugs/<BUG_ID>?format=markdown" \\
  -H "X-API-Key: {agent_key}"
```

## 3. 回传复测结论

复测完成后调用：

```bash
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
* 仅 `pending_verify` 状态可回传；该 Bug 被其他 Agent 租约内认领时会被 409 拒绝，先 claim 再复测
"""


# ==================== 项目与 Key 管理 ====================

@app.get("/api/projects")
def list_projects(_: AuthPrincipal = Depends(get_principal)) -> dict[str, Any]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT project_id, name, target_url, current_version, created_at FROM projects ORDER BY created_at DESC"
        ).fetchall()
        stat_rows = conn.execute(
            "SELECT project_id, status, COUNT(*) AS cnt FROM bugs GROUP BY project_id, status"
        ).fetchall()

    stats: dict[str, dict[str, int]] = {}
    for r in stat_rows:
        s = stats.setdefault(r["project_id"], {"to_fix": 0, "pending_verify": 0, "total": 0})
        cnt = int(r["cnt"])
        s["total"] += cnt
        if r["status"] in ("open", "reopened"):
            s["to_fix"] += cnt
        elif r["status"] == "pending_verify":
            s["pending_verify"] += cnt

    projects = []
    for r in rows:
        item = dict(r)
        st = stats.get(r["project_id"], {})
        item["to_fix"] = st.get("to_fix", 0)
        item["pending_verify"] = st.get("pending_verify", 0)
        item["bug_total"] = st.get("total", 0)
        projects.append(item)
    return {"projects": projects}


@app.post("/api/projects", status_code=201)
def create_project(payload: ProjectCreate, _: AuthPrincipal = Depends(require_developer)) -> dict[str, Any]:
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


@app.patch("/api/projects/{project_id}")
def update_project(
    project_id: str,
    payload: ProjectPatch,
    _: AuthPrincipal = Depends(require_developer),
) -> dict[str, Any]:
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    if not fields:
        raise HTTPException(status_code=422, detail="No fields to update")
    with get_conn() as conn:
        row = conn.execute("SELECT project_id FROM projects WHERE project_id = ?", (project_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        sets = ", ".join(f"{k} = :{k}" for k in fields)
        conn.execute(f"UPDATE projects SET {sets} WHERE project_id = :__pid", {**fields, "__pid": project_id})
        updated = conn.execute(
            "SELECT project_id, name, target_url, current_version, created_at FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    return {"project": dict(updated)}


@app.get("/api/projects/{project_id}/summary")
def project_summary(project_id: str, _: AuthPrincipal = Depends(get_principal)) -> dict[str, Any]:
    with get_conn() as conn:
        proj = conn.execute("SELECT project_id FROM projects WHERE project_id = ?", (project_id,)).fetchone()
        if not proj:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        return {"project_id": project_id, "summary": build_summary(conn, project_id)}


@app.get("/api/keys")
def list_keys(_: AuthPrincipal = Depends(require_developer)) -> dict[str, Any]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, key_value, role, name, is_active, created_at, last_used_at FROM api_keys ORDER BY role ASC, created_at ASC"
        ).fetchall()
    return {"keys": [dict(r) for r in rows]}


@app.post("/api/keys/agent", status_code=201)
def create_agent_key(payload: AgentKeyCreate, _: AuthPrincipal = Depends(require_developer)) -> dict[str, Any]:
    item = {
        "id": f"key_agt_{uuid.uuid4().hex[:10]}",
        "key_value": f"agt_{secrets.token_urlsafe(18)}",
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
def toggle_key(key_id: str, _: AuthPrincipal = Depends(require_developer)) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT id, role, is_active FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Key not found")
        if row["role"] == "developer":
            raise HTTPException(status_code=400, detail="Developer key cannot be disabled via this endpoint")
        new_active = 0 if row["is_active"] else 1
        conn.execute("UPDATE api_keys SET is_active = ? WHERE id = ?", (new_active, key_id))
        updated = conn.execute(
            "SELECT id, key_value, role, name, is_active, created_at, last_used_at FROM api_keys WHERE id = ?",
            (key_id,),
        ).fetchone()
    return {"key": dict(updated)}


@app.get("/api/config/site-gate")
def get_site_gate(_: AuthPrincipal = Depends(require_developer)) -> dict[str, Any]:
    """站点 Basic Auth 门禁凭据（仅供开发者查看，接入指令自动携带）。"""
    with get_conn() as conn:
        rows = {r["key"]: r["value"] for r in conn.execute(
            "SELECT key, value FROM config WHERE key IN ('basic_auth_user', 'basic_auth_password')"
        ).fetchall()}
    configured = bool(rows.get("basic_auth_user") and rows.get("basic_auth_password"))
    return {"configured": configured, "user": rows.get("basic_auth_user", ""), "password": rows.get("basic_auth_password", "")}


@app.put("/api/config/site-gate")
def set_site_gate(payload: SiteGateConfig, _: AuthPrincipal = Depends(require_developer)) -> dict[str, Any]:
    user, password = payload.user.strip(), payload.password
    with get_conn() as conn:
        if user and password:
            for k, v in (("basic_auth_user", user), ("basic_auth_password", password)):
                conn.execute(
                    "INSERT INTO config (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, v),
                )
            return {"configured": True, "user": user}
        # 置空即清除配置
        conn.execute("DELETE FROM config WHERE key IN ('basic_auth_user', 'basic_auth_password')")
    return {"configured": False}


# ==================== 截图上传与 Bug 流转 ====================

@app.post("/api/upload", status_code=201)
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    _: AuthPrincipal = Depends(require_agent),
) -> dict[str, str]:
    ext = Path(file.filename or "").suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".txt", ".log", ".json"}:
        raise HTTPException(
            status_code=422,
            detail=f"不支持的文件类型 '{ext or '(无后缀)'}'，允许：png / jpg / jpeg / webp / gif / txt / log / json",
        )
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件超过 10MB 上限，请压缩后重传")
    filename = f"{uuid.uuid4().hex}{ext}"
    dest = UPLOAD_DIR / filename
    dest.write_bytes(content)
    rel_url = f"/uploads/{filename}"
    full_url = f"{str(request.base_url).rstrip('/')}{rel_url}"
    return {"filename": filename, "url": rel_url, "full_url": full_url}


@app.post("/api/projects/{project_id}/bugs", status_code=201)
def report_bug(
    project_id: str,
    payload: BugCreate,
    agent: AuthPrincipal = Depends(require_agent),
) -> dict[str, Any]:
    fp = compute_fingerprint(project_id, payload)
    ts = now_iso()

    with get_conn() as conn:
        proj = conn.execute(
            "SELECT project_id, current_version FROM projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        if not proj:
            raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        # found_version 留空时自动取项目当前版本——版本由开发者维护
        found_version = payload.found_version.strip() or (proj["current_version"] or "")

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
            merged_logs = (list(dict.fromkeys(existing_logs + payload.logs)))[-MAX_MERGED_LOGS:]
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
            return {
                "deduplicated": True,
                "hint": f"已合并到 {dup['id']}（第 {new_count} 次命中），无需重复提交；确属新问题请更换 fingerprint",
                "bug": serialize_bug(row),
            }

        bug_id = next_bug_id(conn)
        conn.execute(
            """
            INSERT INTO bugs (
                id, project_id, title, severity, status, fingerprint,
                description, repro_steps_json, expected, actual,
                screenshots_json, logs_json, found_version, fixed_in_version,
                fix_note, reporter_agent, verifier_agent, verify_note,
                verify_history_json, occurrence_count, reopen_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, '', '', '[]', 1, 0, ?, ?)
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
                found_version,
                agent.name,
                ts,
                ts,
            ),
        )
        row = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
    return {"deduplicated": False, "bug": serialize_bug(row)}


@app.get("/api/projects/{project_id}/bugs")
def list_bugs(
    project_id: str,
    status: Optional[str] = Query(default=None, description="逗号分隔，如 open,reopened 或 pending_verify"),
    severity: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    fmt: str = Query(default="json", alias="format"),
    unclaimed: bool = Query(default=False, description="只看无人认领或租约已过期的待复测 Bug"),
    slim: bool = Query(default=False, description="轻量字段，省 Agent 上下文"),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    offset: int = Query(default=0, ge=0),
    _: AuthPrincipal = Depends(get_principal),
):
    conditions: list[str] = []
    params: list[Any] = []

    if unclaimed:
        # unclaimed=1 隐含 status=pending_verify，并排除他人租约内的认领
        conditions.append("status = 'pending_verify'")
        lease_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=CLAIM_LEASE_MINUTES)).isoformat()
        conditions.append("(claimed_by = '' OR claimed_by IS NULL OR claimed_at IS NULL OR claimed_at <= ?)")
        params.append(lease_cutoff)
    elif status:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        if statuses:
            conditions.append("status IN (" + ",".join("?" for _ in statuses) + ")")
            params.extend(statuses)

    if severity:
        conditions.append("severity = ?")
        params.append(severity.strip())

    if q and q.strip():
        like = f"%{q.strip()}%"
        conditions.append("(id LIKE ? OR title LIKE ? OR description LIKE ? OR actual LIKE ?)")
        params.extend([like, like, like, like])

    where = " AND ".join(conditions) if conditions else "1=1"
    order = "ORDER BY CASE severity WHEN 'blocker' THEN 1 WHEN 'major' THEN 2 ELSE 3 END, updated_at DESC"

    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM bugs WHERE project_id = ? AND {where}",
            [project_id, *params],
        ).fetchone()["cnt"]
        rows = conn.execute(
            f"SELECT * FROM bugs WHERE project_id = ? AND {where} {order} LIMIT ? OFFSET ?",
            [project_id, *params, limit, offset],
        ).fetchall()

    if fmt.lower() == "markdown":
        bugs = [serialize_bug(r) for r in rows]  # markdown 导出需要完整字段
        lines = [f"# 项目 `{project_id}` Bug 清单（第 {offset + 1}-{offset + len(bugs)} 条 / 共 {total} 条）\n"]
        lines.extend(format_bug_markdown(b) for b in bugs)
        return PlainTextResponse("\n".join(lines), media_type="text/markdown; charset=utf-8")

    bugs = [serialize_bug_slim(r) if slim else serialize_bug(r) for r in rows]
    return {
        "project_id": project_id,
        "count": len(bugs),
        "total": total,
        "limit": limit,
        "offset": offset,
        "bugs": bugs,
    }


@app.get("/api/bugs/{bug_id}")
def get_bug(
    bug_id: str,
    fmt: str = Query(default="json", alias="format"),
    _: AuthPrincipal = Depends(get_principal),
):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Bug not found")
    if fmt.lower() == "markdown":
        header = (
            f"# 复测简报 {bug_id}\n\n"
            "按以下复现步骤重放，完成后 POST /api/bugs/{id}/verify 回传 passed: true/false。\n\n"
        )
        return PlainTextResponse(header + format_bug_markdown(serialize_bug(row)), media_type="text/markdown; charset=utf-8")
    return {"bug": serialize_bug(row)}


@app.patch("/api/bugs/{bug_id}")
def update_bug(
    bug_id: str,
    payload: BugPatch,
    _: AuthPrincipal = Depends(require_developer),
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Bug not found")

        next_status = payload.status if payload.status else row["status"]
        # 开发者标记 fixed（已修复上线）后，自动流转为 pending_verify 等待 AI Agent 复测
        if next_status == "fixed":
            next_status = "pending_verify"
        # 状态由开发者变更（离开或进入 pending_verify）都视为新任务，清空上一轮认领
        conn.execute("UPDATE bugs SET claimed_by = '', claimed_at = NULL WHERE id = ?", (bug_id,))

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


@app.post("/api/bugs/{bug_id}/claim")
def claim_bug(bug_id: str, agent: AuthPrincipal = Depends(require_agent)) -> dict[str, Any]:
    """认领待复测任务：租约内独占，防止多个 Agent 重复复测同一条；重复调用 = 续租。"""
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Bug not found")
        if row["status"] != "pending_verify":
            raise HTTPException(
                status_code=409,
                detail=f"仅 pending_verify 状态可认领，当前为 {row['status']}",
            )
        claimed_by = (row["claimed_by"] or "") if "claimed_by" in row.keys() else ""
        if claimed_by and claimed_by != agent.name and claim_is_active(row["claimed_at"], now):
            raise HTTPException(
                status_code=409,
                detail=f"已被 {claimed_by} 认领（租约 {CLAIM_LEASE_MINUTES} 分钟内），请先处理其他任务",
            )
        conn.execute(
            "UPDATE bugs SET claimed_by = ?, claimed_at = ?, updated_at = ? WHERE id = ?",
            (agent.name, now_iso(), now_iso(), bug_id),
        )
        updated = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
    return {"bug": serialize_bug(updated)}


@app.post("/api/bugs/{bug_id}/verify")
def verify_bug(
    bug_id: str,
    payload: BugVerify,
    agent: AuthPrincipal = Depends(require_agent),
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Bug not found")
        if row["status"] != "pending_verify":
            raise HTTPException(
                status_code=409,
                detail=f"仅 pending_verify 状态可回传复测结论，当前为 {row['status']}；如需重新复测请开发者先标记 fixed",
            )
        claimed_by = (row["claimed_by"] or "") if "claimed_by" in row.keys() else ""
        if claimed_by and claimed_by != agent.name and claim_is_active(row["claimed_at"], now):
            raise HTTPException(
                status_code=409,
                detail=f"该 Bug 已被 {claimed_by} 认领（租约内），请先 POST /api/bugs/{bug_id}/claim 认领再复测",
            )

        ts = now_iso()
        existing_shots = json.loads(row["screenshots_json"] or "[]")
        merged_shots = list(dict.fromkeys(existing_shots + payload.screenshots))

        hist = json.loads(row["verify_history_json"] or "[]")
        hist.append(
            {
                "at": ts,
                "agent": agent.name,
                "passed": bool(payload.passed),
                "note": payload.verify_note.strip(),
            }
        )
        hist = hist[-MAX_VERIFY_HISTORY:]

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
                screenshots_json = ?, verify_history_json = ?,
                claimed_by = '', claimed_at = NULL,
                reopen_count = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                new_status,
                agent.name,
                payload.verify_note.strip(),
                json.dumps(merged_shots, ensure_ascii=False),
                json.dumps(hist, ensure_ascii=False),
                new_reopen,
                ts,
                bug_id,
            ),
        )
        updated = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
    return {"bug": serialize_bug(updated)}


# ==================== Agent 任务队列 ====================

@app.get("/api/agent/tasks")
def agent_tasks(
    agent: AuthPrincipal = Depends(require_agent),
    project_id: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=MAX_PAGE_LIMIT),
) -> dict[str, Any]:
    """Agent 一次调用拿到自己的复测工作队列：已认领的 + 可认领的。"""
    lease_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=CLAIM_LEASE_MINUTES)).isoformat()
    free_cond = "(claimed_by = '' OR claimed_by IS NULL OR claimed_at IS NULL OR claimed_at <= :cutoff)"
    scope = "FROM bugs WHERE status = 'pending_verify'"
    params: dict[str, Any] = {}
    if project_id:
        scope += " AND project_id = :pid"
        params["pid"] = project_id

    with get_conn() as conn:
        if project_id:
            proj = conn.execute("SELECT project_id FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not proj:
                raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found")
        claimed = conn.execute(
            f"SELECT * {scope} AND claimed_by = :agent ORDER BY claimed_at DESC LIMIT :limit",
            {**params, "agent": agent.name, "limit": limit},
        ).fetchall()
        available = conn.execute(
            f"SELECT * {scope} AND {free_cond} ORDER BY updated_at DESC LIMIT :limit",
            {**params, "cutoff": lease_cutoff, "limit": limit},
        ).fetchall()
        cnt_total = conn.execute(f"SELECT COUNT(*) AS c {scope}", params).fetchone()["c"]
        cnt_mine = conn.execute(
            f"SELECT COUNT(*) AS c {scope} AND claimed_by = :agent",
            {**params, "agent": agent.name},
        ).fetchone()["c"]
        cnt_avail = conn.execute(
            f"SELECT COUNT(*) AS c {scope} AND {free_cond}",
            {**params, "cutoff": lease_cutoff},
        ).fetchone()["c"]

    return {
        "agent": agent.name,
        "project_id": project_id,
        "lease_minutes": CLAIM_LEASE_MINUTES,
        "counts": {"pending_verify": cnt_total, "claimed_by_me": cnt_mine, "available": cnt_avail},
        "claimed": [serialize_bug(r) for r in claimed],
        "available": [serialize_bug_slim(r) for r in available],
        "next_step": (
            "对 available 中的 Bug：POST /api/bugs/{id}/claim 认领 → "
            "GET /api/bugs/{id}?format=markdown 看复测简报 → 按步骤重放 → "
            "POST /api/bugs/{id}/verify 回传结论。"
        ),
    }


# ==================== 单页开发者看板 ====================

_COMMON_CSS = r"""<style>
:root {
  --bg: #f2f4f7; --surface: #ffffff; --surface-2: #f6f8fa;
  --border: #dfe4ea; --border-strong: #c9d0d9;
  --ink: #1c222e; --ink-2: #5b6572; --ink-3: #76808c;
  --accent: #2456c6; --accent-ink: #ffffff;
  --danger: #c62839; --ok: #1f7a3d; --warn: #b26b00;
  --open-bg: #fcebed;   --open-ink: #a32031;
  --wip-bg: #fcf3e2;    --wip-ink: #8f5600;
  --verify-bg: #e9f0fd; --verify-ink: #1e49a8;
  --done-bg: #e8f5ec;   --done-ink: #1f7a3d;
  --closed-bg: #eaedf1; --closed-ink: #5b6572;
  --mono: "Cascadia Code", Consolas, "SFMono-Regular", Menlo, monospace;
  --sans: "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, -apple-system, sans-serif;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #10131a; --surface: #171c26; --surface-2: #1d2330;
    --border: #2a3140; --border-strong: #3a4354;
    --ink: #e4e8ef; --ink-2: #9ba5b4; --ink-3: #7d8794;
    --accent: #6c97f2; --accent-ink: #0c1220;
    --open-bg: #3a2126;   --open-ink: #f2a0ab;
    --wip-bg: #382c17;    --wip-ink: #e5b267;
    --verify-bg: #1c2a47; --verify-ink: #9db9f0;
    --done-bg: #1c3325;   --done-ink: #86c79b;
    --closed-bg: #232936; --closed-ink: #9ba5b4;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink); font: 14px/1.55 var(--sans); }
.wrap { max-width: 1280px; margin: 0 auto; padding: 18px 16px 56px; }
a { color: var(--accent); }

/* 顶栏 */
.topbar { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; padding: 10px 14px; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; }
.brand { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; margin-right: auto; }
.brand h1 { font-size: 16px; margin: 0; }
.brand .target { font-family: var(--mono); font-size: 11.5px; color: var(--ink-3); }
.brand .target a { color: inherit; text-decoration: none; }
.brand .target a:hover { color: var(--accent); }

input, select { font: inherit; border: 1px solid var(--border-strong); border-radius: 8px; padding: 6px 10px; background: var(--surface); color: var(--ink); }
button { font: inherit; border: 1px solid var(--border-strong); background: var(--surface); color: var(--ink); border-radius: 8px; padding: 6px 12px; cursor: pointer; }
button:hover { border-color: var(--accent); color: var(--accent); }
button.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-ink); }
button.primary:hover { color: var(--accent-ink); filter: brightness(1.08); }
button.go { background: var(--done-bg); border-color: transparent; color: var(--done-ink); font-weight: 600; }
button.go:hover { color: var(--done-ink); border-color: transparent; filter: brightness(.95); }
button.ghost-danger { border-color: transparent; background: transparent; color: var(--danger); }
button.ghost-danger:hover { background: var(--open-bg); border-color: transparent; color: var(--danger); }
button.mini { padding: 2px 9px; font-size: 11.5px; border-radius: 6px; }
input:focus-visible, select:focus-visible, button:focus-visible, summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }

/* 流水线 —— 页面的视觉主角 */
.pipeline { margin: 14px 0; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px 12px; }
.bar { display: flex; gap: 3px; height: 12px; }
.bar .seg { border: 0; padding: 0; min-width: 10px; flex-grow: var(--w, 1); flex-basis: 0; border-radius: 4px; cursor: pointer; }
.seg[data-st="fix"] { background: var(--danger); }
.seg[data-st="wip"] { background: var(--warn); }
.seg[data-st="verify"] { background: var(--accent); }
.seg[data-st="done"] { background: var(--ok); }
.seg[data-st="closed"] { background: var(--border-strong); }
.seg:hover { filter: brightness(1.12); }
.bar-empty { color: var(--ink-3); font-size: 12.5px; align-self: center; }
.legend { display: flex; gap: 24px; flex-wrap: wrap; margin-top: 10px; }
.legend button { display: flex; align-items: baseline; gap: 7px; border: 0; background: none; padding: 0; cursor: pointer; color: var(--ink-2); font-size: 12.5px; }
.legend button b { font-family: var(--mono); font-size: 17px; font-weight: 600; color: var(--ink); }
.legend .l-fix b { color: var(--open-ink); }
.legend .l-wip b { color: var(--wip-ink); }
.legend .l-verify b { color: var(--verify-ink); }
.legend .l-done b { color: var(--done-ink); }
.legend .l-closed b { color: var(--ink-2); }
.legend button:hover b, .legend button[aria-pressed="true"] b { text-decoration: underline; text-underline-offset: 4px; }
.legend button[aria-pressed="true"] { color: var(--ink); }

/* 工具行 */
.toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 14px; }
.count-label { margin-left: auto; color: var(--ink-3); font-size: 12.5px; font-family: var(--mono); }

/* 主区 */
.panel-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 14px; align-items: start; }
.ledger { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; min-height: 60px; }
.ledger-empty { padding: 30px 16px; color: var(--ink-3); font-size: 13px; text-align: center; }
.bug { padding: 13px 16px 14px; border-top: 1px solid var(--border); }
.bug:first-child { border-top: 0; }
.bug:hover { background: var(--surface-2); }
.bug h3 { margin: 0; font-size: 14px; font-weight: 600; line-height: 1.5; word-break: break-all; }
.bug h3 .bid { font-family: var(--mono); font-size: 12px; font-weight: 500; color: var(--ink-3); margin-right: 8px; }
.chips { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; margin-top: 7px; }
.chip { font-size: 11.5px; font-weight: 600; border-radius: 5px; padding: 1px 8px; }
.chip.c-open { background: var(--open-bg); color: var(--open-ink); }
.chip.c-wip { background: var(--wip-bg); color: var(--wip-ink); }
.chip.c-verify { background: var(--verify-bg); color: var(--verify-ink); }
.chip.c-done { background: var(--done-bg); color: var(--done-ink); }
.chip.c-closed { background: var(--closed-bg); color: var(--closed-ink); }
.meta { display: flex; gap: 4px 14px; flex-wrap: wrap; margin-top: 7px; font-size: 12px; color: var(--ink-2); }
.num { font-family: var(--mono); }
.warn { color: var(--danger); font-weight: 600; }
.evidence { margin-top: 8px; display: grid; gap: 5px; font-size: 13px; }
.evidence .pair b { color: var(--ink-2); font-weight: 500; margin-right: 7px; }
.records { margin-top: 8px; font-size: 12px; color: var(--ink-2); display: grid; gap: 3px; }
.records b { color: var(--ink-2); font-weight: 500; margin-right: 6px; }
details.evd { margin-top: 9px; border-top: 1px dashed var(--border); padding-top: 8px; }
details.evd summary { cursor: pointer; user-select: none; list-style: none; color: var(--accent); font-size: 12.5px; }
details.evd summary::-webkit-details-marker { display: none; }
details.evd summary::before { content: "▸ "; font-size: 11px; }
details.evd[open] summary::before { content: "▾ "; font-size: 11px; }
.evd-body { margin-top: 9px; display: grid; gap: 9px; }
.evd-body .cap { font-size: 11.5px; color: var(--ink-3); }
.steps { margin: 3px 0 0; font-family: var(--mono); font-size: 12px; color: var(--ink-2); white-space: pre-wrap; word-break: break-word; background: var(--surface-2); border: 1px solid var(--border); border-radius: 7px; padding: 8px 10px; max-height: 200px; overflow: auto; }
.logline { font-family: var(--mono); font-size: 12px; color: var(--ink-2); background: var(--surface-2); border: 1px solid var(--border); border-radius: 6px; padding: 3px 8px; word-break: break-all; }
.hist { display: grid; gap: 3px; font-size: 12px; color: var(--ink-2); }
.hist .passed { color: var(--done-ink); }
.hist .failed { color: var(--danger); }
.shots { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 8px; }
.shots img { display: block; width: 88px; height: 58px; object-fit: cover; border-radius: 6px; border: 1px solid var(--border); }
.shots a:hover img { border-color: var(--accent); }
.actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 11px; }

/* 侧栏 */
.panel { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 13px 15px; }
.panel + .panel { margin-top: 14px; }
.panel h2 { margin: 0 0 10px; font-size: 13.5px; }
.keyrow { display: grid; gap: 4px; padding: 9px 0; border-top: 1px solid var(--border); }
.keyrow .who { display: flex; align-items: baseline; gap: 8px; font-size: 13px; }
.keyrow .who .st { font-size: 11.5px; color: var(--ink-3); }
.keyrow .kv { display: flex; align-items: center; gap: 6px; }
.keyrow .kv code { flex: 1; font-family: var(--mono); font-size: 11.5px; color: var(--ink-2); word-break: break-all; }
.keyrow .kv.off code { text-decoration: line-through; color: var(--ink-3); }
.prompt-pre { margin: 0; background: var(--surface-2); border: 1px solid var(--border); border-radius: 8px; padding: 10px; max-height: 300px; overflow: auto; font-family: var(--mono); font-size: 11.5px; color: var(--ink-2); white-space: pre-wrap; word-break: break-word; }
.hint { color: var(--ink-3); font-size: 12px; }

/* 项目管理 */
.proj-form { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
.proj-form input { width: 100%; min-width: 0; }
.proj-form .full { grid-column: 1 / -1; }
.projrow { display: grid; gap: 4px; padding: 9px 0; border-top: 1px solid var(--border); font-size: 12.5px; }
.projrow .who { display: flex; align-items: baseline; gap: 8px; font-size: 13px; flex-wrap: wrap; }
.projrow .who .st { font-family: var(--mono); font-size: 11px; color: var(--ink-3); }
.projline { color: var(--ink-2); word-break: break-all; }
.ver-input { width: 110px; padding: 3px 8px; font-size: 12px; border-radius: 6px; }

/* 提示条（操作反馈） */
.toast { position: fixed; left: 50%; bottom: 22px; transform: translateX(-50%) translateY(8px); max-width: 80vw; background: var(--ink); color: var(--bg); font-size: 12.5px; padding: 7px 14px; border-radius: 8px; opacity: 0; pointer-events: none; transition: opacity .18s ease, transform .18s ease; z-index: 9; }
.toast.show { opacity: .97; transform: translateX(-50%) translateY(0); }
@media (prefers-reduced-motion: reduce) { .toast { transition: none; } }
</style>"""

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bug 工作台</title>
<!--STYLE-->
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <h1>Bug 工作台</h1>
      <span class="target">目标：<a id="targetLink" href="#" target="_blank" rel="noopener" hidden></a><span id="targetFallback">待加载项目</span></span>
    </div>
    <input id="devKeyInput" type="password" placeholder="dev_ 密钥" style="width:220px" />
    <select id="projectSelect" style="max-width:320px"></select>
    <button onclick="refreshAll()">刷新</button>
    <button onclick="copyMarkdownList()">复制 Markdown 清单</button>
    <button onclick="location.href='/manage'">管理</button>
  </header>

  <section class="pipeline" aria-label="Bug 流水线">
    <div class="bar" id="pipeBar"><div class="bar-empty" id="pipeEmpty">暂无 Bug——等 Agent 提交第一条</div></div>
    <div class="legend" id="pipeLegend" hidden></div>
  </section>

  <div class="toolbar">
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
    <input id="searchInput" placeholder="搜索 ID / 标题 / 报错…" style="width:220px" onkeydown="if(event.key==='Enter')loadBugs()" />
    <button onclick="loadBugs()">查询</button>
    <span class="count-label" id="bugCountLabel"></span>
  </div>

  <section class="ledger" id="bugList" aria-label="Bug 列表"><div class="ledger-empty">填入 Developer Key 后加载</div></section>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>

<script>
const API = location.origin;
let currentBugs = [];
let currentProjects = [];
let toastTimer = null;

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function authHeaders(extra = {}) {
  const key = document.getElementById('devKeyInput').value.trim();
  return Object.assign({ 'X-API-Key': key }, extra);
}

function saveLocal(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
function readLocal(k) { try { return localStorage.getItem(k) || ''; } catch (e) { return ''; } }

function toast(msg, ms = 1800) {
  const t = document.getElementById('toast');
  t.textContent = typeof msg === 'string' ? msg : JSON.stringify(msg);
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), ms);
}

function copyText(text, okMsg) {
  navigator.clipboard.writeText(text).then(() => toast(okMsg), () => toast('复制失败'));
}

function shortTime(iso) { return String(iso || '').slice(0, 16).replace('T', ' '); }

async function loadProjects() {
  const sel = document.getElementById('projectSelect');
  try {
    const res = await fetch(`${API}/api/projects`, { headers: authHeaders() });
    if (!res.ok) throw new Error('auth');
    const data = await res.json();
    currentProjects = data.projects || [];
    sel.innerHTML = currentProjects.length
      ? currentProjects.map(p => `<option value="${esc(p.project_id)}" title="${esc(p.project_id)}">${esc(p.name)} · 待修 ${p.to_fix || 0}</option>`).join('')
      : `<option value="">（无项目）</option>`;
    const saved = readLocal('mvp_project');
    if (saved && [...sel.options].some(o => o.value === saved)) {
      sel.value = saved;
    } else if (currentProjects.length) {
      sel.value = currentProjects[currentProjects.length - 1].project_id;  // 默认选最早创建的主项目
    }
  } catch (e) {
    currentProjects = [];
    sel.innerHTML = `<option value="">（填入 Developer Key 加载）</option>`;
  }
  sel.onchange = () => {
    saveLocal('mvp_project', sel.value);
    updateTarget();
    Promise.all([loadBugs(), loadSummary()]);
  };
  updateTarget();
}

function updateTarget() {
  const sel = document.getElementById('projectSelect');
  const p = (currentProjects || []).find(x => x.project_id === sel.value);
  const el = document.getElementById('targetLink');
  const ph = document.getElementById('targetFallback');
  if (!el || !ph) return;
  if (p) {
    el.href = p.target_url;
    el.textContent = String(p.target_url).replace(/^https?:\/\//, '');
    el.hidden = false;
    ph.hidden = true;
  } else {
    el.hidden = true;
    ph.hidden = false;
  }
}

async function loadSummary() {
  const pid = document.getElementById('projectSelect').value;
  if (!pid) {
    document.getElementById('pipeBar').innerHTML = '<div class="bar-empty">创建项目后，这里显示 Bug 流水线</div>';
    document.getElementById('pipeLegend').hidden = true;
    return;
  }
  const barEl = document.getElementById('pipeBar');
  const legendEl = document.getElementById('pipeLegend');
  try {
    const res = await fetch(`${API}/api/projects/${encodeURIComponent(pid)}/summary`, { headers: authHeaders() });
    if (!res.ok) throw new Error('auth');
    const s = (await res.json()).summary;
    const stages = [
      { st: 'fix',    label: '待修复',   value: 'open,reopened',  count: s.to_fix },
      { st: 'wip',    label: '修复中',   value: 'in_progress',    count: s.in_progress },
      { st: 'verify', label: '待复测',   value: 'pending_verify', count: s.pending_verify },
      { st: 'done',   label: '复测通过', value: 'verified',       count: s.verified },
      { st: 'closed', label: '已关闭',   value: 'closed',         count: s.closed },
    ];
    const total = stages.reduce((n, x) => n + x.count, 0);
    if (!total) {
      barEl.innerHTML = '<div class="bar-empty">暂无 Bug——等 Agent 提交第一条</div>';
      legendEl.hidden = true;
      legendEl.innerHTML = '';
      return;
    }
    barEl.innerHTML = stages.filter(x => x.count > 0).map(x =>
      `<button class="seg" data-st="${x.st}" style="--w:${x.count}" title="${x.label} ${x.count}" onclick="applyFilter('${x.value}')"></button>`
    ).join('');
    legendEl.hidden = false;
    legendEl.innerHTML = stages.map(x =>
      `<button class="l-${x.st}" data-value="${x.value}" onclick="applyFilter('${x.value}')"><b>${x.count}</b> ${x.label}</button>`
    ).join('');
    syncLegendPressed();
  } catch (e) {
    barEl.innerHTML = '';
    legendEl.hidden = true;
  }
}

function syncLegendPressed() {
  const cur = document.getElementById('statusFilter').value;
  document.querySelectorAll('#pipeLegend button').forEach(b =>
    b.setAttribute('aria-pressed', b.dataset.value === cur ? 'true' : 'false'));
}

function applyFilter(value) {
  const sel = document.getElementById('statusFilter');
  sel.value = (sel.value === value) ? '' : value;
  loadBugs();
}

async function loadBugs() {
  const pid = document.getElementById('projectSelect').value;
  if (!pid) {
    currentBugs = [];
    document.getElementById('bugCountLabel').textContent = '';
    document.getElementById('bugList').innerHTML = '<div class="ledger-empty">先在「管理」页创建第一个项目</div>';
    syncLegendPressed();
    return;
  }
  const status = document.getElementById('statusFilter').value;
  const severity = document.getElementById('severityFilter').value;
  const q = document.getElementById('searchInput').value.trim();
  const params = new URLSearchParams();
  if (status) params.set('status', status);
  if (severity) params.set('severity', severity);
  if (q) params.set('q', q);
  const list = document.getElementById('bugList');
  const label = document.getElementById('bugCountLabel');
  try {
    const res = await fetch(`${API}/api/projects/${encodeURIComponent(pid)}/bugs?${params}`, { headers: authHeaders() });
    if (!res.ok) throw new Error('auth');
    const data = await res.json();
    currentBugs = data.bugs || [];
    label.textContent = `${currentBugs.length} 条`;
    list.innerHTML = currentBugs.length
      ? currentBugs.map(renderBug).join('')
      : '<div class="ledger-empty">没有匹配的 Bug——调整筛选条件，或等 Agent 上报</div>';
  } catch (e) {
    currentBugs = [];
    label.textContent = '';
    list.innerHTML = '<div class="ledger-empty">加载失败：请填入有效的 Developer Key</div>';
  }
  syncLegendPressed();
}

const STATUS_CLASS = { open: 'c-open', reopened: 'c-open', in_progress: 'c-wip', pending_verify: 'c-verify', verified: 'c-done', closed: 'c-closed' };
const SEVERITY_CLASS = { blocker: 'c-open', major: 'c-wip', minor: 'c-closed' };

function renderBug(b) {
  const steps = (b.repro_steps || []).map((s, i) => `${i + 1}. ${esc(s)}`).join('\n');
  const logs = (b.logs || []).map(l => `<div class="logline">${esc(l)}</div>`).join('');
  const hist = (b.verify_history || []).map(h =>
    `<div class="${h.passed ? 'passed' : 'failed'}">[${esc(shortTime(h.at))}] ${esc(h.agent || '')} → ${h.passed ? '通过' : '打回'}：${esc(h.note || '')}</div>`).join('');
  const shots = (b.screenshots || []).length
    ? `<div class="shots">${(b.screenshots || []).map(u => `<a href="${esc(u)}" target="_blank" rel="noopener"><img src="${esc(u)}" alt="截图" loading="lazy" /></a>`).join('')}</div>`
    : '';
  const evd = [];
  if (steps) evd.push(`<div><div class="cap">复现步骤</div><pre class="steps">${steps}</pre></div>`);
  if (logs) evd.push(`<div><div class="cap">控制台 / 网络日志</div>${logs}</div>`);
  if (hist) evd.push(`<div><div class="cap">复测历史</div><div class="hist">${hist}</div></div>`);
  return `
  <article class="bug">
    <h3><span class="bid">${esc(b.id)}</span>${esc(b.title)}</h3>
    <div class="chips">
      <span class="chip ${SEVERITY_CLASS[b.severity] || 'c-closed'}">${esc(b.severity)}</span>
      <span class="chip ${STATUS_CLASS[b.status] || 'c-closed'}">${esc(b.status)}</span>
      ${b.claimed_by ? `<span class="chip ${STATUS_CLASS[b.status] || 'c-closed'}" title="认领时间 ${esc(b.claimed_at || '')}">复测中 · ${esc(b.claimed_by)}</span>` : ''}
    </div>
    <div class="meta">
      <span>发现 <span class="num">${esc(b.reporter_agent || '-')}</span></span>
      <span>命中 <span class="num">${b.occurrence_count}</span></span>
      <span>打回 <span class="num ${Number(b.reopen_count) > 0 ? 'warn' : ''}">${b.reopen_count}</span></span>
      <span>版本 <span class="num">${esc(b.found_version || '-')}</span></span>
      <span>更新 <span class="num">${esc(shortTime(b.updated_at))}</span></span>
    </div>
    <div class="evidence">
      ${b.description ? `<div class="pair"><b>描述</b>${esc(b.description)}</div>` : ''}
      ${b.expected ? `<div class="pair"><b>预期</b>${esc(b.expected)}</div>` : ''}
      ${b.actual ? `<div class="pair"><b>实际</b>${esc(b.actual)}</div>` : ''}
    </div>
    ${shots}
    ${(b.fix_note || b.fixed_in_version) ? `<div class="records"><div><b>修复</b>版本 <span class="num">${esc(b.fixed_in_version || '-')}</span>，${esc(b.fix_note || '')}</div></div>` : ''}
    ${b.verify_note ? `<div class="records"><div><b>复测</b>${esc(b.verify_note)}（${esc(b.verifier_agent || '')}）</div></div>` : ''}
    ${evd.length ? `<details class="evd"><summary>展开复现步骤、日志与复测历史</summary><div class="evd-body">${evd.join('')}</div></details>` : ''}
    <div class="actions">
      ${(b.status === 'open' || b.status === 'reopened') ? `<button onclick="patchBug('${esc(b.id)}', 'in_progress')">开始修复</button>` : ''}
      ${(b.status === 'open' || b.status === 'reopened' || b.status === 'in_progress') ? `<button class="go" onclick="markFixed('${esc(b.id)}')">标记已修复上线</button>` : ''}
      ${b.status !== 'closed' ? `<button class="ghost-danger" onclick="closeBug('${esc(b.id)}')">关闭</button>` : ''}
    </div>
  </article>`;
}

async function patchBug(bugId, status, extra = {}) {
  const res = await fetch(`${API}/api/bugs/${encodeURIComponent(bugId)}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ status, ...extra })
  });
  if (!res.ok) { toast('更新失败：检查 Developer Key'); return; }
  toast(`${bugId} → ${status === 'fixed' ? '待复测' : status}`);
  Promise.all([loadBugs(), loadSummary()]);
}

function markFixed(bugId) {
  const fixed_in_version = prompt('输入已上线的版本号（如 v1.0.1）:', 'v1.0.1') || '';
  const fix_note = prompt('输入修复说明（可选）:', '') || '';
  patchBug(bugId, 'fixed', { fixed_in_version, fix_note });
}

function closeBug(bugId) {
  if (!confirm(`确认关闭 ${bugId}？（如非 Bug / 暂不修）`)) return;
  patchBug(bugId, 'closed');
}

function copyMarkdownList() {
  const pid = document.getElementById('projectSelect').value;
  if (!pid) { toast('先选择一个项目'); return; }
  const lines = currentBugs.map(b => `- **[${b.id}]** (${b.severity}/${b.status}) ${b.title} — ${b.actual || b.description || ''}`);
  copyText(`# ${pid} Bug 清单\n\n` + lines.join('\n'), '已复制 Markdown 清单');
}

async function refreshAll() {
  await loadProjects();
  await Promise.all([loadBugs(), loadSummary()]);
}

(() => {
  const saved = readLocal('mvp_dev_key');
  if (saved) document.getElementById('devKeyInput').value = saved;
  document.getElementById('devKeyInput').addEventListener('change', () => {
    saveLocal('mvp_dev_key', document.getElementById('devKeyInput').value.trim());
    refreshAll();
  });
  refreshAll();
})();
</script>
</body>
</html>
"""

MANAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>系统管理 · agent-bug-mvp</title>
<!--STYLE-->
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <h1>系统管理</h1>
      <span class="target"><a href="/">← 返回 Bug 清单</a></span>
    </div>
    <input id="devKeyInput" type="password" placeholder="dev_ 密钥" style="width:220px" />
    <select id="projectSelect" style="max-width:320px"></select>
    <button onclick="refreshAll()">刷新</button>
  </header>

  <div class="hint" style="margin:12px 2px">以下面板需要 Developer Key；Muse 接入提示词按上方所选项目生成。</div>

  <div class="panel-grid">
    <div class="panel">
      <h2>看板门禁（仅浏览器）</h2>
      <div class="proj-form">
        <input id="gateUser" placeholder="用户名，如 bugadmin" />
        <input id="gatePass" placeholder="看板口令" />
        <button class="primary full" onclick="saveSiteGate()">保存门禁凭据</button>
      </div>
      <div id="gateStatus" class="hint" style="margin-top:8px">仅保护浏览器打开的看板页面（/ 与 /manage）；API 与 Agent 不使用此凭据</div>
    </div>

    <div class="panel">
      <h2>项目</h2>
      <div class="proj-form">
        <input id="newProjectId" class="full" placeholder="项目 ID，如 my-game-001" />
        <input id="newProjectName" placeholder="项目名称" />
        <input id="newProjectUrl" placeholder="目标站点 https://…" />
        <input id="newProjectVersion" placeholder="当前版本，默认 v1.0.0" class="full" />
        <button class="primary full" onclick="createProject()">新建项目</button>
      </div>
      <div id="projectListBox" class="hint" style="margin-top:10px">填入 Developer Key 后可管理</div>
    </div>

    <div class="panel">
      <h2>Agent Keys</h2>
      <div class="toolbar" style="margin-bottom:10px">
        <input id="newAgentName" placeholder="新 Agent 名称，如 muse-worker-6" style="flex:1;min-width:150px" />
        <button class="primary" onclick="createAgentKey()">生成</button>
      </div>
      <div id="agentKeysBox" class="hint">填入 Developer Key 后可查看与管理</div>
      <div class="hint" style="margin-top:8px">「接入指令」按上方所选项目生成——下发前先切好项目</div>
    </div>

    <div class="panel">
      <h2>Muse 接入提示词 <span id="promptProjectTag" style="font-weight:400;color:var(--ink-3);font-size:12px"></span></h2>
      <pre class="prompt-pre" id="promptPreview"></pre>
      <div class="hint" style="margin-top:8px">
        <button class="mini" onclick="copyAgentPrompt()">复制模板（占位符版）</button>
        给具体实例下发：在 Agent Keys 行点「接入指令」，复制含该 Key 与身份名的完整提示词。
      </div>
    </div>
  </div>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>

<script>
const API = location.origin;
let currentProjects = [];
let currentAgentKeys = [];
let currentGate = {};
let toastTimer = null;

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function authHeaders(extra = {}) {
  const key = document.getElementById('devKeyInput').value.trim();
  return Object.assign({ 'X-API-Key': key }, extra);
}

function saveLocal(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
function readLocal(k) { try { return localStorage.getItem(k) || ''; } catch (e) { return ''; } }

function toast(msg, ms = 1800) {
  const t = document.getElementById('toast');
  t.textContent = typeof msg === 'string' ? msg : JSON.stringify(msg);
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), ms);
}

function copyText(text, okMsg) {
  navigator.clipboard.writeText(text).then(() => toast(okMsg), () => toast('复制失败'));
}

async function loadProjects() {
  const sel = document.getElementById('projectSelect');
  try {
    const res = await fetch(`${API}/api/projects`, { headers: authHeaders() });
    if (!res.ok) throw new Error('auth');
    const data = await res.json();
    currentProjects = data.projects || [];
    sel.innerHTML = currentProjects.length
      ? currentProjects.map(p => `<option value="${esc(p.project_id)}" title="${esc(p.project_id)}">${esc(p.name)} · 待修 ${p.to_fix || 0}</option>`).join('')
      : `<option value="">（无项目）</option>`;
    const saved = readLocal('mvp_project');
    if (saved && [...sel.options].some(o => o.value === saved)) {
      sel.value = saved;
    } else if (currentProjects.length) {
      sel.value = currentProjects[currentProjects.length - 1].project_id;
    }
  } catch (e) {
    currentProjects = [];
    sel.innerHTML = `<option value="">（填入 Developer Key 加载）</option>`;
  }
  sel.onchange = () => {
    saveLocal('mvp_project', sel.value);
    updatePromptPreview();
  };
}

function renderProjects() {
  const box = document.getElementById('projectListBox');
  box.innerHTML = (currentProjects || []).map(p => `
    <div class="projrow">
      <div class="who"><strong>${esc(p.name)}</strong><span class="st">${esc(p.project_id)}</span></div>
      <div class="projline"><span class="num">${p.bug_total || 0}</span> 条 Bug，待修 <span class="num ${Number(p.to_fix) > 0 ? 'warn' : ''}">${p.to_fix || 0}</span>，待复测 <span class="num">${p.pending_verify || 0}</span></div>
      <div class="projline">目标 <a href="${esc(p.target_url)}" target="_blank" rel="noopener">${esc(String(p.target_url).replace(/^https?:\/\//, ''))}</a></div>
      <div class="kv">
        <input class="ver-input" id="ver-${esc(p.project_id)}" value="${esc(p.current_version || '')}" placeholder="版本" aria-label="当前版本" />
        <button class="mini" onclick="saveVersion('${esc(p.project_id)}')">存版本</button>
        <button class="mini" onclick="editTarget('${esc(p.project_id)}')">改目标</button>
      </div>
    </div>`).join('') || '<span class="hint">还没有项目——用上方表单创建第一个</span>';
}

function createProject() {
  const pid = document.getElementById('newProjectId').value.trim();
  const name = document.getElementById('newProjectName').value.trim();
  const url = document.getElementById('newProjectUrl').value.trim();
  const version = document.getElementById('newProjectVersion').value.trim();
  if (!pid || !name || !url) { toast('项目 ID、名称、目标站点都要填'); return; }
  if (!/^[a-zA-Z0-9_-]{2,64}$/.test(pid)) {
    toast('项目 ID 只能是 2-64 位字母、数字、下划线或连字符（不能用中文/空格/点号）；中文名请填在「项目名称」栏', 5000);
    return;
  }
  fetch(`${API}/api/projects`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ project_id: pid, name, target_url: url, current_version: version || 'v1.0.0' })
  }).then(async res => {
    if (!res.ok) {
      let msg = '创建失败：检查 Developer Key';
      try {
        const data = await res.json();
        const d = data.detail;
        if (typeof d === 'string') {
          msg = d;
        } else if (Array.isArray(d)) {
          msg = '字段校验失败：' + d.map(e => `${(e.loc || []).slice(-1)[0] || ''} ${e.msg || ''}`.trim()).join('；');
        } else if (d && typeof d === 'object') {
          msg = JSON.stringify(d);
        }
      } catch (e) {}
      toast(msg, 5000);
      return;
    }
    ['newProjectId', 'newProjectName', 'newProjectUrl', 'newProjectVersion'].forEach(id => document.getElementById(id).value = '');
    toast('项目已创建：' + pid);
    await loadProjects();
    document.getElementById('projectSelect').value = pid;
    saveLocal('mvp_project', pid);
    updatePromptPreview();
    await loadKeys();
  });
}

async function patchProject(pid, payload) {
  const res = await fetch(`${API}/api/projects/${encodeURIComponent(pid)}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload)
  });
  if (!res.ok) { toast('更新失败：检查 Developer Key'); return; }
  toast('项目已更新');
  await refreshAll();
}

function saveVersion(pid) {
  const input = document.getElementById('ver-' + pid);
  if (!input || !input.value.trim()) { toast('版本号不能为空'); return; }
  patchProject(pid, { current_version: input.value.trim() });
}

function editTarget(pid) {
  const p = (currentProjects || []).find(x => x.project_id === pid);
  const v = prompt('新目标站点地址：', (p && p.target_url) || 'https://');
  if (!v || (p && v === p.target_url)) return;
  patchProject(pid, { target_url: v.trim() });
}

function renderGate() {
  const g = currentGate || {};
  const u = document.getElementById('gateUser'), pw = document.getElementById('gatePass');
  if (!u || !pw) return;
  u.value = g.user || '';
  pw.value = g.password || '';
  document.getElementById('gateStatus').textContent = g.configured
    ? '已配置：仅浏览器打开看板页面（/ 与 /manage）时需要；API 与 Agent 不使用此凭据'
    : '未配置：看板门禁凭据未登记（不影响 API 与 Agent）';
}

async function loadSiteGate() {
  try {
    const res = await fetch(`${API}/api/config/site-gate`, { headers: authHeaders() });
    currentGate = res.ok ? await res.json() : {};
  } catch (e) {
    currentGate = {};
  }
  renderGate();
}

async function saveSiteGate() {
  const user = document.getElementById('gateUser').value.trim();
  const password = document.getElementById('gatePass').value;
  if (!user || !password) { toast('用户名与口令都要填（两处留空保存=清除配置）'); return; }
  const res = await fetch(`${API}/api/config/site-gate`, {
    method: 'PUT',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ user, password })
  });
  if (!res.ok) { toast('保存失败：检查 Developer Key'); return; }
  toast('门禁凭据已保存（仅看板页面生效）');
  loadSiteGate();
}

async function loadKeys() {
  const box = document.getElementById('agentKeysBox');
  try {
    const res = await fetch(`${API}/api/keys`, { headers: authHeaders() });
    if (!res.ok) {
      box.textContent = '填入有效 Developer Key 后可管理 Agent Key';
      return;
    }
    const data = await res.json();
    const agents = (data.keys || []).filter(k => k.role === 'agent');
    currentAgentKeys = agents;
    box.innerHTML = agents.map(k => `
      <div class="keyrow">
        <div class="who"><strong>${esc(k.name)}</strong><span class="st">${k.is_active ? '启用' : '已停用'}</span></div>
        <div class="kv ${k.is_active ? '' : 'off'}">
          <code>${esc(k.key_value)}</code>
          <button class="mini" onclick="copyText('${esc(k.key_value)}', 'Key 已复制')">复制</button>
          <button class="mini ${k.is_active ? 'primary' : ''}" ${k.is_active ? '' : 'disabled'} onclick="copyAgentPromptFor('${esc(k.id)}')" title="复制含该 Key 的完整接入提示词">接入指令</button>
          <button class="mini ${k.is_active ? 'ghost-danger' : ''}" onclick="toggleKey('${esc(k.id)}')">${k.is_active ? '禁用' : '启用'}</button>
        </div>
      </div>`).join('') || '<span class="hint">暂无 Agent Key——上方输入名称后生成</span>';
  } catch (e) {
    box.textContent = '加载失败：请检查 Developer Key';
  }
}

async function createAgentKey() {
  const name = document.getElementById('newAgentName').value.trim();
  if (!name) { toast('请输入 Agent 名称'); return; }
  const res = await fetch(`${API}/api/keys/agent`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ name })
  });
  if (!res.ok) { toast('创建失败'); return; }
  document.getElementById('newAgentName').value = '';
  toast('Agent Key 已生成');
  loadKeys();
}

async function toggleKey(keyId) {
  await fetch(`${API}/api/keys/${encodeURIComponent(keyId)}/toggle`, {
    method: 'PATCH',
    headers: authHeaders()
  });
  loadKeys();
}

function buildAgentPrompt(keyValue, agentName) {
  const pid = document.getElementById('projectSelect').value;
  if (!pid) return '创建项目后，这里会生成对应项目的 Muse 接入提示词。';
  const p = (currentProjects || []).find(x => x.project_id === pid);
  const target = p ? p.target_url : '（目标站点见 agent-guide）';
  const k = keyValue || '<你的_AGENT_KEY>';
  const who = agentName || '<你的_AGENT_NAME>';
  return `你是测试 Agent（Meta Muse），请测试项目 ${pid}（目标站点：${target}）并对接 Bug 管理服务（${location.origin}）。

你的 Agent 名称是「${who}」，上报与复测会以此记录身份，请始终使用下发给你的 Key。

【鉴权】所有 API 请求带 X-API-Key 请求头：${k}。缺失或错误会收到 401，响应体为 JSON（{"detail": ...}）。

1. 首次调用 GET ${location.origin}/api/agent-guide?project_id=${pid}&agent_key=${k} 获取完整接口规范。

2. 测试目标站点时，若发现 Bug，先调 POST ${location.origin}/api/upload 上传截图，再调 POST ${location.origin}/api/projects/${pid}/bugs 提交结构化 Bug（Header: X-API-Key: ${k}）。

3. 定期调 GET ${location.origin}/api/agent/tasks?project_id=${pid} 拉取自己的复测工作队列，按 next_step 认领并复测，通过 POST ${location.origin}/api/bugs/<BUG_ID>/verify 回传 passed: true/false。`;
}

function updatePromptPreview() {
  const pid = document.getElementById('projectSelect').value;
  const p = (currentProjects || []).find(x => x.project_id === pid);
  document.getElementById('promptProjectTag').textContent = p ? `— 项目：${p.name}（${pid}）` : '';
  document.getElementById('promptPreview').textContent = buildAgentPrompt(null, null);
}

function copyAgentPrompt() {
  copyText(buildAgentPrompt(null, null), '已复制接入指令模板（占位符版，替换后再下发）');
}

function copyAgentPromptFor(keyId) {
  const k = (currentAgentKeys || []).find(x => x.id === keyId);
  if (!k) return;
  const pid = document.getElementById('projectSelect').value;
  copyText(buildAgentPrompt(k.key_value, k.name), `已复制 ${k.name} 的接入指令（项目 ${pid}）`);
}

async function refreshAll() {
  await loadProjects();
  await Promise.all([loadKeys(), loadSiteGate()]);
  updatePromptPreview();
}

(() => {
  const saved = readLocal('mvp_dev_key');
  if (saved) document.getElementById('devKeyInput').value = saved;
  document.getElementById('devKeyInput').addEventListener('change', () => {
    saveLocal('mvp_dev_key', document.getElementById('devKeyInput').value.trim());
    refreshAll();
  });
  refreshAll();
})();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    # no-store：看板更新后浏览器必须拿新版，避免旧页面造成"改了没生效"的错觉
    return HTMLResponse(DASHBOARD_HTML.replace("<!--STYLE-->", _COMMON_CSS), headers={"Cache-Control": "no-store"})


@app.get("/manage", response_class=HTMLResponse)
def manage_page() -> HTMLResponse:
    # 管理页：项目 / Agent Keys / 看板门禁 / 接入指令（Caddy 门禁同样覆盖此路径）
    return HTMLResponse(MANAGE_HTML.replace("<!--STYLE-->", _COMMON_CSS), headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
