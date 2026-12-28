"""OBK index code validation for single codes typed in chat.

Lightweight port (no pandas) of validate_index_code.py; same rules and results.
The reference bundle (obk_ref_bundle.json) holds project data and is NOT committed;
point OBK_BUNDLE_PATH at it.
"""
import difflib
import json
import logging
import re

log = logging.getLogger("vicky")

_SUFFIX_RE = re.compile(r'\s*(?:-\s*[ATH]|-?\s*NONE)\s*$')

SPECIAL_TYPE_OVERRIDES = [
    {'patterns': ['ICTN-002DS', 'ICTN-003DS'], 'type': 'N/A', 'match': 'contains'},
]

PART_SPECS = [
    ("11", "Component", "Component", 3, True),
    ("12", "Floor", "Floor", 3, True),
    ("13", "Space", "Space", 4, True),
    ("4", "Main System", "Main System (AssetMainSys)", 2, False),
    ("5", "Sub System", "Sub System (AssetCategory)", 4, False),
    ("6", "Equipment", "Equipment Code", 6, False),
    ("7", "Running No.", "Running Number", 3, False),
]
PART_NAMES_TH = ["Component", "Floor", "Space", "Main System", "Sub System", "Equipment", "Running No."]


def _t(lang, th, en):
    """Pick the Thai or English text (en is used for every non-Thai language)."""
    return th if lang == 'th' else en

# Anything with 4+ dashes between letters/digits looks like an index code worth checking
CODE_CANDIDATE_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.]*(?:-[A-Za-z0-9_.]+){4,}(?:\s+NONE\b)?')


def load_master(path):
    with open(path, encoding='utf-8') as f:
        return master_from_dict(json.load(f))


def master_from_dict(b):
    """Reference bundle dict -> lookup sets (same as master_from_bundle in validate_index_code.py)."""
    md = {k: set(b[k]) for k in ['equipment_type', 'equipment_code', 'main_system', 'sub_system', 'bim_id']}
    approved = set()
    for k in b.get('approve', []):
        p = k.split('-')
        if len(p) != 3:
            continue
        md['main_system'].add(p[0]); md['sub_system'].add(p[1]); md['equipment_code'].add(p[2])
        md['equipment_type'].add(k); approved.add(k)
    md['approved'] = approved
    md['code_to_name'] = dict(zip(b['sub_keywords'], b['sub_names']))
    md['main_names'] = dict(b.get('main_names') or {})          # optional: newer bundles only
    md['equipment_names'] = dict(b.get('equipment_names') or {})
    md['keywords'] = list(b['sub_keywords'])
    # Pre-sorted lists for "did you mean" suggestions
    md['_locations'] = sorted(x for x in md['bim_id'] if x.count('-') == 2)
    md['_equipment_types'] = sorted(md['equipment_type'])
    return md


def has_exception_suffix(c):
    return bool(_SUFFIX_RE.search(c))


def strip_exception_suffix(c):
    return _SUFFIX_RE.sub('', c).rstrip()


def has_allf_area(c):
    return any('ALLF' in p for p in c.split('-')[:3])


def bim_floors(md):
    """Rule 2: Component-Floor of every BIM ID ("C3A-001" from "C3A-001-ME01"). Built once per reference table."""
    floors = md.get('bim_floor')
    if floors is None:
        floors = md['bim_floor'] = {"-".join(str(k).split("-")[:2]) for k in md['bim_id']
                                    if k and len(str(k).split("-")) >= 2}
    return floors

