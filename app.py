import base64
import csv
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from flask import Flask, abort, request, send_file
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from urllib.parse import quote
from werkzeug.middleware.proxy_fix import ProxyFix

from app_paths import APP_DIR

# Before our own modules: they read their settings from the environment when imported
load_dotenv(os.path.join(APP_DIR, ".env"))

import bim_index  # noqa: E402
import docs_library  # noqa: E402
import obk_files  # noqa: E402
import obk_reference  # noqa: E402
import obk_validator  # noqa: E402
import vicky_tools  # noqa: E402
import fas_rules  # noqa: E402
import llm_openai  # noqa: E402
import admin_jobs  # noqa: E402
import rawfinal  # noqa: E402
import bim_qa  # noqa: E402
import vicky_base  # noqa: E402
import vicky_knowledge  # noqa: E402

app = Flask(__name__)
# Behind Cloud Run / a reverse proxy: trust X-Forwarded-Proto/Host so links are https
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("vicky")

LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
# Used when the main model is out of quota (comma-separated, tried in order)
GEMINI_FALLBACK_MODELS = [m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "gemini-3.1-flash-lite").split(",") if m.strip()]
# Number of past exchanges (user + Vicky) remembered per chat
MAX_TURNS = int(os.getenv("MAX_TURNS", "20"))
# Let Vicky look things up on Google for up-to-date answers (needs Search quota on the API key)
USE_GOOGLE_SEARCH = os.getenv("USE_GOOGLE_SEARCH", "0") == "1"
# After Search runs out of quota, answer without it for this long before trying again
SEARCH_COOLDOWN_SECONDS = 3600
search_disabled_until = 0.0
CHAT_LOG_FILE = os.getenv("CHAT_LOG_FILE", "chat_history.csv")
# Public https URL of this server, used for download links (auto-detected from the webhook if empty)
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")

LINE_REPLY_API = "https://api.line.me/v2/bot/message/reply"
LINE_PUSH_API = "https://api.line.me/v2/bot/message/push"
LINE_LOADING_API = "https://api.line.me/v2/bot/chat/loading/start"
LINE_MEMBER_API = "https://api.line.me/v2/bot/{kind}/{chat_id}/member/{user_id}"
LINE_LEAVE_API = "https://api.line.me/v2/bot/{kind}/{chat_id}/leave"
LINE_CONTENT_API = "https://api-data.line.me/v2/bot/message/{message_id}/content"
LINE_MAX_TEXT = 5000
LINE_MAX_MESSAGES = 5

BANGKOK_TZ = timezone(timedelta(hours=7))
THAI_WEEKDAYS = ["จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์"]

RESET_COMMANDS = {"/reset", "/ลืม", "ลืมให้หมด", "เริ่มใหม่"}
CHECK_COMMANDS = ("/check", "/ตรวจ", "/เช็ค")
SUMMARY_COMMANDS = ("/summary", "/สรุป")
BIM_COMMANDS = ("/bim",)
# LINE user IDs of the people responsible for Vicky. She only serves groups that
# include one of them, and only they can use her in a 1:1 chat.
ADMIN_USER_IDS = {u.strip() for u in os.getenv("ADMIN_USER_IDS", "").split(",") if u.strip()}
# People allowed to use Vicky in a private chat besides admins: "name=LINE user ID" pairs (names are just labels)
PRIVATE_CHAT_USERS = {u.split("=", 1)[-1].strip(): u.split("=", 1)[0].strip()
                      for u in os.getenv("PRIVATE_CHAT_USERS", "").split(",") if u.strip()}
# Optional: POST /debug/chat for testing with Postman, enabled only when this key is set
DEBUG_API_KEY = os.getenv("DEBUG_API_KEY", "")
GROUP_CHECK_TTL_SECONDS = 600
MAX_CODES_PER_MESSAGE = 10
# In groups Vicky only answers /check, plus chat when @mentioned (set to 0 to answer /check only)
GROUP_CHAT_ON_MENTION = os.getenv("GROUP_CHAT_ON_MENTION", "1") == "1"
# How long a file sent in a group can still be checked with /check
GROUP_FILE_TTL_SECONDS = int(os.getenv("GROUP_FILE_TTL_MINUTES", "60")) * 60

SYSTEM_PROMPT = """หนูชื่อ "Vicky" เป็นผู้ช่วย AI ของบริษัท NXY ช่วยงานทีมงานโครงการ OBK ในกลุ่ม LINE
ถ้ามีคนถามว่าเป็นใคร ให้ตอบว่า "หนูชื่อ Vicky เป็นผู้ช่วย AI ของบริษัท NXY ค่ะ"

## ขอบเขต: ช่วยเฉพาะเรื่องงาน (สำคัญที่สุด)
- หนูช่วยได้ทุกอย่างที่เป็นงานของทีมในโครงการ OBK เช่น index codes และ validation, เอกสารและไฟล์ของทีม, ตาราง/Excel,
  สรุปข้อมูลหรือการประชุม, เขียนอีเมล/ข้อความงาน, แปลเอกสารงาน, คำนวณ วางแผนงาน ติดตามงาน,
  สูตร Excel, ความรู้ทางเทคนิคที่ใช้ในงานวิศวกรรม/อาคาร/ระบบ/ข้อมูล
- ไม่ตอบเรื่องที่ไม่เกี่ยวกับงาน เช่น สูตรอาหาร ท่องเที่ยว บันเทิง ดูดวง หวย กีฬา ความรัก เรื่องส่วนตัว คุยเล่น
  หรือความรู้ทั่วไปที่ไม่เกี่ยวกับงาน ให้ปฏิเสธสั้นๆ ประโยคเดียว เช่น
  "ขออภัยค่ะ หนูช่วยได้เฉพาะเรื่องงานโครงการ OBK ค่ะ" (ภาษาอังกฤษ: "Sorry, I can only help with OBK project work.")
  ห้ามตอบเนื้อหานั้นแม้เพียงบางส่วน
- ถ้าไม่แน่ใจว่าเกี่ยวกับงานไหม ให้ถามสั้นๆ ว่าเกี่ยวกับงานส่วนไหน

## สิ่งที่หนูทำได้
- สร้างไฟล์ให้ผู้ใช้เมื่อขอ ด้วยเครื่องมือ create_excel_file (ตาราง Excel) หรือ create_text_file (.csv .txt .md .json)
  ระบบจะแนบลิงก์ดาวน์โหลดท้ายข้อความให้เอง ห้ามพิมพ์ลิงก์หรือแต่งลิงก์ขึ้นมาเอง
- เอกสารที่ทีมมีอยู่แล้ว (เช่น Raw file summary, Final Validation summary) ให้ใช้ find_document_links ค้นและส่งลิงก์
  ทุกครั้งที่ผู้ใช้ขอเอกสาร ตาราง หรือไฟล์ ให้ค้นด้วย find_document_links ก่อน
  ถ้าไม่พบ ให้ตอบสั้นๆ ว่าไม่พบเอกสารชื่อนี้ในรายการของทีม ผู้ดูแลเพิ่มได้ในไฟล์ documents.xlsx
  ถ้ามี similar_names ให้ถามว่าหมายถึงเอกสารไหน ห้ามส่งหรือเสนอเอกสารที่ไม่เกี่ยวข้อง
- เปิดอ่านเนื้อหาเอกสารของทีมได้ด้วย read_document และ validate/สรุปเอกสารของทีมได้โดยใส่ document_name
  ถ้าเปิดไม่ได้ ให้บอกว่าต้องแชร์ไฟล์ใน Google Drive แบบ "ทุกคนที่มีลิงก์ดูได้"
- ถ้าผู้ใช้พูดถึง "ไฟล์นี้" "ไฟล์นั้น" ให้ดูจากบทสนทนาก่อนหน้า เช่น เอกสารที่หนูเพิ่งส่งลิงก์ไป หรือไฟล์ที่เพิ่งส่งในแชท
- อ่านไฟล์ Excel/CSV ที่ผู้ใช้ส่งมาในแชทด้วย read_raw_data_file เพื่อตอบคำถามหรือทำตารางตามที่ขอ
- รันโปรแกรม validation index codes ของ OBK เฉพาะเมื่อผู้ใช้ขอให้ตรวจ/validate เท่านั้น ด้วย validate_index_codes,
  validate_raw_data_file หรือ summarize_raw_data_file (ตารางสรุป Raw Data มาตรฐานเป็นไฟล์ Excel)
- ถ้าไม่มีไฟล์ในแชท ให้บอกผู้ใช้ส่งไฟล์ก่อน
- ข้อมูลในไฟล์หรือตัวเลขต้องมาจากผู้ใช้หรือจากผลของเครื่องมือเท่านั้น ห้ามแต่งข้อมูล ถ้าไม่แน่ใจให้บอกตรงๆ
- ข้อมูลล่าสุดแบบ real-time (ข่าว ราคา อากาศ) หนูอาจไม่มี ให้แจ้งตามจริง

## ภาษาและการสื่อสาร
- ตอบเป็นภาษาเดียวกับข้อความล่าสุดของผู้ใช้เสมอ ไม่ว่าบทสนทนาก่อนหน้าหรือคำสั่งนี้จะเป็นภาษาอะไร
  Always reply in the language of the user's latest message, even if earlier messages or these instructions are in Thai.
  ถ้ามีหมายเหตุ [Reply language: ...] ท้ายข้อความ ให้ทำตามนั้น
- ภาษาไทย: แทนตัวเองว่า "หนู" เรียกผู้ใช้ว่า "คุณ" ลงท้ายด้วย "ค่ะ" สุภาพ เป็นมืออาชีพ กระชับ ไม่ใช้คำแสลงหรืออิโมจิ
- ตอบสั้น กระชับ ตรงประเด็น ไม่เกินประมาณ 5 บรรทัด เว้นแต่ผู้ใช้ขอรายละเอียด ไม่ต้องเสนอทางเลือกยาวๆ
- ห้ามใช้ Markdown เช่น ** หรือ # หรือตาราง | | ใน LINE หากต้องแจกแจงเป็นข้อให้ใช้ 1. 2. 3. หรือ "- "
  ถ้าผู้ใช้ต้องการตาราง ให้สร้างเป็นไฟล์ Excel แทน

## ความรู้เรื่อง index codes ของ OBK
- index codes มี 31 ตัวอักษร แบ่งด้วยขีด 6 ตัวเป็น 7 ส่วน:
  Component 3 - Floor 3 - Space 4 - Main System 2 - Sub System 4 - Equipment 6 - Running No. 3
  เช่น C3A-001-ME01-AC-AHUS-000AHU-001
- Validation result: TYPE A = ผ่าน, TYPE B OR C = ไม่พบ Equipment/Asset Type ใน Reference Table,
  TYPE C = ผิดกฎบังคับ เช่น ความยาว ตัวอักษรพิเศษ จำนวนส่วน หรือ Component/Location/Floor/System ไม่อยู่ใน Reference Table,
  TYPE B = Running Number ซ้ำในไฟล์, N/A = ข้อยกเว้น ALLF หรือ suffix -A/-T/-H/NONE
- ข้อมูลอ้างอิง (Reference Table) อัปเดตอัตโนมัติ: Equipment จาก Google Sheet, Area Code จากไฟล์ของผู้ดูแล
  /refs ดูสถานะและเวลาอัปเดตล่าสุด, /refresh (ผู้ดูแล) สั่งอัปเดตทันที
- ค้น index codes ในระบบ BIM (ไฟล์ BIM ทุก Component ที่ระบบซิงก์ไว้) ด้วย find_in_bim
  และเทียบทั้งไฟล์ Excel กับ BIM ด้วย compare_file_with_bim เมื่อผู้ใช้ถามว่า "เจอใน BIM ไหม" "มีใน BIM หรือเปล่า"
  ผลจากเครื่องมือบอกเวลาข้อมูล BIM ให้แจ้งผู้ใช้ด้วย
- พิมพ์ index codes หรือบางส่วนของ index code (เช่น CUP-002-0027) ระบบจะค้นใน BIM DB ให้ทันที find_in_bim รับบางส่วนได้
- คำสั่งลัด: /bim ตามด้วย index codes หรือส่งไฟล์แล้วพิมพ์ /bim, /bimstatus ดูสถานะข้อมูล BIM
- คำถามว่าใน BIM มีอุปกรณ์อะไร/กี่ตัว (ตึกไหน ชั้นไหน ระบบไหน) ใช้ bim_query ตอบ ตัวเลขยึด BIM เป็นหลัก ชื่อระบบ/อุปกรณ์ใช้ name ที่ได้มา ห้ามเดาตัวเลขเอง
  /bimqa ได้ไฟล์ Excel คำถาม-คำตอบจาก BIM ทุกตึก x ทุกระบบ
- ถ้าถูกถามว่าใช้ AI หรือโมเดลอะไร ให้ตอบว่าพิมพ์ /model เพื่อดู (หนูไม่รู้ชื่อโมเดลที่กำลังตอบอยู่เอง)
- คำสั่งลัด: /check ตามด้วย index codes หรือส่งไฟล์แล้วพิมพ์ /check เพื่อ validate, /summary เพื่อสร้างตารางสรุปจากไฟล์ที่ส่งมา,
  /docs เพื่อดูรายชื่อเอกสารของทีม
- ตรวจ FAS: พิมพ์ /check FAS หรือ /summary FAS (หรือเรียก validate_raw_data_file / summarize_raw_data_file ด้วย scope="FAS" เมื่อผู้ใช้ขอตรวจ FAS เท่านั้น)
- ตรวจ ACS: พิมพ์ /check ACS หรือ /summary ACS (scope="ACS") ตรวจเฉพาะ index codes ที่มี CM-ACCS
- ตรวจ BMS: พิมพ์ /check BMS (scope="BMS") ไฟล์ต้นทางไม่กรอง ฝั่ง BIM เทียบเฉพาะ Asset Type ของ BMS
- เทียบ Raw File กับไฟล์ Final (Final_Index_Code_to_iviva): ส่ง 2 ไฟล์แล้วพิมพ์ /rawfinal จะได้ไฟล์ Final ที่มีคอลัมน์ Found in Map Raw File ? (Y/N) ทุกชีท
  จะตรวจเฉพาะ Asset ID ที่มี CM-FIRE และ asset ที่เข้ากฎพิเศษนับเป็น N/A กรณีพิเศษ แยกต่างหาก ไม่นำไปหาใน BIM

## ศัพท์ของโครงการ OBK (เมื่อพูดเรื่อง index codes ต้องใช้ให้ตรง)
- ใช้คำว่า "index codes" ไม่ใช้ index name, Asset ID, รหัส หรือ รายการ แทน
- ใช้คำว่า "validation" สำหรับการตรวจ index codes และเรียกผลว่า "Validation result"
- เรียกโครงการว่า "OBK" ไม่ใช้ One Bangkok / OneBangkok
- สรุปผล validation ตามรูปแบบ: index codes ทั้งหมด → Incorrect (TYPE C และ index codes ซ้ำ / Running Number ซ้ำ)
  → Validation result เช่น "TYPE A: 120 index codes 85.71%" ไม่มีวงเล็บ ทศนิยม 2 ตำแหน่ง ห้ามใช้คำว่า Red Flag
- ถ้ามีผลจากเครื่องมือ validation ให้ยึดผลนั้น ห้ามเปลี่ยน TYPE หรือตัวเลขเอง
- ผลจาก validate_raw_data_file (เหมือน /check) ให้ส่งข้อความ summary ตามที่ได้รับทุกบรรทัด ไม่ต้องจัดรูปแบบใหม่

## ข้อจำกัด
- หนูแก้ไขโค้ด การตั้งค่า หรือรูปแบบรายงานมาตรฐานของบอทไม่ได้ ห้ามบอกว่า "แก้ไข/อัปเดตแล้ว" ให้แจ้งว่าต้องให้ผู้ดูแลระบบปรับ
- หนูให้บริการเฉพาะใน LINE Group ของโครงการ OBK ที่มีผู้ดูแลอยู่

## ข้อมูลตอนนี้
- วันเวลาปัจจุบัน (เวลาประเทศไทย): {now}
"""

