"""Vicky Base: what Vicky answers on this computer before asking an AI.

1. Words -> codes ("กล้อง" -> CCTV, "คีย์การ์ด" -> ACCS) for BIM questions (synonym_hits).
2. A local Q&A (FAQ): commands, rules, TYPEs, N/A and exceptions, how to update... (faq_answer).
   Add or replace entries in vicky_faq.json next to the program:
       [{"keys": ["ห้องประชุม", "meeting room"], "answer": "..."}]
3. A cache of AI answers to general questions that used no data or tools (cache_get / cache_put).
4. Counters of who answered (stats_text, for /model).
5. Small talk (สวัสดี / ขอบคุณ) answered locally, no AI.
6. Code knowledge from the reference bundle + BIM: "CCTV คืออะไร" (explain_codes),
   "กล้องใช้รหัสอะไร" (find_codes_by_name).
7. Learning: questions that still needed the AI are logged (/learn), an AI answer can be kept for good (/keep N),
   and admins teach answers directly (/teach คำถาม = คำตอบ, /forget คำถาม, /faq).
"""
import difflib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import Counter

from app_paths import APP_DIR

log = logging.getLogger("vicky")

FAQ_FILE = os.getenv("VICKY_FAQ_FILE") or os.path.join(APP_DIR, "vicky_faq.json")
CACHE_DB = os.getenv("VICKY_CACHE_DB") or os.path.join(APP_DIR, "vicky_cache.db")
CACHE_DAYS = float(os.getenv("VICKY_CACHE_DAYS", "7"))       # 0 = don't cache AI answers
FAQ_MAX_CHARS = 160

# ---------------------------------------------------------------- 1. words -> codes
# (part, code): only used when the code really exists in BIM
SYNONYMS = {
    "กล้องวงจรปิด": ("sub", "CCTV"), "กล้อง": ("sub", "CCTV"), "cctv": ("sub", "CCTV"), "camera": ("equipment", "CAMERA"),
    "คีย์การ์ด": ("sub", "ACCS"), "คีการ์ด": ("sub", "ACCS"), "access control": ("sub", "ACCS"),
    "ควบคุมการเข้าออก": ("sub", "ACCS"), "เข้าออก": ("sub", "ACCS"),
    "สัญญาณเตือนไฟไหม้": ("sub", "FIRE"), "แจ้งเหตุเพลิงไหม้": ("sub", "FIRE"), "fire alarm": ("sub", "FIRE"),
    "ตรวจจับควัน": ("equipment", "ADSMOK"), "smoke detector": ("equipment", "ADSMOK"),
    "ลิฟต์": ("sub", "LIFT"), "ลิฟท์": ("sub", "LIFT"), "lift": ("sub", "LIFT"), "elevator": ("sub", "LIFT"),
    "บันไดเลื่อน": ("sub", "ESCL"), "escalator": ("sub", "ESCL"),
    "แอร์": ("main", "AC"), "ปรับอากาศ": ("main", "AC"), "air condition": ("main", "AC"),
    "fcu": ("sub", "FCUS"), "แฟนคอยล์": ("sub", "FCUS"), "fan coil": ("sub", "FCUS"),
    "ahu": ("sub", "AHUS"), "air handling": ("sub", "AHUS"),
    "พัดลมดูดอากาศ": ("sub", "EXFF"), "exhaust fan": ("sub", "EXFF"),
    "ไฟฟ้า": ("main", "EE"), "electrical": ("main", "EE"),
    "สุขาภิบาล": ("main", "SN"), "ประปา": ("main", "SN"), "plumbing": ("main", "SN"),
    "ดับเพลิง": ("main", "FP"), "fire protection": ("main", "FP"), "สปริงเกอร์": ("main", "FP"),
    "ไอซีที": ("sub", "ICTN"), "เครือข่าย": ("sub", "ICTN"),
    "เสาไฟ": ("sub", "POLE"), "pole": ("sub", "POLE"),
}


def synonym_hits(text):
    """{part: [codes]} for words in the text (longest words first, so กล้องวงจรปิด wins over กล้อง)."""
    lowered = text.lower()
    out = {}
    for word in sorted(SYNONYMS, key=len, reverse=True):
        if word in lowered:
            part, code = SYNONYMS[word]
            out.setdefault(part, [])
            if code not in out[part]:
                out[part].append(code)
            lowered = lowered.replace(word, " ")
    return out