def validate_index_code(code, md):
    """Returns (result_en, result_th, TYPE, rules[]) — same as the original script with running_counts=None."""
    if has_allf_area(code):
        return "EXCEPTION (ALLF)", "ข้อยกเว้น (ALLF)", "N/A", ["EXCEPTION"]
    has_suffix = has_exception_suffix(code)
    chk = strip_exception_suffix(code) if has_suffix else code
    R, RT, cnt = [], [], []
    mandatory = planBoC = 0
    parts = chk.split('-')

    if len(chk) != 31:
        R.append("Rule 15: Index code length is not 31 characters"); RT.append("กฏ 15: Index code ต้องมี 31 ตัวอักษร"); mandatory += 1; cnt.append("15")
    if not re.fullmatch(r'[A-Z0-9-]+', chk):
        R.append("Rule 14: Special characters are not allowed"); RT.append("กฏ 14: ห้ามมีตัวอักษรพิเศษ (อนุญาตเฉพาะ A-Z 0-9 และ -)"); mandatory += 1; cnt.append("14")
    if len(parts) != 7:
        R.append("Rule 16: Index code must be split into 7 parts by 6 dashes"); RT.append("กฏ 16: ต้องแบ่งด้วยขีด (-) จำนวน 6 ตัว ได้ 7 ส่วน"); cnt.append("16"); mandatory += 1
        while len(parts) < 7:
            parts.append("X")
        parts = parts[:7]

    for i, (tag, en, th, n, official) in enumerate(PART_SPECS):
        if len(parts[i]) != n:
            if official:
                R.append(f"Rule {tag}: {en} must be {n} characters"); RT.append(f"กฏ {tag}: {th} ต้องมี {n} ตัวอักษร")
            else:
                R.append(f"Length: {en} must be {n} characters"); RT.append(f"ความยาว: {th} ต้องมี {n} ตัวอักษร")
            cnt.append(tag); mandatory += 1

    bim = md['bim_id']
    k_eq = f"{parts[3]}-{parts[4]}-{parts[5]}"
    k_loc = f"{parts[0]}-{parts[1]}-{parts[2]}"
    k_floor = f"{parts[0]}-{parts[1]}"
    if parts[0] not in bim:
        R.append("Rule 1: Component is not in Reference Table"); RT.append("กฏ 1: ไม่พบ Component นี้ใน Reference Table"); mandatory += 1; cnt.append("1")
    if k_loc not in bim:
        R.append("Rule 4: Location is not in Reference Table"); RT.append("กฏ 4: ไม่พบ Location นี้ใน Reference Table")
        R.append("Rule 3: CCDD is not in Reference Table"); RT.append("กฏ 3: ไม่พบ CCDD นี้ใน Reference Table")
        cnt += ["4", "3"]; mandatory += 1
        if k_floor not in bim_floors(md):
            R.append("Rule 2: Floor is not in Reference Table"); RT.append("กฏ 2: ไม่พบ Floor นี้ใน Reference Table"); mandatory += 1; cnt.append("2")
    if parts[5] not in md['equipment_code']:
        R.append("Rule 7: Equipment Type is not in Reference Table"); RT.append("กฏ 7: ไม่พบ Equipment Type นี้ใน Reference Table"); planBoC += 1; cnt.append("7")
    if k_eq not in md['equipment_type']:
        R.append("Rule 8: Asset Type is not in Reference Table"); RT.append("กฏ 8: ไม่พบ Asset Type นี้ใน Reference Table"); planBoC += 1; cnt.append("8")
    if parts[3] not in md['main_system']:
        R.append("Rule 5: AssetMainSys (Main System) is not in Reference Table"); RT.append("กฏ 5: ไม่พบ Main System นี้ใน Reference Table"); mandatory += 1; cnt.append("5")
    if parts[4] not in md['sub_system']:
        R.append("Rule 6: AssetCategory (Sub System) is not in Reference Table"); RT.append("กฏ 6: ไม่พบ Sub System นี้ใน Reference Table"); mandatory += 1; cnt.append("6")
    # Rule 9 (unique running number) needs a whole file, so it is skipped for single codes

    t = ''
    if planBoC: t = 'TYPE B OR C'
    if mandatory: t = 'TYPE C'
    if R:
        return "; ".join(R), "; ".join(RT), t, cnt
    if has_suffix:
        return "EXCEPTION (suffix)", "ข้อยกเว้น (suffix)", "N/A", ["EXCEPTION"]
    return "VALID TYPE A", "ผ่าน TYPE A", "TYPE A", cnt


