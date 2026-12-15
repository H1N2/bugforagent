"""取证工具：从 SQLite 主库 + WAL 的历史页版本中打捞被删除的 bugs 行。

背景：2026-12-15 误用无差别 DELETE 清理冒烟残留，误删 Muse 提交的 12 条真实
Bug；本工具按 bugs 表记录结构（22/23/25 列三种形态）扫描数据页与 WAL 帧，
成功全量找回。仅在需要应急恢复时使用，只读不改库。

用法（在服务器上）：python3 - < forensic_wal_scan.py
（BASE 目录下需有 bug_mvp.db 与 bug_mvp.db-wal 的快照副本）
"""
import json
import os
import re
import struct

BASE = "/root/dbrescue"
page_size = 4096

# ---------- 收集所有页版本（主库 + WAL 每一帧） ----------
pages = {}  # pageno -> list[bytes]（按出现顺序）

db = open(os.path.join(BASE, "bug_mvp.db"), "rb").read()
n = len(db) // page_size
for i in range(n):
    pages.setdefault(i + 1, []).append(db[i * page_size:(i + 1) * page_size])

wal = open(os.path.join(BASE, "bug_mvp.db-wal"), "rb").read()
if wal[:4] in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83"):
    off = 32
    while off + 24 + page_size <= len(wal):
        pgno = struct.unpack(">I", wal[off:off + 4])[0]
        pages.setdefault(pgno, []).append(wal[off + 24:off + 24 + page_size])
        off += 24 + page_size

print(f"页版本池：{sum(len(v) for v in pages.values())} 个页副本 / {len(pages)} 个页号")


def varint(buf, pos):
    result = 0
    for i in range(9):
        b = buf[pos + i]
        if i == 8:
            return (result << 8) | b, pos + 9
        result = (result << 7) | (b & 0x7F)
        if not (b & 0x80):
            return result, pos + i + 1


def serial_len(st):
    if st in (0, 8, 9, 12, 13):
        return 0
    if st == 1:
        return 1
    if st == 2:
        return 2
    if st == 3:
        return 3
    if st == 4:
        return 4
    if st == 5:
        return 6
    if st in (6, 7):
        return 8
    if st >= 12:
        return (st - 12) // 2
    return 0


def parse_record(body):
    hdr_size, pos = varint(body, 0)
    types = []
    while pos < hdr_size:
        st, pos = varint(body, pos)
        types.append(st)
    vals = []
    pos = hdr_size
    for st in types:
        ln = serial_len(st)
        raw = body[pos:pos + ln]
        pos += ln
        if st == 0:
            vals.append(None)
        elif st in (1, 2, 3, 4, 5, 6):
            vals.append(int.from_bytes(raw, "big", signed=True))
        elif st == 8:
            vals.append(0)
        elif st == 9:
            vals.append(1)
        elif st >= 13 and st % 2 == 1:
            vals.append(raw.decode("utf-8", "replace"))
        elif st >= 12:
            vals.append(raw)
        else:
            vals.append(raw)
    return vals