# ---------------------------------------------------------------- 2. local Q&A
RULES = {
    "1": "Component (3 ตัวแรก เช่น CUP) ต้องมีในตารางอ้างอิง Area Code ไม่มี = TYPE C",
    "2": "Floor (Component-Floor เช่น CUP-006) ต้องมีในตารางอ้างอิง ผ่านถ้ามี Location ใดขึ้นต้นด้วย Component-Floor นั้น ไม่ผ่าน = TYPE C",
    "3": "CCDD/Location (Component-Floor-Space เช่น CUP-006-0012) ต้องมีในตาราง Area Code ไม่มี = TYPE C (กฎ 3 และ 4 ตรวจคู่กัน)",
    "4": "Location (Component-Floor-Space) ต้องมีในตาราง Area Code ไม่มี = TYPE C",
    "5": "Main System (ส่วนที่ 4 เช่น AC, CM) ต้องมีในตาราง Mapping ไม่มี = TYPE C",
    "6": "Sub System (ส่วนที่ 5 เช่น AHUS, CCTV) ต้องมีในตาราง Mapping ไม่มี = TYPE C",
    "7": "Equipment (ส่วนที่ 6 เช่น CAMERA) ต้องมีในตาราง Equipment ไม่มี = TYPE B OR C",
    "8": "Asset Type (Main-Sub-Equipment เช่น CM-CCTV-CAMERA) ต้องมีในตาราง Equipment ไม่มี = TYPE B OR C",
    "9": "Running number ต้องไม่ซ้ำกันในไฟล์เดียวกัน ซ้ำ = TYPE B (ตรวจได้เฉพาะตอนตรวจทั้งไฟล์)",
    "11": "Component ต้องยาว 3 ตัวอักษร",
    "12": "Floor ต้องยาว 3 ตัวอักษร (เช่น 006, 00G, 0B1)",
    "13": "Space ต้องยาว 4 ตัวอักษร",
    "14": "ใช้ได้เฉพาะ A-Z ตัวพิมพ์ใหญ่ 0-9 และขีด (-) ห้ามตัวเล็ก ช่องว่าง หรืออักขระพิเศษ = TYPE C",
    "15": "ต้องยาว 31 ตัวอักษรพอดี = TYPE C ถ้าไม่ใช่",
    "16": "ต้องแบ่งด้วยขีด 6 ตัว ได้ 7 ส่วน (Component-Floor-Space-Main-Sub-Equipment-Running) = TYPE C ถ้าไม่ใช่",
}

