"""冒烟测试残留的精确清理（在服务器上以 root 运行）。

用法：python3 - < cleanup_smoke.py

只删除冒烟测试自己产生的痕迹（fingerprint 前缀 smoke-、smoke-second 项目、
smoke-% Key），绝不无差别清表——2026-12-15 曾因无差别 DELETE 误删 Muse
提交的 12 条真实 Bug（当日经 WAL 页扫描全部找回，见 forensic_wal_scan.py）。
"""
import sqlite3

c = sqlite3.connect("/opt/agent-bug-mvp/bug_mvp.db")
bugs = c.execute("DELETE FROM bugs WHERE fingerprint LIKE 'smoke-%' OR project_id = 'smoke-second'").rowcount
projects = c.execute("DELETE FROM projects WHERE project_id LIKE 'smoke-%'").rowcount
keys = c.execute("DELETE FROM api_keys WHERE name LIKE 'smoke-%'").rowcount
c.commit()
print(f"精确清理：{bugs} Bug，{projects} 项目，{keys} Key")
print("剩余 Bug:", c.execute("SELECT COUNT(*) FROM bugs").fetchone()[0])