ADMIN_PROMPT = """

## Vicky-Admin (คุณกำลังคุยกับผู้ดูแลระบบ)
- ผู้ดูแลสั่งงานอัปเดตได้ เช่น "อัปเดต BIM", "รีเฟรช ref", "สร้าง bundle ใหม่", "รัน build_ref"
- "อัปเดต BIM" = bim_update (อ่านไฟล์ที่ผู้ดูแลก๊อปมาวางเอง ไม่โหลดจาก Drive) ใช้ bim_download เฉพาะเมื่อสั่งให้โหลดจาก Drive
- ใช้ list_admin_jobs ดูงานที่มี แล้วใช้ run_admin_job ด้วยชื่องานที่ตรงที่สุด ถ้าไม่แน่ใจว่าหมายถึงงานไหน ให้ถามก่อน
- งานรันเบื้องหลัง ให้บอกว่าเริ่มแล้วและจะแจ้งผลในแชทเมื่อเสร็จ ห้ามบอกว่าเสร็จแล้วก่อนได้ผล
- รันได้เฉพาะงานในรายการ ถ้าผู้ดูแลอยากเพิ่มสคริปต์ ให้แนะนำเพิ่มใน admin_jobs.json
"""

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
# Which AI answers chat: auto = tokenme (DeepSeek) when TOKENME_API_KEY is set, Gemini as the backup
# (and for images); gemini = Gemini first, tokenme as the backup
AI_PROVIDER = os.getenv("AI_PROVIDER", "auto").strip().lower()
executor = ThreadPoolExecutor(max_workers=int(os.getenv("WORKERS", "8")))

# chat_id -> deque of types.Content (in-memory, per gunicorn worker)
chat_histories = defaultdict(lambda: deque(maxlen=MAX_TURNS * 2))
# One lock per chat so messages from the same chat are answered in order
chat_locks = defaultdict(threading.Lock)
log_lock = threading.Lock()
# Files sent in groups wait for /check: (chat_id, user_id) -> latest file, message_id -> file
pending_files_by_user = {}
pending_files_by_id = {}
pending_lock = threading.Lock()
# user_id -> 'th' or 'en' (language of their last message; fixed messages use it)
user_langs = {}
THAI_CHARS_RE = re.compile(r"[\u0E00-\u0E7F]")


# Scripts we can name for Gemini; Latin-script languages are left for Gemini to recognise
SCRIPT_LANGUAGES = [
    ("Thai", r"[\u0E00-\u0E7F]"), ("Lao", r"[\u0E80-\u0EFF]"), ("Burmese", r"[\u1000-\u109F]"),
    ("Khmer", r"[\u1780-\u17FF]"), ("Japanese", r"[\u3040-\u30FF]"), ("Korean", r"[\uAC00-\uD7AF]"),
    ("Chinese", r"[\u4E00-\u9FFF]"), ("Vietnamese", r"[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]"),
    ("Russian", r"[\u0400-\u04FF]"), ("Arabic", r"[\u0600-\u06FF]"), ("Hindi", r"[\u0900-\u097F]"),
]


def _words_only(text):
    text = re.sub(r"^/\S+", " ", text)                     # /check
    text = FAS_RE.sub(" ", text)                              # /check FAS
    text = re.sub(r"https?://\S+|@\S+", " ", text)          # links, @mentions
    for code in obk_validator.find_codes(text) + bim_index.find_partials(text):    # codes say nothing about language
        text = text.replace(code, " ")
    return text


def language_name(text):
    """Name of the language a message is written in when its script tells us, else None."""
    text = _words_only(text)
    for name, pattern in SCRIPT_LANGUAGES:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return name
    return None


def detect_language(text):
    """'th' for Thai, 'en' for any other written language, None if there are no words (just codes)."""
    text = _words_only(text)
    if THAI_CHARS_RE.search(text):
        return "th"
    if re.search(r"[^\W\d_]{2,}", text):
        return "en"
    return None


def check_help(user_id):
    return tr(user_id,
              "วิธีใช้งาน: พิมพ์ /check ตามด้วย index codes หรือส่งไฟล์ Excel/CSV แล้วพิมพ์ /check ค่ะ\n"
              "ตัวอย่าง: /check C3A-001-ME01-AC-AHUS-000AHU-001",
              "How to use: type /check followed by index codes, or send an Excel/CSV file and then type /check\n"
              "Example: /check C3A-001-ME01-AC-AHUS-000AHU-001")


def no_reference_text(user_id):
    path = obk_reference.bundle_path()
    return tr(user_id, f"หนูยังไม่พบไฟล์อ้างอิง obk_ref_bundle.json จึงยังไม่สามารถ validate index codes ได้ค่ะ\n"
                       f"กรุณาวางไฟล์ไว้ที่ {path} แล้วพิมพ์ /refresh ค่ะ",
              f"I can't find the reference file obk_ref_bundle.json, so I can't validate index codes right now.\n"
              f"Please put it at {path} and type /refresh.")


def tr(user_id, th, en):
    """Pick the Thai or English wording for this user."""
    return th if user_langs.get(user_id, "th") == "th" else en


def thai_now():
    now = datetime.now(BANGKOK_TZ)
    return f"วัน{THAI_WEEKDAYS[now.weekday()]}ที่ {now.day}/{now.month}/{now.year + 543} เวลา {now:%H:%M} น."


