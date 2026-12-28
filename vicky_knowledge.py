"""Vicky Base knowledge: what the reference bundle and BIM already know about codes, answered without an AI.

- explain_codes("CCTV คืออะไร")      -> what the code is (part, name, where it belongs, how many in BIM)
- find_codes_by_name("กล้องใช้รหัสอะไร") -> which codes / Asset Types to use for a thing named in words
- fix_suggestion(code, md)          -> a corrected index code that passes (TYPE A), for /check of one code
"""
import itertools
import re

import bim_index
import bim_qa
import obk_validator
import vicky_base

EXPLAIN_WORDS = ("คืออะไร", "คือ", "หมายถึง", "ย่อมาจาก", "ย่อจาก", "ชื่อเต็ม", "แปลว่า", "อะไรนะ", "ระบบอะไร",
                 "อุปกรณ์อะไร", "what is", "what's", "whats", "meaning", "stands for", "mean")
FIND_WORDS = ("รหัส", "โค้ด", "code", "asset type", "ตั้งชื่อ", "ใช้ตัวไหน", "ใช้อะไร", "ใส่อะไร", "ใช้ main", "ใช้ sub")
STOP = {"CODE", "WHAT", "IS", "THE", "ASSET", "TYPE", "OF", "FOR", "INDEX", "BIM", "MEAN", "MEANING", "STANDS",
        "USE", "WHICH", "IN", "A", "AN", "AND", "OR", "TO", "IT", "VICKY", "OBK"}
MAX_LIST = 8


def _parts(md):
    """{part: set of codes} from the reference tables (and the BIM DB when it is there)."""
    out = {"main": set(md.get("main_system", ())), "sub": set(md.get("sub_system", ())),
           "equipment": set(md.get("equipment_code", ())),
           "component": {b for b in md.get("bim_id", ()) if "-" not in b and len(b) == 3}}
    if bim_index.ready() and bim_qa.ensure_summary():
        known = bim_qa.known_values()
        for part in out:
            out[part] |= known.get(part, set())
    return out


def _bim_count(**filters):
    if not bim_index.ready():
        return None
    r = bim_qa.query(group_by="component", **filters)
    return None if r.get("error") else r


def _where_in_bim(r):
    if not r:
        return ""
    if not r["total_tags"]:
        return "ใน BIM: ยังไม่มี"
    by = ", ".join(f"{x['code']} {x['tags']:,}" for x in r["rows"][:MAX_LIST])
    return f"ใน BIM: {r['total_tags']:,} ตัว ({by})"


def _asset_types(md, part, code):
    idx = {"main": 0, "sub": 1, "equipment": 2}[part]
    return sorted(t for t in md.get("equipment_type", ()) if t.count("-") == 2 and t.split("-")[idx] == code)


def _explain_one(code, part, md, nm):
    name = nm.get(part, {}).get(code, "")
    title = {"main": "Main System", "sub": "Sub System", "equipment": "Equipment", "component": "Component (ตึก)"}[part]
    in_ref = code in {"main": md.get("main_system", ()), "sub": md.get("sub_system", ()),
                      "equipment": md.get("equipment_code", ()), "component": md.get("bim_id", ())}[part]
    lines = [f"{code} = {title}" + (f": {name}" if name else "") + ("" if in_ref else " (ไม่มีในตารางอ้างอิง มีแค่ใน BIM)")]
    if part == "component":
        floors = sorted({b.split("-")[1] for b in md.get("bim_id", ()) if b.startswith(code + "-") and b.count("-") >= 1})
        if floors:
            lines.append(f"ชั้นในตารางอ้างอิง {len(floors)} ชั้น: {', '.join(floors[:12])}" + (" ..." if len(floors) > 12 else ""))
        r = _bim_count(component=code)
        if r:
            lines.append(f"ใน BIM: {r['total_tags']:,} index codes")
        return "\n".join(lines)
    types = _asset_types(md, part, code)
    if part == "sub":
        mains = sorted({t.split("-")[0] for t in types})
        if mains:
            lines.append("อยู่ใต้ Main System: " + ", ".join(f"{m} ({nm['main'].get(m)})" if nm["main"].get(m) else m
                                                         for m in mains))
    if part == "main":
        subs = sorted({t.split("-")[1] for t in types})
        if subs:
            lines.append(f"Sub System {len(subs)} ตัว: " + ", ".join(subs[:12]) + (" ..." if len(subs) > 12 else ""))
    if types and part != "main":
        lines.append(f"Asset Type ที่ใช้ได้ ({len(types)}): " + ", ".join(types[:MAX_LIST])
                     + (" ..." if len(types) > MAX_LIST else ""))
    where = _where_in_bim(_bim_count(**{part: code}))
    if where:
        lines.append(where)
    return "\n".join(lines)