def check_index_code(c):
    """Correct BIM Format (BFV)"""
    if len(c) != 31 or c.count('-') != 6:
        return False
    p = c.split('-')
    if len(p) != 7 or any(len(x) != n for x, n in zip(p, [3, 3, 4, 2, 4, 6, 3])):
        return False
    return bool(re.fullmatch(r'[A-Z0-9-]+', c))


def apply_override(code, t):
    if t != 'TYPE A':
        return t
    for r in SPECIAL_TYPE_OVERRIDES:
        for p in r['patterns']:
            if (code == p) if r['match'] == 'exact' else (p in code):
                return r['type']
    return t


def find_codes(text):
    """Pull index-code-looking tokens out of free text (repeats kept so duplicates can be flagged)."""
    return [m.group(0) for m in CODE_CANDIDATE_RE.finditer(text)]


# Asset Type = Main System-Sub System-Equipment, e.g. AC-AHUS-000AHU (rule 8), not part of a longer code
ASSET_TYPE_RE = re.compile(r"(?<![A-Za-z0-9-])[A-Za-z0-9]{2}-[A-Za-z0-9]{4}-[A-Za-z0-9]{6}(?![A-Za-z0-9-])")


def find_asset_types(text):
    return list(dict.fromkeys(m.group(0).upper() for m in ASSET_TYPE_RE.finditer(text or "")))


def format_asset_types(asset_types, md, lang='th'):
    """Short answer: which Asset Types are in the equipment reference (the table rule 8 checks)."""
    lines = [_t(lang, "Asset Type ในตารางอ้างอิง (Equipment)", "Asset Types in the reference (Equipment)")]
    found = 0
    for a in asset_types:
        if a in md['equipment_type']:
            found += 1
            note = "" if a.split('-')[2] in md['equipment_code'] else \
                _t(lang, f" (แต่ Equipment {a.split('-')[2]} ไม่อยู่ในตาราง: กฎ 7)", f" (but equipment {a.split('-')[2]} is not listed: rule 7)")
            lines.append(f"✅ {a}{note}")
        else:
            lines.append(f"❌ {a}")
    lines.append(_t(lang, f"พบ {found} จาก {len(asset_types)}", f"Found {found} of {len(asset_types)}"))
    return "\n".join(lines)


def check_code(code, md):
    """Validate one code and add hints a human can act on."""
    code = code.strip()
    if '_' in code:                      # drop the _point suffix like the file pipeline does
        code = code.split('_')[0]
    en, th, t, rules = validate_index_code(code, md)
    t = apply_override(code, t)
    parts = (strip_exception_suffix(code) if has_exception_suffix(code) else code).split('-')
    result = {
        'code': code, 'TYPE': t, 'reasons_th': th, 'reasons_en': en, 'rules': rules,
        'correct_bim_format': check_index_code(code), 'parts': parts, 'hints': [],
    }
    # hints are (thai, english) pairs
    if len(parts) >= 6:
        asset_type = '-'.join(parts[3:6])
        result['approved'] = asset_type in md['approved']
        result['category'] = md['code_to_name'].get(parts[4])
        if '8' in rules:
            close = difflib.get_close_matches(asset_type, md['_equipment_types'], n=3, cutoff=0.6)
            if close:
                result['hints'].append((f"Asset Type ที่ใกล้เคียงใน Reference Table: {', '.join(close)}",
                                        f"Closest Asset Types in the Reference Table: {', '.join(close)}"))
    if code != code.upper() and t != 'TYPE A':
        upper_type = apply_override(code.upper(), validate_index_code(code.upper(), md)[2])
        if upper_type == 'TYPE A':
            result['hints'].append((f"หากแก้เป็นตัวพิมพ์ใหญ่ {code.upper()} จะได้ Validation result TYPE A",
                                    f"In upper case, {code.upper()} gets Validation result TYPE A"))
    if len(parts) >= 3 and '4' in rules:
        loc = '-'.join(parts[:3])
        close = difflib.get_close_matches(loc, md['_locations'], n=3, cutoff=0.7)
        if close:
            result['hints'].append((f"Location ที่ใกล้เคียงใน Reference Table: {', '.join(close)}",
                                    f"Closest Locations in the Reference Table: {', '.join(close)}"))
    if t in ('TYPE C', 'TYPE B OR C'):
        from vicky_knowledge import fix_suggestion      # lazy: vicky_knowledge imports this module
        fixed = fix_suggestion(code, md)
        if fixed:
            fixed, sure = fixed
            result['hints'].append(
                (f"แนะนำให้แก้เป็น {fixed} (ได้ TYPE A)", f"Suggested fix: {fixed} (gets TYPE A)") if sure else
                (f"ตัวที่ใกล้เคียงที่สุดที่ผ่าน: {fixed} (ได้ TYPE A แต่เดาจากความใกล้เคียง ตรวจสอบก่อนใช้)",
                 f"Closest code that passes: {fixed} (TYPE A, a guess by similarity; check before using)"))
    return result