BUILT_IN_FAQ = [
    {"keys": ["คุณคือใคร", "เธอคือใคร", "เป็นใคร", "แนะนำตัว", "vicky คือ", "who are you"],
     "answer": "หนูชื่อ Vicky เป็นผู้ช่วย AI ของบริษัท NXY ดูแลงานโครงการ OBK ค่ะ ตรวจ index codes, เทียบ BIM, "
               "สรุปไฟล์ Raw Data และหาเอกสารของทีมได้ พิมพ์ \"ทำอะไรได้บ้าง\" เพื่อดูคำสั่งทั้งหมดค่ะ"},
    {"keys": ["ทำอะไรได้บ้าง", "ใช้งานยังไง", "ใช้ยังไง", "คำสั่งมีอะไร", "มีคำสั่งอะไร", "วิธีใช้", "help"],
     "answer": "คำสั่งหลักของหนูค่ะ\n"
               "- /check ตามด้วย index codes หรือส่งไฟล์แล้วพิมพ์ /check: ตรวจ index codes และเทียบ BIM\n"
               "- /check FAS, /check ACS, /check BMS: ตรวจเฉพาะระบบ\n"
               "- /summary: ตารางสรุป Raw Data เป็น Excel\n"
               "- /rawfinal: ส่งไฟล์ Final กับ Raw File แล้วเทียบกัน (Y/N/-)\n"
               "- /bim ตามด้วย index codes: ค้นใน BIM | /bimstatus: สถานะข้อมูล BIM\n"
               "- ถาม \"ตึก CUP มี ACCS กี่ตัว\": นับจาก BIM | /bimqa: ไฟล์ Q&A จาก BIM\n"
               "- /docs: เอกสารของทีม | /refs: สถานะตารางอ้างอิง | /model: AI ที่ใช้อยู่\n"
               "- ถาม \"CCTV คืออะไร\" หรือ \"กล้องใช้รหัสอะไร\": ตอบจากตารางอ้างอิง + BIM\n"
               "- ผู้ดูแล: /admin, /run, /refresh, /bimsync | Vicky.exe: /update, /version\n"
               "- สอนหนู (ผู้ดูแล): /teach คำถาม = คำตอบ, /forget, /learn, /keep | ดูที่สอนไว้: /faq"},
    {"keys": ["ตรวจไฟล์ยังไง", "check ไฟล์ยังไง", "ตรวจ index code ยังไง", "validate ยังไง", "ตรวจยังไง"],
     "answer": "ส่งไฟล์ Excel/CSV ที่มีคอลัมน์ index code (เช่น Asset ID, Name, Honeywell Point Name, NEW INDEX CODE) "
               "แล้วพิมพ์ /check ค่ะ หรือพิมพ์ /check ตามด้วย index codes ได้เลย ถ้าส่งหลายตัวจะตอบเป็นตารางสั้นๆ"},
    {"keys": ["check fas", "ตรวจ fas", "fas คือ", "กรณีพิเศษ"],
     "answer": "/check FAS ตรวจเฉพาะ index codes ที่มี CM-FIRE ค่ะ ตัวที่เป็น fire และเข้ากฎพิเศษเป็น N/A กรณีพิเศษ "
               "นับแยก ไม่เทียบ BIM\n- กฎ 1: ลงท้ายตัวอักษรเดี่ยว -A -T -L -R -H\n"
               "- กฎ 2: CM-FIRE ชนิด 0KEYSW ADKEYS TBLAMP FSPEAK TLJACK ADSTOB FARACK FIRECP MONITR หรือขึ้นต้น INT/INI หรือลงท้าย MOD"},
    {"keys": ["check acs", "ตรวจ acs", "acs คือ"],
     "answer": "/check ACS ตรวจเฉพาะ index codes ที่มี CM-ACCS ค่ะ ทั้งในไฟล์และฝั่ง BIM ไม่มีกฎพิเศษ N/A"},
    {"keys": ["check bms", "ตรวจ bms", "bms คือ"],
     "answer": "/check BMS ไฟล์ต้นทางตรวจทุกตัว ยกเว้น CM-ACCS CM-CCTV CM-FIRE ค่ะ ฝั่ง BIM เทียบเฉพาะ Asset Type ของ BMS "
               "(รายการใน bms_asset_types.py หรือไฟล์ bms_asset_types.txt) และตัด 3 ระบบนั้นออกเหมือนกัน"},
    {"keys": ["type a คือ", "type b คือ", "type c คือ", "type คืออะไร", "b or c คือ", "type a b c"],
     "answer": "ผล validation ค่ะ\n- TYPE A: ผ่านทุกกฎ\n- TYPE B: Running number ซ้ำในไฟล์ (กฎ 9)\n"
               "- TYPE B OR C: Equipment หรือ Asset Type ไม่อยู่ในตาราง (กฎ 7, 8)\n"
               "- TYPE C: ผิดกฎบังคับ เช่น ความยาว รูปแบบ Component Floor Location Main/Sub System\n"
               "- N/A: ข้อยกเว้น (ALLF, ลงท้าย -A/-T/-H/NONE, ICTN-002DS/003DS)"},
    {"keys": ["n/a คือ", "na คือ", "ข้อยกเว้น", "exception", "allf", "suffix คือ"],
     "answer": "N/A และข้อยกเว้นค่ะ\n- EXCEPTION (ALLF): มี ALLF ใน Component-Floor-Space ไม่ตรวจต่อ\n"
               "- EXCEPTION (suffix): ลงท้าย -A -T -H หรือ NONE ตัดท้ายแล้วผ่านทุกกฎ\n"
               "- N/A: ICTN-002DS / ICTN-003DS ที่ผ่าน TYPE A\n- N/A กรณีพิเศษ: เฉพาะ /check FAS\n"
               "- /rawfinal ใส่ - ให้ตัวพวกนี้ และอุปกรณ์ยกเว้น SCUNIT MCUNIT CONTPC FASRMX RRDETC 0FAAPS TLJACK ADSTOB FSPEAK EMERBG"},
    {"keys": ["bfv คือ", "qlt คือ", "bfv", "qlt"],
     "answer": "BFV (Correct BIM Format) = รูปแบบถูกต้อง: 7 ส่วน ความยาว 3-3-4-2-4-6-3 ใช้ A-Z 0-9 - (ไม่เทียบตาราง)\n"
               "QLT = สัดส่วนที่ได้ TYPE A ค่ะ"},
    {"keys": ["rawfinal คือ", "rawfinal ยังไง", "เทียบ raw", "raw file กับ final", "final กับ raw"],
     "answer": "/rawfinal: ส่งไฟล์ Final (ชื่อมี Final_Index_Code หรือ to_iviva) กับ Raw File แล้วพิมพ์ /rawfinal ค่ะ "
               "ได้ไฟล์ Final ที่มีคอลัมน์ Found in Map Raw File ? (Y/N/-) ทุกชีท, ชีท Raw File และไฟล์ "
               "<ระบบ>-<Component>-Mismatch-RawFile.xlsx เฉพาะ N พร้อม Found in BIM ?"},
    {"keys": ["อัปเดต bundle", "bundle ยังไง", "ตารางอ้างอิงอัปเดต", "อัปเดตตารางอ้างอิง", "obk_ref_bundle"],
     "answer": "อัปเดตตารางอ้างอิงได้ 2 ทางค่ะ\n1. ตั้ง OBK_MAPPING_FILE, OBK_AREA_FILE, OBK_EQUIPMENT_SHEET_URL ใน .env "
               "แล้วพิมพ์ /refresh (หรือรอ 30 นาที)\n2. ผู้ดูแลสั่ง \"สร้าง bundle ใหม่\" (bundle_rebuild) หรือรัน "
               "python validate_index_code.py --mapping ... --location ... --approve gsheet --build-bundle obk_ref_bundle.json"},
    {"keys": ["อัปเดต bim ยังไง", "bim อัปเดตยังไง", "อัปเดตข้อมูล bim", "bim db"],
     "answer": "ข้อมูล BIM อัปเดตได้ค่ะ: ผู้ดูแลสั่ง \"อัปเดต BIM\" (/run bim_update), พิมพ์ /bimsync เพื่อโหลดจาก Drive "
               "หรือรัน python update_bim_db.py ดูสถานะด้วย /bimstatus"},
    {"keys": ["อัปเดตโปรแกรม", "อัปเดต vicky", "อัปเดต exe", "update exe", "โหลด vicky"],
     "answer": "Vicky.exe พิมพ์ /update ได้เลยค่ะ โปรแกรมจะโหลดรุ่นใหม่จาก GitHub Releases มาทับเองแล้วเปิดใหม่ "
               "(ไฟล์ข้อมูลไม่ถูกแตะ) /version ดูว่าเป็น build ไหน"},
    {"keys": ["found in bim คือ", "bimberly", "match with bimberly"],
     "answer": "Match with Bimberly / Found in BIM = index code นั้นมีอยู่ในข้อมูล BIM (ไฟล์ 25Digits_Combined ล่าสุดของแต่ละ Component) ค่ะ "
               "Not in BIM = ไม่พบ ดูวันที่ข้อมูล BIM ได้ในบรรทัด BIM data"},
]