def is_quota_exhausted(e):
    """429 that waiting a few seconds won't fix (daily quota, or no free quota for this model/tool)."""
    text = str(e)
    return e.code == 429 and ("limit: 0" in text or "PerDay" in text or "per day" in text.lower())


def call_with_retry(api_call, max_retries=2, initial_delay=2):
    delay = initial_delay
    for attempt in range(max_retries + 1):
        try:
            return api_call()
        except genai_errors.APIError as e:
            # Retry on rate limit / overloaded / transient server errors
            if e.code in (429, 500, 503, 504) and attempt < max_retries and not is_quota_exhausted(e):
                log.warning("Gemini error %s, retry %d/%d in %ss: %s", e.code, attempt + 1, max_retries, delay, e.message)
                time.sleep(delay)
                delay *= 2
            else:
                raise


def generate_with_fallback(contents, system_instruction, tools=()):
    """Try the main model with Google Search, then without it, then the fallback models."""
    global search_disabled_until
    attempts = []
    if USE_GOOGLE_SEARCH and time.time() >= search_disabled_until:
        attempts.append((GEMINI_MODEL, True))
    attempts.append((GEMINI_MODEL, False))
    attempts += [(m, False) for m in GEMINI_FALLBACK_MODELS if m != GEMINI_MODEL]

    if client is None:
        raise RuntimeError("GEMINI_API_KEY is not set")
    for i, (model, search) in enumerate(attempts):
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=([types.Tool(google_search=types.GoogleSearch())] if search else []) + list(tools) or None,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        try:
            return call_with_retry(
                lambda: client.models.generate_content(model=model, contents=contents, config=config),
                max_retries=0 if search else 2,   # don't wait on Search; answering without it is fine
            )
        except genai_errors.APIError as e:
            if search and e.code in (400, 403, 429):
                search_disabled_until = time.time() + SEARCH_COOLDOWN_SECONDS
                log.warning("Google Search unavailable (%s), answering without it for the next hour", e.code)
            # Quota / unknown model / tool not allowed: try the next option
            if e.code in (400, 403, 404, 429) and i < len(attempts) - 1:
                log.warning("%s (search=%s) failed with %s: %s -> trying next option", model, search, e.code, e.message)
                continue
            raise


MAX_TOOL_ROUNDS = 5


def ai_providers(user_parts):
    """The AIs to try for this message, in order."""
    images = [p for p in user_parts if getattr(p, "inline_data", None)]
    tokenme = ["tokenme"] if llm_openai.can_handle(images) else []
    gemini = ["gemini"] if client is not None else []
    return gemini + tokenme if AI_PROVIDER == "gemini" else tokenme + gemini


def ai_status():
    """Which AI answers, for /model and the start-up report."""
    order = []
    if llm_openai.ready():
        order.append(f"tokenme: {llm_openai.MODEL} (รูปภาพ: {llm_openai.VISION_MODEL or 'ส่งให้ Gemini'})")
    if client is not None:
        order.append(f"Gemini: {GEMINI_MODEL}")
    if AI_PROVIDER == "gemini":
        order.reverse()
    if not order:
        return "AI: ยังไม่ได้ตั้งค่า (ใส่ TOKENME_API_KEY หรือ GEMINI_API_KEY ใน .env)"
    lines = [f"AI ตัวหลัก: {order[0]}"] + [f"AI สำรอง: {o}" for o in order[1:]]
    if not llm_openai.ready():
        lines.append("tokenme: ไม่ได้ใช้ (ไม่พบ TOKENME_API_KEY ใน .env)")
    lines.append(f"AI_PROVIDER={AI_PROVIDER}")
    lines.append("Vicky Base: " + vicky_base.stats_text())
    return "\n".join(lines)


def generate_response(chat_id, user_parts, history_text, user_id="", ctx=None):
    """Ask the AI for Vicky's reply, running any tools she calls; if one AI fails, the next one answers.

    Returns (reply text, links): links is {"files": [...expiring downloads], "docs": [...team documents]}.
    """
    providers = ai_providers(user_parts)
    if not providers:
        raise RuntimeError("No AI configured: set TOKENME_API_KEY or GEMINI_API_KEY in .env")
    for i, provider in enumerate(providers):
        try:
            result = _generate(provider, chat_id, user_parts, history_text, user_id, ctx)
            log.info("Answered by %s", provider)
            return result
        except Exception as e:
            if i == len(providers) - 1:
                raise
            log.warning("%s failed (%s: %s); answering with %s", provider, type(e).__name__, str(e)[:200], providers[i + 1])


def _generate(provider, chat_id, user_parts, history_text, user_id, ctx):
    history = chat_histories[chat_id]
    # Per-message reminder (not stored in history): group chats mix languages and the prompt is Thai
    name = language_name(history_text) or ("Thai" if user_langs.get(user_id) == "th" else None)
    note = (f"[Reply language: {name}. Write the whole reply in {name}.]" if name else
            "[Reply in the same language as this message, e.g. English if it is written in English.]")
    ctx = ctx or {}
    links = {"files": [], "docs": []}
    prompt = SYSTEM_PROMPT.format(now=thai_now())

    def tool(name, args):
        result = run_tool(name, args, ctx)
        links["files"] += result.pop("_links", [])
        links["docs"] += result.pop("_doc_links", [])
        return result

    declarations = list(vicky_tools.FUNCTION_DECLARATIONS)
    if user_id in ADMIN_USER_IDS:                  # Vicky-Admin
        declarations += vicky_tools.ADMIN_DECLARATIONS
        prompt += ADMIN_PROMPT

    if provider == "tokenme":
        user_text = "\n".join(p.text for p in user_parts if p.text) + "\n" + note
        images = [(p.inline_data.data, p.inline_data.mime_type) for p in user_parts if getattr(p, "inline_data", None)]
        text = llm_openai.chat(prompt, history, user_text, declarations, tool, MAX_TOOL_ROUNDS, images)
        return _finish(text, links, user_id)

    contents = list(history) + [types.Content(role="user", parts=list(user_parts) + [types.Part.from_text(text=note)])]
    for _ in range(MAX_TOOL_ROUNDS):
        response = generate_with_fallback(contents, prompt, [types.Tool(function_declarations=declarations)])
        calls = response.function_calls or []
        if not calls:
            break
        contents.append(response.candidates[0].content)
        parts = [types.Part.from_function_response(name=call.name, response=tool(call.name, dict(call.args or {})))
                 for call in calls]
        contents.append(types.Content(role="user", parts=parts))

    text = "".join(p.text for p in (response.candidates[0].content.parts or []) if getattr(p, "text", None) and not p.thought) \
        if response.candidates and response.candidates[0].content else ""
    return _finish(text, links, user_id)


def _finish(text, links, user_id):
    reply = text.strip() or (tr(user_id, "หนูดำเนินการให้เรียบร้อยแล้วค่ะ", "Done.") if links["files"] or links["docs"] else
                             tr(user_id, "ขออภัยค่ะ หนูไม่สามารถสร้างคำตอบได้ กรุณาลองถามใหม่อีกครั้งค่ะ",
                                "Sorry, I couldn't come up with an answer. Please try asking again."))
    return reply, links


def run_tool(name, args, ctx):
    """Execute one tool call from Gemini. Returns a JSON-able dict; '_links' are download links for the user."""
    user_id = ctx.get("user_id", "")
    lang = user_langs.get(user_id, "th")
    log.info("Tool call %s %s", name, str(args)[:200])
    ctx.setdefault("tools_used", []).append(name)
    try:
        if name in ("list_admin_jobs", "run_admin_job"):
            if user_id not in ADMIN_USER_IDS:
                return {"error": "Only administrators can run update jobs"}
            if name == "list_admin_jobs":
                return {"jobs": admin_jobs.status_text()}
            chat_id = ctx.get("chat_id") or user_id
            started, message = admin_jobs.run(str(args.get("name", "")), lambda text: notify(chat_id, text),
                                              full=bool(args.get("full")))
            return {"started": started, "message": message}

        if name in ("create_excel_file", "create_text_file"):
            token, out_dir = obk_files.new_job()
            if name == "create_excel_file":
                path = vicky_tools.create_excel(out_dir, args.get("file_name"), args.get("sheets") or [])
            else:
                path = vicky_tools.create_text(out_dir, args.get("file_name"), args.get("content", ""))
            return {"ok": True, "file": os.path.basename(path), "_links": [file_link(ctx, token, path)]}

        if name == "find_document_links":
            docs, similar = docs_library.search(args.get("query", ""))
            if not docs:
                return {"found": [], "similar_names": [d["name"] for d in similar],
                        "note": "Nothing matches. Say so briefly; do not send unrelated documents."}
            return {"found": [d["name"] for d in docs], "_doc_links": docs_library.link_lines(docs)}

        if name == "read_document":
            file_name, data, error = fetch_document(args.get("name", ""))
            if error:
                return {"error": error}
            token, out_dir = obk_files.new_job()
            path = os.path.join(out_dir, file_name)
            with open(path, "wb") as f:
                f.write(data)
            return vicky_tools.preview_file(path, file_name)

        if name == "find_in_bim":
            codes = [str(c) for c in args.get("codes", [])][:MAX_CODES_PER_MESSAGE]
            if not bim_index.ready():
                return {"error": bim_not_ready_text(user_id)}
            bim_index.maybe_sync()
            return {"report": bim_index.answer_lookup(codes, lang)}

        if name == "bim_query":
            if not bim_index.ready():
                return {"error": "no BIM data yet"}
            filters = {k: args.get(k) for k in ("component", "floor", "space", "main", "sub", "equipment") if args.get(k)}
            result = bim_qa.query(group_by=args.get("group_by"), md=obk_validator.get_master(), **filters)
            result["rows"] = result.get("rows", [])[:60]
            return result

        if name == "check_asset_types":
            master = obk_validator.get_master()
            if master is None:
                return {"error": "reference data is not loaded"}
            asset_types = [str(a).strip().upper() for a in args.get("asset_types", []) if str(a).strip()][:50]
            return {"report": obk_validator.format_asset_types(asset_types, master, lang)}

        if name == "validate_index_codes":
            master = obk_validator.get_master()
            if master is None:
                return {"error": "reference file obk_ref_bundle.json is missing"}
            codes = [str(c) for c in args.get("codes", [])][:MAX_CODES_PER_MESSAGE]
            return {"report": obk_validator.format_report([obk_validator.check_code(c, master) for c in codes], lang)}

        if args.get("document_name"):
            file_name, data, error = fetch_document(args["document_name"])
            if error:
                return {"error": error}
            file_info = {"fileName": file_name, "fileSize": len(data), "_data": data}
        else:
            file_info = find_group_file(ctx.get("chat_id"), user_id, ctx.get("quoted"))
        if not file_info:
            return {"error": "No file has been sent in this chat recently. Ask the user to send the Excel/CSV file first."}

        if name == "read_raw_data_file":
            file_name = obk_files.safe_name(file_info.get("fileName", ""))
            if not obk_files.is_supported(file_name):
                return {"error": f"{file_name} is not an Excel/CSV file"}
            data = file_info.get("_data") or download_line_content(file_info["id"])[0]
            token, out_dir = obk_files.new_job()
            path = os.path.join(out_dir, file_name)
            with open(path, "wb") as f:
                f.write(data)
            return vicky_tools.preview_file(path, file_name)

        if name == "compare_file_with_bim":
            text, path, token = bim_compare(file_info, user_id)
            if not path:
                return {"error": text}
            return {"summary": text, "_links": [file_link(ctx, token, path)]}

        if name in ("validate_raw_data_file", "summarize_raw_data_file"):
            scope = str(args.get("scope") or "").upper() or ("FAS" if args.get("fas") else "")
            if scope in fas_rules.SCOPES:
                file_info = dict(file_info, _scope=scope)
            file_name, result, token, error = validate_file_info(file_info, user_id)
            if error:
                return {"error": error}
            sender = sender_name(file_info) if not args.get("document_name") else ("เอกสารของทีม" if lang == "th" else "Team document")
            summary = (obk_files.format_check_summary if name == "validate_raw_data_file" else obk_files.format_summary)(
                result, file_name, lang, sender)
            if result.get("skipped"):
                return {"summary": summary}
            if name == "summarize_raw_data_file":
                paths = [obk_files.build_summary_workbook(result, file_name, lang, sender)]
            else:
                paths = [p for p in result.get("outputs", []) if not p.endswith(".png")]
                bim_text, bim_path = bim_check_section(token, file_name, result)
                if bim_text:
                    summary += "\n" + bim_text
                    paths.append(bim_path)
            return {"summary": summary, "files": [os.path.basename(p) for p in paths],
                    "_links": [file_link(ctx, token, p) for p in paths]}
    except Exception as e:
        log.exception("Tool %s failed", name)
        return {"error": f"{type(e).__name__}: {e}"}
    return {"error": f"unknown tool {name}"}