def reason_text(reason):
    """Display form of a rule message: 'กฎข้อ 8: ...', no parentheses."""
    reason = re.sub(r'^กฏ\s*', 'กฎข้อ ', reason)
    return re.sub(r'\s*\(([^)]*)\)', r' \1', reason).strip()


def pct_text(n, total):
    return f"{(n / total * 100 if total else 0):.2f}%"


TYPE_ORDER = ['TYPE A', 'TYPE B', 'TYPE B OR C', 'TYPE C', 'N/A']


def summary_lines(total, dup_count, dup_lines, running_dup_count, type_counts, type_c_codes=(), lang='th'):
    """The agreed summary: total index codes, Incorrect (TYPE C and duplicates), Validation result."""
    lines = [_t(lang, f"index codes ทั้งหมด: {total:,}", f"Total index codes: {total:,}"), "", "Incorrect"]
    type_c = type_counts.get('TYPE C', 0)
    lines.append(f"- TYPE C: {type_c:,} index codes")
    lines += [f"  {c}" for c in type_c_codes]
    if type_c > len(type_c_codes) and type_c_codes:
        lines.append(_t(lang, f"  และอีก {type_c - len(type_c_codes):,} index codes ดูในไฟล์ผล validation",
                        f"  and {type_c - len(type_c_codes):,} more index codes in the validation result file"))
    if dup_count:
        lines.append(_t(lang, f"- พบ index codes ซ้ำ: {dup_count:,} index codes",
                        f"- Duplicate index codes: {dup_count:,} index codes"))
        lines += dup_lines
    if running_dup_count:
        lines.append(_t(lang, f"- พบ Running Number ซ้ำ TYPE B: {running_dup_count:,} index codes",
                        f"- Duplicate running numbers TYPE B: {running_dup_count:,} index codes"))
    lines += ["", "Validation result"]
    order = TYPE_ORDER + [t for t in type_counts if t not in TYPE_ORDER]
    for typ in order:
        n = type_counts.get(typ, 0)
        if n:
            lines.append(f"- {typ}: {n:,} index codes {pct_text(n, total)}")
    return lines


def _bim_line(elements, lang):
    if not elements:
        return _t(lang, "BIM: ไม่พบ", "BIM: not found")
    e = elements[0]
    sheet = f"sheet {e['source_sheet']}" if e.get("source_sheet") else ""
    where = " | ".join(x for x in [e.get("bim_file"), sheet, e.get("discipline"), e.get("category"), e.get("family")] if x)
    status = f" | Status {e['status']}" if e.get("status") else ""
    return _t(lang, f"BIM: พบ {len(elements)} elements", f"BIM: {len(elements)} elements") + f" | {where}{status}"