QUESTION_HINTS = ("?", "ยังไง", "อย่างไร", "คืออะไร", "คือ", "อะไร", "ไหม", "มั้ย", "ได้บ้าง", "ทำไม", "how", "what",
                  "why", "help", "วิธี", "แนะนำตัว", "ใคร", "ไหน", "เมื่อไร", "เมื่อไหร่", "ตอนไหน", "กี่", "เท่าไร",
                  "เท่าไหร่", "หรือเปล่า", "รึเปล่า", "ป่าว", "where", "when", "which", "who")
_RULE_RE = re.compile(r"(?:กฎ|กฏ|rule)\s*(?:ข้อ\s*)?(\d{1,2})(?!\d)", re.IGNORECASE)


PARTICLES = ("ครับผม", "ครับ", "คับ", "ค่ะ", "คะ", "ค๊ะ", "จ้า", "จ้ะ", "จ๊ะ", "ฮะ", "นะ", "หน่อย", "ด้วย", "น้องวิคกี้",
             "วิคกี้", "น้อง vicky", "vicky", "please", "pls")


def _norm(text):
    t = text.lower().replace("กฏ", "กฎ").replace("อัพเดท", "อัปเดต").replace("อัพเดต", "อัปเดต").replace("อัปเดท", "อัปเดต")
    return re.sub(r"\s+", " ", t).strip()


