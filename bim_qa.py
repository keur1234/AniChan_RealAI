"""Questions about what is in BIM: "ตึก CUP ใน BIM มีอุปกรณ์ ACCS กี่ตัว", "CUP มี CAMERA กี่ตัว แยกตามชั้น".

BIM is the source of the numbers: each BIM index code (tag) is split into its 7 parts and counted in a summary
table (bim_summary) that is rebuilt whenever the BIM DB changes. Names come from the reference bundle
(sub system names, and main system / equipment names when the bundle has them) and from BIM's own Family.

- answer(text): a direct reply for simple counting questions, or None (the AI then answers with query()).
- query(...): counts with any filters and an optional group-by, for the AI tool bim_query.
- build_qa_workbook(): an Excel "Q&A" of ready answers (every component x sub system, x equipment).
"""
import re
import sqlite3

import bim_index

PARTS = ["component", "floor", "space", "main", "sub", "equipment"]
PART_TH = {"component": "ตึก (Component)", "floor": "ชั้น", "space": "ห้อง (Space)", "main": "Main System",
           "sub": "Sub System", "equipment": "อุปกรณ์ (Equipment)"}
GROUP_WORDS = [  # (words in the question, group by)
    (("แต่ละชั้น", "แยกชั้น", "แยกตามชั้น", "รายชั้น", "ชั้นไหน", "by floor", "per floor"), "floor"),
    (("แต่ละตึก", "แยกตึก", "แยกตามตึก", "ตึกไหน", "by component", "per component", "each building"), "component"),
    (("แต่ละห้อง", "แยกห้อง", "ห้องไหน", "by space", "per space", "by room"), "space"),
    (("แต่ละระบบ", "แยกระบบ", "ระบบอะไรบ้าง", "ระบบไหน", "by system", "per system"), "sub"),
    (("อุปกรณ์อะไรบ้าง", "แยกอุปกรณ์", "แยกตามอุปกรณ์", "ชนิดไหน", "by equipment", "per equipment", "what equipment"), "equipment"),
]
QUESTION_WORDS = ("กี่", "จำนวน", "เท่าไร", "เท่าไหร่", "how many", "count", "มีอะไรบ้าง", "อะไรบ้าง", "total")
MAX_GROUP_ROWS = 25


def _connect():
    con = sqlite3.connect(bim_index.DB_PATH, timeout=30)
    con.execute("""CREATE TABLE IF NOT EXISTS bim_summary (
        component TEXT, floor TEXT, space TEXT, main TEXT, sub TEXT, equipment TEXT, tags INTEGER, elements INTEGER)""")
    con.execute("CREATE TABLE IF NOT EXISTS bim_equipment_family (equipment TEXT PRIMARY KEY, family TEXT, category TEXT)")
    return con


def ensure_summary():
    """Rebuild bim_summary if the BIM DB changed since it was built. Returns False when there is no BIM data."""
    if not bim_index.ready():
        return False
    con = _connect()
    try:
        synced = bim_index.last_sync()
        row = con.execute("SELECT v FROM meta WHERE k='summary_sync'").fetchone()
        if row and row[0] == synced:
            return True
        counts = {}
        families = {}
        for tag, n, family, category in con.execute(
                "SELECT tag, COUNT(*), MAX(family), MAX(category) FROM elements GROUP BY tag"):
            p = str(tag).upper().split("-")
            if len(p) != 7:
                continue                                   # malformed tags are not counted
            key = tuple(p[:6])
            t, e = counts.get(key, (0, 0))
            counts[key] = (t + 1, e + n)
            if family or category:
                families.setdefault(p[5], {}).setdefault((family or "", category or ""), 0)
                families[p[5]][(family or "", category or "")] += 1
        con.execute("DELETE FROM bim_summary")
        con.executemany("INSERT INTO bim_summary VALUES (?,?,?,?,?,?,?,?)", [k + v for k, v in counts.items()])
        con.execute("DELETE FROM bim_equipment_family")
        con.executemany("INSERT INTO bim_equipment_family VALUES (?,?,?)",
                        [(eq, *max(fc.items(), key=lambda x: x[1])[0]) for eq, fc in families.items()])
        con.execute("INSERT OR REPLACE INTO meta VALUES ('summary_sync', ?)", (synced,))
        con.commit()
        return True
    finally:
        con.close()


def known_values():
    """{part: set of codes present in BIM} for recognising codes in a question."""
    con = _connect()
    try:
        return {part: {r[0] for r in con.execute(f"SELECT DISTINCT {part} FROM bim_summary")} for part in PARTS}
    finally:
        con.close()