TYPE_SHORT = {'TYPE A': 'A', 'TYPE B': 'B', 'TYPE B OR C': 'B/C', 'TYPE C': 'C', 'N/A': 'N/A'}


def short_result(r, lang='th'):
    """One-cell validation result: ผ่าน / EXCEPTION (ALLF) / กฎ 2,3,4 ยาว Equipment."""
    if r['TYPE'] == 'TYPE A':
        return _t(lang, "ผ่าน", "OK")
    reasons = r['reasons_en'] or ''
    if reasons.startswith('EXCEPTION') or not reasons or reasons == 'VALID TYPE A':
        return reasons or r['TYPE'] or '-'
    rules, lengths = [], []
    for reason in reasons.split('; '):
        m = re.match(r'Rule (\d+):', reason)
        if m:
            rules.append(m.group(1))
        elif reason.startswith('Length: '):
            lengths.append(reason[len('Length: '):].split(' must')[0])
    parts = []
    if rules:
        parts.append(_t(lang, "กฎ ", "Rule ") + ",".join(sorted(dict.fromkeys(rules), key=int)))
    if lengths:
        parts.append(_t(lang, "ยาว ", "length ") + ",".join(dict.fromkeys(lengths)))
    return " ".join(parts) or (r['TYPE'] or '-')


def format_table(results, lang='th', bim=None):
    """Compact per-code table for several index codes: ASSET ID | TYPE | Result | BIM."""
    unique = list({r['code']: r for r in results}.values())
    rows = ["---- " + _t(lang, "ผลรายตัว", "Per index code") + " ----",
            "ASSET ID | TYPE | Validation result | Found in BIM"]
    for i, r in enumerate(unique, 1):
        found = "-" if bim is None else ("Y" if bim.get(r['code'].upper()) else "N")
        rows.append(f"{i}. {r['code']} | {TYPE_SHORT.get(r['TYPE'], r['TYPE'] or '-')} | {short_result(r, lang)} | {found}")
    return rows