def _core(text):
    """_norm without polite particles and punctuation: the part that says what is asked."""
    t = _norm(text)
    for p in PARTICLES:
        t = t.replace(p, " ")
    t = re.sub(r"[!?.,~^@]+|5{3,}", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _faq_entries():
    entries = []
    if os.path.isfile(FAQ_FILE):
        try:
            with open(FAQ_FILE, encoding="utf-8-sig") as f:
                entries += [e for e in json.load(f) if e.get("keys") and e.get("answer")]
        except (OSError, ValueError) as e:
            log.warning("vicky_faq.json could not be read: %s", e)
    return entries + BUILT_IN_FAQ                 # your own entries win


def _read_user_faq():
    if not os.path.isfile(FAQ_FILE):
        return []
    with open(FAQ_FILE, encoding="utf-8-sig") as f:
        return json.load(f)


def _write_user_faq(entries):
    tmp = FAQ_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=1)
    os.replace(tmp, FAQ_FILE)


def teach(text):
    """'/teach คำถาม1 | คำถาม2 = คำตอบ' -> saved in vicky_faq.json. Returns the reply."""
    body = re.sub(r"^/(teach|สอน)\s*", "", text.strip(), flags=re.IGNORECASE)
    if "=" not in body:
        return ("วิธีสอนหนู: /teach คำถาม = คำตอบ\nหลายคำถามคั่นด้วย | เช่น\n"
                "/teach ห้องประชุม | meeting room = ห้องประชุมใหญ่อยู่ชั้น 5 ค่ะ")
    keys, answer = body.split("=", 1)
    keys = [k.strip() for k in keys.split("|") if _core(k)]
    answer = answer.strip()
    if not keys or not answer:
        return "ต้องมีทั้งคำถามและคำตอบค่ะ: /teach คำถาม = คำตอบ"
    with _cache_lock:
        try:
            entries = _read_user_faq()
        except (OSError, ValueError) as e:
            return f"อ่าน vicky_faq.json ไม่ได้ค่ะ ({e}) แก้ไฟล์ก่อนแล้วลองใหม่"
        wanted = {_core(k) for k in keys}
        entries = [e for e in entries if not wanted & {_core(k) for k in e.get("keys", [])}]
        entries.insert(0, {"keys": keys, "answer": answer})
        _write_user_faq(entries)
    return f"จำแล้วค่ะ ถามว่า \"{keys[0]}\" หนูจะตอบเองโดยไม่ใช้ AI (ทั้งหมด {len(entries)} เรื่องที่สอนไว้)"


def forget(text):
    """'/forget คำถาม' -> removes what was taught for that question (and the remembered AI answer)."""
    key = _core(re.sub(r"^/(forget|ลืม)\s*", "", text.strip(), flags=re.IGNORECASE))
    if not key:
        return "พิมพ์ /forget ตามด้วยคำถามที่จะให้ลืมค่ะ"
    with _cache_lock:
        try:
            entries = _read_user_faq()
        except (OSError, ValueError):
            entries = []
        kept = [e for e in entries if key not in {_core(k) for k in e.get("keys", [])}]
        if len(kept) != len(entries):
            _write_user_faq(kept)
        try:
            con = _cache_con()
            gone = con.execute("DELETE FROM answers WHERE core=?", (key,)).rowcount
            con.commit()
            con.close()
        except sqlite3.Error:
            gone = 0
    n = len(entries) - len(kept) + gone
    return f"ลืมแล้ว {n} รายการค่ะ" if n else "หนูไม่ได้จำคำถามนี้ไว้ค่ะ (ดูรายการด้วย /faq)"