def names(md=None):
    """{part: {code: description}} from the reference bundle and BIM Family."""
    out = {"sub": {}, "main": {}, "equipment": {}}
    if md:
        out["sub"].update({k: str(v).strip() for k, v in md.get("code_to_name", {}).items()})
        out["main"].update(md.get("main_names", {}) or {})
        out["equipment"].update(md.get("equipment_names", {}) or {})
    con = _connect()
    try:
        for eq, family, category in con.execute("SELECT equipment, family, category FROM bim_equipment_family"):
            out["equipment"].setdefault(eq, family or category or "")
    finally:
        con.close()
    return out


def _label(part, code, nm):
    name = nm.get(part, {}).get(code)
    return f"{code} ({name})" if name else code


def query(component=None, floor=None, space=None, main=None, sub=None, equipment=None, group_by=None, md=None):
    """Counts in BIM. Each filter is a code or a list of codes. Returns {total_tags, total_elements, rows, filters}."""
    if not ensure_summary():
        return {"error": "no BIM data"}
    filters = {"component": component, "floor": floor, "space": space, "main": main, "sub": sub, "equipment": equipment}
    where, args = [], []
    for part, value in filters.items():
        if value:
            values = [str(v).strip().upper() for v in (value if isinstance(value, (list, tuple, set)) else [value])]
            where.append(f"{part} IN ({','.join('?' * len(values))})")
            args += values
    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    con = _connect()
    try:
        tags, elements = con.execute(f"SELECT COALESCE(SUM(tags),0), COALESCE(SUM(elements),0) FROM bim_summary{sql_where}",
                                     args).fetchone()
        rows = []
        if group_by in PARTS:
            rows = [{"code": r[0], "tags": r[1], "elements": r[2]} for r in con.execute(
                f"SELECT {group_by}, SUM(tags), SUM(elements) FROM bim_summary{sql_where} GROUP BY {group_by} "
                f"ORDER BY SUM(tags) DESC", args)]
    finally:
        con.close()
    nm = names(md)
    for r in rows:
        r["name"] = nm.get(group_by, {}).get(r["code"], "")
    return {"filters": {k: v for k, v in filters.items() if v}, "group_by": group_by, "total_tags": tags,
            "total_elements": elements, "rows": rows, "bim_data_as_of": bim_index.last_sync()}


def parse_question(text, md=None):
    """(filters, group_by) recognised in a question, or (None, None) when it isn't a counting question about BIM."""
    lowered = text.lower()
    if not any(w in lowered for w in QUESTION_WORDS):
        return None, None
    if not ensure_summary():
        return None, None
    known = known_values()
    tokens = re.findall(r"[A-Za-z0-9]+", text.upper())
    filters = {}
    import vicky_base
    words = vicky_base.synonym_hits(text)               # "กล้อง" -> CCTV, "คีย์การ์ด" -> ACCS ...
    for part in ("component", "main", "sub", "equipment"):
        hits = [t for t in tokens if t in known[part]]
        if part == "main":                                 # 2-letter codes: only when written as a word on its own
            hits = [t for t in hits if re.search(rf"(?<![A-Za-z0-9]){t}(?![A-Za-z0-9])", text)]
        hits += [c for c in words.get(part, []) if c in known[part]]
        if hits:
            filters[part] = list(dict.fromkeys(hits))
    m = re.search(r"(?:ชั้น|floor|level)\s*([A-Za-z0-9]{1,3})", text, re.IGNORECASE)
    if m:
        f = m.group(1).upper().rjust(3, "0")
        if f in known["floor"]:
            filters["floor"] = [f]
    # Sub systems named in words ("access control", "กล้องวงจรปิด" if the bundle has such a name)
    for code, name in names(md)["sub"].items():
        if name and len(name) >= 4 and name.lower() in lowered and code in known["sub"]:
            filters.setdefault("sub", []).append(code)
    group_by = next((g for words, g in GROUP_WORDS if any(w in lowered for w in words)), None)
    if not filters:
        return None, None
    return filters, group_by