def format_report(results, lang='th', bim=None, bim_as_of=None, compact=None):
    """Report for index codes typed in chat, in the agreed OBK format (no Markdown, no parentheses).

    bim: optional {index code: [BIM elements]} from bim_index.lookup, shown per code and as a summary.
    compact: a short table instead of the per-code details (default: when there is more than one index code).
    """
    from collections import Counter
    total = len(results)
    seen = Counter(r['code'] for r in results)
    dup_codes = [c for c, n in seen.items() if n > 1]
    type_counts = Counter(r['TYPE'] or '-' for r in results)

    lines = [_t(lang, "ผล validation index codes", "Index codes validation result")]
    dup_lines = [_t(lang, f"  {c} ซ้ำ {seen[c]} ครั้ง", f"  {c} appears {seen[c]} times") for c in dup_codes]
    unique = list({r['code']: r for r in results}.values())
    if compact is None:
        compact = len(unique) > 1
    # in the table the TYPE C codes are listed already
    type_c_codes = [] if compact else list(dict.fromkeys(r['code'] for r in results if r['TYPE'] == 'TYPE C'))
    lines += summary_lines(total, len(dup_codes), dup_lines, 0, type_counts, type_c_codes, lang)
    if bim is not None:
        unique_codes = list(dict.fromkeys(r['code'].upper() for r in results))
        found = sum(1 for c in unique_codes if bim.get(c))
        n = len(unique_codes)
        pct = lambda k: f"{(k / n * 100 if n else 0):.2f}%"
        lines += ["", bim_as_of or "BIM",
                  _t(lang, f"- พบใน BIM: {found:,} index codes {pct(found)}", f"- Found in BIM: {found:,} index codes {pct(found)}"),
                  _t(lang, f"- ไม่พบใน BIM: {n - found:,} index codes {pct(n - found)}", f"- Not in BIM: {n - found:,} index codes {pct(n - found)}")]
    if compact:
        lines += [""] + format_table(results, lang, bim)
        if bim is None:
            lines.append(_t(lang, "Found in BIM: - = ยังไม่มีข้อมูล BIM", "Found in BIM: - = no BIM data"))
        fixes = []
        for i, r in enumerate(unique, 1):
            for th, en in r['hints']:
                if th.startswith(("แนะนำให้แก้เป็น", "ตัวที่ใกล้เคียงที่สุด", "หากแก้เป็นตัวพิมพ์ใหญ่")):
                    fixes.append(f"{i}. {th if lang == 'th' else en}")
                    break
        if fixes:
            lines += ["", _t(lang, "แนะนำให้แก้:", "Suggested fixes:")] + fixes[:20]
            if len(fixes) > 20:
                lines.append(_t(lang, f"... และอีก {len(fixes) - 20} ตัว", f"... and {len(fixes) - 20} more"))
        lines += ["", _t(lang, "ส่ง index code ทีละตัวเพื่อดูรายละเอียดและข้อเสนอแนะ",
                         "Send one index code at a time for details and suggestions."),
                  _t(lang, "หมายเหตุ: ไม่ครอบคลุมกฎข้อ 9 Running Number ซ้ำ ซึ่งต้อง validate จากไฟล์ทั้งชุด",
                     "Note: Rule 9 duplicate running numbers needs the whole file.")]
        return "\n".join(lines).strip()
    lines += ["", _t(lang, "รายละเอียด", "Details")]
    for i, r in enumerate(unique, 1):
        lines.append(f"{i}. {r['code']}")
        lines.append(f"Validation result: {r['TYPE'] or '-'}")
        if bim is not None:
            lines.append(_bim_line(bim.get(r['code'].upper(), []), lang))
        reasons = r['reasons_th'] if lang == 'th' else r['reasons_en']
        if r['TYPE'] != 'TYPE A' and reasons:
            lines.append(_t(lang, "กฎที่ไม่ผ่าน:", "Failed rules:"))
            lines += [f"- {reason_text(reason)}" for reason in reasons.split('; ')]
        lines.append(_t(lang, "รูปแบบ BIM BFV: ", "BIM format BFV: ")
                     + (_t(lang, "ถูกต้อง", "correct") if r['correct_bim_format'] else _t(lang, "ไม่ถูกต้อง", "incorrect")))
        if 'approved' in r:
            lines.append(_t(lang, "Asset Type ใน approved list: ", "Asset Type in approved list: ")
                         + (_t(lang, "อยู่", "yes") if r['approved'] else _t(lang, "ไม่อยู่", "no")))
        if r.get('category'):
            lines.append(_t(lang, "หมวดระบบ: ", "System category: ") + r['category'].strip())
        if len(r['parts']) == 7:
            lines.append(_t(lang, "องค์ประกอบ: ", "Parts: ") + " | ".join(f"{n} {p}" for n, p in zip(PART_NAMES_TH, r['parts'])))
        if r['hints']:
            lines.append(_t(lang, "ข้อเสนอแนะ:", "Suggestions:"))
            lines += [f"- {h[0] if lang == 'th' else h[1]}" for h in r['hints']]
        lines.append("")
    lines.append(_t(lang,
                    "หมายเหตุ: validation index codes รายตัวไม่ครอบคลุมกฎข้อ 9 Running Number ซ้ำ ซึ่งต้อง validate จากไฟล์ทั้งชุด",
                    "Note: validating single index codes does not cover Rule 9 duplicate running numbers, which needs the whole file."))
    return "\n".join(lines).strip()


def get_master():
    """Current reference data (bundle + live sources, refreshed automatically); None if nothing is configured."""
    import obk_reference
    return obk_reference.get_master()