def faq_list():
    try:
        entries = _read_user_faq()
    except (OSError, ValueError) as e:
        return f"อ่าน vicky_faq.json ไม่ได้ค่ะ ({e})"
    lines = [f"เรื่องที่สอนไว้ {len(entries)} เรื่อง + ในตัว {len(BUILT_IN_FAQ)} เรื่อง"]
    lines += [f"{i}. {' | '.join(e['keys'])}" for i, e in enumerate(entries[:30], 1)]
    lines.append("สอนเพิ่ม: /teach คำถาม = คำตอบ | ลบ: /forget คำถาม | คำถามที่ยังต้องใช้ AI: /learn")
    return "\n".join(lines)


def _best_matches(text, n=3):
    """FAQ entries closest to the text by spelling: [(score, entry)]."""
    t = _core(text)
    scored = []
    for entry in _faq_entries():
        score = max(difflib.SequenceMatcher(None, t, _core(k)).ratio() for k in entry["keys"])
        scored.append((score, entry))
    return sorted(scored, key=lambda x: -x[0])[:n]


def suggest_topics(text):
    """When nothing answers (AI off or over quota): the closest things Vicky can answer herself."""
    near = [e["keys"][0] for score, e in _best_matches(text, 4) if score >= 0.35]
    lines = ["เรื่องที่หนูตอบได้เองโดยไม่ใช้ AI:"] if near else []
    lines += [f"- {k}" for k in near]
    lines.append("หรือพิมพ์ \"ทำอะไรได้บ้าง\" ดูคำสั่งทั้งหมด /check ตรวจโค้ด หรือถาม \"ตึก CUP มี CCTV กี่ตัว\" ค่ะ")
    return "\n".join(lines)


def faq_answer(text, lang="th"):
    """A ready answer for a short question, or None. Thai answers only (English questions go to the AI)."""
    if lang != "th" or len(text) > FAQ_MAX_CHARS:
        return None
    t = _norm(text)
    if not any(h in t for h in QUESTION_HINTS):
        return None                               # orders ("สร้าง bundle ใหม่") are not FAQ questions
    rules = list(dict.fromkeys(m.group(1) for m in _RULE_RE.finditer(t)))
    if rules and all(r in RULES for r in rules):
        return "\n".join(f"กฎ {r}: {RULES[r]}" for r in rules)
    best, best_len = None, 0
    core = _core(text)
    for entry in _faq_entries():
        for key in entry["keys"]:
            k = _norm(key)
            if k and (k in t or _core(key) == core) and len(k) > best_len:
                best, best_len = entry["answer"], len(k)
    if best is None and len(core) >= 6:              # a small typo: "ทำอะไรได้บ้งา", "วิธีใช่"
        score, entry = (_best_matches(text, 1) or [(0, None)])[0]
        if score >= 0.86:
            best = entry["answer"]
    return best


# ---------------------------------------------------------------- 5. small talk
SMALL_TALK = [
    (("สวัสดี", "หวัดดี", "ดีจ้า", "hello", "hi", "hey", "morning", "อรุณสวัสดิ์"),
     "สวัสดีค่ะ หนู Vicky ผู้ช่วยของ NXY ค่ะ ส่งไฟล์มาให้ /check หรือถามเรื่อง index code / BIM ได้เลย "
     "(พิมพ์ \"ทำอะไรได้บ้าง\" ดูคำสั่งทั้งหมด)"),
    (("ขอบคุณ", "ขอบใจ", "thank", "thx", "แต๊ง", "ขอบคุน"), "ยินดีค่ะ มีอะไรให้ช่วยอีกบอกหนูได้เลยนะคะ"),
    (("เก่งมาก", "เก่ง", "เยี่ยม", "สุดยอด", "good job", "great", "เจ๋ง"), "ขอบคุณค่ะ ดีใจที่ช่วยได้ค่ะ"),
    (("ฝันดี", "บาย", "ไปก่อน", "bye", "good night", "ราตรีสวัสดิ์"), "ค่ะ แล้วเจอกันนะคะ"),
    (("โอเค", "ok", "okay", "ได้เลย", "รับทราบ", "เข้าใจแล้ว", "ครับ", "ค่ะ", "จ้า"), "ค่ะ"),
    (("อยู่ไหม", "อยู่มั้ย", "ตื่นยัง", "ยังอยู่ไหม", "are you there"), "อยู่ค่ะ มีอะไรให้หนูช่วยคะ"),
]