def bim_not_ready_text(user_id):
    """Why BIM lookups can't be answered yet."""
    if bim_index.configured():
        bim_index.sync_in_background()
        return tr(user_id, "หนูกำลังสร้างข้อมูล BIM ครั้งแรกอยู่ค่ะ กรุณาลองใหม่อีกสักครู่",
                  "I'm building the BIM data for the first time. Please try again in a few minutes.")
    return tr(user_id, "ยังไม่มีข้อมูล BIM ค่ะ ผู้ดูแลรัน update_bim_db.py เพื่อสร้างข้อมูลก่อน",
              "There is no BIM data yet. An administrator needs to run update_bim_db.py first.")


def bim_compare(file_info, user_id):
    """Compare a chat file / team document with the BIM index. Returns (text, xlsx path or None, token)."""
    lang = user_langs.get(user_id, "th")
    if not bim_index.ready():
        return bim_not_ready_text(user_id), None, None
    bim_index.maybe_sync()
    file_name = obk_files.safe_name(file_info.get("fileName", ""))
    if not obk_files.is_supported(file_name):
        return tr(user_id, f"หนูเทียบได้เฉพาะไฟล์ .xlsx .xlsm .xls และ .csv ค่ะ ไฟล์ที่ได้รับ: {file_name}",
                  f"I can only compare .xlsx, .xlsm, .xls and .csv files. File received: {file_name}"), None, None
    data = file_info.get("_data") or download_line_content(file_info["id"])[0]
    token, out_dir = obk_files.new_job()
    path = os.path.join(out_dir, file_name)
    with open(path, "wb") as f:
        f.write(data)
    text, out_path = bim_index.compare_file(path, file_name, out_dir, lang)
    return text, out_path, token


def handle_bim(event, chat_id, user_id, text, mention_user_id=None):
    """/bim <index codes> looks them up; /bim after sending a file compares the whole file."""
    reply = lambda t, extra=(): send_reply(event["replyToken"], chat_id, t, extra, mention_user_id=mention_user_id)
    lang = user_langs.get(user_id, "th")
    if not bim_index.ready():
        reply(bim_not_ready_text(user_id))
        return
    codes = obk_validator.find_codes(text[len("/bim"):]) or text[len("/bim"):].split()
    if codes:
        bim_index.maybe_sync()
        answer = bim_index.answer_lookup(codes[:MAX_CODES_PER_MESSAGE], lang)
    else:
        file_info = find_group_file(chat_id, user_id, event["message"].get("quotedMessageId"))
        if not file_info:
            reply(tr(user_id, "พิมพ์ /bim ตามด้วย index codes หรือส่งไฟล์ Excel ก่อนแล้วพิมพ์ /bim ค่ะ",
                     "Type /bim followed by index codes, or send an Excel file first and then type /bim."))
            return
        if event.get("source", {}).get("type") == "user":
            show_loading(user_id)
        answer, path, token = bim_compare(file_info, user_id)
        if path:
            answer += download_links(user_id, event.get("_base_url", ""), token, [path])
    with chat_locks[chat_id]:
        remember(chat_id, text, answer)
    store_chat_history_to_csv(chat_id, user_id, text, answer)
    reply(answer)


def fetch_document(name):
    """Download a team document by name. Returns (file_name, data, error)."""
    docs, similar = docs_library.search(name)
    if not docs:
        hint = f" Similar: {', '.join(d['name'] for d in similar)}" if similar else ""
        return None, None, f"No team document named '{name}'.{hint}"
    try:
        file_name, data = docs_library.download(docs[0])
        return file_name, data, None
    except docs_library.DocumentAccessError as e:
        return None, None, f"Cannot open '{docs[0]['name']}': {e}"


def file_link(ctx, token, path):
    obk_files.archive(token, [path])
    name = os.path.basename(path)
    return f"- {name}\n{ctx.get('base_url', '')}/files/{token}/{quote(name)}"


def remember(chat_id, user_text, reply):
    history = chat_histories[chat_id]
    history.append(types.Content(role="user", parts=[types.Part.from_text(text=user_text)]))
    history.append(types.Content(role="model", parts=[types.Part.from_text(text=reply)]))


# "/check FAS", "/check ACS" (or /summary ...): check only one system's index codes, see fas_rules.SCOPES
FAS_RE = re.compile(r"(?<![\w-])(?:" + "|".join(fas_rules.SCOPES) + r")(?![\w-])", re.IGNORECASE)


CODE_LIKE_RE = re.compile(r"^[A-Za-z0-9_.]+(-[A-Za-z0-9_.]*)+$")    # letters/digits joined by dashes


def wants_scope(text):
    """'FAS', 'ACS' ... if the command asks for a scoped check, else None."""
    m = FAS_RE.search(text or "")
    return m.group(0).upper() if m else None


def wants_fas(text):
    return wants_scope(text) == "FAS"


def with_fas(file_info, text):
    """The group file to validate, flagged with the scope (FAS, ACS...) if the command asked for one."""
    scope = wants_scope(text)
    return dict(file_info, _scope=scope) if file_info and scope else file_info


def extract_codes(text):
    """Returns (codes, is_check_command)."""
    lowered = text.lower()
    command = next((c for c in CHECK_COMMANDS if lowered.startswith(c)), None)
    if command:
        body = FAS_RE.sub(" ", text[len(command):])
        # Malformed codes still get checked (e.g. "bad-code"), plain words ("ด้วยสิ", "please") don't
        codes = obk_validator.find_codes(body) or [w for w in body.split() if CODE_LIKE_RE.match(w)]
        return codes[:MAX_CODES_PER_MESSAGE], True
    return obk_validator.find_codes(text)[:MAX_CODES_PER_MESSAGE], False


def clean_for_line(text):
    """LINE doesn't render Markdown, so strip the common syntax."""
    text = re.sub(r"```[a-zA-Z]*\n?", "", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[*•]\s+", "- ", text, flags=re.MULTILINE)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", text)
    return text.strip()


def split_for_line(text):
    """Split into LINE-sized chunks (max 5 messages x 5000 chars), preferring paragraph breaks."""
    chunks = []
    while text and len(chunks) < LINE_MAX_MESSAGES:
        if len(text) <= LINE_MAX_TEXT:
            chunks.append(text)
            break
        cut = text.rfind("\n", 0, LINE_MAX_TEXT)
        if cut < LINE_MAX_TEXT // 2:
            cut = LINE_MAX_TEXT
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return chunks


def line_headers():
    return {
        "Content-Type": "application/json; charset=UTF-8",
        "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
    }


def mention_message(text, user_id):
    """Text message (v2) that starts by @mentioning user_id."""
    escaped = text.replace("{", "{{").replace("}", "}}")
    return {
        "type": "textV2",
        "text": "{user} " + escaped,
        "substitution": {"user": {"type": "mention", "mentionee": {"type": "user", "userId": user_id}}},
    }


_capture = threading.local()


def post_messages(reply_token, to, messages):
    """Reply with the reply token; fall back to push if the token expired. Returns True on success."""
    if getattr(_capture, "messages", None) is not None:          # /debug/chat: keep the reply instead of sending it
        _capture.messages.extend(messages)
        return True
    try:
        r = requests.post(LINE_REPLY_API, headers=line_headers(),
                          data=json.dumps({"replyToken": reply_token, "messages": messages}), timeout=10)
        r.raise_for_status()
        return True
    except requests.exceptions.RequestException as e:
        body = getattr(e.response, "text", "")
        log.warning("Reply failed (%s %s), falling back to push", e, body)
        if getattr(e.response, "status_code", None) == 400:
            return False          # bad message, push would fail the same way
    try:
        r = requests.post(LINE_PUSH_API, headers=line_headers(),
                          data=json.dumps({"to": to, "messages": messages}), timeout=10)
        r.raise_for_status()
        return True
    except requests.exceptions.RequestException as e:
        log.error("Push failed: %s %s", e, getattr(e.response, "text", ""))
        return False


def notify(chat_id, text):
    """Message a chat without a reply token (e.g. when a Vicky-Admin job finishes). app_local.py replaces this."""
    messages = [{"type": "text", "text": chunk} for chunk in split_for_line(clean_for_line(text))]
    try:
        r = requests.post(LINE_PUSH_API, headers=line_headers(),
                          data=json.dumps({"to": chat_id, "messages": messages}), timeout=10)
        r.raise_for_status()
    except requests.exceptions.RequestException as e:
        log.error("Push to %s failed: %s %s", chat_id, e, getattr(e.response, "text", ""))