def read_payload(page, cell_off, usable):
    """读 leaf cell：payload_len varint -> rowid varint -> record。
    返回 (record bytes, 溢出页号 or None)。"""
    p_len, pos = varint(page, cell_off)
    _rowid, pos = varint(page, pos)  # 跳过 rowid
    X = usable - 35
    if p_len <= X:
        return page[pos:pos + p_len], None
    M = ((usable - 12) * 32 // 255) - 23
    K = M + ((p_len - M) % (usable - 4))
    local = K if K <= X else M
    overflow_pgno = struct.unpack(">I", page[pos + local:pos + local + 4])[0]
    return page[pos:pos + local], overflow_pgno


def chain_payload(payload, overflow_pgno, seen_pages):
    """拼接溢出链。"""
    chunks = [payload]
    pgno = overflow_pgno
    while pgno and pgno not in seen_pages:
        seen_pages.add(pgno)
        versions = pages.get(pgno)
        if not versions:
            break
        pg = versions[-1]
        nxt = struct.unpack(">I", pg[:4])[0]
        chunks.append(pg[4:page_size])
        pgno = nxt
    return b"".join(chunks)


usable = page_size - 8  # 叶子页可用大小（预留 8 字节）——非页1
found = {}  # id -> dict（保留 updated_at 最新的一版）
seen_pages = set()
id_re = re.compile(r"^BUG-\d{6}$")

for pgno, versions in pages.items():
    if pgno == 1:
        continue  # 页1 带 100 字节文件头，bugs 表不在那里
    for page in versions:
        if not page or page[0] != 13:
            continue
        ncell = struct.unpack(">H", page[3:5])[0]
        if ncell == 0 or ncell > 200:
            continue
        ptr_base = 8
        for ci in range(ncell):
            off = struct.unpack(">H", page[ptr_base + 2 * ci:ptr_base + 2 * ci + 2])[0]
            if off < 8 or off >= page_size:
                continue
            try:
                payload, ovf = read_payload(page, off, usable)
                if ovf:
                    payload = chain_payload(payload, ovf, seen_pages)
                vals = parse_record(payload)
            except Exception:
                continue
            # 列数因 ALTER 加列而异：22（无 verify_history）/ 23 / 25（含 claimed 两列）
            if len(vals) not in (22, 23, 25):
                continue
            if not isinstance(vals[0], str) or not id_re.match(vals[0]):
                continue
            if not (isinstance(vals[1], str) and vals[1]):
                continue
            if vals[4] not in ("open", "in_progress", "pending_verify", "verified", "reopened", "closed"):
                continue
            if not isinstance(vals[5], str):
                continue
            row = {
                "id": vals[0], "project_id": vals[1], "title": vals[2],
                "severity": vals[3], "status": vals[4], "fingerprint": vals[5],
                "description": vals[6], "repro_steps_json": vals[7],
                "expected": vals[8], "actual": vals[9],
                "screenshots_json": vals[10], "logs_json": vals[11],
                "found_version": vals[12], "fixed_in_version": vals[13],
                "fix_note": vals[14], "reporter_agent": vals[15],
                "verifier_agent": vals[16], "verify_note": vals[17],
            }
            if len(vals) == 25:
                row["verify_history_json"] = vals[18]
                row["occurrence_count"] = vals[19]
                row["reopen_count"] = vals[20]
                row["created_at"] = vals[21]
                row["updated_at"] = vals[22]
            elif len(vals) == 23:
                row["verify_history_json"] = vals[18]
                row["occurrence_count"] = vals[19]
                row["reopen_count"] = vals[20]
                row["created_at"] = vals[21]
                row["updated_at"] = vals[22]
            else:  # 22：verify_history 尚未加列的更早记录
                row["verify_history_json"] = "[]"
                row["occurrence_count"] = vals[18]
                row["reopen_count"] = vals[19]
                row["created_at"] = vals[20]
                row["updated_at"] = vals[21]
            old = found.get(row["id"])
            if old is None or (row["updated_at"] or "") > (old["updated_at"] or ""):
                found[row["id"]] = row

print(f"打捞到 {len(found)} 个不同的 Bug（含所有版本中的最新版）")
for rid in sorted(found):
    r = found[rid]
    smoke = "SMOKE" if (r["fingerprint"] or "").startswith("smoke-") else "REAL?"
    hist = len(json.loads(r["verify_history_json"] or "[]"))
    print(f"  {rid} [{smoke}] {r['severity']:8s} {r['status']:14s} 命中{r['occurrence_count']} 打回{r['reopen_count']} 复测{hist}轮 | {r['project_id']} | {r['title'][:36]}")

os.makedirs("/root/dbrescue/out", exist_ok=True)
with open("/root/dbrescue/out/recovered_bugs.json", "w", encoding="utf-8") as f:
    json.dump([found[k] for k in sorted(found)], f, ensure_ascii=False, indent=1)
print("已写出 /root/dbrescue/out/recovered_bugs.json")