def explain_codes(text, md, lang="th"):
    """'CCTV คืออะไร', 'ADSMOK หมายถึงอะไร', 'CM-ACCS คือ' -> answer from the tables, or None."""
    if lang != "th" or md is None or len(text) > 120:
        return None
    lowered = text.lower()
    if not any(w in lowered for w in EXPLAIN_WORDS):
        return None
    tokens = [t for t in dict.fromkeys(re.findall(r"[A-Za-z0-9]{2,6}", text)) if t.upper() not in STOP]
    if not tokens:
        return None
    parts, nm = _parts(md), bim_qa.names(md)
    found = []
    for t in tokens:
        up = t.upper()
        if len(up) == 2 and t != up:          # "ac" in a sentence is a word, "AC" is a code
            continue
        for part in ("component", "main", "sub", "equipment"):
            if up in parts[part]:
                found.append((up, part))
    if not found:
        return None
    blocks = [_explain_one(code, part, md, nm) for code, part in found[:4]]
    return "\n\n".join(blocks) + f"\n(จากตารางอ้างอิง{' และ BIM ' + bim_index.last_sync() if bim_index.ready() else ''})"


def find_codes_by_name(text, md, lang="th"):
    """'กล้องวงจรปิดใช้รหัสอะไร', 'smoke detector code' -> codes and Asset Types to use, or None."""
    if lang != "th" or md is None or len(text) > 120:
        return None
    lowered = text.lower()
    if not any(w in lowered for w in FIND_WORDS):
        return None
    parts, nm = _parts(md), bim_qa.names(md)
    hits = []                                         # (part, code)
    for part, codes in vicky_base.synonym_hits(text).items():
        hits += [(part, c) for c in codes if c in parts.get(part, ())]
    words = [w for w in re.findall(r"[a-z]{3,}|[\u0e00-\u0e7f]{3,}", lowered) if w.upper() not in STOP
             and w not in ("รหัส", "โค้ด", "อะไร", "ตัวไหน", "ใช้อะไร", "ตั้งชื่อ", "อุปกรณ์", "ระบบ")]
    for part in ("sub", "equipment", "main"):
        for code, name in nm[part].items():
            n = str(name or "").lower()
            if n and any(len(w) >= 4 and w in n for w in words) and code in parts[part]:
                hits.append((part, code))
    hits = list(dict.fromkeys(hits))
    if not hits:
        return None
    lines = ["รหัสที่ตรงกับที่ถามค่ะ"]
    for part, code in hits[:6]:
        name = nm[part].get(code, "")
        types = _asset_types(md, part, code)
        line = f"- {code}" + (f" ({name})" if name else "") + f" [{part}]"
        if types:
            line += ": " + ", ".join(types[:5]) + (" ..." if len(types) > 5 else "")
        lines.append(line)
    lines.append("รูปแบบ index code: Component-Floor-Space-Main-Sub-Equipment-Running เช่น CUP-006-0012-"
                 + (_asset_types(md, *hits[0])[:1] or ["CM-CCTV-CAMERA"])[0] + "-001")
    return "\n".join(lines)


_TYPO = str.maketrans({"O": "0", "I": "1", "L": "1"})


def _obvious_locations(loc):
    """Fixes a person would make without thinking: letter O -> 0, I/L -> 1, missing leading zeros."""
    p = loc.split("-")
    if len(p) != 3:
        return []
    floors = dict.fromkeys([p[1], p[1].translate(_TYPO), p[1].rjust(3, "0"), p[1].translate(_TYPO).rjust(3, "0")])
    spaces = dict.fromkeys([p[2], p[2].translate(_TYPO), p[2].rjust(4, "0"), p[2].translate(_TYPO).rjust(4, "0")])
    return [f"{p[0]}-{f}-{sp}" for f in floors for sp in spaces if f"{p[0]}-{f}-{sp}" != loc]


def fix_suggestion(code, md, max_tries=60):
    """(an index code close to `code` that gets TYPE A, sure) or None.
    sure=True: only obvious fixes (upper case, O->0, leading zeros); False: the closest match, check before using."""
    import difflib
    code = code.strip().upper().split("_")[0]
    parts = code.split("-")
    if len(parts) != 7 or md is None:
        return None
    loc, asset, run = "-".join(parts[:3]), "-".join(parts[3:6]), parts[6]
    sure_locs = [loc] if loc in md["bim_id"] else [x for x in _obvious_locations(loc) if x in md["bim_id"]]
    sure_assets = [asset] if asset in md["equipment_type"] else []
    runs = [run] if re.fullmatch(r"[0-9A-Z]{3}", run) else [re.sub(r"[^0-9A-Z]", "", run.translate(_TYPO)).rjust(3, "0")[-3:]]
    near_locs = sure_locs or difflib.get_close_matches(loc, md["_locations"], n=3, cutoff=0.7)
    near_assets = sure_assets or difflib.get_close_matches(asset, md["_equipment_types"], n=3, cutoff=0.6)
    for sure, locs, assets in ((True, sure_locs, sure_assets), (False, near_locs, near_assets)):
        for l, a, r in itertools.islice(itertools.product(locs, assets, runs), max_tries):
            candidate = f"{l}-{a}-{r}"
            if candidate == code:
                continue
            t = obk_validator.apply_override(candidate, obk_validator.validate_index_code(candidate, md)[2])
            if t == "TYPE A":
                return candidate, sure
    return None