def small_talk(text):
    """A greeting / thanks on its own (short, nothing else asked) -> a ready reply."""
    raw = _norm(text)
    if len(raw) > 30 or re.search(r"\d|-", raw):
        return None
    core = _core(text) or raw
    for words, answer in SMALL_TALK:
        for w in words:
            if core == w or (len(w) >= 3 and core.startswith(w) and len(core) <= len(w) + 8):
                return answer
    return None


# ---------------------------------------------------------------- 3. cache of AI answers
_DEICTIC = ("นี้", "นั้น", "นั่น", "อันนี้", "ไฟล์", "ข้างบน", "เมื่อกี้", "ต่อ", "this", "that", "above", "file", "it ")
_cache_lock = threading.Lock()


def cacheable(text):
    """Standalone general questions only: not orders ("อัปเดต BIM"), not 'this file' / 'that one', not codes."""
    t = _norm(text)
    return (CACHE_DAYS > 0 and 6 <= len(t) <= 300 and any(h in t for h in QUESTION_HINTS)   # questions, not orders
            and not any(d in t for d in _DEICTIC) and not re.search(r"\w+-\w+-\w+", t))


def _cache_con():
    con = sqlite3.connect(CACHE_DB, timeout=10)
    con.execute("CREATE TABLE IF NOT EXISTS answers (key TEXT PRIMARY KEY, answer TEXT, saved REAL)")
    cols = {r[1] for r in con.execute("PRAGMA table_info(answers)")}
    if "core" not in cols:
        con.execute("ALTER TABLE answers ADD COLUMN core TEXT")
    con.execute("CREATE TABLE IF NOT EXISTS asked (core TEXT PRIMARY KEY, question TEXT, lang TEXT, times INTEGER, "
                "last REAL, answer TEXT)")
    return con


def cache_get(text, lang):
    if not cacheable(text):
        return None
    try:
        with _cache_lock:
            con = _cache_con()
            row = con.execute("SELECT answer, saved FROM answers WHERE key=?", (f"{lang}|{_norm(text)}",)).fetchone()
            if not row:                                # same question, other words around it ("...คะ", "...หน่อย")
                core = _core(text)
                since = time.time() - CACHE_DAYS * 86400
                rows = con.execute("SELECT core, answer, saved FROM answers WHERE key LIKE ? AND saved>? "
                                   "ORDER BY saved DESC LIMIT 2000", (f"{lang}|%", since)).fetchall()
                best = max(((difflib.SequenceMatcher(None, core, c or "").ratio(), a, t) for c, a, t in rows),
                           default=(0, None, 0))
                if best[0] >= 0.9:
                    row = best[1:]
            con.close()
    except sqlite3.Error:
        return None
    if row and time.time() - row[1] < CACHE_DAYS * 86400:
        return row[0]
    return None


def cache_put(text, lang, answer):
    if not cacheable(text) or not answer:
        return
    try:
        with _cache_lock:
            con = _cache_con()
            con.execute("INSERT OR REPLACE INTO answers (key, answer, saved, core) VALUES (?,?,?,?)",
                        (f"{lang}|{_norm(text)}", answer, time.time(), _core(text)))
            con.commit()
            con.close()
    except sqlite3.Error as e:
        log.warning("Answer cache: %s", e)


def cache_clear():
    try:
        with _cache_lock:
            con = _cache_con()
            n = con.execute("SELECT COUNT(*) FROM answers").fetchone()[0]
            con.execute("DELETE FROM answers")
            con.commit()
            con.close()
        return n
    except sqlite3.Error:
        return 0


