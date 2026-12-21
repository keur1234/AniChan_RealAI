"""Vicky Base: what Vicky answers on this computer before asking an AI.

1. Words -> codes ("กล้อง" -> CCTV, "คีย์การ์ด" -> ACCS) for BIM questions (synonym_hits).
2. A local Q&A (FAQ): commands, rules, TYPEs, N/A and exceptions, how to update... (faq_answer).
   Add or replace entries in vicky_faq.json next to the program:
       [{"keys": ["ห้องประชุม", "meeting room"], "answer": "..."}]
3. A cache of AI answers to general questions that used no data or tools (cache_get / cache_put).
4. Counters of who answered (stats_text, for /model).
"""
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
               "- ผู้ดูแล: /admin, /run, /refresh, /bimsync | Vicky.exe: /update, /version"},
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
                  "why", "help", "วิธี", "แนะนำตัว", "ใคร")
_RULE_RE = re.compile(r"(?:กฎ|กฏ|rule)\s*(?:ข้อ\s*)?(\d{1,2})(?!\d)", re.IGNORECASE)


def _norm(text):
    t = text.lower().replace("กฏ", "กฎ").replace("อัพเดท", "อัปเดต").replace("อัพเดต", "อัปเดต").replace("อัปเดท", "อัปเดต")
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
    for entry in _faq_entries():
        for key in entry["keys"]:
            k = _norm(key)
            if k and k in t and len(k) > best_len:
                best, best_len = entry["answer"], len(k)
    return best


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
    return con


def cache_get(text, lang):
    if not cacheable(text):
        return None
    try:
        with _cache_lock:
            con = _cache_con()
            row = con.execute("SELECT answer, saved FROM answers WHERE key=?", (f"{lang}|{_norm(text)}",)).fetchone()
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
            con.execute("INSERT OR REPLACE INTO answers VALUES (?,?,?)", (f"{lang}|{_norm(text)}", answer, time.time()))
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


# ---------------------------------------------------------------- 4. who answered
STATS = Counter()
STAT_NAMES = {"faq": "Q&A ในเครื่อง", "bim": "นับจาก BIM", "codes": "ตรวจ index codes", "asset": "Asset Type",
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