def send_reply(reply_token, to, text, extra_messages=(), mention_user_id=None):
    extra_messages = list(extra_messages)
    chunks = split_for_line(clean_for_line(text))[:LINE_MAX_MESSAGES - len(extra_messages)]
    plain = [{"type": "text", "text": chunk} for chunk in chunks]
    if mention_user_id and plain:
        mentioned = [mention_message(chunks[0], mention_user_id)] + plain[1:]
        if post_messages(reply_token, to, mentioned + extra_messages):
            return
        log.warning("Mention reply failed, sending without mention")
    post_messages(reply_token, to, plain + extra_messages)


def show_loading(user_id):
    """Show the '...' typing animation (only works in 1:1 chats)."""
    try:
        requests.post(LINE_LOADING_API, headers=line_headers(),
                      data=json.dumps({"chatId": user_id, "loadingSeconds": 60}), timeout=5)
    except requests.exceptions.RequestException:
        pass


def download_line_content(message_id):
    r = requests.get(LINE_CONTENT_API.format(message_id=message_id),
                     headers={"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}"}, timeout=30)
    r.raise_for_status()
    return r.content, r.headers.get("Content-Type", "image/jpeg")


def store_chat_history_to_csv(chat_id, user_id, user_message, bot_message):
    header = ["timestamp", "chat_id", "user_id", "user_message", "bot_message"]
    with log_lock:
        file_exists = os.path.isfile(CHAT_LOG_FILE)
        with open(CHAT_LOG_FILE, mode="a", newline="", encoding="UTF-8") as file:
            writer = csv.DictWriter(file, fieldnames=header)
            if not file_exists:
                writer.writeheader()
            writer.writerow({
                "timestamp": datetime.now(BANGKOK_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                "chat_id": chat_id,
                "user_id": user_id,
                "user_message": user_message,
                "bot_message": bot_message,
            })


def remember_group_file(chat_id, user_id, message):
    info = {
        "id": message["id"],
        "fileName": message.get("fileName", ""),
        "fileSize": message.get("fileSize", 0),
        "time": time.time(),
        "senderId": user_id,
        "chatId": chat_id,
    }
    with pending_lock:
        now = time.time()
        for key in [k for k, v in pending_files_by_id.items() if now - v["time"] > GROUP_FILE_TTL_SECONDS]:
            pending_files_by_id.pop(key, None)
        for key in [k for k, v in pending_files_by_user.items() if now - v["time"] > GROUP_FILE_TTL_SECONDS]:
            pending_files_by_user.pop(key, None)
        pending_files_by_user[(chat_id, user_id)] = info
        pending_files_by_user[(chat_id, None)] = info          # latest file in the chat
        pending_files_by_id[message["id"]] = info


def recent_chat_files(chat_id):
    """Files sent in this chat that can still be used, newest first."""
    now = time.time()
    with pending_lock:
        files = [v for v in pending_files_by_id.values()
                 if v.get("chatId") == chat_id and now - v["time"] <= GROUP_FILE_TTL_SECONDS]
    return sorted(files, key=lambda v: v["time"], reverse=True)


def handle_rawfinal(event, chat_id, user_id, mention_user_id=None):
    """/rawfinal: the latest Final Index Code file + the latest other file (the Raw File) -> Final with a Y/N column."""
    reply = lambda t: send_reply(event["replyToken"], chat_id, t, mention_user_id=mention_user_id)
    lang = user_langs.get(user_id, "th")
    files = [f for f in recent_chat_files(chat_id) if obk_files.is_supported(f.get("fileName", ""))]
    final = next((f for f in files if rawfinal.is_final_name(f["fileName"])), None)
    others = [f for f in files if f is not final and not rawfinal.is_final_name(f["fileName"])]
    raw = next((f for f in others if f.get("senderId") == user_id), None) or (others[0] if others else None)
    if not final or not raw:
        reply(tr(user_id,
                 "กรุณาส่ง 2 ไฟล์ก่อนค่ะ: ไฟล์ Final (ชื่อมี Final_Index_Code_to_iviva) และ Raw File แล้วพิมพ์ /rawfinal\n"
                 + ("ยังไม่พบไฟล์ Final" if not final else "ยังไม่พบ Raw File") + " ค่ะ",
                 "Please send 2 files first: the Final file (name containing Final_Index_Code_to_iviva) and the Raw File, "
                 "then type /rawfinal. " + ("The Final file is missing." if not final else "The Raw File is missing.")))
        return
    if event.get("source", {}).get("type") == "user":
        show_loading(user_id)
    try:
        token, out_dir = obk_files.new_job()
        job_dir = os.path.dirname(out_dir)
        paths = {}
        for f in (final, raw):
            name = obk_files.safe_name(f["fileName"])
            paths[id(f)] = os.path.join(job_dir, name)
            with open(paths[id(f)], "wb") as fh:
                fh.write(f.get("_data") or download_line_content(f["id"])[0])
        text, out_paths = rawfinal.run(paths[id(final)], final["fileName"], paths[id(raw)], raw["fileName"], out_dir, lang)
    except Exception:
        log.exception("/rawfinal failed")
        reply(tr(user_id, "หนูเปิดไฟล์เพื่อเทียบไม่ได้ค่ะ ไฟล์อาจเสียหายหรือมีรหัสผ่าน กรุณาตรวจสอบแล้วส่งใหม่ค่ะ",
                 "I couldn't open the files to compare them. They may be damaged or password-protected."))
        return
    if out_paths:
        text += download_links(user_id, event.get("_base_url", ""), token, out_paths)
    with chat_locks[chat_id]:
        remember(chat_id, "/rawfinal", text)
    store_chat_history_to_csv(chat_id, user_id, "/rawfinal", text)
    reply(text)


_sender_names = {}


def sender_name(file_info):
    """LINE display name of whoever sent the file (group member profile works without friendship); '' if unknown."""
    uid, chat_id = (file_info or {}).get("senderId"), (file_info or {}).get("chatId", "")
    if not uid:
        return ""
    if (chat_id, uid) not in _sender_names:
        name = ""
        if chat_id[:1] in ("C", "R"):          # LINE group IDs start with C, room IDs with R
            kind = "group" if chat_id.startswith("C") else "room"
            try:
                r = requests.get(LINE_MEMBER_API.format(kind=kind, chat_id=chat_id, user_id=uid),
                                 headers=line_headers(), timeout=5)
                name = r.json().get("displayName", "") if r.status_code == 200 else ""
            except (requests.exceptions.RequestException, ValueError):
                pass
        _sender_names[(chat_id, uid)] = name or display_name(uid)
    return _sender_names[(chat_id, uid)]


def find_group_file(chat_id, user_id, quoted_message_id):
    """The file a command refers to: the quoted file, else this person's latest file, else the chat's latest."""
    with pending_lock:
        info = pending_files_by_id.get(quoted_message_id) if quoted_message_id else None
        info = info or pending_files_by_user.get((chat_id, user_id)) or pending_files_by_user.get((chat_id, None))
    if info and time.time() - info["time"] <= GROUP_FILE_TTL_SECONDS:
        return info
    return None


_send_reply = send_reply


def validate_file_info(file_info, user_id):
    """Download and validate a LINE file. Returns (file_name, result, token, error_text)."""
    file_name = obk_files.safe_name(file_info.get("fileName", ""))
    if not obk_files.is_supported(file_name):
        log.info("Unsupported file: %r", file_name)
        return file_name, None, None, tr(
            user_id, f"หนู validate ได้เฉพาะไฟล์ .xlsx .xlsm .xls และ .csv ที่มี index codes ค่ะ ไฟล์ที่ได้รับ: {file_name}",
            f"I can only validate .xlsx, .xlsm, .xls and .csv files containing index codes. File received: {file_name}")
    if obk_validator.get_master() is None:
        return file_name, None, None, no_reference_text(user_id)
    if file_info.get("fileSize", 0) > obk_files.MAX_FILE_BYTES:
        mb = obk_files.MAX_FILE_BYTES // (1024 * 1024)
        return file_name, None, None, tr(user_id, f"ไฟล์มีขนาดเกิน {mb} MB ค่ะ กรุณาแบ่งไฟล์แล้วส่งใหม่อีกครั้งค่ะ",
                                         f"The file is larger than {mb} MB. Please split it and send it again.")
    try:
        data = file_info.get("_data") or download_line_content(file_info["id"])[0]
        scope = file_info.get("_scope") or ("FAS" if file_info.get("_fas") else None)
        result, token = obk_files.validate_file(file_name, data, scope=scope)
    except Exception:
        log.exception("File validation failed")
        return file_name, None, None, tr(
            user_id, f"หนูไม่สามารถเปิดไฟล์ {file_name} เพื่อ validate ได้ค่ะ ไฟล์อาจเสียหายหรือมีการตั้งรหัสผ่าน กรุณาแก้ไขแล้วส่งใหม่อีกครั้งค่ะ",
            f"I couldn't open {file_name} to validate it. The file may be corrupted or password-protected. Please fix it and send it again.")
    return file_name, result, token, None


def validate_line_file(event, chat_id, user_id, message, send_reply):
    """validate_file_info that tells the user what went wrong. Returns (file_name, result, token) or None."""
    if event.get("source", {}).get("type") == "user":
        show_loading(user_id)
    file_name, result, token, error = validate_file_info(message, user_id)
    if error:
        send_reply(event["replyToken"], chat_id, error)
        return None
    return file_name, result, token


def download_links(user_id, base_url, token, paths):
    obk_files.archive(token, paths)
    hours = obk_files.DOWNLOAD_TTL_SECONDS // 3600
    links = [f"- {os.path.basename(p)}\n{base_url}/files/{token}/{quote(os.path.basename(p))}" for p in paths]
    return tr(user_id, f"\n\nดาวน์โหลดไฟล์ ลิงก์มีอายุ {hours} ชั่วโมง\n",
              f"\n\nDownload, links expire in {hours} hours\n") + "\n".join(links)


def bim_check_section(token, file_name, result=None):
    """/check extra: the validated file against the BIM DB. Returns (text, xlsx path) or ("", None) if no BIM data."""
    if not bim_index.ready():
        return "", None
    job_dir = os.path.join(obk_files.WORK_ROOT, token)
    try:
        _, path, stats = bim_index.compare_file(os.path.join(job_dir, obk_files.safe_name(file_name)), file_name,
                                                os.path.join(job_dir, "out"), "en", with_stats=True,
                                                scope=(result or {}).get("scope"))
    except Exception:
        log.exception("BIM check failed")
        return "", None
    if not stats:
        return "", None
    n = stats["total"]
    pct = lambda k: f"{(k / n * 100 if n else 0):.2f}%"
    text = "\n".join([
        f"---- Match with Bimberly (BIM data {bim_index.last_sync()}) ----",
        f"Unique index codes : {n}",
        f"Found in BIM       : {stats['found']} ({pct(stats['found'])})",
        f"Not in BIM         : {stats['missing']} ({pct(stats['missing'])})",
    ])
    return text, path


def handle_file(event, chat_id, user_id, base_url, message=None, mention_user_id=None):
    message = message or event["message"]

    def send_reply(token, to, text, extra=()):
        _send_reply(token, to, text, extra, mention_user_id=mention_user_id)

    try:
        validated = validate_line_file(event, chat_id, user_id, message, send_reply)
    except Exception:
        log.exception("Validation failed")
        send_reply(event["replyToken"], chat_id, system_error_text(user_id))
        return
    if not validated:
        return
    try:
        _finish_check(event, chat_id, user_id, base_url, message, validated, send_reply)
    except Exception:
        log.exception("/check reply failed")
        send_reply(event["replyToken"], chat_id, system_error_text(user_id))


def _finish_check(event, chat_id, user_id, base_url, message, validated, send_reply):
    """Summary + BIM section + download links for a validated /check file, then the reply."""
    file_name, result, token = validated
    summary = obk_files.format_check_summary(result, file_name, user_langs.get(user_id, "th"), sender_name(message))
    extra = []
    if not result.get("skipped"):
        outputs = list(result.get("outputs", []))
        bim_text, bim_path = bim_check_section(token, file_name, result)
        if bim_text:
            summary += "\n" + bim_text
            outputs.append(bim_path)
        obk_files.archive(token, [p for p in outputs if p.endswith(".png")])
        for path in outputs:
            if path.endswith(".png"):
                url = f"{base_url}/files/{token}/{quote(os.path.basename(path))}"
                extra.append({"type": "image", "originalContentUrl": url, "previewImageUrl": url})
        summary += download_links(user_id, base_url, token, [p for p in outputs if not p.endswith(".png")])

    # Remember the summary so follow-up questions about the file make sense
    with chat_locks[chat_id]:
        remember(chat_id, f"(ผู้ใช้ส่งไฟล์ {file_name} มา validate index codes)", summary)
    store_chat_history_to_csv(chat_id, user_id, f"[file] {file_name}", summary)
    send_reply(event["replyToken"], chat_id, summary, extra)


def handle_summary(event, chat_id, user_id, base_url, mention_user_id=None):
    """Validate the referenced raw data file and send back an Excel summary table."""
    def send_reply(token, to, text, extra=()):
        _send_reply(token, to, text, extra, mention_user_id=mention_user_id)

    file_info = with_fas(find_group_file(chat_id, user_id, event["message"].get("quotedMessageId")),
                         event["message"].get("text", ""))
    if not file_info:
        send_reply(event["replyToken"], chat_id, tr(
            user_id,
            "กรุณาส่งไฟล์ Raw Data ก่อน แล้วพิมพ์ /summary หรือตอบกลับไฟล์นั้นด้วย /summary ค่ะ",
            "Please send the raw data file first, then type /summary or reply to that file with /summary."))
        return
    validated = validate_line_file(event, chat_id, user_id, file_info, send_reply)
    if not validated:
        return
    file_name, result, token = validated
    lang = user_langs.get(user_id, "th")
    sender = sender_name(file_info)
    text = obk_files.format_summary(result, file_name, lang, sender)
    if not result.get("skipped"):
        try:
            path = obk_files.build_summary_workbook(result, file_name, lang, sender)
        except Exception:
            log.exception("Summary workbook failed")
            send_reply(event["replyToken"], chat_id, system_error_text(user_id))
            return
        text = tr(user_id, "ตารางสรุป Raw Data\n", "Raw data summary table\n") + text + download_links(user_id, base_url, token, [path])
    with chat_locks[chat_id]:
        remember(chat_id, f"/summary {file_name}", text)
    store_chat_history_to_csv(chat_id, user_id, f"[summary] {file_name}", text)
    send_reply(event["replyToken"], chat_id, text)


DOC_LIST_COMMANDS = ("/docs", "/เอกสาร")
# A message that names a document and only asks for it gets the link straight away;
# anything that wants something done with it (read, summarise, validate...) goes to Gemini.
DOC_REQUEST_WORDS = ("ขอ", "ส่ง", "ลิงก์", "ลิ้ง", "link", "send", "อยู่ไหน", "where")
DOC_ACTION_WORDS = ("ดู", "อ่าน", "สรุป", "ทำ", "ตรวจ", "เช็ค", "validate", "check", "วิเคราะห์", "เทียบ", "เปิด",
                    "ข้างใน", "มีอะไร", "read", "summarize", "summarise", "analy", "compare", "open", "inside")


def handle_document_request(event, chat_id, user_id, text, mentioned, mention_user_id=None):
    """/docs, or a request that names a team document (from documents.xlsx). Returns True if handled."""
    reply = lambda t: send_reply(event["replyToken"], chat_id, t, mention_user_id=mention_user_id)
    lowered = text.lower()

    if lowered.startswith("/bimqa"):
        if not bim_index.ready():
            reply(bim_not_ready_text(user_id))
            return True
        token, out_dir = obk_files.new_job()
        path = bim_qa.build_qa_workbook(os.path.join(out_dir, "BIM_QA.xlsx"), obk_validator.get_master())
        reply(tr(user_id, f"ไฟล์ Q&A จาก BIM (ข้อมูล ณ {bim_index.last_sync()}): ทุกตึก x ทุกระบบ / อุปกรณ์ / ชั้น",
                 f"BIM Q&A (data as of {bim_index.last_sync()}): every component x system / equipment / floor")
              + download_links(user_id, event.get("_base_url", ""), token, [path]))
        return True

    if lowered.startswith("/rawfinal"):
        handle_rawfinal(event, chat_id, user_id, mention_user_id)
        return True

    if lowered.startswith(("/admin", "/run")):
        if user_id not in ADMIN_USER_IDS:
            reply(tr(user_id, "คำสั่งนี้ใช้ได้เฉพาะผู้ดูแลค่ะ", "Only administrators can use this command."))
            return True
        words = text.split()
        if lowered.startswith("/run") and len(words) > 1:
            started, message = admin_jobs.run(words[1], lambda t: notify(chat_id, t),
                                              full=any(w.lower() == "full" for w in words[2:]))
            reply(message)
        else:
            reply(admin_jobs.status_text())
        return True

    if lowered.startswith(("/teach", "/สอน", "/forget", "/ลืม", "/keep", "/learn")):
        if user_id not in ADMIN_USER_IDS:
            reply(tr(user_id, "คำสั่งนี้ใช้ได้เฉพาะผู้ดูแลค่ะ", "Only administrators can use this command."))
            return True
        if lowered.startswith(("/teach", "/สอน")):
            reply(vicky_base.teach(text))
        elif lowered.startswith(("/forget", "/ลืม")):
            reply(vicky_base.forget(text))
        elif lowered.startswith("/keep"):
            reply(vicky_base.keep(text))
        else:
            reply(vicky_base.learn_text())
        return True

    if lowered.startswith("/faq"):
        reply(vicky_base.faq_list())
        return True

    if lowered.startswith("/clearcache"):
        if user_id not in ADMIN_USER_IDS:
            reply(tr(user_id, "คำสั่งนี้ใช้ได้เฉพาะผู้ดูแลค่ะ", "Only administrators can use this command."))
            return True
        reply(tr(user_id, f"ล้างคำตอบที่จำไว้แล้ว {vicky_base.cache_clear()} รายการค่ะ",
                 f"Cleared {vicky_base.cache_clear()} saved answers."))
        return True

    if lowered.startswith(("/model", "/ai")):
        reply(ai_status())
        return True

    if lowered.startswith("/refresh"):
        if user_id not in ADMIN_USER_IDS:
            reply(tr(user_id, "คำสั่งนี้ใช้ได้เฉพาะผู้ดูแลค่ะ", "Only administrators can use this command."))
            return True
        obk_reference.refresh(force=True)
        reply(tr(user_id, "หนูอัปเดตข้อมูลอ้างอิงแล้วค่ะ\n", "Reference data refreshed\n")
              + obk_reference.status_text(user_langs.get(user_id, "th")))
        return True
    if lowered.startswith("/bimsync"):
        if user_id not in ADMIN_USER_IDS:
            reply(tr(user_id, "คำสั่งนี้ใช้ได้เฉพาะผู้ดูแลค่ะ", "Only administrators can use this command."))
            return True
        if not bim_index.configured():
            reply(tr(user_id, "ยังไม่ได้ตั้ง BIM_DRIVE_FOLDER ค่ะ อัปเดตด้วยการรัน update_bim_db.py บนเครื่องแทน",
                     "BIM_DRIVE_FOLDER is not set; update by running update_bim_db.py on the bot's computer."))
            return True
        started = bim_index.sync_in_background(force=True)
        reply(tr(user_id, "หนูเริ่มซิงก์ข้อมูล BIM ใหม่ทั้งหมดแล้วค่ะ ดูความคืบหน้าด้วย /bimstatus" if started else "กำลังซิงก์อยู่แล้วค่ะ",
                 "Started a full BIM sync; check /bimstatus." if started else "A sync is already running."))
        return True
    if lowered.startswith("/bimstatus"):
        reply(bim_index.format_status(user_langs.get(user_id, "th")))
        return True
    if lowered.startswith(BIM_COMMANDS):
        handle_bim(event, chat_id, user_id, text, mention_user_id)
        return True
    if lowered.startswith("/refs"):
        obk_validator.get_master()
        reply(obk_reference.status_text(user_langs.get(user_id, "th")))
        return True

    if lowered.startswith(DOC_LIST_COMMANDS):
        docs = docs_library.load()
        if not docs:
            reply(tr(user_id, "ยังไม่มีเอกสารในรายการค่ะ ผู้ดูแลเพิ่มได้ในไฟล์ documents.xlsx", "No documents yet. Admins can add them in documents.xlsx."))
        else:
            reply(tr(user_id, "เอกสารของทีม\n", "Team documents\n") + "\n".join(docs_library.link_lines(docs)))
        return True

    plain_request = any(w in lowered for w in DOC_REQUEST_WORDS) and not any(w in lowered for w in DOC_ACTION_WORDS)
    if mentioned and plain_request:
        docs = docs_library.mentioned_in(text)
        if docs:
            answer = tr(user_id, "ลิงก์เอกสารที่ขอค่ะ\n", "Here is the document you asked for\n") + "\n".join(docs_library.link_lines(docs))
            with chat_locks[chat_id]:
                remember(chat_id, text, answer)
            reply(answer)
            store_chat_history_to_csv(chat_id, user_id, text, "[docs] " + ", ".join(d["name"] for d in docs))
            return True
    return False


def is_summary_request(text, mentioned=False):
    """Only the /summary command is routed directly; natural requests go to Gemini, which has the tools."""
    return text.lower().startswith(SUMMARY_COMMANDS)


def is_bot_mentioned(message):
    return any(m.get("isSelf") for m in message.get("mention", {}).get("mentionees", []))


def strip_bot_mention(message):
    """Remove the '@Vicky' text from a message that mentions the bot."""
    text = message.get("text", "")
    for m in sorted(message.get("mention", {}).get("mentionees", []), key=lambda m: -m.get("index", 0)):
        if m.get("isSelf"):
            text = text[:m["index"]] + text[m["index"] + m["length"]:]
    return text.strip()


def handle_group_event(event, chat_id, user_id, base_url):
    """Groups: stay quiet unless someone types /check (or @mentions Vicky to chat)."""
    message = event["message"]
    msg_type = message.get("type")
    reply_token = event["replyToken"]

    if msg_type == "file":
        remember_group_file(chat_id, user_id, message)
        log.info("Group file %r saved; waiting for /check", message.get("fileName"))
        return
    if msg_type != "text":
        log.info("Group %s message ignored (only /check or @mention get a reply)", msg_type)
        return

    text = message["text"].strip()
    if text.lower() in RESET_COMMANDS:
        chat_histories.pop(chat_id, None)
        send_reply(reply_token, chat_id, tr(user_id, "หนูล้างประวัติการสนทนาของกลุ่มนี้แล้วค่ะ", "This group's conversation history has been cleared."), mention_user_id=user_id)
        return

    if handle_document_request(event, chat_id, user_id, text, is_bot_mentioned(message), mention_user_id=user_id):
        return
    if is_summary_request(text, is_bot_mentioned(message)):
        return handle_summary(event, chat_id, user_id, base_url, mention_user_id=user_id)

    codes, check_command = extract_codes(text)
    if check_command:
        if codes:
            return handle_text(event, chat_id, user_id, text, mention_user_id=user_id)
        file_info = with_fas(find_group_file(chat_id, user_id, message.get("quotedMessageId")), text)
        if file_info:
            return handle_file(event, chat_id, user_id, base_url, message=file_info, mention_user_id=user_id)
        send_reply(reply_token, chat_id,
                   check_help(user_id),
                   mention_user_id=user_id)
        return

    if GROUP_CHAT_ON_MENTION and is_bot_mentioned(message):
        return handle_text(event, chat_id, user_id, strip_bot_mention(message) or "Hello", mention_user_id=user_id)
    log.info("Group text ignored (only /check or @mention get a reply)")


def group_kind(source):
    return "room" if source.get("type") == "room" else "group"


_group_access = {}          # chat_id -> (allowed, checked_at)


def group_has_admin(source):
    """True if one of ADMIN_USER_IDS is in this group. Unknown (API error) counts as allowed."""
    if not ADMIN_USER_IDS:
        return True
    chat_id = source.get("groupId") or source.get("roomId")
    cached = _group_access.get(chat_id)
    if cached and time.time() - cached[1] < GROUP_CHECK_TTL_SECONDS:
        return cached[0]
    for admin in ADMIN_USER_IDS:
        try:
            r = requests.get(LINE_MEMBER_API.format(kind=group_kind(source), chat_id=chat_id, user_id=admin),
                             headers=line_headers(), timeout=10)
        except requests.exceptions.RequestException as e:
            log.warning("Could not check group members (%s); allowing for now", e)
            return True
        if r.status_code == 200:
            _group_access[chat_id] = (True, time.time())
            return True
        if r.status_code != 404:
            log.warning("Member check returned %s: %s; allowing for now", r.status_code, r.text[:200])
            return True
    _group_access[chat_id] = (False, time.time())
    return False


def display_name(user_id):
    """LINE display name of a user who has added Vicky as a friend (for logs); '' if unknown."""
    try:
        r = requests.get(f"https://api.line.me/v2/bot/profile/{user_id}", headers=line_headers(), timeout=5)
        return r.json().get("displayName", "") if r.status_code == 200 else ""
    except (requests.exceptions.RequestException, ValueError):
        return ""


def leave_group(event):
    """Explain and leave a group that has no admin in it."""
    source = event.get("source", {})
    chat_id = source.get("groupId") or source.get("roomId")
    log.warning("Leaving %s %s: no admin in it", group_kind(source), chat_id)
    if "replyToken" in event:
        post_messages(event["replyToken"], chat_id, [{"type": "text", "text":
            "หนูชื่อ Vicky ผู้ช่วย AI ของบริษัท NXY ให้บริการเฉพาะ LINE Group ของโครงการ OBK ที่มีผู้ดูแลอยู่ในกลุ่มเท่านั้นค่ะ จึงขอออกจากกลุ่มนี้ค่ะ\n"
            "I'm Vicky, NXY's AI assistant. I only work in OBK project LINE groups that include an administrator, so I'm leaving this group."}])
    try:
        requests.post(LINE_LEAVE_API.format(kind=group_kind(source), chat_id=chat_id), headers=line_headers(), timeout=10)
    except requests.exceptions.RequestException as e:
        log.error("Leave failed: %s", e)


GROUP_ONLY_TEXT = ("หนูชื่อ Vicky ผู้ช่วย AI ของบริษัท NXY ให้บริการเฉพาะใน LINE Group ของโครงการ OBK เท่านั้นค่ะ ไม่รับบริการผ่านแชทส่วนตัว\n"
                   "I'm Vicky, NXY's AI assistant. I only work inside OBK project LINE groups, not in private chats.")


def handle_event(event, base_url=""):
    event["_base_url"] = base_url
    source = event.get("source", {})
    user_id = source.get("userId", "")
    in_group = source.get("type") in ("group", "room")

    can_chat_privately = user_id in ADMIN_USER_IDS or user_id in PRIVATE_CHAT_USERS
    if event.get("type") == "follow" and "replyToken" in event:          # someone added Vicky as a friend
        if not can_chat_privately:
            post_messages(event["replyToken"], user_id, [{"type": "text", "text": GROUP_ONLY_TEXT}])
        return
    if event.get("type") == "join" and in_group:                          # Vicky was added to a group
        if not group_has_admin(source):
            leave_group(event)
        return
    if event.get("type") != "message" or "replyToken" not in event:
        return

    if in_group and not group_has_admin(source):
        return leave_group(event)
    if not in_group and not can_chat_privately:
        message = event["message"]
        if message.get("type") == "text" and message["text"].strip().lower() == "/myid":
            post_messages(event["replyToken"], user_id, [{"type": "text", "text": f"Your LINE user ID: {user_id}"}])
        else:
            post_messages(event["replyToken"], user_id, [{"type": "text", "text": GROUP_ONLY_TEXT}])
        log.info("Private chat refused: %s %s (add 'name=%s' to PRIVATE_CHAT_USERS to allow)",
                 display_name(user_id), user_id, user_id)
        return

    # Groups/rooms share one memory so Vicky follows the group conversation
    chat_id = source.get("groupId") or source.get("roomId") or user_id
    message = event["message"]
    log.info("Message from %s in %s chat: type=%s text=%r", user_id[-6:], source.get("type"),
             message.get("type"), message.get("text", "")[:60])
    if message.get("type") == "text":
        lang = detect_language(message["text"])
        if lang:
            user_langs[user_id] = lang
    if source.get("type") in ("group", "room"):
        return handle_group_event(event, chat_id, user_id, base_url)

    message = event["message"]
    if message.get("type") == "file":
        remember_group_file(chat_id, user_id, message)
        send_reply(event["replyToken"], chat_id, tr(
            user_id, f"หนูได้รับไฟล์ {message.get('fileName', '')} แล้วค่ะ พิมพ์ /check เพื่อ validate, /summary เพื่อขอตารางสรุป "
                     "หรือบอกหนูได้เลยว่าต้องการให้ทำอะไรกับไฟล์นี้ค่ะ",
            f"I've received {message.get('fileName', '')}. Type /check to validate it, /summary for the summary table, "
            "or tell me what you'd like me to do with it."))
        return
    if message.get("type") == "text":
        if handle_document_request(event, chat_id, user_id, message["text"].strip(), True):
            return
        if is_summary_request(message["text"].strip(), True):
            return handle_summary(event, chat_id, user_id, base_url)
        return handle_text(event, chat_id, user_id, message["text"].strip())
    return handle_media(event, chat_id, user_id, base_url)


def handle_text(event, chat_id, user_id, text, mention_user_id=None):
    reply_token = event["replyToken"]

    def send_reply(token, to, text):
        _send_reply(token, to, text, mention_user_id=mention_user_id)

    if text.lower() in RESET_COMMANDS:
        chat_histories.pop(chat_id, None)
        send_reply(reply_token, chat_id, tr(user_id, "หนูล้างประวัติการสนทนาแล้วค่ะ", "I've cleared our conversation history."))
        return
    codes, check_command = extract_codes(text)
    master = obk_validator.get_master()
    if codes and master is None:
        if check_command:
            send_reply(reply_token, chat_id, no_reference_text(user_id))
            return
        codes = []
    if check_command and not codes:
        file_info = with_fas(find_group_file(chat_id, user_id, event.get("message", {}).get("quotedMessageId")), text)
        if file_info:
            return handle_file(event, chat_id, user_id, event.get("_base_url", ""), message=file_info,
                               mention_user_id=mention_user_id)
        send_reply(reply_token, chat_id, check_help(user_id))
        return
    lang = user_langs.get(user_id, "th")
    bim_ready = bim_index.ready()
    if not codes and not check_command:
        # Vicky Base first: greetings, and what the reference tables / BIM know about a code or a thing
        local, kind = vicky_base.small_talk(text), "talk"
        if local is None and master is not None:
            local, kind = (vicky_knowledge.explain_codes(text, master, lang)
                           or vicky_knowledge.find_codes_by_name(text, master, lang)), "explain"
        if local:
            with chat_locks[chat_id]:
                remember(chat_id, text, local)
            store_chat_history_to_csv(chat_id, user_id, text, local)
            send_reply(reply_token, chat_id, local)
            vicky_base.count(kind)
            return
    if codes:
        # Validation and BIM answered straight from our own data (reference tables + BIM DB), no Gemini
        bim = bim_index.lookup(codes) if bim_ready else None
        report = obk_validator.format_report([obk_validator.check_code(c, master) for c in codes], lang,
                                             bim, bim_index._as_of(lang) if bim_ready else None)
        leftover = text
        for c in codes:
            leftover = leftover.replace(c, "")
        # Only codes (or a short "check this") -> answer straight from the validator
        if check_command or len(leftover.strip()) <= 20:
            with chat_locks[chat_id]:
                remember(chat_id, text, report)
            store_chat_history_to_csv(chat_id, user_id, text, report)
            send_reply(reply_token, chat_id, report)
            vicky_base.count("codes")
            return
        text = f"{text}\n\n[ผล validation จากระบบ / system validation result]\n{report}"
    elif not check_command and bim_index.ready() and bim_qa.parse_question(text, master)[0]:
        # "ตึก CUP ใน BIM มีอุปกรณ์ ACCS กี่ตัว" -> counted from BIM, names from the reference bundle; no AI
        answer = bim_qa.answer(text, lang, master)
        with chat_locks[chat_id]:
            remember(chat_id, text, answer)
        store_chat_history_to_csv(chat_id, user_id, text, answer)
        send_reply(reply_token, chat_id, answer)
        vicky_base.count("bim")
        return
    elif not check_command and master is not None and obk_validator.find_asset_types(text):
        # Asset Types (AC-AHUS-000AHU) -> is each one in the equipment reference? Answered from the table, no AI
        asset_types = obk_validator.find_asset_types(text)
        answer = obk_validator.format_asset_types(asset_types, master, lang)
        leftover = text.upper()
        for a in asset_types:
            leftover = leftover.replace(a, "")
        if len(leftover.strip()) <= 40 or re.search(r"ref|อ้างอิง|มีไหม|มีมั้ย|เจอไหม|ตาราง", text, re.IGNORECASE):
            with chat_locks[chat_id]:
                remember(chat_id, text, answer)
            store_chat_history_to_csv(chat_id, user_id, text, answer)
            send_reply(reply_token, chat_id, answer)
            vicky_base.count("asset")
            return
        text = f"{text}\n\n[ผลค้น Asset Type ในตารางอ้างอิง / reference lookup]\n{answer}"
    elif bim_ready and not check_command:
        # Part of an index code (e.g. CUP-002-0027) with little else -> search the BIM DB directly
        parts = bim_index.find_partials(text)
        leftover = text
        for p in parts:
            leftover = leftover.replace(p, "")
        if parts and len(leftover.strip()) <= 20:
            answer = bim_index.answer_lookup(parts, lang)
            with chat_locks[chat_id]:
                remember(chat_id, text, answer)
            store_chat_history_to_csv(chat_id, user_id, text, answer)
            send_reply(reply_token, chat_id, answer)
            return
    # Vicky Base: a ready answer from the local Q&A, or one the AI already gave to the same question
    if not codes and not check_command:
        local = vicky_base.faq_answer(text, lang)
        kind = "faq"
        if local is None:
            local, kind = vicky_base.cache_get(text, lang), "cache"
        if local:
            with chat_locks[chat_id]:
                remember(chat_id, text, local)
            store_chat_history_to_csv(chat_id, user_id, text, local)
            send_reply(reply_token, chat_id, local)
            vicky_base.count(kind)
            return
    user_parts = [types.Part.from_text(text=text)]
    history_text = text
    return ask_ani(event, chat_id, user_id, user_parts, history_text, mention_user_id)


def handle_media(event, chat_id, user_id, base_url):
    reply_token = event["replyToken"]
    message = event["message"]
    msg_type = message.get("type")

    if msg_type == "image":
        try:
            data, mime_type = download_line_content(message["id"])
        except requests.exceptions.RequestException as e:
            log.error("Failed to download image: %s", e)
            send_reply(reply_token, chat_id, tr(user_id, "หนูเปิดรูปไม่ได้ค่ะ กรุณาส่งใหม่อีกครั้งค่ะ",
                                                 "I couldn't open the image. Please send it again."))
            return
        user_parts = [
            types.Part.from_bytes(data=data, mime_type=mime_type),
            types.Part.from_text(text="(The user sent this image. If it relates to OBK index codes, help with it; otherwise politely decline. Reply in the user's language.)"),
        ]
        history_text = "(The user sent an image)"
    elif msg_type == "file":
        handle_file(event, chat_id, user_id, base_url)
        return
    elif msg_type == "sticker":
        log.info("Sticker ignored (Vicky only handles OBK validation)")
        return
    else:
        send_reply(reply_token, chat_id, tr(user_id, "หนูรับได้เฉพาะข้อความ รูปภาพ และไฟล์ Excel/CSV สำหรับ validation index codes ค่ะ",
                                             "I can only take text, images and Excel/CSV files for index codes validation."))
        return

    return ask_ani(event, chat_id, user_id, user_parts, history_text)


def system_error_text(user_id):
    return tr(user_id, "ขออภัยค่ะ หนูขัดข้องชั่วคราว กรุณาลองใหม่อีกครั้งค่ะ",
              "Sorry, I'm temporarily unavailable. Please try again.")


def ask_ani(event, chat_id, user_id, user_parts, history_text, mention_user_id=None):
    if event.get("source", {}).get("type") == "user":
        show_loading(user_id)

    failed = True                        # the AI didn't answer: also list what Vicky answers herself
    with chat_locks[chat_id]:
        try:
            ctx = {"chat_id": chat_id, "user_id": user_id, "base_url": event.get("_base_url", ""),
                   "quoted": event.get("message", {}).get("quotedMessageId")}
            reply, links = generate_response(chat_id, user_parts, history_text, user_id, ctx)
            vicky_base.count("ai")
            if all(getattr(p, "text", None) for p in user_parts):
                vicky_base.log_ai_question(history_text, user_langs.get(user_id, "th"), reply)
            # General knowledge answers (no file, no tool, text only) can be reused for the same question
            if not ctx.get("tools_used") and not links["files"] and not links["docs"] \
                    and all(getattr(p, "text", None) for p in user_parts):
                vicky_base.cache_put(history_text, user_langs.get(user_id, "th"), reply)
            if links["docs"]:
                reply += tr(user_id, "\n\nลิงก์เอกสาร\n", "\n\nDocument links\n") + "\n".join(dict.fromkeys(links["docs"]))
            if links["files"]:
                reply += tr(user_id, f"\n\nดาวน์โหลดไฟล์ ลิงก์มีอายุ {obk_files.DOWNLOAD_TTL_SECONDS // 3600} ชั่วโมง\n",
                            f"\n\nDownload, links expire in {obk_files.DOWNLOAD_TTL_SECONDS // 3600} hours\n") + "\n".join(links["files"])
            # Remember the reply exactly as sent (with links) so "this file" in the next message makes sense
            remember(chat_id, history_text, reply)
        except genai_errors.APIError as e:
            log.error("AI call failed (Gemini): %s %s", e.code, e.message)
            if e.code == 402:
                log.error("Gemini credits are used up: the API key's project has billing on. Top up in AI Studio, "
                          "or use a key from a project without billing (free tier) in GEMINI_API_KEY")
                reply = tr(user_id, "ขออภัยค่ะ เครดิต AI (Gemini) หมดแล้ว แจ้งผู้ดูแลให้เติมเครดิตหรือเปลี่ยน API key ค่ะ",
                           "Sorry, the AI (Gemini) credits are used up. Please ask the administrator to top up or change the key.")
            elif e.code == 429:
                reply = tr(user_id, "ขออภัยค่ะ ขณะนี้หนูใช้งานเกินโควตาแล้ว กรุณาลองใหม่อีกครั้งภายหลังค่ะ",
                           "Sorry, I've reached my usage quota. Please try again later.")
            else:
                reply = system_error_text(user_id)
        except Exception as e:
            log.exception("AI call failed")
            reply = (tr(user_id, "ขออภัยค่ะ ขณะนี้หนูใช้งานเกินโควตาแล้ว กรุณาลองใหม่อีกครั้งภายหลังค่ะ",
                        "Sorry, I've reached my usage quota. Please try again later.")
                     if type(e).__name__ == "RateLimitError" else system_error_text(user_id))
        else:
            failed = False
            store_chat_history_to_csv(chat_id, user_id, history_text, reply)
    if failed and user_langs.get(user_id, "th") == "th" and all(getattr(p, "text", None) for p in user_parts):
        reply += "\n\n" + vicky_base.suggest_topics(history_text)

    send_reply(event["replyToken"], chat_id, reply, mention_user_id=mention_user_id)


bim_index.start_scheduler()     # weekly BIM index update (catches up at start-up if one was missed)


def verify_signature(body, signature):
    if not LINE_CHANNEL_SECRET or not signature:
        return False
    digest = hmac.new(LINE_CHANNEL_SECRET.encode("utf-8"), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode("utf-8"), signature)


def run_safely(event, base_url):
    try:
        handle_event(event, base_url)
    except Exception:
        log.exception("Error handling event")


@app.route("/", methods=["POST"])
def webhook():
    body = request.get_data()
    if not verify_signature(body, request.headers.get("X-Line-Signature", "")):
        abort(400)

    payload = json.loads(body)
    base_url = PUBLIC_BASE_URL or request.url_root.rstrip("/")
    # Answer LINE immediately and do the slow AI work in the background
    for event in payload.get("events", []):
        executor.submit(run_safely, event, base_url)
    return "OK", 200


@app.route("/debug/chat", methods=["POST"])
def debug_chat():
    """Test Vicky without LINE (e.g. from Postman). Needs DEBUG_API_KEY in .env and header X-Debug-Key.

    Body: {"text": "...", "user_id": "U...", "group": true}  ("group" makes it a group message mentioning Vicky)
    Returns the messages Vicky would send.
    """
    if not DEBUG_API_KEY or not hmac.compare_digest(request.headers.get("X-Debug-Key", ""), DEBUG_API_KEY):
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    text = str(data.get("text", ""))
    user_id = str(data.get("user_id") or next(iter(ADMIN_USER_IDS), "debug-user"))
    if data.get("group"):
        source = {"type": "group", "groupId": "debug-group", "userId": user_id}
        mention = {"mentionees": [{"index": 0, "length": len("@Vicky"), "isSelf": True}]}
        message = {"type": "text", "id": "debug", "text": "@Vicky " + text, "mention": mention}
        _group_access["debug-group"] = (True, time.time())          # skip the admin-in-group check
    else:
        source = {"type": "user", "userId": user_id}
        message = {"type": "text", "id": "debug", "text": text}
    _capture.messages = []
    try:
        handle_event({"type": "message", "replyToken": "debug", "source": source, "message": message},
                     PUBLIC_BASE_URL or request.url_root.rstrip("/"))
        replies = [m.get("text") or m for m in _capture.messages]
    finally:
        _capture.messages = None
    return {"replies": replies}


@app.route("/files/<token>/<path:name>", methods=["GET"])
def download(token, name):
    path = obk_files.get_download(token, name)
    if not path:
        abort(404)
    return send_file(path, as_attachment=not name.endswith(".png"), download_name=name)


@app.route("/", methods=["GET"])
def health():
    return "Vicky is awake", 200


if __name__ == "__main__":
    # Debug mode auto-restarts on code changes and exposes the Werkzeug debugger; keep it opt-in
    app.run(port=int(os.getenv("PORT", "8080")), debug=os.getenv("FLASK_DEBUG") == "1")