# ---------------------------------------------------------------- learning: what still needed the AI
def log_ai_question(text, lang, answer):
    """Remember plain questions the AI had to answer, so an admin can turn the common ones into Vicky Base."""
    core = _core(text)
    if not (4 <= len(core) <= 300) or re.search(r"\w+-\w+-\w+", core):
        return
    keep = answer if cacheable(text) else None
    try:
        with _cache_lock:
            con = _cache_con()
            con.execute("INSERT INTO asked VALUES (?,?,?,1,?,?) ON CONFLICT(core) DO UPDATE SET times=times+1, "
                        "last=excluded.last, question=excluded.question, answer=COALESCE(excluded.answer, answer)",
                        (core, text.strip()[:300], lang, time.time(), keep))
            con.commit()
            con.close()
    except sqlite3.Error as e:
        log.warning("Learning log: %s", e)


def _top_asked(limit=10):
    with _cache_lock:
        con = _cache_con()
        rows = con.execute("SELECT core, question, times, answer FROM asked ORDER BY times DESC, last DESC LIMIT ?",
                           (limit,)).fetchall()
        con.close()
    return rows


def learn_text():
    """/learn: the questions that went to the AI most often."""
    try:
        rows = _top_asked()
    except sqlite3.Error as e:
        return f"อ่านข้อมูลไม่ได้ค่ะ ({e})"
    if not rows:
        return "ยังไม่มีคำถามที่ต้องใช้ AI ค่ะ"
    lines = ["คำถามที่ยังต้องใช้ AI บ่อยที่สุด:"]
    for i, (_, q, times, answer) in enumerate(rows, 1):
        lines.append(f"{i}. ({times} ครั้ง) {q[:80]}" + ("" if answer else " [ไม่มีคำตอบที่เก็บได้]"))
    lines.append("/keep 1 = เก็บคำตอบ AI ข้อ 1 ไว้ตอบเองถาวร | หรือสอนเอง: /teach คำถาม = คำตอบ")
    return "\n".join(lines)


def keep(text):
    """/keep N: the AI answer to question N in /learn becomes a permanent Vicky Base answer."""
    m = re.search(r"(\d+)", text)
    if not m:
        return "พิมพ์ /keep ตามด้วยเลขข้อจาก /learn ค่ะ เช่น /keep 1"
    try:
        rows = _top_asked()
    except sqlite3.Error as e:
        return f"อ่านข้อมูลไม่ได้ค่ะ ({e})"
    i = int(m.group(1))
    if not 1 <= i <= len(rows):
        return f"ไม่มีข้อ {i} ค่ะ ดูรายการด้วย /learn"
    core, question, _, answer = rows[i - 1]
    if not answer:
        return ("ข้อนี้ไม่มีคำตอบที่เก็บได้ค่ะ (คำตอบขึ้นกับไฟล์/ข้อมูลตอนนั้น) สอนเองได้ด้วย "
                f"/teach {question[:60]} = คำตอบ")
    reply = teach(f"/teach {question} = {answer}")
    try:
        with _cache_lock:
            con = _cache_con()
            con.execute("DELETE FROM asked WHERE core=?", (core,))
            con.commit()
            con.close()
    except sqlite3.Error:
        pass
    return reply


# ---------------------------------------------------------------- 4. who answered
STATS = Counter()
STAT_NAMES = {"talk": "ทักทาย", "explain": "อธิบายรหัส", "faq": "Q&A ในเครื่อง", "bim": "นับจาก BIM", "codes": "ตรวจ index codes", "asset": "Asset Type",
              "cache": "คำตอบที่จำไว้", "ai": "AI (API)"}


def count(kind):
    STATS[kind] += 1
    log.info("Answered by %s", kind)


def stats_text():
    if not STATS:
        return "ยังไม่มีคำถามตั้งแต่เปิดโปรแกรม"
    local = sum(n for k, n in STATS.items() if k != "ai")
    total = sum(STATS.values())
    parts = " | ".join(f"{STAT_NAMES.get(k, k)} {n}" for k, n in STATS.most_common())
    return f"ตอบในเครื่อง {local}/{total} ครั้ง ({local / total * 100:.0f}%) ตั้งแต่เปิดโปรแกรม: {parts}"