def format_answer(result, lang="th", md=None):
    nm = names(md)
    th = lang == "th"
    f = result["filters"]
    what = " ".join(_label(p, ", ".join(f[p]) if isinstance(f[p], list) else f[p], nm)
                    for p in ("main", "sub", "equipment") if f.get(p)) or ("อุปกรณ์ทั้งหมด" if th else "all equipment")
    where = []
    for p in ("component", "floor", "space"):
        if f.get(p):
            value = ", ".join(f[p]) if isinstance(f[p], list) else f[p]
            where.append((f"ตึก {value}" if p == "component" else f"ชั้น {value}" if p == "floor" else f"ห้อง {value}")
                         if th else f"{p} {value}")
    place = " ".join(where) or ("ทุกตึก" if th else "all components")
    lines = [(f"ใน BIM {place} มี {what}: {result['total_tags']:,} ตัว (index codes ไม่ซ้ำ)"
              if th else f"In BIM, {place} has {what}: {result['total_tags']:,} (unique index codes)"),
             (f"elements ในโมเดล {result['total_elements']:,} | ข้อมูล BIM ณ {result['bim_data_as_of']}"
              if th else f"{result['total_elements']:,} model elements | BIM data as of {result['bim_data_as_of']}")]
    if result["rows"]:
        lines.append(("แยกตาม " if th else "By ") + PART_TH.get(result["group_by"], result["group_by"]) + ":")
        for r in result["rows"][:MAX_GROUP_ROWS]:
            lines.append(f"- {_label(result['group_by'], r['code'], nm)}: {r['tags']:,}")
        if len(result["rows"]) > MAX_GROUP_ROWS:
            lines.append(f"... และอีก {len(result['rows']) - MAX_GROUP_ROWS} รายการ" if th else
                         f"... and {len(result['rows']) - MAX_GROUP_ROWS} more")
    if result["total_tags"] == 0:
        lines.append("ไม่พบใน BIM ลองเช็กรหัสตึก/ระบบ หรือพิมพ์ /bimstatus ดูว่ามีข้อมูลตึกไหนบ้าง" if th else
                     "Nothing found in BIM; check the codes or type /bimstatus to see which components are loaded.")
    return "\n".join(lines)


def answer(text, lang="th", md=None):
    """Direct reply to a simple counting question about BIM, or None."""
    filters, group_by = parse_question(text, md)
    if not filters:
        return None
    return format_answer(query(group_by=group_by, md=md, **filters), lang, md)


def build_qa_workbook(out_path, md=None):
    """Excel of ready answers: every component x sub system and component x equipment, with names."""
    import pandas as pd
    if not ensure_summary():
        return None
    nm = names(md)
    con = _connect()
    try:
        by_sub = pd.read_sql("SELECT component, main, sub, SUM(tags) tags, SUM(elements) elements FROM bim_summary "
                             "GROUP BY component, main, sub ORDER BY component, main, sub", con)
        by_eq = pd.read_sql("SELECT component, main, sub, equipment, SUM(tags) tags, SUM(elements) elements "
                            "FROM bim_summary GROUP BY component, main, sub, equipment "
                            "ORDER BY component, main, sub, equipment", con)
        by_floor = pd.read_sql("SELECT component, floor, sub, SUM(tags) tags FROM bim_summary "
                               "GROUP BY component, floor, sub ORDER BY component, floor, sub", con)
    finally:
        con.close()
    by_sub.insert(3, "sub_name", by_sub["sub"].map(lambda c: nm["sub"].get(c, "")))
    by_eq.insert(4, "equipment_name", by_eq["equipment"].map(lambda c: nm["equipment"].get(c, "")))
    qa = []
    for r in by_sub.itertuples():
        label = f"{r.sub} ({r.sub_name})" if r.sub_name else r.sub
        qa.append([f"ตึก {r.component} ใน BIM มีอุปกรณ์ระบบ {label} กี่ตัว", f"{r.tags:,} ตัว ({r.elements:,} elements)",
                   r.component, r.sub, ""])
    for r in by_eq.itertuples():
        label = f"{r.equipment} ({r.equipment_name})" if r.equipment_name else r.equipment
        qa.append([f"ตึก {r.component} ใน BIM มี {r.main}-{r.sub}-{label} กี่ตัว", f"{r.tags:,} ตัว",
                   r.component, r.sub, r.equipment])
    qa = pd.DataFrame(qa, columns=["คำถาม", "คำตอบ", "Component", "Sub System", "Equipment"])
    with pd.ExcelWriter(out_path) as w:
        qa.to_excel(w, sheet_name="Q&A", index=False)
        by_sub.to_excel(w, sheet_name="By System", index=False)
        by_eq.to_excel(w, sheet_name="By Equipment", index=False)
        by_floor.to_excel(w, sheet_name="By Floor", index=False)
        for ws in w.book.worksheets:
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            for col in ws.columns:
                width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
                ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 10), 70)
    return out_path
