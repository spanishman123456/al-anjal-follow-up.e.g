import time

from fastapi import FastAPI, APIRouter, UploadFile, File, Form, HTTPException, Query, Depends, status, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.middleware.gzip import GZipMiddleware
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import asyncio
import logging
import json
from pathlib import Path

# Setup logging early
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)
from pydantic import BaseModel, Field, ConfigDict
from typing import List, Optional, Dict, Any, Tuple, Literal
import uuid
from datetime import datetime, timezone, timedelta
import pandas as pd
import re
import io
import base64
import unicodedata
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage, PageBreak
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
import random
import math
from reportlab.platypus.flowables import KeepTogether
from sendgrid import SendGridAPIClient
from sendgrid.helpers.mail import (
    Mail,
    Attachment,
    FileContent,
    FileName,
    FileType,
    Disposition,
    Email as SGEmail,
)
from pymongo import UpdateOne
from twilio.rest import Client as TwilioClient
import jwt
from passlib.context import CryptContext
import re

try:
    from google.oauth2 import id_token as google_id_token
    from google.auth.transport import requests as google_requests
    _GOOGLE_AUTH_AVAILABLE = True
except ImportError:
    _GOOGLE_AUTH_AVAILABLE = False


ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')
from lesson_plan_service import (
    LESSON_PLAN_OUTPUT_DIR,
    apply_replacements_to_document,
    ensure_docx_file,
    ensure_pdf_file,
    extract_docx_template,
    extract_pdf_text,
    generate_lesson_plan_replacements,
    sanitize_filename,
    save_generated_docx,
)
from remedial_report import build_remedial_snapshot, render_remedial_pdf
from calendar_pdf_import import CalendarImportError, parse_anjal_calendar_pdf, select_calendar_for_date
from score_sheet import (
    ScoreSheetError, match_roster_order, match_score_rows, parse_roster_text, read_roster_list, read_score_sheet,
)
from starlette.concurrency import run_in_threadpool

# MongoDB: lazy init so `import server` / offline PDF tests do not resolve mongodb+srv at import time.
from urllib.parse import quote_plus

_mongo_client: Optional[AsyncIOMotorClient] = None
_mongo_db = None


def _normalize_mongo_url(mongo_url: str) -> str:
    """URL-encode password special characters when present."""
    if "@" not in mongo_url or "://" not in mongo_url:
        return mongo_url
    try:
        protocol_end = mongo_url.find("://") + 3
        at_pos = mongo_url.find("@", protocol_end)
        if at_pos > protocol_end:
            user_pass = mongo_url[protocol_end:at_pos]
            if ":" in user_pass:
                username, password = user_pass.split(":", 1)
                if any(c in password for c in ["@", "#", "$", "%", "&", "+", "="]):
                    encoded_password = quote_plus(password)
                    return mongo_url[:protocol_end] + f"{username}:{encoded_password}" + mongo_url[at_pos:]
    except Exception:
        pass
    return mongo_url


def get_mongo_client() -> AsyncIOMotorClient:
    """Create Motor client on first use (DNS/SRV runs here, not at import)."""
    global _mongo_client, _mongo_db
    if _mongo_client is not None:
        return _mongo_client
    mongo_url = os.environ.get("MONGO_URL")
    if not mongo_url:
        raise ValueError(
            "MONGO_URL environment variable is not set. Please check your .env file."
        )
    mongo_url = _normalize_mongo_url(mongo_url)
    try:
        _mongo_client = AsyncIOMotorClient(mongo_url, serverSelectionTimeoutMS=5000)
        _mongo_db = _mongo_client[os.environ.get("DB_NAME", "school_db")]
    except Exception as e:
        logger.error("Failed to create MongoDB client: %s", e)
        raise
    return _mongo_client


def get_database():
    get_mongo_client()
    return _mongo_db


class _LazyMongoDB:
    """Defer MongoDB until first collection access (offline PDF export tests)."""

    def __getattr__(self, name):
        return getattr(get_database(), name)

    def __getitem__(self, name):
        return get_database()[name]


class _LazyMongoClient:
    def __getattr__(self, name):
        return getattr(get_mongo_client(), name)

    def close(self) -> None:
        global _mongo_client, _mongo_db
        if _mongo_client is not None:
            _mongo_client.close()
            _mongo_client = None
            _mongo_db = None


db = _LazyMongoDB()
client = _LazyMongoClient()

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer(auto_error=False)


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def create_access_token(data: Dict[str, Any], expires_minutes: int = 60 * 24 * 30):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=expires_minutes)
    to_encode.update({"exp": expire})
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise HTTPException(status_code=500, detail="JWT secret not configured")
    return jwt.encode(to_encode, secret, algorithm="HS256")


def _coerce_auth_version(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


async def _ensure_user_auth_version(user: Dict[str, Any]) -> int:
    version = _coerce_auth_version(user.get("auth_version"))
    if user.get("auth_version") == version:
        return version
    user_id = user.get("id")
    if user_id:
        await db.users.update_one({"id": user_id}, {"$set": {"auth_version": version, "updated_at": iso_now()}})
    user["auth_version"] = version
    return version


async def _bump_user_auth_version(user_id: str) -> int:
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid account")
    existing = await db.users.find_one({"id": user_id}, {"_id": 0, "auth_version": 1})
    current_version = _coerce_auth_version((existing or {}).get("auth_version"))
    next_version = current_version + 1
    result = await db.users.update_one(
        {"id": user_id},
        {"$set": {"auth_version": next_version, "updated_at": iso_now()}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return next_version


async def get_current_user(credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)):
    if not credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token")
    token = credentials.credentials
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise HTTPException(status_code=500, detail="JWT secret not configured")
    try:
        payload = jwt.decode(token, secret, algorithms=["HS256"])
        user_id = payload.get("sub")
        token_auth_version = payload.get("av")
        token_provider = (payload.get("provider") or "").strip().lower()
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    if token_provider not in {"local", "google"}:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session security was updated. Please log in again.",
        )
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    if token_provider == "google":
        gmail_status = (user.get("gmail_approval_status") or "").strip().lower()
        if gmail_status != "approved":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This Gmail sign-in is not approved. Contact an administrator.",
            )
    if not user.get("active", True):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This account is inactive. Contact an administrator.")
    current_auth_version = await _ensure_user_auth_version(user)
    if token_auth_version is None:
        if current_auth_version > 0:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired by a newer login")
    elif _coerce_auth_version(token_auth_version) != current_auth_version:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired by a newer login")
    return user


async def require_admin(current_user: Dict[str, Any] = Depends(get_current_user)):
    """Restrict route to Admin only. Teachers cannot modify admin settings or manage users/roles."""
    if (current_user.get("role_name") or "").strip() != "Admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return current_user


async def require_lesson_plan_access(current_user: Dict[str, Any] = Depends(get_current_user)):
    if (current_user.get("role_name") or "").strip() not in {"Admin", "Teacher"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Lesson Plan Generator access required")
    return current_user


app = FastAPI()
auth_router = APIRouter(prefix="/api/auth")
api_router = APIRouter(prefix="/api", dependencies=[Depends(get_current_user)])


@app.middleware("http")
async def invalidate_data_caches_on_writes(request: Request, call_next):
    """Drop JSON/PDF caches after successful mutating API calls so reads stay fresh."""
    response = await call_next(request)
    if response.status_code >= 400:
        return response
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return response
    path = request.url.path
    if not path.startswith("/api/") or path.startswith("/api/auth/"):
        return response
    bump_data_cache()
    return response


@app.get("/health")
async def health_check():
    """
    Verifies the API process and MongoDB. Login needs the database; /health previously
    only confirmed the process was up, which hid Atlas/network issues from the UI.
    """
    try:
        await asyncio.wait_for(client.admin.command("ping"), timeout=12.0)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unreachable. Check MongoDB Atlas Network Access (your IP) and that the cluster is not paused.",
        )
    return {"status": "ok", "database": "connected"}


@app.get("/health/live")
async def health_live():
    """Process is up and accepting HTTP — no Mongo ping. Used to wake Render and retry login without waiting on Atlas."""
    return {"status": "ok"}


@app.get("/")
async def public_api_root():
    """Clarifies that this host is the API; the React app is served from the static site URL."""
    return {
        "message": "Al-Anjal School Follow-up API is running",
        "health": "/health",
        "health_live": "/health/live",
        "api_docs": "/docs",
        "hint": "Open your frontend URL (Render Static Site), not this one, to use the website in a browser.",
    }


PERFORMANCE_THRESHOLDS = {
    "exceeding": 46,
    "meeting": 46,
    "approaching": 43,
    "below": 43,
}
MAX_RAW_TOTAL = 30
NORMALIZED_MAX = 50
NORMALIZATION_FACTOR = NORMALIZED_MAX / MAX_RAW_TOTAL

REPORT_TIMEZONE = ZoneInfo("Asia/Riyadh")
scheduler = AsyncIOScheduler(timezone=REPORT_TIMEZONE)


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- Short TTL caches for heavy read-only aggregations & export bytes (invalidated on successful API writes) ---
_READ_CACHE_LOCK = asyncio.Lock()
_READ_CACHE: Dict[Any, tuple] = {}
_PDF_BYTES_CACHE: Dict[Any, tuple] = {}
_DATA_CACHE_VERSION = 0
CACHE_TTL_JSON = 30.0
CACHE_TTL_PDF = 180.0
MAX_READ_CACHE_ENTRIES = 384
MAX_PDF_CACHE_ENTRIES = 40


def bump_data_cache() -> None:
    global _DATA_CACHE_VERSION, _READ_CACHE, _PDF_BYTES_CACHE
    _DATA_CACHE_VERSION += 1
    _READ_CACHE.clear()
    _PDF_BYTES_CACHE.clear()


def _prune_read_cache_if_needed() -> None:
    if len(_READ_CACHE) > MAX_READ_CACHE_ENTRIES:
        _READ_CACHE.clear()


async def cache_get_json(cache_key: tuple, ttl_sec: float, producer):
    now = time.monotonic()
    full_key = (_DATA_CACHE_VERSION, cache_key)
    async with _READ_CACHE_LOCK:
        hit = _READ_CACHE.get(full_key)
        if hit and hit[0] > now:
            return hit[1]
    value = await producer()
    async with _READ_CACHE_LOCK:
        _prune_read_cache_if_needed()
        _READ_CACHE[full_key] = (now + ttl_sec, value)
    return value


async def cache_get_bytes(cache_key: tuple, ttl_sec: float, producer):
    now = time.monotonic()
    full_key = (_DATA_CACHE_VERSION, cache_key)
    async with _READ_CACHE_LOCK:
        hit = _PDF_BYTES_CACHE.get(full_key)
        if hit and hit[0] > now:
            return hit[1]
    data = await producer()
    async with _READ_CACHE_LOCK:
        if len(_PDF_BYTES_CACHE) > MAX_PDF_CACHE_ENTRIES:
            _PDF_BYTES_CACHE.clear()
        _PDF_BYTES_CACHE[full_key] = (now + ttl_sec, data)
    return data


def normalize_reward_performance(value: Optional[str]) -> str:
    raw = (value or "").strip().lower()
    compact = re.sub(r"[\s_\-]+", "", raw)
    if not compact:
        return "needs_support"

    advanced_tokens = [
        "advanced", "exceeding", "excellent", "top", "متقدم", "ممتاز", "متفوق"
    ]
    on_level_tokens = [
        "onlevel", "on_level", "meeting", "good", "علىالمستوى", "على", "محقق", "جيد"
    ]
    support_tokens = [
        "needssupport", "support", "approach", "below", "nodata", "بحاجةلدعم", "ضعيف", "منخفض", "قريب"
    ]

    if any(token in compact for token in [t.replace("_", "") for t in advanced_tokens]):
        return "advanced"
    if any(token in compact for token in [t.replace("_", "") for t in on_level_tokens]):
        return "on_level"
    if any(token in compact for token in [t.replace("_", "") for t in support_tokens]):
        return "needs_support"
    return "on_level" if "on" in compact else "needs_support"


CERTIFICATES_DIR = ROOT_DIR / "certificates"
CERTIFICATES_DIR.mkdir(parents=True, exist_ok=True)
FRONTEND_PUBLIC_DIR = ROOT_DIR.parent / "frontend" / "public"
AL_ANJAL_LOGO_PATH = FRONTEND_PUBLIC_DIR / "logo.png"
COGNIA_LOGO_PATH = FRONTEND_PUBLIC_DIR / "logo-cognia.png"

# ---- Arabic-capable PDF font setup ----------------------------------------
# ReportLab's built-in Helvetica does not contain Arabic glyphs, so any Arabic
# text rendered in a PDF shows up as ".notdef" boxes ("tofu"). We register
# Amiri (regular + bold) — it covers both Arabic and basic Latin — and shape
# Arabic strings before drawing them so the characters connect and render in a
# usable RTL visual order. We use arabic_reshaper + python-bidi for this.
from reportlab.pdfbase import pdfmetrics as _pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont as _TTFont
from reportlab.lib.fonts import addMapping as _addMapping

PDF_FONTS_DIR = ROOT_DIR / "assets" / "fonts"
PDF_FONTS_DIR.mkdir(parents=True, exist_ok=True)
AMIRI_REGULAR_PATH = PDF_FONTS_DIR / "Amiri-Regular.ttf"
AMIRI_BOLD_PATH = PDF_FONTS_DIR / "Amiri-Bold.ttf"
# The Amiri release bundles all weights in a single zip; we extract the two we need.
AMIRI_RELEASE_ZIP_URL = (
    "https://github.com/aliftype/amiri/releases/download/1.003/Amiri-1.003.zip"
)

PDF_LATIN_FONT = "Helvetica"
PDF_LATIN_FONT_BOLD = "Helvetica-Bold"
# Updated to "Amiri" / "Amiri-Bold" if registration succeeds.
PDF_ARABIC_FONT = PDF_LATIN_FONT
PDF_ARABIC_FONT_BOLD = PDF_LATIN_FONT_BOLD
_PDF_ARABIC_FONT_READY = False


def _download_amiri_from_release() -> None:
    """Fetch the Amiri release zip and extract Regular + Bold TTFs to PDF_FONTS_DIR.

    Only invoked as a fallback when the TTFs aren't already bundled with the repo.
    """
    try:
        import urllib.request
        import zipfile
        import io as _io
        req = urllib.request.Request(
            AMIRI_RELEASE_ZIP_URL,
            headers={"User-Agent": "al-anjal-pdf-fonts/1.0"},
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = resp.read()
        with zipfile.ZipFile(_io.BytesIO(data)) as zf:
            for name in zf.namelist():
                if name.endswith("Amiri-Regular.ttf"):
                    AMIRI_REGULAR_PATH.write_bytes(zf.read(name))
                elif name.endswith("Amiri-Bold.ttf"):
                    AMIRI_BOLD_PATH.write_bytes(zf.read(name))
    except Exception as exc:
        logger.warning(f"Failed to download Amiri release zip: {exc}")


def _ensure_pdf_arabic_fonts() -> None:
    """Register Amiri fonts with ReportLab, downloading them once if missing."""
    global PDF_ARABIC_FONT, PDF_ARABIC_FONT_BOLD, _PDF_ARABIC_FONT_READY
    if _PDF_ARABIC_FONT_READY:
        return
    try:
        needs_download = (
            not AMIRI_REGULAR_PATH.exists()
            or AMIRI_REGULAR_PATH.stat().st_size < 50_000
            or not AMIRI_BOLD_PATH.exists()
            or AMIRI_BOLD_PATH.stat().st_size < 50_000
        )
        if needs_download:
            _download_amiri_from_release()
        if (
            AMIRI_REGULAR_PATH.exists()
            and AMIRI_REGULAR_PATH.stat().st_size > 50_000
            and AMIRI_BOLD_PATH.exists()
            and AMIRI_BOLD_PATH.stat().st_size > 50_000
        ):
            _pdfmetrics.registerFont(_TTFont("Amiri", str(AMIRI_REGULAR_PATH)))
            _pdfmetrics.registerFont(_TTFont("Amiri-Bold", str(AMIRI_BOLD_PATH)))
            _addMapping("Amiri", 0, 0, "Amiri")
            _addMapping("Amiri", 1, 0, "Amiri-Bold")
            PDF_ARABIC_FONT = "Amiri"
            PDF_ARABIC_FONT_BOLD = "Amiri-Bold"
            _PDF_ARABIC_FONT_READY = True
            logger.info("Registered Amiri fonts for Arabic PDF rendering")
    except Exception as exc:
        logger.warning(f"Arabic PDF font registration failed; falling back to Helvetica: {exc}")


_ARABIC_CHAR_RE = re.compile(
    r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]"
)


def _has_arabic(value: Any) -> bool:
    if value is None:
        return False
    return bool(_ARABIC_CHAR_RE.search(str(value)))


def _shape_arabic(text: str) -> str:
    """Apply Arabic contextual shaping and bidi reordering."""
    if not text:
        return text
    try:
        import arabic_reshaper  # type: ignore
        from bidi.algorithm import get_display  # type: ignore
        return get_display(arabic_reshaper.reshape(text))
    except Exception:
        return text


# Translations used only inside generated PDFs. Kept in sync with frontend/src/lib/i18n.js
# labels that appear in the Reports / Analytics dashboards. Lang is "en" or "ar".
PDF_LABELS: Dict[str, Dict[str, str]] = {
    "en": {
        "Report": "Report",
        "Analytics Dashboard": "Analytics Dashboard",
        "Analytics Report": "Analytics Report",
        "Professional Performance Summary": "Professional Performance Summary",
        "Generated on": "Generated on",
        "Summary metrics": "Summary metrics",
        "Executive Summary": "Executive Summary",
        "Performance distribution (focus quarter)": "Performance distribution (focus quarter)",
        "Class breakdown": "Class breakdown",
        "Top Performers": "Top Performers",
        "Students Needing Support": "Students Needing Support",
        "Key Insights": "Key Insights",
        "Visual dashboard": "Visual dashboard",
        "Grade": "Grade",
        "Semester": "Semester",
        "Quarter": "Quarter",
        "Metric": "Metric",
        "Value": "Value",
        "Scope": "Scope",
        "Term": "Term",
        "Total Students": "Total Students",
        "Average Total Score": "Average Total Score",
        "On Level % (focus quarter)": "On Level % (focus quarter)",
        "Avg quarter total (focus)": "Avg quarter total (focus)",
        "Students with data (focus)": "Students with data (focus)",
        "Level": "Level",
        "Count": "Count",
        "No Data": "No Data",
        "Class": "Class",
        "Students": "Students",
        "Student": "Student",
        "Quarter total (50)": "Quarter total (50)",
        "Total": "Total",
        "Marks breakdown": "Marks breakdown",
        "Strengths": "Strengths",
        "Performance": "Performance",
        "Areas to Improve": "Areas to Improve",
        "Weaknesses": "Weaknesses",
        "Student Performance": "Student Performance",
        "Standout Data": "Standout Data",
        "Recommended Actions": "Recommended Actions",
        "Recommendations": "Recommendations",
        "Insight": "Insight",
        "Details": "Details",
        "Performance Overview": "Performance Overview",
        "Detailed Analysis": "Detailed Analysis",
        "No meaningful data is available for this section.": "No meaningful data is available for this section.",
        "Arabic Section Grade Report": "Arabic Section Grade Report",
        "Arabic Section": "Arabic Section",
        "Academic Year": "Academic Year",
        "Classes Included": "Classes Included",
        "Average /100": "Average /100",
        "Scored Students": "Scored Students",
        "Fully Tested": "Fully Tested",
        "Completion Overview": "Completion Overview",
        "Continuous /40": "Continuous /40",
        "Tests /60": "Tests /60",
        "Quarter /100": "Quarter /100",
        "Tests Completed": "Tests Completed",
        "Missing Scores": "Missing Scores",
        "Highest Recorded Totals": "Highest Recorded Totals",
        "Students Requiring Completion": "Students Requiring Completion",
        "No Arabic scores have been entered for the selected period.": "No Arabic scores have been entered for the selected period.",
        "No students require score completion.": "No students require score completion.",
        "On Level": "On Level",
        "Approaching full score": "Approaching full score",
        "Below Level": "Below Level",
        "Average score by class": "Average score by class",
        "Class mean total for the selected term": "Class mean total for the selected term",
        "On-level rate (selected quarter)": "On-level rate (selected quarter)",
        "Cohort on-level percent for selected term": "Cohort on-level percent for selected term",
        "Quarter total achievement": "Quarter total achievement",
        "Quarter total out of 50": "Quarter total out of 50",
        "Performance levels": "Performance levels",
        "Distribution for selected term": "Distribution for selected term",
        "Student component profile": "Student component profile",
        "Class averages profile": "Class averages profile",
        "Student marks profile": "Student marks profile",
        "How averages spread across groups": "How averages spread across groups",
        "How averages spread across classes": "How averages spread across classes",
        "Students per class": "Students per class",
        "Enrollment by class section": "Enrollment by class section",
        "Assessment": "Assessment",
        "Quiz": "Quiz",
        "Chapter Test": "Chapter Test",
    },
    "ar": {
        "Report": "تقرير",
        "Analytics Dashboard": "لوحة التحليلات",
        "Analytics Report": "تقرير التحليلات",
        "Professional Performance Summary": "ملخص الأداء المهني",
        "Generated on": "تاريخ الإصدار",
        "Summary metrics": "المؤشرات الرئيسية",
        "Executive Summary": "ملخص تنفيذي",
        "Performance distribution (focus quarter)": "توزيع الأداء (الربع الحالي)",
        "Class breakdown": "توزيع الصفوف",
        "Top Performers": "الطلاب المتفوقون",
        "Students Needing Support": "الطلاب الذين يحتاجون إلى دعم",
        "Key Insights": "أهم الملاحظات",
        "Visual dashboard": "اللوحة البصرية",
        "Grade": "الصف",
        "Semester": "الفصل الدراسي",
        "Quarter": "الربع",
        "Metric": "المؤشر",
        "Value": "القيمة",
        "Scope": "النطاق",
        "Term": "الفترة",
        "Total Students": "عدد الطلاب",
        "Average Total Score": "متوسط الدرجات الكلية",
        "On Level % (focus quarter)": "نسبة المستوى المطلوب (الربع الحالي)",
        "Avg quarter total (focus)": "متوسط إجمالي الربع",
        "Students with data (focus)": "الطلاب ذوو بيانات (الربع الحالي)",
        "Level": "المستوى",
        "Count": "العدد",
        "No Data": "لا توجد بيانات",
        "Class": "الصف",
        "Students": "الطلاب",
        "Student": "الطالب",
        "Quarter total (50)": "إجمالي الربع (50)",
        "Total": "الإجمالي",
        "Marks breakdown": "تفصيل الدرجات",
        "Strengths": "نقاط القوة",
        "Performance": "الأداء",
        "Areas to Improve": "مجالات التحسين",
        "Weaknesses": "نقاط الضعف",
        "Student Performance": "أداء الطالب",
        "Standout Data": "بيانات مميزة",
        "Recommended Actions": "إجراءات موصى بها",
        "Recommendations": "التوصيات",
        "Insight": "المؤشر",
        "Details": "التفاصيل",
        "Performance Overview": "نظرة عامة على الأداء",
        "Detailed Analysis": "التحليل التفصيلي",
        "No meaningful data is available for this section.": "لا تتوفر بيانات كافية لهذا القسم.",
        "Arabic Section Grade Report": "تقرير درجات القسم العربي",
        "Arabic Section": "القسم العربي",
        "Academic Year": "العام الدراسي",
        "Classes Included": "الفصول المشمولة",
        "Average /100": "المتوسط من 100",
        "Scored Students": "الطلاب المرصودة درجاتهم",
        "Fully Tested": "مكتملو الاختبارات",
        "Completion Overview": "نظرة عامة على الاكتمال",
        "Continuous /40": "الأعمال المستمرة /40",
        "Tests /60": "الاختبارات /60",
        "Quarter /100": "إجمالي الربع /100",
        "Tests Completed": "الاختبارات المكتملة",
        "Missing Scores": "درجات غير مكتملة",
        "Highest Recorded Totals": "أعلى الدرجات المرصودة",
        "Students Requiring Completion": "طلاب يحتاجون إلى استكمال الرصد",
        "No Arabic scores have been entered for the selected period.": "لم تُرصد درجات للقسم العربي في الفترة المحددة.",
        "No students require score completion.": "لا يوجد طلاب يحتاجون إلى استكمال الدرجات.",
        "On Level": "ضمن المستوى",
        "Approaching full score": "قريب من الدرجة الكاملة",
        "Below Level": "دون المستوى",
        "Average score by class": "متوسط الدرجات حسب الفصل",
        "Class mean total for the selected term": "متوسط إجمالي الفصل للفترة المحددة",
        "On-level rate (selected quarter)": "نسبة المستوى المطلوب في الربع المحدد",
        "Cohort on-level percent for selected term": "نسبة الطلاب ضمن المستوى للفترة المحددة",
        "Quarter total achievement": "تحصيل إجمالي الربع",
        "Quarter total out of 50": "إجمالي الربع من 50",
        "Performance levels": "مستويات الأداء",
        "Distribution for selected term": "التوزيع للفترة المحددة",
        "Student component profile": "تفصيل مكونات درجة الطالب",
        "Class averages profile": "ملف متوسطات الفصول",
        "Student marks profile": "ملف درجات الطالب",
        "How averages spread across groups": "توزيع المتوسطات بين المجموعات",
        "How averages spread across classes": "توزيع المتوسطات بين الفصول",
        "Students per class": "عدد الطلاب حسب الفصل",
        "Enrollment by class section": "توزيع التسجيل حسب الفصل",
        "Assessment": "التقييم",
        "Quiz": "اختبار قصير",
        "Chapter Test": "اختبار الوحدة",
    },
}


def _normalize_lang(lang: Optional[str]) -> str:
    if not lang:
        return "en"
    code = str(lang).strip().lower()[:2]
    return "ar" if code == "ar" else "en"


def _tr(key: str, lang: Optional[str] = "en") -> str:
    code = _normalize_lang(lang)
    return PDF_LABELS.get(code, PDF_LABELS["en"]).get(key, key)


def _pdf_paragraph_text(value: Any, bold: bool = False) -> str:
    """
    Return an escaped, ReportLab-paragraph-ready string for arbitrary user input.
    Any line that contains Arabic characters is shaped, bidi-reordered, and wrapped with
    a <font name="Amiri"> tag so the glyphs render properly even when the surrounding
    paragraph style uses Helvetica. Newlines become <br/> tags.
    """
    _ensure_pdf_arabic_fonts()
    raw = "" if value is None else str(value)
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines: List[str] = []
    for line in raw.split("\n"):
        if _has_arabic(line):
            shaped = _shape_arabic(line)
            font_name = PDF_ARABIC_FONT_BOLD if bold else PDF_ARABIC_FONT
            lines.append(f'<font name="{font_name}">{escape(shaped)}</font>')
        else:
            lines.append(escape(line))
    return "<br/>".join(lines)


# ---------------------------------------------------------------------------


def build_branded_certificate_pdf(
    student_name: str,
    performance: str,
    award: str = "Badge Award",
    lang: Literal["en", "ar"] = "en",
) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9\-_.]+", "-", (student_name or "student")).strip("-") or "student"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    filename = f"certificate-{safe_name}-{timestamp}.pdf"
    file_path = CERTIFICATES_DIR / filename

    width, height = A4
    c = canvas.Canvas(str(file_path), pagesize=A4)

    # Branded login-like soft gradient, slightly darkened for better white-logo contrast.
    top_color = colors.HexColor("#e9eef4")
    bottom_color = colors.HexColor("#f5f7fa")
    steps = 70
    for i in range(steps):
        ratio = i / (steps - 1)
        r = top_color.red + (bottom_color.red - top_color.red) * ratio
        g = top_color.green + (bottom_color.green - top_color.green) * ratio
        b = top_color.blue + (bottom_color.blue - top_color.blue) * ratio
        c.setFillColor(colors.Color(r, g, b))
        y = height * (i / steps)
        c.rect(0, y, width, height / steps + 1, stroke=0, fill=1)

    # Subtle confetti/glitter background (light, non-distracting).
    rng = random.Random(f"{student_name}-{timestamp}")
    confetti_palette = ["#14b8a6", "#22c55e", "#f59e0b", "#ec4899", "#38bdf8", "#a78bfa"]
    for _ in range(180):
        x = rng.uniform(24, width - 24)
        y = rng.uniform(40, height - 40)
        radius = rng.uniform(0.8, 2.1)
        c.setFillColor(colors.HexColor(confetti_palette[rng.randint(0, len(confetti_palette) - 1)]))
        c.circle(x, y, radius, stroke=0, fill=1)

    # Frame and header accent.
    c.setStrokeColor(colors.HexColor("#d1d5db"))
    c.setLineWidth(1.8)
    c.roundRect(28, 28, width - 56, height - 56, 16, stroke=1, fill=0)
    c.setFillColor(colors.HexColor("#0f766e"))
    c.roundRect(44, height - 70, width - 88, 10, 5, stroke=0, fill=1)

    # Top corner logos.
    logo_height = 58
    logo_y = height - 120
    if AL_ANJAL_LOGO_PATH.exists():
        c.drawImage(
            ImageReader(str(AL_ANJAL_LOGO_PATH)),
            42,
            logo_y,
            width=140,
            height=logo_height,
            preserveAspectRatio=True,
            mask="auto",
        )
    if COGNIA_LOGO_PATH.exists():
        c.drawImage(
            ImageReader(str(COGNIA_LOGO_PATH)),
            width - 182,
            logo_y,
            width=140,
            height=logo_height,
            preserveAspectRatio=True,
            mask="auto",
        )

    # Typography and layout. Arabic-section certificates deliberately stay
    # Arabic even if the application's global display language is English.
    is_arabic = lang == "ar"
    if is_arabic or _has_arabic(student_name):
        _ensure_pdf_arabic_fonts()
    normalized_key = normalize_reward_performance(performance)
    normalized_perf = (
        {"advanced": "متقدم", "on_level": "على المستوى", "needs_support": "يحتاج إلى دعم"}.get(
            normalized_key, "على المستوى"
        )
        if is_arabic
        else normalized_key.replace("_", " ").title()
    )
    issue_date = datetime.now(REPORT_TIMEZONE).strftime("%Y-%m-%d")

    def certificate_font(text: str, bold: bool = False) -> str:
        if is_arabic or _has_arabic(text):
            return PDF_ARABIC_FONT_BOLD if bold else PDF_ARABIC_FONT
        return "Helvetica-Bold" if bold else "Helvetica"

    def certificate_text(text: str) -> str:
        return _shape_arabic(text) if _has_arabic(text) else text

    def draw_centered(text: str, y: float, size: float, bold: bool = False) -> None:
        c.setFont(certificate_font(text, bold), size)
        c.drawCentredString(width / 2, y, certificate_text(text))

    title = "شهادة تقدير" if is_arabic else "Certificate of Achievement"
    presented_to = "تتقدم مدارس الأنجال بهذه الشهادة إلى" if is_arabic else "This certificate is proudly presented to"
    performance_line = f"مستوى الأداء: {normalized_perf}" if is_arabic else f"Performance Level: {normalized_perf}"
    award_line = f"الشارة: {award}" if is_arabic else f"Award / Badge: {award}"
    date_line = f"التاريخ: {issue_date}" if is_arabic else f"Date: {issue_date}"
    achievement_line = (
        "تقديرًا لجهوده المتميزة ومشاركته الفعالة والتزامه بالتعلّم."
        if is_arabic
        else "has demonstrated outstanding effort, consistency, and commitment to learning."
    )

    c.setFillColor(colors.HexColor("#0f766e"))
    draw_centered(title, height - 180, 30, bold=True)

    c.setFillColor(colors.HexColor("#1f2937"))
    draw_centered(presented_to, height - 218, 15)

    # Keep the name prominent but balanced; auto-shrink long names.
    name_font_size = 24
    max_name_width = width - 120
    display_student_name = certificate_text(student_name)
    name_font = certificate_font(student_name, bold=True)
    while name_font_size > 18 and c.stringWidth(display_student_name, name_font, name_font_size) > max_name_width:
        name_font_size -= 1
    c.setFont(name_font, name_font_size)
    c.drawCentredString(width / 2, height - 276, display_student_name)

    c.setStrokeColor(colors.HexColor("#9ca3af"))
    c.setLineWidth(1)
    c.line(width / 2 - 220, height - 286, width / 2 + 220, height - 286)

    c.setFillColor(colors.HexColor("#374151"))
    draw_centered(performance_line, height - 328, 14)
    draw_centered(award_line, height - 356, 14)
    draw_centered(date_line, height - 384, 14)

    c.setFillColor(colors.HexColor("#4b5563"))
    if is_arabic:
        draw_centered(achievement_line, height - 430, 12)
    else:
        c.setFont("Helvetica-Oblique", 12)
        c.drawCentredString(width / 2, height - 430, achievement_line)

    # Signature line.
    sig_y = 118
    c.setStrokeColor(colors.HexColor("#6b7280"))
    c.line(width - 250, sig_y, width - 70, sig_y)
    c.setFillColor(colors.HexColor("#6b7280"))
    signature = "التوقيع" if is_arabic else "Signature"
    c.setFont(certificate_font(signature), 10)
    c.drawCentredString(width - 160, sig_y - 16, certificate_text(signature))

    c.showPage()
    c.save()
    return filename


def normalize_score(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, float) and pd.isna(value):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def average_values(values: List[Optional[float]]) -> float:
    filtered = [value for value in values if value is not None]
    if not filtered:
        return 0.0
    return float(sum(filtered)) / len(filtered)


def compute_quarter_totals(scores_by_week: Dict[int, Dict[str, Optional[float]]]) -> Dict[str, Optional[float]]:
    """
    Same 50-point quarter model as Dashboard, Classes, Analytics, and Reports:
    30 (follow-up + quizzes/chapter, quarter-wide) + 20 (quarter exams from effective weeks).
    Works when scores_by_week contains only Q1 weeks, only Q2 weeks, or both (e.g. full-year map).
    """
    sw = _normalize_scores_by_week_keys(scores_by_week)
    res_q1 = _compute_cumulative_final_quarter(sw, 1)
    res_q2 = _compute_cumulative_final_quarter(sw, 2)
    q1 = res_q1.get("combined_total")
    q2 = res_q2.get("combined_total")
    semester_total: Optional[float] = None
    if q1 is not None and q2 is not None:
        semester_total = round(float(q1) + float(q2), 2)
    elif q1 is not None:
        semester_total = round(float(q1), 2)
    elif q2 is not None:
        semester_total = round(float(q2), 2)
    return {
        "quarter1_total": q1,
        "quarter2_total": q2,
        "semester_total": semester_total,
    }


# Quarter-total thresholds (out of 50): On Level 46-50, Approach 43-45.99, Below <43.
QUARTER_TOTAL_ON_LEVEL = 46
QUARTER_TOTAL_APPROACH = 43

# Dashboard / class / report lists titled "need support": any scored student below on-level (<46/50).
PERFORMANCE_LEVELS_NEED_SUPPORT = {"approach", "below"}


def include_in_need_support_list(student: Dict[str, Any]) -> bool:
    """
    True if this student should appear on 'Students Needing Support' and related lists.
    Includes both Approach and Below bands. The numeric quarter total is the source of truth
    when available, so a 44.5/50 student is not missed because of a stale label.
    """
    total = student.get("total_score_normalized")
    if total is None:
        total = student.get("semester_total")
    if total is not None:
        try:
            return float(total) < float(QUARTER_TOTAL_ON_LEVEL)
        except (TypeError, ValueError):
            pass
    return student.get("performance_level") in PERFORMANCE_LEVELS_NEED_SUPPORT


def quarter_total_to_level(quarter_total: Optional[float]) -> str:
    """Map quarter total to performance level (on_level, approach, below, no_data)."""
    if quarter_total is None or (isinstance(quarter_total, float) and pd.isna(quarter_total)):
        return "no_data"
    v = float(quarter_total)
    if v >= QUARTER_TOTAL_ON_LEVEL:
        return "on_level"
    if v >= QUARTER_TOTAL_APPROACH:
        return "approach"
    return "below"


def on_level_rate_full_cohort(distribution: List[Dict[str, Any]]) -> float:
    """On-level % across the full cohort in the snapshot (includes no_data in denominator)."""
    dist = distribution or []
    on_level = next((int(d.get("count") or 0) for d in dist if d.get("level") == "on_level"), 0)
    total = sum(int(d.get("count") or 0) for d in dist)
    return round((on_level / total) * 100, 1) if total else 0.0


def is_quarter_total_full_marks(val: Any) -> bool:
    """True when the 50-point quarter total is full marks (50/50), allowing tiny float noise."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return False
    try:
        return round(float(val), 2) >= 49.99
    except (TypeError, ValueError):
        return False


def is_top_performer_total(val: Any) -> bool:
    """Dashboard Top Performers: full marks or 49+/50 (excellence tier; rounding-safe)."""
    if is_quarter_total_full_marks(val):
        return True
    f = _safe_float(val)
    return f is not None and f >= 49.0


def _safe_float(val: Any) -> Optional[float]:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _coalesce_score(*values: Any) -> Optional[float]:
    """Return first non-missing score (None/NaN are missing; 0 is valid)."""
    for value in values:
        parsed = _safe_float(value)
        if parsed is not None:
            return parsed
    return None


def compute_student_insights(
    scores_by_week: Dict[int, Dict[str, Optional[float]]],
    quarter: int = 1,
) -> Dict[str, List[str]]:
    """
    Weak/strength labels for one quarter. Uses effective quiz/chapter/exam scores (best across weeks),
    matching the 50-point quarter total and Final Exams page.
    """
    sw = _normalize_scores_by_week_keys(scores_by_week)
    weak_areas: List[str] = []
    strengths: List[str] = []
    week_range = range(1, 10) if quarter == 1 else range(10, 19)

    def avg_followup(field: str, max_val: float) -> Optional[float]:
        vals: List[float] = []
        for w in week_range:
            s = sw.get(w) or {}
            v = s.get(field)
            if v is not None and not (isinstance(v, float) and pd.isna(v)):
                vals.append(float(v))
        if vals:
            return sum(vals) / len(vals)
        # Q1 follow-up sometimes keyed on weeks 10-18 (mis-tagged rows); mirror compute_avg_first_9_weeks fallback.
        if quarter == 1:
            for w in range(10, 19):
                s = sw.get(w) or {}
                v = s.get(field)
                if v is not None and not (isinstance(v, float) and pd.isna(v)):
                    vals.append(float(v))
        return sum(vals) / len(vals) if vals else None

    for label, field, max_val in [
        ("Attendance", "attendance", 2.5),
        ("Participation", "participation", 2.5),
        ("Project", "behavior", 5.0),
        ("Homework", "homework", 5.0),
    ]:
        v = avg_followup(field, max_val)
        if v is None:
            weak_areas.append(label)
        elif v < 0.6 * max_val:
            weak_areas.append(label)
        elif v >= 0.85 * max_val:
            strengths.append(label)

    if quarter == 1:
        eq = _effective_scores_q1(sw)
        qa, qb = eq.get("quiz1"), eq.get("quiz2")
        if qa is None and qb is None:
            quiz_val = None
        else:
            quiz_val = max(float(qa or 0), float(qb or 0))
        ch_val = _safe_float(eq.get("chapter_test1_practical"))
        ex_p = _safe_float(eq.get("quarter1_practical"))
        ex_t = _safe_float(eq.get("quarter1_theory"))
    else:
        eq = _effective_scores_q2(sw)
        qa, qb = eq.get("quiz3"), eq.get("quiz4")
        if qa is None and qb is None:
            quiz_val = None
        else:
            quiz_val = max(float(qa or 0), float(qb or 0))
        ch_val = _safe_float(eq.get("chapter_test2_practical"))
        ex_p = _safe_float(eq.get("quarter2_practical"))
        ex_t = _safe_float(eq.get("quarter2_theory"))

    if quiz_val is None:
        weak_areas.append("Quizzes")
    elif quiz_val < 3.0:
        weak_areas.append("Quizzes")
    elif quiz_val >= 4.25:
        strengths.append("Quizzes")

    if ch_val is None:
        weak_areas.append("Chapter tests")
    elif ch_val < 6.0:
        weak_areas.append("Chapter tests")
    elif ch_val >= 8.5:
        strengths.append("Chapter tests")

    exam_val = (ex_p or 0) + (ex_t or 0)
    has_exam = ex_p is not None or ex_t is not None
    if not has_exam:
        weak_areas.append("Quarter exams")
    elif exam_val < 12:
        weak_areas.append("Quarter exams")
    elif exam_val >= 17:
        strengths.append("Quarter exams")

    return {"weak_areas": weak_areas, "strengths": strengths}


def _week_quarter(week: Dict[str, Any]) -> int:
    """Infer quarter from week doc (for backward compat when quarter is missing)."""
    if "quarter" in week and week["quarter"] in (1, 2):
        return week["quarter"]
    num = week.get("number", 1)
    return 1 if num <= 9 else 2


async def build_semester_score_map(student_ids: List[str], semester: int) -> Dict[str, Dict[int, Dict[str, Optional[float]]]]:
    if not student_ids:
        return {}
    semester_weeks = await db.weeks.find({"semester": semester}, {"_id": 0}).to_list(200)
    week_number_map = {week["id"]: week["number"] for week in semester_weeks}
    semester_week_ids = list(week_number_map.keys())
    if not semester_week_ids:
        return {}
    all_scores = await db.student_scores.find(
        {"week_id": {"$in": semester_week_ids}, "student_id": {"$in": student_ids}}, {"_id": 0}
    ).to_list(5000)
    scores_by_student: Dict[str, Dict[int, Dict[str, Optional[float]]]] = {}
    for score in all_scores:
        week_number = week_number_map.get(score.get("week_id"))
        if week_number is None:
            continue
        try:
            week_number = int(week_number)
        except (TypeError, ValueError):
            continue
        scores_by_student.setdefault(score["student_id"], {})[week_number] = score
    return scores_by_student


async def build_quarter_score_map(
    student_ids: List[str], semester: int, quarter: int
) -> Dict[str, Dict[int, Dict[str, Optional[float]]]]:
    """Load scores only for weeks in (semester, quarter). Full separation: S1Q1, S1Q2, S2Q1, S2Q2."""
    if not student_ids:
        return {}
    query = {"semester": semester, "quarter": quarter}
    quarter_weeks = await db.weeks.find(query, {"_id": 0}).to_list(200)
    if not quarter_weeks:
        # Backward compat: weeks may lack quarter field
        all_sem = await db.weeks.find({"semester": semester}, {"_id": 0}).to_list(200)
        quarter_weeks = [w for w in all_sem if _week_quarter(w) == quarter]
    week_number_map = {w["id"]: w["number"] for w in quarter_weeks}
    week_ids = list(week_number_map.keys())
    if not week_ids:
        return {}
    all_scores = await db.student_scores.find(
        {"week_id": {"$in": week_ids}, "student_id": {"$in": student_ids}}, {"_id": 0}
    ).to_list(5000)
    scores_by_student: Dict[str, Dict[int, Dict[str, Optional[float]]]] = {}
    for score in all_scores:
        wn = week_number_map.get(score.get("week_id"))
        if wn is not None:
            try:
                wn = int(wn)
            except (TypeError, ValueError):
                continue
            scores_by_student.setdefault(score["student_id"], {})[wn] = score
    return scores_by_student


async def build_quarter_score_map_with_q1_spillover(
    student_ids: List[str], semester: int, quarter: int
) -> Dict[str, Dict[int, Dict[str, Optional[float]]]]:
    """
    Load scores for one (semester, quarter) using native week *numbers* as keys (Q1 → 1–9, Q2 → 10–18).
    When quarter==1, merge quarter1_practical / quarter1_theory from the first week of Q2 in the same
    semester (week number 10) into bucket 10 so finals entered after Q1 still count — without using
    build_full_year_score_map, which re-keys Semester 2 weeks to 10–18 and breaks _effective_scores_q1
    (it only reads weeks 1–9 for quiz/chapter).
    """
    base = await build_quarter_score_map(student_ids, semester, quarter)
    if quarter != 1 or not student_ids:
        return base
    # Merge Q1 final exam fields from every week in Q2 of the same semester (teachers may use any Q2 week).
    q2_weeks = await db.weeks.find({"semester": semester, "quarter": 2}, {"_id": 0, "id": 1}).to_list(200)
    week_ids = [w["id"] for w in q2_weeks if w.get("id")]
    if not week_ids:
        return base
    spill_scores = await db.student_scores.find(
        {"week_id": {"$in": week_ids}, "student_id": {"$in": student_ids}}, {"_id": 0}
    ).to_list(10000)
    for doc in spill_scores:
        sid = doc.get("student_id")
        if not sid:
            continue
        qp = doc.get("quarter1_practical")
        qt = doc.get("quarter1_theory")
        if isinstance(qp, float) and pd.isna(qp):
            qp = None
        if isinstance(qt, float) and pd.isna(qt):
            qt = None
        if qp is None and qt is None:
            continue
        bucket = base.setdefault(sid, {})
        w10 = dict(bucket.get(10) or {})
        for key, raw in (("quarter1_practical", qp), ("quarter1_theory", qt)):
            if raw is None:
                continue
            try:
                fv = min(float(raw), 10.0)
            except (TypeError, ValueError):
                continue
            old = w10.get(key)
            if old is None or (isinstance(old, float) and pd.isna(old)):
                w10[key] = fv
            else:
                try:
                    w10[key] = max(float(old), fv)
                except (TypeError, ValueError):
                    w10[key] = fv
        bucket[10] = w10
    return base


def _normalize_scores_by_week_keys(
    scores_by_week: Optional[Dict[Any, Dict[str, Optional[float]]]],
) -> Dict[int, Dict[str, Optional[float]]]:
    """Use int week keys so lookups with range(1,10) / range(10,19) match DB values stored as strings."""
    if not scores_by_week:
        return {}
    out: Dict[int, Dict[str, Optional[float]]] = {}
    for k, doc in scores_by_week.items():
        try:
            ik = int(k)
        except (TypeError, ValueError):
            continue
        if isinstance(doc, dict):
            out[ik] = doc
    return out


def _normalized_week_number(week: Dict[str, Any]) -> int:
    """Map to global week index: semester 1 = 1-9, semester 2 = 10-18. So Q1 and Q2 never overwrite."""
    num = week.get("number", 1)
    sem = week.get("semester", 1)
    if sem == 2 and num <= 9:
        return 9 + num  # 1->10, 2->11, ... 9->18
    return num


async def build_full_year_score_map(student_ids: List[str]) -> Dict[str, Dict[int, Dict[str, Optional[float]]]]:
    """Load scores for weeks from BOTH semesters so Q1 (weeks 1-9) and Q2 (weeks 10-18) both have data for Dashboard, Analytics, Classes, Reports."""
    if not student_ids:
        return {}
    all_weeks = await db.weeks.find({"semester": {"$in": [1, 2]}}, {"_id": 0}).to_list(200)
    week_number_map = {week["id"]: _normalized_week_number(week) for week in all_weeks}
    week_ids = list(week_number_map.keys())
    if not week_ids:
        return {}
    all_scores = await db.student_scores.find(
        {"week_id": {"$in": week_ids}, "student_id": {"$in": student_ids}}, {"_id": 0}
    ).to_list(10000)
    scores_by_student: Dict[str, Dict[int, Dict[str, Optional[float]]]] = {}
    for score in all_scores:
        week_number = week_number_map.get(score.get("week_id"))
        if week_number is None:
            continue
        try:
            week_number = int(week_number)
        except (TypeError, ValueError):
            continue
        scores_by_student.setdefault(score["student_id"], {})[week_number] = score
    return scores_by_student


_FOLLOWUP_FIELDS = ("attendance", "participation", "behavior", "homework")


def _is_blank_score(v: Any) -> bool:
    """True when a score field is unset (None, NaN, or blank string)."""
    if v is None:
        return True
    if isinstance(v, float) and pd.isna(v):
        return True
    if isinstance(v, str) and not str(v).strip():
        return True
    return False


def _week_has_entered_followup(score: Dict[str, Optional[float]]) -> bool:
    """True when at least one follow-up field was entered (including explicit 0)."""
    doc = score or {}
    return any(not _is_blank_score(doc.get(field)) for field in _FOLLOWUP_FIELDS)


def _week_followup_total(score: Dict[str, Optional[float]]) -> float:
    doc = score or {}
    total = sum(_safe_float_score(doc.get(field)) for field in _FOLLOWUP_FIELDS)
    return round(min(max(0, total), TOTAL_SCORE_MAX), 2)


def _collect_followup_week_totals_for_range(
    scores_by_week: Dict[int, Dict[str, Optional[float]]], start: int, end_inclusive: int
) -> List[float]:
    week_totals: List[float] = []
    for week_num in range(start, end_inclusive + 1):
        score = scores_by_week.get(week_num) or {}
        if not _week_has_entered_followup(score):
            continue
        week_totals.append(_week_followup_total(score))
    return week_totals


def compute_avg_first_9_weeks(scores_by_week: Dict[int, Dict[str, Optional[float]]]) -> Optional[float]:
    """Average follow-up total (max 15) over Q1. Uses weeks 1-9 first; if none have data, uses 10-18 (mis-keyed S2 Q1 rows)."""
    scores_by_week = _normalize_scores_by_week_keys(scores_by_week)
    week_totals = _collect_followup_week_totals_for_range(scores_by_week, 1, 9)
    if not week_totals:
        week_totals = _collect_followup_week_totals_for_range(scores_by_week, 10, 18)
    if not week_totals:
        return None
    return round(sum(week_totals) / len(week_totals), 2)


def compute_avg_first_9_weeks_inclusive(scores_by_week: Dict[int, Dict[str, Optional[float]]]) -> float:
    """Average over all 9 weeks (1-9); weeks with no data count as 0. Makes totals cumulative so empty weeks reduce the score."""
    n_weeks = 9
    total_sum = 0.0
    for week_num in range(1, 10):
        score = scores_by_week.get(week_num) or {}
        a, p, b, h = score.get("attendance"), score.get("participation"), score.get("behavior"), score.get("homework")
        week_total = sum(
            float(v) if v is not None and not (isinstance(v, float) and pd.isna(v)) else 0
            for v in [a, p, b, h]
        )
        total_sum += min(week_total, TOTAL_SCORE_MAX)
    return round(total_sum / n_weeks, 2)


def compute_avg_weeks_10_18(scores_by_week: Dict[int, Dict[str, Optional[float]]]) -> Optional[float]:
    """Average follow-up total (max 15) over weeks 10-18 with entered data; None if no weeks have follow-up marks."""
    scores_by_week = _normalize_scores_by_week_keys(scores_by_week)
    week_totals = _collect_followup_week_totals_for_range(scores_by_week, 10, 18)
    if not week_totals:
        return None
    return round(sum(week_totals) / len(week_totals), 2)


def compute_avg_weeks_10_18_inclusive(scores_by_week: Dict[int, Dict[str, Optional[float]]]) -> float:
    """Average over all 9 weeks (10-18); weeks with no data count as 0. Makes totals cumulative."""
    n_weeks = 9
    total_sum = 0.0
    for week_num in range(10, 19):
        score = scores_by_week.get(week_num) or {}
        a, p, b, h = score.get("attendance"), score.get("participation"), score.get("behavior"), score.get("homework")
        week_total = sum(
            float(v) if v is not None and not (isinstance(v, float) and pd.isna(v)) else 0
            for v in [a, p, b, h]
        )
        total_sum += min(week_total, 15)
    return round(total_sum / n_weeks, 2)


def compute_students_total_for_assessment(
    scores_by_week: Dict[int, Dict[str, Optional[float]]],
    avg_first_9_weeks: Optional[float] = None,
    avg_weeks_10_18: Optional[float] = None,
    weeks_10_18: bool = False,
) -> Optional[float]:
    """
    Students follow-up total (max 15) for the 30-point assessment / 50-point quarter model.
    Uses averages over weeks that actually have follow-up scores (non-inclusive). Returns None when
    no follow-up marks were entered in the quarter (distinct from an entered average of 0).
    """
    if weeks_10_18:
        avg = avg_weeks_10_18 if avg_weeks_10_18 is not None else compute_avg_weeks_10_18(scores_by_week)
    else:
        avg = avg_first_9_weeks if avg_first_9_weeks is not None else compute_avg_first_9_weeks(scores_by_week)
    if avg is None:
        return None
    return round(min(max(0, float(avg)), 15), 2)


def _safe_float_score(val: Any) -> float:
    """Return float value or 0 if None/NaN."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return 0.0
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def compute_inclusive_quiz_chapter_q1(
    scores_by_week: Dict[int, Dict[str, Optional[float]]],
) -> tuple:
    """Avg quiz (max 5) and avg chapter (max 10) over weeks 1-9; empty weeks = 0. Returns (avg_quiz, avg_chapter)."""
    n = 9
    quiz_sum = 0.0
    chapter_sum = 0.0
    for w in range(1, 10):
        s = scores_by_week.get(w) or {}
        q1 = _safe_float_score(s.get("quiz1"))
        q2 = _safe_float_score(s.get("quiz2"))
        quiz_sum += min(max(q1, q2), 5.0)
        ch = _safe_float_score(s.get("chapter_test1_practical"))
        chapter_sum += min(ch, 10.0)
    return (round(quiz_sum / n, 2), round(chapter_sum / n, 2))


def compute_inclusive_quiz_chapter_q2(
    scores_by_week: Dict[int, Dict[str, Optional[float]]],
) -> tuple:
    """Avg quiz (max 5) and avg chapter (max 10) over weeks 10-18; empty weeks = 0. Returns (avg_quiz, avg_chapter)."""
    n = 9
    quiz_sum = 0.0
    chapter_sum = 0.0
    for w in range(10, 19):
        s = scores_by_week.get(w) or {}
        q3 = _safe_float_score(s.get("quiz3"))
        q4 = _safe_float_score(s.get("quiz4"))
        quiz_sum += min(max(q3, q4), 5.0)
        ch = _safe_float_score(s.get("chapter_test2_practical"))
        chapter_sum += min(ch, 10.0)
    return (round(quiz_sum / n, 2), round(chapter_sum / n, 2))


def compute_inclusive_quarter_exams_q1(
    scores_by_week: Dict[int, Dict[str, Optional[float]]],
) -> tuple:
    """Avg practical/theory (max 10 each) over weeks 1-9; empty weeks = 0. Returns (avg_practical, avg_theory)."""
    n = 9
    practical_sum = 0.0
    theory_sum = 0.0
    for w in range(1, 10):
        s = scores_by_week.get(w) or {}
        practical_sum += min(_safe_float_score(s.get("quarter1_practical")), 10.0)
        theory_sum += min(_safe_float_score(s.get("quarter1_theory")), 10.0)
    return (round(practical_sum / n, 2), round(theory_sum / n, 2))


def compute_inclusive_quarter_exams_q2(
    scores_by_week: Dict[int, Dict[str, Optional[float]]],
) -> tuple:
    """Avg practical/theory (max 10 each) over weeks 10-18; empty weeks = 0. Returns (avg_practical, avg_theory)."""
    n = 9
    practical_sum = 0.0
    theory_sum = 0.0
    for w in range(10, 19):
        s = scores_by_week.get(w) or {}
        practical_sum += min(_safe_float_score(s.get("quarter2_practical")), 10.0)
        theory_sum += min(_safe_float_score(s.get("quarter2_theory")), 10.0)
    return (round(practical_sum / n, 2), round(theory_sum / n, 2))


# Students page total: attendance (2.5) + participation (2.5) + behavior (5) + homework (5) = 15 max.
# Assessment Marks: Students total (15) + best(Quiz1, Quiz2)(5) + Chapter Test 1 Practical(10) = 30 max.
# Final Exams: Assessment (30) + Quarter Practical(10) + Quarter Theory(10) = 50 max.
# Performance: On Level 13-15 (Students), 25-30 (Assessment), 46-50 (Final); Approach/Below per thresholds.
TOTAL_SCORE_MAX = 15  # 2.5 + 2.5 + 5 + 5


def compute_performance(scores: Dict[str, Optional[float]]) -> Dict[str, Any]:
    behavioral = {
        "attendance": scores.get("attendance"),
        "participation": scores.get("participation"),
        "behavior": scores.get("behavior"),
        "homework": scores.get("homework"),
    }
    if all(v is None or (isinstance(v, float) and pd.isna(v)) for v in behavioral.values()):
        return {
            "performance_level": "no_data",
            "performance_label": "No Data",
            "total_score_raw": None,
            "total_score_normalized": None,
        }
    # Direct sum: attendance + participation + behavior + homework (out of 15). Cap at 15.
    total = sum(float(v) if v is not None and not (isinstance(v, float) and pd.isna(v)) else 0 for v in behavioral.values())
    total_score = round(min(max(0, total), TOTAL_SCORE_MAX), 2)
    if total_score >= 13:
        level = "on_level"
    elif total_score >= 10:
        level = "approach"
    else:
        level = "below"
    label_map = {
        "on_level": "On Level",
        "approach": "Approach",
        "below": "Below",
        "no_data": "No Data",
    }
    return {
        "performance_level": level,
        "performance_label": label_map[level],
        "total_score_raw": round(total, 2),
        "total_score_normalized": total_score,
    }


def _quiz_chapter_fields_for_quarter(quarter: int) -> tuple:
    if quarter == 2:
        return ("quiz3", "quiz4", "chapter_test2_practical")
    return ("quiz1", "quiz2", "chapter_test1_practical")


def _quarter_exam_fields_for_quarter(quarter: int) -> tuple:
    if quarter == 2:
        return ("quarter2_practical", "quarter2_theory")
    return ("quarter1_practical", "quarter1_theory")


def _has_meaningful_quiz_chapter_scores(scores: Dict[str, Optional[float]], quarter: int) -> bool:
    return any(_is_meaningful_score(scores.get(k)) for k in _quiz_chapter_fields_for_quarter(quarter))


def _has_meaningful_quarter_exam_scores(scores: Dict[str, Optional[float]], quarter: int) -> bool:
    return any(_is_meaningful_score(scores.get(k)) for k in _quarter_exam_fields_for_quarter(quarter))


def _quiz_chapter_subtotal(scores: Dict[str, Optional[float]], quarter: int) -> float:
    if quarter == 2:
        q3 = _safe_float_score(scores.get("quiz3"))
        q4 = _safe_float_score(scores.get("quiz4"))
        pt = _safe_float_score(scores.get("chapter_test2_practical"))
        best_quiz = max(q3, q4)
    else:
        q1 = _safe_float_score(scores.get("quiz1"))
        q2 = _safe_float_score(scores.get("quiz2"))
        pt = _safe_float_score(scores.get("chapter_test1_practical"))
        best_quiz = max(q1, q2)
    return round(min(max(0, best_quiz + pt), 15), 2)


def compute_assessment_combined(
    scores: Dict[str, Optional[float]],
    avg_first_9_weeks: Optional[float] = None,
    avg_weeks_10_18: Optional[float] = None,
    students_total_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Combined total = students part (max 15) + best(Quiz1, Quiz2) + Chapter Test (max 15), total max 30."""
    if students_total_override is not None:
        students_total = round(min(max(0, float(students_total_override)), 15), 2)
        has_followup = True
    elif avg_weeks_10_18 is not None:
        students_total = round(min(max(0, float(avg_weeks_10_18)), 15), 2)
        has_followup = True
    elif avg_first_9_weeks is not None:
        students_total = round(min(max(0, float(avg_first_9_weeks)), 15), 2)
        has_followup = True
    else:
        behavioral = {
            "attendance": scores.get("attendance"),
            "participation": scores.get("participation"),
            "behavior": scores.get("behavior"),
            "homework": scores.get("homework"),
        }
        has_followup = any(not _is_blank_score(v) for v in behavioral.values())
        students_total = round(
            min(
                max(
                    0,
                    sum(_safe_float_score(v) for v in behavioral.values()),
                ),
                15,
            ),
            2,
        )
    assessment_total = _quiz_chapter_subtotal(scores, quarter=1)
    combined = round(min(students_total + assessment_total, 30), 2)
    has_any = has_followup or _has_meaningful_quiz_chapter_scores(scores, quarter=1)
    if not has_any:
        return {"combined_total": None, "students_total": None, "performance_level": "no_data", "performance_label": "No Data"}
    if combined >= 25:
        level, label = "on_level", "On Level"
    elif combined >= 20:
        level, label = "approach", "Approach"
    else:
        level, label = "below", "Below"
    return {"combined_total": combined, "students_total": students_total, "performance_level": level, "performance_label": label}


def compute_assessment_combined_q2(
    scores: Dict[str, Optional[float]],
    avg_weeks_10_18: Optional[float] = None,
    students_total_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Q2 Assessment combined: students part (max 15) + best(Quiz3, Quiz4) + Chapter Test 2 Practical (max 15), total max 30."""
    if students_total_override is not None:
        students_total = round(min(max(0, float(students_total_override)), 15), 2)
        has_followup = True
    elif avg_weeks_10_18 is not None:
        students_total = round(min(max(0, float(avg_weeks_10_18)), 15), 2)
        has_followup = True
    else:
        behavioral = {
            "attendance": scores.get("attendance"),
            "participation": scores.get("participation"),
            "behavior": scores.get("behavior"),
            "homework": scores.get("homework"),
        }
        has_followup = any(not _is_blank_score(v) for v in behavioral.values())
        students_total = round(
            min(
                max(
                    0,
                    sum(_safe_float_score(v) for v in behavioral.values()),
                ),
                15,
            ),
            2,
        )
    assessment_total = _quiz_chapter_subtotal(scores, quarter=2)
    combined = round(min(students_total + assessment_total, 30), 2)
    has_any = has_followup or _has_meaningful_quiz_chapter_scores(scores, quarter=2)
    if not has_any:
        return {"combined_total": None, "students_total": None, "performance_level": "no_data", "performance_label": "No Data"}
    if combined >= 25:
        level, label = "on_level", "On Level"
    elif combined >= 20:
        level, label = "approach", "Approach"
    else:
        level, label = "below", "Below"
    return {"combined_total": combined, "students_total": students_total, "performance_level": level, "performance_label": label}


def compute_final_exams_combined(
    scores: Dict[str, Optional[float]],
    avg_first_9_weeks: Optional[float] = None,
    avg_weeks_10_18: Optional[float] = None,
    quarter: int = 1,
    students_total_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Final total = assessment part (30) + quarter practical (10) + quarter theory (10), max 50. quarter=1 uses weeks 1-9 and quarter1_*; quarter=2 uses weeks 10-18 and quarter2_*."""
    if quarter == 2:
        assessment_result = compute_assessment_combined_q2(
            scores, avg_weeks_10_18=avg_weeks_10_18, students_total_override=students_total_override
        )
    else:
        assessment_result = compute_assessment_combined(
            scores,
            avg_first_9_weeks=avg_first_9_weeks,
            avg_weeks_10_18=avg_weeks_10_18,
            students_total_override=students_total_override,
        )
    assessment_part = float(assessment_result.get("combined_total") or 0)
    if quarter == 2:
        qp = _safe_float_score(scores.get("quarter2_practical"))
        qt = _safe_float_score(scores.get("quarter2_theory"))
    else:
        qp = _safe_float_score(scores.get("quarter1_practical"))
        qt = _safe_float_score(scores.get("quarter1_theory"))
    quarter_sum = round(min(max(0, qp + qt), 20), 2)
    # Full Quizzes & Chapter Test cumulative (assessment_part, max 30) + quarter exams (max 20) = max 50.
    combined = round(min(assessment_part + quarter_sum, 50), 2)
    has_any = (
        assessment_result.get("combined_total") is not None
        or _has_meaningful_quarter_exam_scores(scores, quarter)
    )
    if not has_any:
        return {"combined_total": None, "performance_level": "no_data", "performance_label": "No Data"}
    if combined >= QUARTER_TOTAL_ON_LEVEL:
        level, label = "on_level", "On Level"
    elif combined >= QUARTER_TOTAL_APPROACH:
        level, label = "approach", "Approach"
    else:
        level, label = "below", "Below"
    return {"combined_total": combined, "performance_level": level, "performance_label": label}


def _effective_scores_q1(scores_by_week: Dict[int, Dict[str, Optional[float]]]) -> Dict[str, Optional[float]]:
    """Build effective Q1 scores: best quiz/chapter from any week in 1-18 (Q1 quizzes are sometimes saved on week 10-18 rows)."""
    scores_by_week = _normalize_scores_by_week_keys(scores_by_week)
    q1_list = []
    q2_list = []
    ch1_list = []
    qp_list: List[float] = []
    qt_list: List[float] = []
    for w in range(1, 19):
        s = scores_by_week.get(w) or {}
        if s.get("quiz1") is not None:
            q1_list.append(float(s["quiz1"]) if not (isinstance(s["quiz1"], float) and pd.isna(s["quiz1"])) else 0)
        if s.get("quiz2") is not None:
            q2_list.append(float(s["quiz2"]) if not (isinstance(s["quiz2"], float) and pd.isna(s["quiz2"])) else 0)
        if s.get("chapter_test1_practical") is not None:
            ch1_list.append(float(s["chapter_test1_practical"]) if not (isinstance(s["chapter_test1_practical"], float) and pd.isna(s["chapter_test1_practical"])) else 0)
        if s.get("quarter1_practical") is not None and not (isinstance(s.get("quarter1_practical"), float) and pd.isna(s.get("quarter1_practical"))):
            qp_list.append(min(float(s["quarter1_practical"]), 10.0))
        if s.get("quarter1_theory") is not None and not (isinstance(s.get("quarter1_theory"), float) and pd.isna(s.get("quarter1_theory"))):
            qt_list.append(min(float(s["quarter1_theory"]), 10.0))
    quiz1 = max(q1_list) if q1_list else None
    quiz2 = max(q2_list) if q2_list else None
    ch1 = max(ch1_list) if ch1_list else None
    quarter1_practical = max(qp_list) if qp_list else None
    quarter1_theory = max(qt_list) if qt_list else None
    return {
        "quiz1": quiz1, "quiz2": quiz2, "chapter_test1_practical": ch1,
        "quarter1_practical": quarter1_practical, "quarter1_theory": quarter1_theory,
    }


def _effective_scores_q2(scores_by_week: Dict[int, Dict[str, Optional[float]]]) -> Dict[str, Optional[float]]:
    """Build effective Q2 scores from weeks 10-18: best quiz/chapter from any week; quarter exams = max across any week."""
    scores_by_week = _normalize_scores_by_week_keys(scores_by_week)
    q3_list = []
    q4_list = []
    ch2_list = []
    qp_list: List[float] = []
    qt_list: List[float] = []
    for w in range(10, 19):
        s = scores_by_week.get(w) or {}
        if s.get("quiz3") is not None:
            q3_list.append(float(s["quiz3"]) if not (isinstance(s["quiz3"], float) and pd.isna(s["quiz3"])) else 0)
        if s.get("quiz4") is not None:
            q4_list.append(float(s["quiz4"]) if not (isinstance(s["quiz4"], float) and pd.isna(s["quiz4"])) else 0)
        if s.get("chapter_test2_practical") is not None:
            ch2_list.append(float(s["chapter_test2_practical"]) if not (isinstance(s["chapter_test2_practical"], float) and pd.isna(s["chapter_test2_practical"])) else 0)
        if s.get("quarter2_practical") is not None and not (isinstance(s.get("quarter2_practical"), float) and pd.isna(s.get("quarter2_practical"))):
            qp_list.append(min(float(s["quarter2_practical"]), 10.0))
        if s.get("quarter2_theory") is not None and not (isinstance(s.get("quarter2_theory"), float) and pd.isna(s.get("quarter2_theory"))):
            qt_list.append(min(float(s["quarter2_theory"]), 10.0))
    s19 = scores_by_week.get(19) or {}
    if s19.get("quarter2_practical") is not None and not (isinstance(s19.get("quarter2_practical"), float) and pd.isna(s19.get("quarter2_practical"))):
        qp_list.append(min(float(s19["quarter2_practical"]), 10.0))
    if s19.get("quarter2_theory") is not None and not (isinstance(s19.get("quarter2_theory"), float) and pd.isna(s19.get("quarter2_theory"))):
        qt_list.append(min(float(s19["quarter2_theory"]), 10.0))
    quiz3 = max(q3_list) if q3_list else None
    quiz4 = max(q4_list) if q4_list else None
    ch2 = max(ch2_list) if ch2_list else None
    quarter2_practical = max(qp_list) if qp_list else None
    quarter2_theory = max(qt_list) if qt_list else None
    return {
        "quiz3": quiz3, "quiz4": quiz4, "chapter_test2_practical": ch2,
        "quarter2_practical": quarter2_practical, "quarter2_theory": quarter2_theory,
    }


# Only these fields count as "entered marks". Ignore id, student_id, week_id, etc.
_SCORE_VALUE_KEYS = (
    "attendance", "participation", "behavior", "homework",
    "quiz1", "quiz2", "quiz3", "quiz4",
    "chapter_test1_practical", "chapter_test2_practical",
    "quarter1_practical", "quarter1_theory", "quarter2_practical", "quarter2_theory",
)


def _is_meaningful_score(v: Any) -> bool:
    """True only if value is a number strictly greater than 0. Avoids counting missing/zero/default as 'submitted'."""
    if v is None:
        return False
    if isinstance(v, float) and pd.isna(v):
        return False
    try:
        n = float(v)
        return n > 0
    except (TypeError, ValueError):
        return False


def _has_any_scores(scores_by_week: Dict[int, Dict[str, Optional[float]]]) -> bool:
    """True only if at least one week has at least one *meaningful* score (non-null, non-NaN, non-zero). So no marks / all zeros = no data."""
    for week_data in scores_by_week.values():
        doc = week_data or {}
        for key in _SCORE_VALUE_KEYS:
            if _is_meaningful_score(doc.get(key)):
                return True
    return False


def _quarter_has_quiz_chapter_or_exam_substance(
    scores_by_week: Dict[int, Dict[str, Optional[float]]], quarter: int
) -> bool:
    """
    True if this quarter has at least one meaningful quiz, chapter practical, or final exam field.
    Used to avoid labeling students 'Below' (and listing them as needing support) when the 50-point
    total is driven only by follow-up/behavior or missing assessment rows — which misclassifies
    high-performing students when structured marks are not in the loaded week map.
    """
    scores_by_week = _normalize_scores_by_week_keys(scores_by_week)
    if quarter == 1:
        eq = _effective_scores_q1(scores_by_week)
        keys = ("quiz1", "quiz2", "chapter_test1_practical", "quarter1_practical", "quarter1_theory")
    else:
        eq = _effective_scores_q2(scores_by_week)
        keys = ("quiz3", "quiz4", "chapter_test2_practical", "quarter2_practical", "quarter2_theory")
    return any(_is_meaningful_score(eq.get(k)) for k in keys)


def compute_cumulative_quarter_score_50(
    scores_by_week: Dict[int, Dict[str, Optional[float]]],
    quarter: int,
    exam_scores: Optional[Dict[str, Optional[float]]] = None,
) -> Dict[str, Any]:
    """
    Canonical 50-point quarter total used across Assessment, Quizzes & Chapter Test, and Final Exams.
    Breakdown: follow-up (max 15) + quizzes/chapter (max 15) + quarter exams (max 20).
    Missing or blank values contribute 0; full marks are never assumed as defaults.
    """
    sw = _normalize_scores_by_week_keys(scores_by_week)
    if quarter == 2:
        avg = compute_avg_weeks_10_18(sw)
        students_total = compute_students_total_for_assessment(sw, avg_weeks_10_18=avg, weeks_10_18=True)
        eq = _effective_scores_q2(sw)
        exam_src = exam_scores if exam_scores is not None else eq
        qc_scores = {
            "quiz3": eq.get("quiz3"),
            "quiz4": eq.get("quiz4"),
            "chapter_test2_practical": eq.get("chapter_test2_practical"),
        }
        assess = compute_assessment_combined_q2(
            qc_scores, avg_weeks_10_18=avg, students_total_override=students_total
        )
        exam20 = round(
            min(
                max(
                    0,
                    _safe_float_score(exam_src.get("quarter2_practical"))
                    + _safe_float_score(exam_src.get("quarter2_theory")),
                ),
                20,
            ),
            2,
        )
    else:
        avg = compute_avg_first_9_weeks(sw)
        students_total = compute_students_total_for_assessment(sw, avg_first_9_weeks=avg, weeks_10_18=False)
        eq = _effective_scores_q1(sw)
        exam_src = exam_scores if exam_scores is not None else eq
        qc_scores = {
            "quiz1": eq.get("quiz1"),
            "quiz2": eq.get("quiz2"),
            "chapter_test1_practical": eq.get("chapter_test1_practical"),
        }
        assess = compute_assessment_combined(
            qc_scores, avg_first_9_weeks=avg, students_total_override=students_total
        )
        exam20 = round(
            min(
                max(
                    0,
                    _safe_float_score(exam_src.get("quarter1_practical"))
                    + _safe_float_score(exam_src.get("quarter1_theory")),
                ),
                20,
            ),
            2,
        )

    followup_15 = float(assess.get("students_total") or 0)
    quizzes_15 = round(max(0, float(assess.get("combined_total") or 0) - followup_15), 2)
    total_50 = round(min(float(assess.get("combined_total") or 0) + exam20, 50), 2)

    if assess.get("combined_total") is None and exam20 == 0:
        return {
            "followup_15": 0.0,
            "quizzes_chapter_15": 0.0,
            "exams_20": 0.0,
            "total_50": None,
            "combined_total": None,
            "performance_level": "no_data",
            "performance_label": "No Data",
        }

    if total_50 >= QUARTER_TOTAL_ON_LEVEL:
        level, label = "on_level", "On Level"
    elif total_50 >= QUARTER_TOTAL_APPROACH:
        level, label = "approach", "Approach"
    else:
        level, label = "below", "Below"

    return {
        "followup_15": followup_15,
        "quizzes_chapter_15": quizzes_15,
        "exams_20": exam20,
        "total_50": total_50,
        "combined_total": total_50,
        "performance_level": level,
        "performance_label": label,
    }


def _compute_cumulative_final_quarter(
    scores_by_week: Dict[int, Dict[str, Optional[float]]],
    quarter: int,
) -> Dict[str, Any]:
    """Quarter total out of 50 — delegates to compute_cumulative_quarter_score_50 (single source of truth)."""
    res = compute_cumulative_quarter_score_50(scores_by_week, quarter)
    combined = res.get("combined_total")
    if combined is None:
        return {"combined_total": None, "performance_level": "no_data", "performance_label": "No Data"}
    level = res.get("performance_level")
    label = res.get("performance_label")
    if level == "below" and not _quarter_has_quiz_chapter_or_exam_substance(scores_by_week, quarter):
        return {"combined_total": None, "performance_level": "no_data", "performance_label": "No Data"}
    return {"combined_total": combined, "performance_level": level, "performance_label": label}


def _compute_quizzes_chapter_assessment_sw(
    sw: Dict[int, Dict[str, Optional[float]]],
    quarter: int,
) -> Optional[float]:
    """
    30-point block (max): follow-up average (15) + best quiz + chapter practical (15), same as Quizzes & Chapter page.
    Used inside the 50-point quarter total (30 + quarter exams 20) for Reports and cumulative quarter.
    """
    sw = _normalize_scores_by_week_keys(sw)
    if not sw:
        return None
    if quarter == 1:
        avg_9 = compute_avg_first_9_weeks(sw)
        st = compute_students_total_for_assessment(sw, avg_first_9_weeks=avg_9, weeks_10_18=False)
        eq = _effective_scores_q1(sw)
        scores_dict = {
            "quiz1": eq.get("quiz1"),
            "quiz2": eq.get("quiz2"),
            "chapter_test1_practical": eq.get("chapter_test1_practical"),
        }
        r = compute_assessment_combined(scores_dict, avg_first_9_weeks=avg_9, students_total_override=st)
        return r.get("combined_total")
    avg_10 = compute_avg_weeks_10_18(sw)
    st = compute_students_total_for_assessment(sw, avg_weeks_10_18=avg_10, weeks_10_18=True)
    eq = _effective_scores_q2(sw)
    scores_dict = {
        "quiz3": eq.get("quiz3"),
        "quiz4": eq.get("quiz4"),
        "chapter_test2_practical": eq.get("chapter_test2_practical"),
    }
    r = compute_assessment_combined_q2(scores_dict, avg_weeks_10_18=avg_10, students_total_override=st)
    return r.get("combined_total")


def _enrich_student_single_quarter(
    student: Dict[str, Any],
    sw: Dict[int, Dict[str, Optional[float]]],
    quarter: int,
) -> None:
    """Enrich student with only one quarter's total and performance (for S1Q1, S1Q2, S2Q1, S2Q2 separation)."""
    if not _has_any_scores(sw):
        student["quarter1_total"] = None
        student["quarter2_total"] = None
        student["performance_level_q1"] = "no_data"
        student["performance_level_q2"] = "no_data"
        student["performance_level"] = "no_data"
        student["semester_total"] = None
        student["total_score_normalized"] = None
        student["performance_label"] = "No Data"
        for k in ("quiz1", "quiz2", "quiz3", "quiz4", "chapter_test1", "chapter_test2"):
            student[k] = None
        for k in ("quarter1_practical", "quarter1_theory", "quarter2_practical", "quarter2_theory"):
            student[k] = None
        for k in (
            "focus_assessment",
            "focus_quiz_primary",
            "focus_quiz_secondary",
            "focus_chapter_test",
            "focus_final_practical",
            "focus_final_theory",
        ):
            student[k] = None
        student["quizzes_chapter_total_q1"] = None
        student["quizzes_chapter_total_q2"] = None
        return
    if quarter == 2:
        effective = _effective_scores_q2(sw)
        res = _compute_cumulative_final_quarter(sw, quarter=2)
        avg_10 = compute_avg_weeks_10_18(sw)
        assessment_followup = compute_students_total_for_assessment(sw, avg_weeks_10_18=avg_10, weeks_10_18=True)
        student["quarter1_total"] = None
        student["quarter2_total"] = res.get("combined_total")
        student["performance_level_q1"] = "no_data"
        student["performance_level_q2"] = res.get("performance_level", "no_data")
        student["performance_level"] = res.get("performance_level", "no_data")
        val = res.get("combined_total")
        student["semester_total"] = round(float(val), 2) if val is not None else None
        student["total_score_normalized"] = round(float(val), 2) if val is not None else None
        student["quiz3"] = effective.get("quiz3")
        student["quiz4"] = effective.get("quiz4")
        student["chapter_test2"] = effective.get("chapter_test2_practical")
        student["quiz1"] = None
        student["quiz2"] = None
        student["chapter_test1"] = None
        student["quarter2_practical"] = effective.get("quarter2_practical")
        student["quarter2_theory"] = effective.get("quarter2_theory")
        student["quarter1_practical"] = None
        student["quarter1_theory"] = None
        student["focus_assessment"] = assessment_followup
        student["focus_quiz_primary"] = effective.get("quiz3")
        student["focus_quiz_secondary"] = effective.get("quiz4")
        student["focus_chapter_test"] = effective.get("chapter_test2_practical")
        student["focus_final_practical"] = effective.get("quarter2_practical")
        student["focus_final_theory"] = effective.get("quarter2_theory")
        student["quizzes_chapter_total_q2"] = _compute_quizzes_chapter_assessment_sw(sw, 2)
        student["quizzes_chapter_total_q1"] = None
    else:
        effective = _effective_scores_q1(sw)
        res = _compute_cumulative_final_quarter(sw, quarter=1)
        avg_9 = compute_avg_first_9_weeks(sw)
        assessment_followup = compute_students_total_for_assessment(sw, avg_first_9_weeks=avg_9, weeks_10_18=False)
        student["quarter1_total"] = res.get("combined_total")
        student["quarter2_total"] = None
        student["performance_level_q1"] = res.get("performance_level", "no_data")
        student["performance_level_q2"] = "no_data"
        student["performance_level"] = res.get("performance_level", "no_data")
        val = res.get("combined_total")
        student["semester_total"] = round(float(val), 2) if val is not None else None
        student["total_score_normalized"] = round(float(val), 2) if val is not None else None
        student["quiz1"] = effective.get("quiz1")
        student["quiz2"] = effective.get("quiz2")
        student["chapter_test1"] = effective.get("chapter_test1_practical")
        student["quiz3"] = None
        student["quiz4"] = None
        student["chapter_test2"] = None
        student["quarter1_practical"] = effective.get("quarter1_practical")
        student["quarter1_theory"] = effective.get("quarter1_theory")
        student["quarter2_practical"] = None
        student["quarter2_theory"] = None
        student["focus_assessment"] = assessment_followup
        student["focus_quiz_primary"] = effective.get("quiz1")
        student["focus_quiz_secondary"] = effective.get("quiz2")
        student["focus_chapter_test"] = effective.get("chapter_test1_practical")
        student["focus_final_practical"] = effective.get("quarter1_practical")
        student["focus_final_theory"] = effective.get("quarter1_theory")
        student["quizzes_chapter_total_q1"] = _compute_quizzes_chapter_assessment_sw(sw, 1)
        student["quizzes_chapter_total_q2"] = None
    label_map = {"on_level": "On Level", "approach": "Approach", "below": "Below", "no_data": "No Data"}
    student["performance_label"] = label_map.get(student["performance_level"], "No Data")


def _focus_component_snapshot(student: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "focus_assessment": student.get("focus_assessment"),
        "focus_quiz_primary": student.get("focus_quiz_primary"),
        "focus_quiz_secondary": student.get("focus_quiz_secondary"),
        "focus_chapter_test": student.get("focus_chapter_test"),
        "focus_final_practical": student.get("focus_final_practical"),
        "focus_final_theory": student.get("focus_final_theory"),
    }


def _focus_component_column_defs(
    semester: int,
    quarter: int,
    lang: str = "en",
) -> List[Tuple[str, str]]:
    sem = int(semester or 1)
    q = 2 if int(quarter or 1) == 2 else 1
    practical_label, theory_label = _quarter_exam_component_labels(sem, q, lang)
    if q == 2:
        return [
            (_tr("Assessment", lang), "focus_assessment"),
            (f"{_tr('Quiz', lang)} 3", "focus_quiz_primary"),
            (f"{_tr('Quiz', lang)} 4", "focus_quiz_secondary"),
            (f"{_tr('Chapter Test', lang)} 2", "focus_chapter_test"),
            (practical_label, "focus_final_practical"),
            (theory_label, "focus_final_theory"),
        ]
    return [
        (_tr("Assessment", lang), "focus_assessment"),
        (f"{_tr('Quiz', lang)} 1", "focus_quiz_primary"),
        (f"{_tr('Quiz', lang)} 2", "focus_quiz_secondary"),
        (f"{_tr('Chapter Test', lang)} 1", "focus_chapter_test"),
        (practical_label, "focus_final_practical"),
        (theory_label, "focus_final_theory"),
    ]


def _focus_component_chart_rows(
    student: Dict[str, Any],
    semester: int,
    quarter: int,
    lang: str = "en",
) -> List[Dict[str, Any]]:
    palette = ["#0ea5e9", "#38bdf8", "#22c55e", "#f59e0b", "#8b5cf6", "#ef4444"]
    rows: List[Dict[str, Any]] = []
    quiz_values: List[float] = []
    for _, key in _focus_component_column_defs(semester, quarter, lang):
        if key not in ("focus_quiz_primary", "focus_quiz_secondary"):
            continue
        raw_quiz_value = student.get(key)
        quiz_value = 0.0
        if raw_quiz_value is not None:
            try:
                quiz_value = max(0.0, float(raw_quiz_value))
            except (TypeError, ValueError):
                quiz_value = 0.0
        quiz_values.append(quiz_value)
    best_quiz_index = 0 if len(quiz_values) == 2 and quiz_values[0] >= quiz_values[1] else 1
    current_quiz_index = 0
    for idx, (label, key) in enumerate(_focus_component_column_defs(semester, quarter, lang)):
        raw_value = student.get(key)
        value = 0.0
        if raw_value is not None:
            try:
                value = max(0.0, float(raw_value))
            except (TypeError, ValueError):
                value = 0.0
        excluded_from_total = False
        counted_value = value
        if key in ("focus_quiz_primary", "focus_quiz_secondary") and value > 0:
            excluded_from_total = current_quiz_index != best_quiz_index
            counted_value = 0.0 if excluded_from_total else value
            current_quiz_index += 1
        elif key in ("focus_quiz_primary", "focus_quiz_secondary"):
            excluded_from_total = current_quiz_index != best_quiz_index
            counted_value = 0.0 if excluded_from_total else value
            current_quiz_index += 1
        rows.append(
            {
                "label": label,
                "raw_value": raw_value,
                "value": value,
                "counted_value": counted_value,
                "excluded_from_total": excluded_from_total,
                "color": palette[idx % len(palette)],
            }
        )
    return rows


def _focus_component_summary_text(
    student: Dict[str, Any],
    semester: int,
    quarter: int,
    lang: str = "en",
) -> str:
    parts: List[str] = []
    for row in _focus_component_chart_rows(student, semester, quarter, lang):
        value = "-" if row.get("raw_value") is None else row["value"]
        if row.get("excluded_from_total") and row["value"] > 0:
            parts.append(f"{row['label']}: {value} (shown only)")
        else:
            parts.append(f"{row['label']}: {value}")
    return ", ".join(parts)


def parse_class_name(name: str) -> Dict[str, Optional[Any]]:
    normalized = (name or "").strip().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    if not normalized:
        return {"grade": None, "section": None}

    match = re.match(r"^(\d+)\s*([A-Za-z])$", normalized)
    if match:
        return {"grade": int(match.group(1)), "section": match.group(2).upper()}

    match = re.match(r"^Grade\s*(\d+)(?:\s*([A-Za-z]))?$", normalized, flags=re.I)
    if match:
        return {
            "grade": int(match.group(1)),
            "section": match.group(2).upper() if match.group(2) else None,
        }

    match = re.match(r"^(\d+)$", normalized)
    if match:
        return {"grade": int(match.group(1)), "section": None}

    match = re.search(r"(\d+)", normalized)
    grade = int(match.group(1)) if match else None
    section_match = re.search(r"([A-Za-z])$", normalized)
    section = section_match.group(1).upper() if section_match else None
    if grade is not None:
        return {"grade": grade, "section": section}

    # Arabic class names are common in the Arabic section (e.g. "رابع أ").
    # Normalize orthography, remove optional definite articles, then resolve an
    # unambiguous ordinal without changing the user-facing class name.
    arabic = unicodedata.normalize("NFKC", normalized)
    arabic = re.sub(r"[\u064b-\u065f\u0670\u06d6-\u06ed\u0640]", "", arabic)
    arabic = arabic.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي"}))
    words = [word[2:] if word.startswith("ال") and len(word) > 3 else word for word in arabic.split()]
    normalized_arabic = " ".join(word for word in words if word != "صف")
    arabic_grades = [
        ("حادي عشر", 11), ("احد عشر", 11), ("ثاني عشر", 12),
        ("اول", 1), ("اولي", 1), ("ثاني", 2), ("ثالث", 3),
        ("رابع", 4), ("خامس", 5), ("سادس", 6), ("سابع", 7),
        ("ثامن", 8), ("تاسع", 9), ("عاشر", 10),
    ]
    for phrase, value in arabic_grades:
        if re.search(rf"(?:^|\s){re.escape(phrase)}(?:\s|$)", normalized_arabic):
            grade = value
            break
    last_word = normalized_arabic.split()[-1] if normalized_arabic else ""
    section = {"ا": "A", "ب": "B", "ج": "C", "د": "D"}.get(last_word, section)
    return {"grade": grade, "section": section}


def normalize_class_section(value: Any) -> Optional[str]:
    """Return the canonical A/B-style suffix for Latin or Arabic input."""
    if value is None:
        return None
    text = unicodedata.normalize("NFKC", str(value)).strip().upper()
    if re.fullmatch(r"[A-Z]", text):
        return text
    arabic = text.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا"}))
    return {"ا": "A", "ب": "B", "ج": "C", "د": "D"}.get(arabic)


def resolve_arabic_class_grade(class_doc: Dict[str, Any]) -> int:
    """Resolve legacy Arabic names while keeping classes.grade authoritative."""
    raw_grade = class_doc.get("grade")
    try:
        grade = int(raw_grade)
    except (TypeError, ValueError):
        grade = parse_class_name(class_doc.get("name") or "").get("grade")
    if grade is None or grade < 1:
        raise ValueError("arabic_class_grade_required")
    return grade


async def migrate_arabic_class_metadata() -> Dict[str, int]:
    """Backfill only missing/invalid grade and section on unambiguous Arabic classes."""
    examined = updated = unresolved = 0
    async for class_doc in db.classes.find({"school_section": SCHOOL_SECTION_ARABIC}):
        examined += 1
        parsed = parse_class_name(class_doc.get("name") or "")
        changes: Dict[str, Any] = {}
        try:
            existing_grade = int(class_doc.get("grade"))
        except (TypeError, ValueError):
            existing_grade = None
        if (existing_grade is None or existing_grade < 1) and parsed.get("grade") is not None:
            changes["grade"] = parsed["grade"]
        if normalize_class_section(class_doc.get("section")) is None and parsed.get("section"):
            changes["section"] = parsed["section"]
        if changes:
            changes["updated_at"] = iso_now()
            await db.classes.update_one({"_id": class_doc["_id"]}, {"$set": changes})
            updated += 1
        if (existing_grade is None or existing_grade < 1) and parsed.get("grade") is None:
            unresolved += 1
    return {"examined": examined, "updated": updated, "unresolved": unresolved}


def _normalize_excel_grade(val: Any) -> Optional[int]:
    """Parse grade/level from Excel (handles 4, 4.0, '4', 'Grade 4')."""
    if pd.isna(val):
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        if f != f:  # NaN
            return None
        return int(round(f))
    s = str(val).strip()
    m = re.match(r"^(\d+)", s)
    return int(m.group(1)) if m else None


def _normalize_excel_section(val: Any) -> Optional[str]:
    """Parse section letter from Excel (handles 'A', 'a', ' A ')."""
    if pd.isna(val):
        return None
    s = str(val).strip().upper()
    if not s:
        return None
    normalized = normalize_class_section(s)
    if normalized:
        return normalized
    m = re.match(r"^([A-Z])$", s)
    if m:
        return m.group(1)
    m2 = re.search(r"[A-Z]", s)
    return m2.group(0) if m2 else None


def _normalize_class_name_for_uniqueness(name: str) -> str:
    """Normalize class name for duplicate check: '5A', '5 A', '5a' -> same key."""
    if not name or not isinstance(name, str):
        return ""
    s = re.sub(r"\s+", "", str(name).strip().upper())
    if s.startswith("G"):
        s = s[1:]
    return s or name.strip()


def _class_sort_key(class_name: str) -> tuple:
    """Sort key for class names: (grade, section) so 6A before 6B, 7A before 7B."""
    parsed = parse_class_name(class_name)
    grade = parsed.get("grade") if parsed.get("grade") is not None else 999
    section = parsed.get("section") or "Z"
    return (grade, section)


def enrich_student(student: Dict[str, Any]) -> Dict[str, Any]:
    performance = compute_performance(
        {
            "attendance": student.get("attendance"),
            "participation": student.get("participation"),
            "behavior": student.get("behavior"),
            "homework": student.get("homework"),
            "quiz1": student.get("quiz1"),
            "quiz2": student.get("quiz2"),
            "quiz3": student.get("quiz3"),
            "quiz4": student.get("quiz4"),
            "chapter_test1": student.get("chapter_test1"),
            "chapter_test2": student.get("chapter_test2"),
            "chapter_test1_practical": student.get("chapter_test1_practical"),
            "chapter_test2_practical": student.get("chapter_test2_practical"),
            "quarter1_practical": student.get("quarter1_practical"),
            "quarter1_theory": student.get("quarter1_theory"),
            "quarter2_practical": student.get("quarter2_practical"),
            "quarter2_theory": student.get("quarter2_theory"),
        }
    )
    return {**student, **performance}


def average(values: List[float]) -> Optional[float]:
    if not values:
        return None
    return round(sum(values) / len(values), 2)


def default_schedule() -> Dict[str, List[str]]:
    days = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]
    return {day: [""] * 8 for day in days}


def normalize_schedule(schedule: Optional[Dict[str, List[str]]]) -> Dict[str, List[str]]:
    base = default_schedule()
    if not schedule:
        return base
    for day, periods in schedule.items():
        if day not in base:
            continue
        normalized = list(periods)[:8] + [""] * max(0, 8 - len(periods))
        base[day] = normalized
    return base


def normalize_timetable_academic_year(value: Optional[str]) -> str:
    academic_year = str(value or current_academic_year()).strip()
    match = re.fullmatch(r"(\d{4})-(\d{4})", academic_year)
    if not match or int(match.group(2)) != int(match.group(1)) + 1:
        raise HTTPException(status_code=422, detail="Invalid academic year")
    return academic_year


def timetable_storage_key(school_section: Optional[str], academic_year: Optional[str]) -> str:
    section = normalize_school_section(school_section)
    year = normalize_timetable_academic_year(academic_year)
    return f"{section}__{year.replace('-', '_')}"


def resolve_user_timetable(
    user: Dict[str, Any], school_section: Optional[str], academic_year: Optional[str]
) -> Tuple[Dict[str, List[str]], bool]:
    """Return a scoped user timetable, falling back to legacy schedule for International only."""
    section = normalize_school_section(school_section)
    year = normalize_timetable_academic_year(academic_year)
    key = timetable_storage_key(section, year)
    records = user.get("timetable_records")
    record = records.get(key) if isinstance(records, dict) else None
    if isinstance(record, dict) and isinstance(record.get("schedule"), dict):
        return normalize_schedule(record["schedule"]), False
    if section == SCHOOL_SECTION_INTERNATIONAL and year == current_academic_year():
        return normalize_schedule(user.get("schedule")), True
    return default_schedule(), False


def current_international_timetable_fields(
    schedule: Optional[Dict[str, List[str]]], updated_at: Optional[str] = None
) -> Dict[str, Any]:
    """Mirror legacy International schedule writes into the active-year scoped record."""
    normalized = normalize_schedule(schedule)
    year = current_academic_year()
    now = updated_at or iso_now()
    key = timetable_storage_key(SCHOOL_SECTION_INTERNATIONAL, year)
    return {
        "schedule": normalized,
        f"timetable_records.{key}": {
            "school_section": SCHOOL_SECTION_INTERNATIONAL,
            "academic_year": year,
            "schedule": normalized,
            "updated_at": now,
        },
    }


def create_distribution_chart(distribution: List[Dict[str, Any]]) -> io.BytesIO:
    """Pie chart for three performance bands only (on level, approach, below)."""
    _chart_prepare_mpl()
    distribution = distribution or []
    graded_only = [item for item in distribution if item.get("level") != "no_data"]
    labels = [item["level"].replace("_", " ").title() for item in graded_only]
    sizes = [item["count"] for item in graded_only]
    colors_map = {
        "on_level": "#10b981",
        "approach": "#f59e0b",
        "below": "#ef4444",
        "no_data": "#94a3b8",
    }
    chart_colors = [colors_map.get(item["level"], "#94a3b8") for item in graded_only]
    if not graded_only or sum(sizes) == 0:
        return _analytics_empty_chart("No graded distribution")
    fig, ax = plt.subplots(figsize=(5.0, 3.8))
    wedges, _, _ = ax.pie(
        sizes,
        labels=None,  # use legend to avoid label overlaps on small segments
        colors=chart_colors,
        autopct=lambda pct: f"{pct:.0f}%" if pct >= 4 else "",
        startangle=90,
        counterclock=False,
        textprops={"fontsize": 9},
    )
    legend_labels = [f"{label}: {count}" for label, count in zip(labels, sizes)]
    ax.legend(
        wedges,
        legend_labels,
        title="Levels",
        loc="center left",
        bbox_to_anchor=(1.0, 0.5),
        frameon=False,
        fontsize=8,
        title_fontsize=9,
    )
    ax.axis("equal")
    buffer = io.BytesIO()
    plt.tight_layout()
    plt.savefig(buffer, format="png", dpi=150)
    plt.close(fig)
    buffer.seek(0)
    return buffer


def create_class_breakdown_chart(class_breakdown: List[Dict[str, Any]]) -> io.BytesIO:
    _chart_prepare_mpl()
    names = [_chart_label(item["class_name"]) for item in class_breakdown]
    counts = [item["student_count"] for item in class_breakdown]
    fig, ax = plt.subplots(figsize=(5.8, 3.6))
    ax.set_facecolor("white")
    x = range(len(names))
    bar_colors = [plt.cm.Blues(0.35 + 0.55 * (i / max(len(names) - 1, 1))) for i in range(len(names))]
    bars = ax.bar(x, counts, color=bar_colors, edgecolor="white", linewidth=1.0, width=0.62)
    ymax = max(counts) if counts else 1
    for i, bar in enumerate(bars):
        h = bar.get_height()
        ax.text(bar.get_x() + bar.get_width() / 2, h + ymax * 0.03, str(counts[i]), ha="center", va="bottom", fontsize=9, color="#475569")
    ax.set_xticks(list(x))
    rot = 28 if len(names) > 4 or any(_has_arabic(n) for n in names) else 0
    ax.set_xticklabels(names, fontsize=9, color="#475569", rotation=rot, ha="right" if rot else "center")
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    fig.subplots_adjust(left=0.1, right=0.98, top=0.9, bottom=0.28 if rot else 0.16)
    buffer = io.BytesIO()
    plt.savefig(buffer, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buffer.seek(0)
    return buffer


# Matches frontend `VisualBoard.jsx` BOARD palette for PDF exports from Analytics.
BOARD_ANALYTICS = {
    "bar": "#7dd3fc",
    "grid": "#e2e8f0",
    "line": "#22c55e",
    "area_fill": "#93c5fd",
    "area_line": "#2563eb",
    "donut_on": "#10b981",
    "donut_rest": "#86efac",  # legacy; see create_analytics_pass_donut for level colors
    "donut_approach": "#f59e0b",
    "donut_below": "#ef4444",
    "donut_no_data": "#94a3b8",
}

# Sharp charts for print-ready PDFs (balance speed vs clarity).
PDF_EXPORT_CHART_DPI = 140


def _chart_prepare_mpl() -> None:
    try:
        from pdf_report_engine import ensure_matplotlib_arabic_font
        ensure_matplotlib_arabic_font()
    except Exception:
        pass


def _chart_label(text: Any, max_len: int = 32) -> str:
    try:
        from pdf_report_engine import chart_axis_label
        return chart_axis_label(text, max_len=max_len)
    except Exception:
        raw = str(text or "?")
        return raw[:max_len] if len(raw) > max_len else raw


def _analytics_empty_chart(message: str) -> io.BytesIO:
    fig, ax = plt.subplots(figsize=(4.2, 2.8))
    ax.set_facecolor("white")
    ax.text(0.5, 0.5, message, ha="center", va="center", fontsize=11, color="#64748b")
    ax.axis("off")
    buf = io.BytesIO()
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return buf


def create_analytics_class_avg_bar_chart(class_rows: List[Dict[str, Any]]) -> io.BytesIO:
    if not class_rows:
        return _analytics_empty_chart("No class averages")
    _chart_prepare_mpl()
    names = [_chart_label(r.get("class_name") or "?") for r in class_rows]
    scores = [float(r.get("avg_total_score") or 0) for r in class_rows]
    fig, ax = plt.subplots(figsize=(5.8, 3.8))
    ax.set_facecolor("white")
    x = range(len(names))
    bar_colors = [plt.cm.Purples(0.35 + 0.55 * (i / max(len(names) - 1, 1))) for i in range(len(names))]
    bars = ax.bar(x, scores, color=bar_colors, edgecolor="white", linewidth=1.0, width=0.62)
    ymax = max(scores) if scores else 1
    ax.set_ylim(0, max(ymax * 1.15, 5))
    for i, bar in enumerate(bars):
        h = bar.get_height()
        ax.text(
            bar.get_x() + bar.get_width() / 2,
            h + ymax * 0.02,
            f"{scores[i]:.1f}",
            ha="center",
            va="bottom",
            fontsize=9,
            color="#475569",
        )
    ax.set_xticks(list(x))
    rot = 28 if len(names) > 4 or any(_has_arabic(n) for n in names) else 0
    ax.set_xticklabels(names, fontsize=9, color="#475569", rotation=rot, ha="right" if rot else "center")
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8, alpha=0.9)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.1, right=0.98, top=0.9, bottom=0.28 if rot else 0.16)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_analytics_pass_donut(distribution: List[Dict[str, Any]]) -> io.BytesIO:
    """Donut: three bands — on-level (green), approaching (amber), below (red). No-data students are not part of the ring."""
    list_d = distribution or []

    def _count(level: str) -> int:
        return next((int(d.get("count") or 0) for d in list_d if d.get("level") == level), 0)

    on_level = _count("on_level")
    approach = _count("approach")
    below = _count("below")
    no_data = _count("no_data")
    total = on_level + approach + below + no_data
    if total == 0:
        return _analytics_empty_chart("No distribution data")
    pct = round((on_level / total) * 1000) / 10.0 if total else 0.0
    segments: List[tuple] = [
        (on_level, BOARD_ANALYTICS["donut_on"], "On Level"),
        (approach, BOARD_ANALYTICS["donut_approach"], "Approaching full score"),
        (below, BOARD_ANALYTICS["donut_below"], "Below Level"),
    ]
    sizes: List[float] = []
    cols: List[str] = []
    labels: List[str] = []
    for count, color, lab in segments:
        if count > 0:
            sizes.append(float(count))
            cols.append(color)
            labels.append(lab)
    if not sizes:
        return _analytics_empty_chart("No graded students (all no data)")
    _chart_prepare_mpl()
    fig, ax = plt.subplots(figsize=(5.2, 4.0))
    ax.set_facecolor("white")
    wedges, _ = ax.pie(
        sizes,
        colors=cols,
        startangle=90,
        wedgeprops=dict(width=0.42, edgecolor="white", linewidth=2.5),
    )
    ax.axis("equal")
    legend_handles = [
        Patch(facecolor=BOARD_ANALYTICS["donut_on"], edgecolor="white", label=f"On Level: {on_level}"),
        Patch(facecolor=BOARD_ANALYTICS["donut_approach"], edgecolor="white", label=f"Approaching: {approach}"),
        Patch(facecolor=BOARD_ANALYTICS["donut_below"], edgecolor="white", label=f"Below: {below}"),
    ]
    ax.legend(handles=legend_handles, loc="center left", fontsize=8, frameon=True, fancybox=True, framealpha=0.92, bbox_to_anchor=(-0.02, 0.5))
    ax.text(0, 0.03, f"{pct}%", ha="center", va="center", fontsize=22, fontweight="bold", color="#0f172a")
    ax.text(0, -0.14, "ON LEVEL", ha="center", va="center", fontsize=8, color="#64748b")
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.22, right=0.98, top=0.92, bottom=0.12)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.06)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_component_breakdown_bar_chart(
    student: Dict[str, Any], semester: int, quarter: int, lang: str = "en"
) -> io.BytesIO:
    rows = _focus_component_chart_rows(student, semester, quarter, lang)
    if not rows:
        return _analytics_empty_chart("No score breakdown data")
    _chart_prepare_mpl()
    names = [_chart_label(row["label"]) for row in rows]
    values = [float(row["value"]) for row in rows]
    colors_list = [row["color"] for row in rows]
    fig, ax = plt.subplots(figsize=(5.4, 3.5))
    ax.set_facecolor("white")
    x = range(len(names))
    ymax = max(values) if values else 1
    bars = ax.bar(x, values, color=colors_list, edgecolor="white", linewidth=0.8, width=0.65)
    ax.set_ylim(0, max(ymax * 1.18, 5))
    for i, bar in enumerate(bars):
        h = bar.get_height()
        ax.text(
            bar.get_x() + bar.get_width() / 2,
            h + max(ymax * 0.03, 0.1),
            f"{values[i]:.1f}",
            ha="center",
            va="bottom",
            fontsize=9,
            color="#475569",
        )
    ax.set_xticks(list(x))
    rot = 22 if len(names) > 4 else 0
    ax.set_xticklabels(names, fontsize=9, color="#475569", rotation=rot, ha="right" if rot else "center")
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.1, right=0.98, top=0.9, bottom=0.3 if rot else 0.22)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_component_breakdown_donut(
    student: Dict[str, Any], semester: int, quarter: int, lang: str = "en"
) -> io.BytesIO:
    rows = [row for row in _focus_component_chart_rows(student, semester, quarter, lang) if float(row["value"]) > 0]
    if not rows:
        return _analytics_empty_chart("No score breakdown data")
    total = sum(float(row.get("counted_value") or 0) for row in rows)
    fig, ax = plt.subplots(figsize=(5.8, 3.6))
    ax.set_facecolor("white")
    ax.set_position([0.50, 0.12, 0.46, 0.76])
    ax.pie(
        [row["value"] for row in rows],
        colors=[row["color"] for row in rows],
        startangle=90,
        wedgeprops=dict(width=0.38, edgecolor="white", linewidth=2),
    )
    ax.axis("equal")
    legend_handles = [
        Patch(
            facecolor=row["color"],
            edgecolor="white",
            label=f"{row['label']}: {row['value']:.1f}" + (" (shown only)" if row.get("excluded_from_total") else ""),
        )
        for row in rows
    ]
    fig.legend(handles=legend_handles, loc="upper left", fontsize=8, frameon=False, bbox_to_anchor=(0.02, 0.92))
    ax.text(0, 0.04, f"{total:.1f}", ha="center", va="center", fontsize=20, fontweight="bold", color="#0f172a")
    ax.text(0, -0.10, "TOTAL", ha="center", va="center", fontsize=8, color="#64748b")
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.02, right=0.98, top=0.92, bottom=0.16)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return buf


def create_component_breakdown_area_chart(
    student: Dict[str, Any], semester: int, quarter: int, lang: str = "en"
) -> io.BytesIO:
    rows = _focus_component_chart_rows(student, semester, quarter, lang)
    if not rows:
        return _analytics_empty_chart("No score breakdown data")
    _chart_prepare_mpl()
    xs = list(range(len(rows)))
    names = [_chart_label(row["label"]) for row in rows]
    ys = [float(row["value"]) for row in rows]
    ymax = max(ys) if ys else 1
    fig, ax = plt.subplots(figsize=(5.4, 3.5))
    ax.set_facecolor("white")
    ax.fill_between(xs, ys, color=BOARD_ANALYTICS["area_fill"], alpha=0.55, linewidth=0)
    ax.plot(xs, ys, color=BOARD_ANALYTICS["area_line"], linewidth=2.2, marker="o", markersize=7)
    ax.set_xticks(xs)
    ax.set_xticklabels(names, fontsize=9, color="#64748b", rotation=16 if len(rows) > 4 else 0)
    ax.set_ylim(0, max(ymax * 1.15, 5))
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.08, right=0.98, top=0.92, bottom=0.24)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return buf


def create_analytics_quarter_line_chart(q1_rate: Any, q2_rate: Any) -> io.BytesIO:
    y1 = float(q1_rate or 0)
    y2 = float(q2_rate or 0)
    fig, ax = plt.subplots(figsize=(5.2, 3.4))
    ax.set_facecolor("white")
    xs = [0, 1]
    ys = [y1, y2]
    (line,) = ax.plot(
        xs,
        ys,
        color=BOARD_ANALYTICS["line"],
        linewidth=2.8,
        marker="o",
        markersize=9,
        markerfacecolor=BOARD_ANALYTICS["line"],
        markeredgecolor="white",
        markeredgewidth=1.5,
    )
    ax.set_xticks([0, 1])
    ax.set_xticklabels(["Quarter 1", "Quarter 2"], fontsize=9, color="#64748b")
    ax.set_ylim(0, 105)
    ax.set_yticks([0, 25, 50, 75, 100])
    ax.set_yticklabels(["0%", "25%", "50%", "75%", "100%"], fontsize=8, color="#64748b")
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.legend([line], ["Cohort on-level %"], loc="lower center", fontsize=8, frameon=False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.08, right=0.98, top=0.92, bottom=0.16)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return buf


def create_analytics_quarter_focus_bar_chart(
    rate: Any,
    xlabel: str = "Focus",
    max_value: float = 100.0,
    label_suffix: str = "%",
    legend_label: str = "Cohort on-level %",
) -> io.BytesIO:
    """Single bar for either cohort percentage or student total, depending on the provided scale."""
    _chart_prepare_mpl()
    r = float(rate or 0)
    label = _chart_label((xlabel or "Focus")[:32])
    fig, ax = plt.subplots(figsize=(5.4, 3.6))
    ax.set_facecolor("white")
    ax.bar(
        [0],
        [r],
        color=BOARD_ANALYTICS["line"],
        width=0.5,
        edgecolor="white",
        linewidth=0.8,
    )
    ax.text(
        0,
        min(r + (4 if max_value == 100 else 1.5), max_value),
        f"{round(r, 1)}{label_suffix}",
        ha="center",
        va="bottom",
        fontsize=10,
        color="#475569",
    )
    ax.set_xticks([0])
    ax.set_xticklabels([label], fontsize=9, color="#475569")
    if max_value == 100:
        ax.set_ylim(0, 105)
        ax.set_yticks([0, 25, 50, 75, 100])
        ax.set_yticklabels(["0%", "25%", "50%", "75%", "100%"], fontsize=8, color="#64748b")
    else:
        ax.set_ylim(0, max_value + 2)
        marks_ticks = [0, 10, 20, 30, 40, 50]
        ax.set_yticks(marks_ticks)
        ax.set_yticklabels([str(v) for v in marks_ticks], fontsize=8, color="#64748b")
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.legend([legend_label], loc="lower center", fontsize=8, frameon=False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.1, right=0.98, top=0.9, bottom=0.22)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


def _pdf_focus_quarter_total(student: Dict[str, Any], report_quarter: int) -> Any:
    """Cumulative quarter total (50 max): follow-up, quizzes, chapter tests, quarter exams."""
    rq = int(report_quarter or 1)
    if rq == 2:
        return student.get("quarter2_total")
    return student.get("quarter1_total")


def _display_quarter_number(semester: int, quarter: int) -> int:
    """Match frontend displayQuarterNumber (S2 internal Q1 -> displayed Q3)."""
    sem = int(semester or 1)
    q = 2 if int(quarter or 1) == 2 else 1
    return (q + 2) if sem == 2 else q


def _ordinal_quarter_label(display_quarter: int) -> str:
    labels = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th"}
    return labels.get(int(display_quarter), f"{int(display_quarter)}th")


def _resolve_display_quarter_for_export(
    semester: Optional[int],
    quarter: Optional[int],
    view_lower: str,
) -> int:
    if semester is not None and quarter is not None:
        return _display_quarter_number(int(semester), int(quarter))
    if view_lower in ("final_exams_q2", "total_marks_q2", "assessment_q2"):
        return 2
    if view_lower in ("final_exams", "total_marks", "assessment"):
        return 1
    return 1


def _quarter_exam_export_headers(
    semester: Optional[int],
    quarter: Optional[int],
    view_lower: str,
) -> tuple[str, str]:
    display_quarter = _resolve_display_quarter_for_export(semester, quarter, view_lower)
    ordinal = _ordinal_quarter_label(display_quarter)
    return (
        f"{ordinal} Quarter Practical Exam (10)",
        f"{ordinal} Quarter Theoretical Exam (10)",
    )


def _quarter_exam_component_labels(semester: int, quarter: int, lang: str = "en") -> tuple[str, str]:
    """Short practical/theory labels for analytics/report component columns (no point suffix)."""
    practical, theory = _quarter_exam_export_headers(int(semester or 1), int(quarter or 1), "final_exams")
    return practical.replace(" (10)", ""), theory.replace(" (10)", "")


def _pdf_term_display_label(semester: int, quarter: int, lang: str = "en") -> str:
    sem = int(semester or 1)
    q_disp = _display_quarter_number(sem, quarter)
    return f"{_tr('Semester', lang)} {sem} · {_tr('Quarter', lang)} {q_disp}"


def _pdf_reporting_period_label(report: Dict[str, Any], lang: str = "en") -> str:
    """Presentation-only period override for quarter/midterm/semester/year exports."""
    configured = report.get("reporting_period_label")
    if isinstance(configured, dict):
        localized = configured.get(_normalize_lang(lang)) or configured.get("en")
        if localized:
            return str(localized)
    elif configured:
        return str(configured)
    return _pdf_term_display_label(
        int(report.get("semester") or 1), int(report.get("quarter") or 1), lang
    )


def _pdf_term_short_label(report: Dict[str, Any]) -> str:
    sem = int(report.get("semester") or 1)
    qn = int(report.get("quarter") or 1)
    return f"S{sem}·Q{_display_quarter_number(sem, qn)}"


def create_analytics_class_area_chart(class_rows: List[Dict[str, Any]]) -> io.BytesIO:
    if not class_rows:
        return _analytics_empty_chart("No class averages")
    n = len(class_rows)
    xs = list(range(n))
    _chart_prepare_mpl()
    names = [_chart_label(r.get("class_name") or "?") for r in class_rows]
    ys = [float(r.get("avg_total_score") or 0) for r in class_rows]
    fig, ax = plt.subplots(figsize=(5.8, 3.8))
    ax.set_facecolor("white")
    ymax = max(ys) if ys else 1
    ax.fill_between(xs, ys, color=BOARD_ANALYTICS["area_fill"], alpha=0.55, linewidth=0)
    ax.plot(xs, ys, color=BOARD_ANALYTICS["area_line"], linewidth=2.2, marker="o", markersize=7)
    ax.set_xticks(xs)
    rot = 28 if n > 4 else 0
    ax.set_xticklabels(names, fontsize=9, color="#475569", rotation=rot, ha="right" if rot else "center")
    ax.set_ylim(0, max(ymax * 1.12, 5))
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.1, right=0.98, top=0.9, bottom=0.28 if rot else 0.16)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_reports_enrollment_bar_chart(class_breakdown: List[Dict[str, Any]]) -> io.BytesIO:
    """Enrollment per class (student_count) — same data as Reports `reportEnrollmentBars`."""
    if not class_breakdown:
        return _analytics_empty_chart("No class enrollment data")
    _chart_prepare_mpl()
    names = [_chart_label(r.get("class_name") or "?") for r in class_breakdown]
    counts = [int(r.get("student_count") or 0) for r in class_breakdown]
    fig, ax = plt.subplots(figsize=(5.8, 3.8))
    ax.set_facecolor("white")
    x = range(len(names))
    ymax = max(counts) if counts else 1
    y_top = max(6, int(math.ceil((ymax * 1.15) / 6) * 6))
    bars = ax.bar(x, counts, color=BOARD_ANALYTICS["bar"], edgecolor="white", linewidth=0.8, width=0.65)
    ax.set_ylim(0, y_top)
    for i, bar in enumerate(bars):
        h = bar.get_height()
        ax.text(
            bar.get_x() + bar.get_width() / 2,
            h + y_top * 0.015,
            str(int(counts[i])),
            ha="center",
            va="bottom",
            fontsize=9,
            color="#475569",
        )
    ax.set_xticks(list(x))
    rot = 28 if len(names) > 4 else 0
    ax.set_xticklabels(names, fontsize=9, color="#475569", rotation=rot, ha="right" if rot else "center")
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.1, right=0.98, top=0.9, bottom=0.28 if rot else 0.16)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_reports_enrollment_area_chart(class_breakdown: List[Dict[str, Any]]) -> io.BytesIO:
    """Enrollment profile across classes — same series as Reports `ClassScoreArea` with enrollment bars."""
    if not class_breakdown:
        return _analytics_empty_chart("No class enrollment data")
    n = len(class_breakdown)
    xs = list(range(n))
    _chart_prepare_mpl()
    names = [_chart_label(r.get("class_name") or "?") for r in class_breakdown]
    ys = [float(int(r.get("student_count") or 0)) for r in class_breakdown]
    fig, ax = plt.subplots(figsize=(5.8, 3.8))
    ax.set_facecolor("white")
    ymax = max(ys) if ys else 1
    y_top = max(6, int(math.ceil((ymax * 1.15) / 6) * 6))
    ax.fill_between(xs, ys, color=BOARD_ANALYTICS["area_fill"], alpha=0.55, linewidth=0)
    ax.plot(xs, ys, color=BOARD_ANALYTICS["area_line"], linewidth=2.2, marker="o", markersize=7)
    ax.set_xticks(xs)
    rot = 28 if n > 4 else 0
    ax.set_xticklabels(names, fontsize=9, color="#475569", rotation=rot, ha="right" if rot else "center")
    ax.set_ylim(0, y_top)
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.1, right=0.98, top=0.9, bottom=0.28 if rot else 0.16)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


def _arabic_report_average(values: List[Any]) -> Optional[float]:
    valid: List[float] = []
    for value in values:
        if value is None:
            continue
        try:
            valid.append(float(value))
        except (TypeError, ValueError):
            continue
    return sum(valid) / len(valid) if valid else None


def _arabic_report_chart_labels(lang: str) -> Dict[str, str]:
    if _normalize_lang(lang) == "ar":
        return {
            "continuous": "أعمال السنة /40",
            "theory": "أفضل نظري /20",
            "practical": "العملي /40",
            "theory1": "النظري 1",
            "theory2": "النظري 2",
            "practical_raw": "العملي",
            "recorded": "الدرجة المحققة",
            "maximum": "الدرجة النهائية",
            "on_level": "على المستوى",
            "approach": "قريب من المستوى",
            "below": "أقل من المستوى",
            "total": "الإجمالي /100",
        }
    return {
        "continuous": "Continuous /40",
        "theory": "Best theory /20",
        "practical": "Practical /40",
        "theory1": "Theory 1",
        "theory2": "Theory 2",
        "practical_raw": "Practical",
        "recorded": "Recorded score",
        "maximum": "Maximum",
        "on_level": "On level",
        "approach": "Approaching",
        "below": "Below level",
        "total": "Total /100",
    }


def create_arabic_performance_donut(distribution: List[Dict[str, Any]], lang: str = "en") -> io.BytesIO:
    labels = _arabic_report_chart_labels(lang)
    counts = {
        level: next((int(item.get("count") or 0) for item in distribution if item.get("level") == level), 0)
        for level in ("on_level", "approach", "below")
    }
    segments = [
        ("on_level", BOARD_ANALYTICS["donut_on"]),
        ("approach", BOARD_ANALYTICS["donut_approach"]),
        ("below", BOARD_ANALYTICS["donut_below"]),
    ]
    visible = [(level, color) for level, color in segments if counts[level] > 0]
    if not visible:
        return _analytics_empty_chart("No graded students")
    _chart_prepare_mpl()
    fig, ax = plt.subplots(figsize=(5.2, 4.0))
    values = [counts[level] for level, _ in visible]
    colors_list = [color for _, color in visible]
    ax.pie(values, colors=colors_list, startangle=90, wedgeprops=dict(width=0.42, edgecolor="white", linewidth=2.5))
    ax.axis("equal")
    legend_handles = [
        Patch(facecolor=color, edgecolor="white", label=f"{_chart_label(labels[level])}: {counts[level]}")
        for level, color in segments
    ]
    ax.legend(handles=legend_handles, loc="center left", fontsize=8, frameon=True, fancybox=True, framealpha=0.92, bbox_to_anchor=(-0.08, 0.5))
    graded_total = sum(counts.values())
    on_level_rate = counts["on_level"] * 100 / graded_total if graded_total else 0
    ax.text(0, 0.03, f"{on_level_rate:.0f}%", ha="center", va="center", fontsize=22, fontweight="bold", color="#0f172a")
    ax.text(0, -0.14, _chart_label(labels["on_level"]), ha="center", va="center", fontsize=8, color="#64748b")
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.25, right=0.98, top=0.92, bottom=0.12)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.06)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_arabic_component_bar_chart(students: List[Dict[str, Any]], lang: str = "en") -> io.BytesIO:
    labels = _arabic_report_chart_labels(lang)
    names = [labels["continuous"], labels["theory"], labels["practical"]]
    values = [
        _arabic_report_average([row.get("continuous_total") for row in students]) or 0,
        _arabic_report_average([row.get("best_theory_weighted") for row in students]) or 0,
        _arabic_report_average([row.get("practical_weighted") for row in students]) or 0,
    ]
    maxima = [40, ARABIC_BEST_THEORY_WEIGHT, ARABIC_PRACTICAL_WEIGHT]
    if not students or not any(value > 0 for value in values):
        return _analytics_empty_chart("No weighted score data")
    _chart_prepare_mpl()
    fig, ax = plt.subplots(figsize=(5.8, 3.8))
    x = list(range(len(names)))
    width = 0.34
    bars = ax.bar([item - width / 2 for item in x], values, width=width, color="#8b5cf6", label=_chart_label(labels["recorded"]))
    ax.bar([item + width / 2 for item in x], maxima, width=width, color="#22d3ee", alpha=0.3, label=_chart_label(labels["maximum"]))
    for index, bar in enumerate(bars):
        ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.8, f"{values[index]:.1f}", ha="center", fontsize=8, color="#475569")
    ax.set_xticks(x)
    ax.set_xticklabels([_chart_label(name) for name in names], fontsize=8)
    ax.set_ylim(0, 44)
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.legend(fontsize=8, frameon=False, loc="upper right")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.1, right=0.98, top=0.9, bottom=0.22)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_arabic_component_donut(students: List[Dict[str, Any]], lang: str = "en") -> io.BytesIO:
    labels = _arabic_report_chart_labels(lang)
    rows = [
        (labels["continuous"], _arabic_report_average([row.get("continuous_total") for row in students]) or 0, "#8b5cf6"),
        (labels["theory"], _arabic_report_average([row.get("best_theory_weighted") for row in students]) or 0, "#06b6d4"),
        (labels["practical"], _arabic_report_average([row.get("practical_weighted") for row in students]) or 0, "#22c55e"),
    ]
    visible = [row for row in rows if row[1] > 0]
    if not visible:
        return _analytics_empty_chart("No component contribution data")
    _chart_prepare_mpl()
    fig, ax = plt.subplots(figsize=(5.2, 4.0))
    ax.pie([row[1] for row in visible], colors=[row[2] for row in visible], startangle=90, wedgeprops=dict(width=0.42, edgecolor="white", linewidth=2.5))
    ax.axis("equal")
    ax.legend(
        handles=[Patch(facecolor=color, edgecolor="white", label=f"{_chart_label(name)}: {value:.1f}") for name, value, color in rows],
        loc="center left", fontsize=8, frameon=False, bbox_to_anchor=(-0.12, 0.5),
    )
    total = sum(row[1] for row in visible)
    ax.text(0, 0.03, f"{total:.1f}", ha="center", va="center", fontsize=20, fontweight="bold", color="#0f172a")
    ax.text(0, -0.14, _chart_label(labels["total"]), ha="center", va="center", fontsize=8, color="#64748b")
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.27, right=0.98, top=0.92, bottom=0.12)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.06)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_arabic_raw_tests_chart(students: List[Dict[str, Any]], lang: str = "en") -> io.BytesIO:
    labels = _arabic_report_chart_labels(lang)
    fields = [
        ("theory_test_1", labels["theory1"]),
        ("theory_test_2", labels["theory2"]),
        ("practical_test", labels["practical_raw"]),
    ]
    values: List[float] = []
    for field, _ in fields:
        normalized = [
            float(row[field]) * 100 / arabic_field_raw_max(row, field)
            for row in students
            if row.get(field) is not None and arabic_field_raw_max(row, field) > 0
        ]
        values.append(_arabic_report_average(normalized) or 0)
    if not students or not any(value > 0 for value in values):
        return _analytics_empty_chart("No raw test data")
    _chart_prepare_mpl()
    fig, ax = plt.subplots(figsize=(5.8, 3.8))
    names = [_chart_label(name) for _, name in fields]
    bars = ax.bar(range(len(names)), values, color=["#8b5cf6", "#06b6d4", "#f59e0b"], width=0.62)
    for index, bar in enumerate(bars):
        ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 2, f"{values[index]:.1f}%", ha="center", fontsize=8, color="#475569")
    ax.set_xticks(range(len(names)))
    ax.set_xticklabels(names, fontsize=9)
    ax.set_ylim(0, 108)
    ax.yaxis.set_major_formatter(lambda value, _position: f"{value:.0f}%")
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.12, right=0.98, top=0.9, bottom=0.2)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_arabic_class_metric_chart(class_breakdown: List[Dict[str, Any]], field: str, lang: str = "en") -> io.BytesIO:
    if not class_breakdown:
        return _analytics_empty_chart("No class data")
    _chart_prepare_mpl()
    names = [_chart_label(row.get("class_name") or "?") for row in class_breakdown]
    values = [float(row.get(field) or 0) for row in class_breakdown]
    fig, ax = plt.subplots(figsize=(5.8, 3.8))
    bars = ax.bar(range(len(names)), values, color="#06b6d4" if field == "average_total" else "#22c55e", width=0.62)
    for index, bar in enumerate(bars):
        suffix = "%" if field == "completion_percentage" else ""
        ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 2, f"{values[index]:.1f}{suffix}", ha="center", fontsize=8, color="#475569")
    ax.set_xticks(range(len(names)))
    rotation = 28 if len(names) > 4 or any(_has_arabic(name) for name in names) else 0
    ax.set_xticklabels(names, fontsize=8, rotation=rotation, ha="right" if rotation else "center")
    ax.set_ylim(0, 108)
    if field == "completion_percentage":
        ax.yaxis.set_major_formatter(lambda value, _position: f"{value:.0f}%")
    ax.yaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.1, right=0.98, top=0.9, bottom=0.28 if rotation else 0.18)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


def create_arabic_student_totals_chart(students: List[Dict[str, Any]], lang: str = "en") -> io.BytesIO:
    scored = sorted(
        [row for row in students if row.get("quarter_total") is not None],
        key=lambda row: float(row.get("quarter_total") or 0),
        reverse=True,
    )[:12]
    if not scored:
        return _analytics_empty_chart("No student totals")
    _chart_prepare_mpl()
    names = [_chart_label(row.get("full_name") or "?", max_len=28) for row in reversed(scored)]
    values = [float(row.get("quarter_total") or 0) for row in reversed(scored)]
    fig, ax = plt.subplots(figsize=(7.6, 4.8))
    bars = ax.barh(range(len(names)), values, color="#0ea5e9", height=0.62)
    for index, bar in enumerate(bars):
        ax.text(min(bar.get_width() + 1.2, 98), bar.get_y() + bar.get_height() / 2, f"{values[index]:.1f}", va="center", fontsize=8, color="#475569")
    ax.set_yticks(range(len(names)))
    ax.set_yticklabels(names, fontsize=8)
    ax.set_xlim(0, 105)
    ax.xaxis.grid(True, linestyle="--", color=BOARD_ANALYTICS["grid"], linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    buf = io.BytesIO()
    fig.subplots_adjust(left=0.34, right=0.98, top=0.94, bottom=0.12)
    plt.savefig(buf, format="png", dpi=PDF_EXPORT_CHART_DPI, facecolor="white", bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)
    buf.seek(0)
    return buf


PDF_REPORT_PRIMARY_HEX = "#8B2BEC"
PDF_REPORT_ORG_NAME = "Al Anjal School Follow-up Record"


def _pdf_footer_canvas(lang: str = "en"):
    """Page footer: page number, org name, generation timestamp."""

    def _draw(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#94a3b8"))
        page_num = canvas.getPageNumber()
        ts = datetime.now(REPORT_TIMEZONE).strftime("%Y-%m-%d %H:%M")
        width, _ = A4
        canvas.drawString(28, 18, f"Page {page_num}")
        canvas.drawCentredString(width / 2, 18, PDF_REPORT_ORG_NAME)
        canvas.drawRightString(width - 28, 18, ts)
        canvas.restoreState()

    return _draw


def _pdf_cover_band() -> Table:
    band = Table([[""]], colWidths=[530], rowHeights=[10])
    band.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(PDF_REPORT_PRIMARY_HEX)),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return band


def _pdf_cover_meta_table(meta_rows: List[Tuple[str, str]], lang: str = "en") -> Table:
    style = ParagraphStyle(
        name="PdfCoverMetaCell",
        fontSize=8.5,
        leading=12,
        textColor=colors.HexColor("#334155"),
        alignment=2 if _normalize_lang(lang) == "ar" else 0,
    )
    cells: List[Paragraph] = []
    for key, value in meta_rows[:4]:
        key_esc = _pdf_paragraph_text(key, bold=True)
        value_esc = _pdf_paragraph_text(value if value not in (None, "") else "-")
        cells.append(Paragraph(f"<font color='#64748b'>{key_esc}</font><br/>{value_esc}", style))
    while len(cells) < 4:
        cells.append(Paragraph("-", style))
    tbl = Table([cells[:2], cells[2:4]], colWidths=[265, 265], hAlign="LEFT")
    tbl.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#e2e8f0")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    return tbl


def _pdf_clamp_text(value: Any, max_chars: int = 220) -> str:
    text = str(value or "").strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0].strip()
    return f"{cut or text[:max_chars].strip()}..."


def _pdf_kpi_cards_table(cards: List[Tuple[str, str]], lang: str = "en") -> Table:
    try:
        from pdf_report_engine import pdf_kpi_cards
        return pdf_kpi_cards(cards, lang)
    except Exception:
        pass
    kpi_style = ParagraphStyle(
        name="PdfKpiCell",
        fontSize=10,
        leading=16,
        textColor=colors.HexColor("#0f172a"),
    )
    padded = list(cards) + [("", "—")] * 3
    cells = []
    for label, value in padded[:3]:
        label_esc = _pdf_paragraph_text(label)
        value_esc = _pdf_paragraph_text(value if value not in (None, "") else "—", bold=True)
        cells.append(
            Paragraph(
                f"<font size='8' color='#64748b'>{label_esc}</font><br/>"
                f"<b><font size='13' color='{PDF_REPORT_PRIMARY_HEX}'>{value_esc}</font></b>",
                kpi_style,
            )
        )
    tbl = Table([cells], colWidths=[176, 176, 176], hAlign="LEFT")
    tbl.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#e2e8f0")),
                ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#e2e8f0")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    return tbl


def _build_pdf_premium_intro(
    elements: List[Any],
    *,
    report_title: str,
    scope_line: str,
    term_line: str,
    meta_rows: List[Tuple[str, str]],
    kpi_cards: List[Tuple[str, str]],
    insight_triplet: List[Tuple[str, str]],
    insights: Optional[Dict[str, str]],
    lang: str,
) -> None:
    """Premium cover, executive summary, KPI rows, insight cards, and recommendations."""
    from pdf_report_engine import (
        pdf_cover_header,
        pdf_executive_summary,
        pdf_insight_cards,
        pdf_kpi_section,
        pdf_recommendations_block,
        resolve_logo_path,
    )

    generated_on = datetime.now(REPORT_TIMEZONE).strftime("%Y-%m-%d %H:%M")
    elements.extend(
        pdf_cover_header(
            report_title=report_title,
            org_name=PDF_REPORT_ORG_NAME,
            scope_line=scope_line,
            term_line=term_line,
            generated_on=generated_on,
            meta_rows=meta_rows,
            lang=lang,
            logo_path=resolve_logo_path(),
        )
    )
    pdf_executive_summary(elements, insights, lang)
    elements.extend(pdf_kpi_section(kpi_cards, lang))
    elements.append(Spacer(1, 10))
    elements.append(pdf_insight_cards(insight_triplet, lang))
    elements.append(Spacer(1, 10))
    pdf_recommendations_block(elements, insights, lang)


def _pdf_engine_styled_table(
    data: List[List[Any]],
    lang: str,
    col_widths: Optional[List[int]] = None,
    repeat_header: bool = True,
) -> Table:
    from pdf_report_engine import pdf_styled_table
    return pdf_styled_table(data, lang, col_widths, repeat_header)


def _pdf_engine_footer(lang: str, report_label: str = "Analytics Report"):
    from pdf_report_engine import pdf_footer_draw
    return pdf_footer_draw(lang, report_label)


def _pdf_engine_section_style(lang: str) -> ParagraphStyle:
    from pdf_report_engine import pdf_paragraph_styles
    return pdf_paragraph_styles(lang)["section"]


def _pdf_engine_section_heading(title: str, lang: str, subtitle: str = "") -> Table:
    from pdf_report_engine import pdf_section_heading
    return pdf_section_heading(title, lang, subtitle)


def _pdf_engine_empty_state(lang: str, message: Optional[str] = None) -> Table:
    from pdf_report_engine import pdf_empty_state
    return pdf_empty_state(
        message or _tr("No meaningful data is available for this section.", lang), lang
    )


def _pdf_append_executive_summary(
    elements: List[Any],
    insights: Optional[Dict[str, str]],
    section_style: ParagraphStyle,
    body_style: ParagraphStyle,
    lang: str,
) -> None:
    insights = insights or {}
    snippets: List[str] = []
    for key, label_key in [
        ("analysis_strengths", "Strengths"),
        ("analysis_performance", "Student Performance"),
        ("analysis_standout_data", "Standout Data"),
    ]:
        text = _pdf_clamp_text((insights.get(key) or "").strip(), max_chars=340)
        if text:
            snippets.append(
                f"<b>{_tr(label_key, lang)}:</b> {_pdf_paragraph_text(text)}"
            )
    if not snippets:
        return
    elements.append(Paragraph(_pdf_paragraph_text(_tr("Executive Summary", lang), bold=True), section_style))
    elements.append(Paragraph("<br/>".join(snippets), body_style))
    elements.append(Spacer(1, 12))


def _pdf_story_cards_table(stories: List[Tuple[str, str]], lang: str = "en") -> Table:
    code = _normalize_lang(lang)
    heading_style = ParagraphStyle(
        name="PdfStoryHeading",
        fontSize=9,
        leading=12,
        textColor=colors.HexColor(PDF_REPORT_PRIMARY_HEX),
        alignment=2 if code == "ar" else 0,
    )
    body_style = ParagraphStyle(
        name="PdfStoryBody",
        fontSize=8.5,
        leading=12,
        textColor=colors.HexColor("#334155"),
        alignment=2 if code == "ar" else 0,
    )
    cells: List[Paragraph] = []
    for title, text in stories[:3]:
        title_esc = _pdf_paragraph_text(title, bold=True)
        text_esc = _pdf_paragraph_text(_pdf_clamp_text(text if text else "-", max_chars=180))
        cells.append(Paragraph(f"{title_esc}<br/><font color='#475569'>{text_esc}</font>", heading_style))
    while len(cells) < 3:
        cells.append(Paragraph("-", body_style))
    tbl = Table([cells], colWidths=[176, 176, 176], hAlign="LEFT")
    tbl.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#dbeafe")),
                ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#e2e8f0")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#eff6ff")),
                ("LEFTPADDING", (0, 0), (-1, -1), 9),
                ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    return tbl


def _pdf_wrap_card(title: str, content: Any, lang: str = "en", col_width: float = 530) -> Table:
    code = _normalize_lang(lang)
    heading = Paragraph(
        _pdf_paragraph_text(title, bold=True),
        ParagraphStyle(
            name=f"PdfCardHead_{title[:8]}",
            fontSize=9.5,
            leading=12,
            textColor=colors.HexColor(PDF_REPORT_PRIMARY_HEX),
            alignment=2 if code == "ar" else 0,
            spaceAfter=5,
        ),
    )
    body = content if isinstance(content, Table) else Paragraph(
        _pdf_paragraph_text(content),
        ParagraphStyle(
            name=f"PdfCardBody_{title[:8]}",
            fontSize=8.3,
            leading=11.5,
            textColor=colors.HexColor("#334155"),
            alignment=2 if code == "ar" else 0,
        ),
    )
    card = Table([[heading], [body]], colWidths=[col_width], hAlign="LEFT")
    card.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#cbd5e1")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("LEFTPADDING", (0, 0), (-1, -1), 9),
                ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    return card


def _pdf_donut_split_panel(
    title: str,
    subtitle: str,
    chart_image: Optional[io.BytesIO],
    notes: List[str],
    lang: str = "en",
    panel_width: float = 255,
    chart_width: float = 118,
    chart_height: float = 118,
) -> Table:
    """Donut/pie card: legend text left, chart right — no stacked overlap."""
    code = _normalize_lang(lang)
    title_style = ParagraphStyle(
        name=f"PdfDonutTitle_{title[:8]}",
        fontSize=9.5,
        leading=12,
        textColor=colors.HexColor("#0f172a"),
        alignment=2 if code == "ar" else 0,
    )
    sub_style = ParagraphStyle(
        name=f"PdfDonutSub_{title[:8]}",
        fontSize=8,
        leading=11,
        textColor=colors.HexColor("#64748b"),
        alignment=2 if code == "ar" else 0,
    )
    note_style = ParagraphStyle(
        name=f"PdfDonutNote_{title[:8]}",
        fontSize=8,
        leading=12,
        textColor=colors.HexColor("#334155"),
        alignment=2 if code == "ar" else 0,
        wordWrap="CJK",
    )
    gap = 36 if panel_width >= 400 else 18
    text_col_w = max(panel_width - chart_width - gap - 24, 120)
    note_text = "\n".join(f"• {line}" for line in notes if str(line).strip())
    text_cell = Paragraph(_pdf_paragraph_text(note_text or "-"), note_style)
    if chart_image is not None:
        chart_cell = RLImage(chart_image, width=chart_width, height=chart_height)
    else:
        chart_cell = Paragraph(_pdf_paragraph_text(_tr("No Data", lang)), sub_style)
    body = Table([[text_cell, chart_cell]], colWidths=[text_col_w, chart_width], hAlign="LEFT")
    body.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (0, 0), gap),
                ("RIGHTPADDING", (1, 0), (1, 0), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    rows: List[List[Any]] = [
        [Paragraph(_pdf_paragraph_text(title, bold=True), title_style)],
        [Paragraph(_pdf_paragraph_text(subtitle), sub_style)],
        [body],
    ]
    panel = Table(rows, colWidths=[panel_width], hAlign="LEFT")
    panel.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    return panel


def _pdf_chart_panel(
    title: str,
    subtitle: str,
    chart_image: Optional[io.BytesIO],
    *,
    notes: Optional[List[str]] = None,
    lang: str = "en",
    panel_width: float = 255,
    chart_width: float = 228,
    chart_height: float = 160,
) -> Table:
    if notes:
        return _pdf_donut_split_panel(
            title,
            subtitle,
            chart_image,
            notes,
            lang=lang,
            panel_width=panel_width,
            chart_width=min(chart_width, panel_width * 0.48),
            chart_height=min(chart_height, panel_width * 0.48),
        )
    code = _normalize_lang(lang)
    title_style = ParagraphStyle(
        name=f"PdfChartTitle_{title[:8]}",
        fontSize=9.5,
        leading=12,
        textColor=colors.HexColor("#0f172a"),
        alignment=2 if code == "ar" else 0,
    )
    sub_style = ParagraphStyle(
        name=f"PdfChartSub_{title[:8]}",
        fontSize=8,
        leading=11,
        textColor=colors.HexColor("#64748b"),
        alignment=2 if code == "ar" else 0,
    )
    rows: List[List[Any]] = [
        [Paragraph(_pdf_paragraph_text(title, bold=True), title_style)],
        [Paragraph(_pdf_paragraph_text(subtitle), sub_style)],
    ]
    if chart_image is not None:
        rows.append([RLImage(chart_image, width=chart_width, height=chart_height)])
    else:
        rows.append([Paragraph(_pdf_paragraph_text(_tr("No Data", lang)), sub_style)])
    panel = Table(rows, colWidths=[panel_width], hAlign="LEFT")
    panel.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#E2E8F0")),
                ("LINEABOVE", (0, 0), (-1, 0), 2.5, colors.HexColor(PDF_REPORT_PRIMARY_HEX)),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    return panel


def _pdf_side_by_side_panels(left_panel: Table, right_panel: Table) -> Table:
    row = Table(
        [[left_panel, right_panel]],
        colWidths=[261, 261],
        hAlign="LEFT",
    )
    row.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (0, -1), 4),
                ("LEFTPADDING", (1, 0), (1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return row


def format_scope_label(scope: Any) -> str:
    if isinstance(scope, int):
        return f"Grade {scope}"
    return str(scope)


def generate_report_pdf(
    report: Dict[str, Any],
    scope: Any,
    insights: Optional[Dict[str, str]] = None,
    lang: str = "en",
) -> bytes:
    lang = _normalize_lang(lang)
    def _fmt(value: Any, suffix: str = "") -> str:
        if value is None or value == "":
            return "-"
        return f"{value}{suffix}"

    def _styled_table(data: List[List[Any]], col_widths: Optional[List[int]] = None, repeat_header: bool = True) -> Table:
        return _pdf_engine_styled_table(data, lang, col_widths, repeat_header)

    buffer = io.BytesIO()
    section_style = _pdf_engine_section_style(lang)

    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=28, rightMargin=28, topMargin=36, bottomMargin=36)
    elements: List[Any] = []
    scope_label = format_scope_label(scope)
    q1 = report.get("quarter1") or {}
    q2 = report.get("quarter2") or {}
    rq = int(report.get("quarter") or 1)
    distribution = report.get("distribution") or []
    dist_approach = next((int(item.get("count") or 0) for item in distribution if str(item.get("level")) == "approach"), 0)
    dist_below = next((int(item.get("count") or 0) for item in distribution if str(item.get("level")) == "below"), 0)
    support_count = len(report.get("students_needing_support") or [])
    term_sub = _pdf_reporting_period_label(report, lang)
    generated_on_text = datetime.now(REPORT_TIMEZONE).strftime("%Y-%m-%d %H:%M")
    insights = insights or {}
    report_title = f"{scope_label} {_tr('Report', lang)}"

    _build_pdf_premium_intro(
        elements,
        report_title=report_title,
        scope_line=scope_label,
        term_line=term_sub,
        meta_rows=[
            (_tr("Scope", lang), scope_label),
            (_tr("Term", lang), term_sub),
            (_tr("Generated on", lang), generated_on_text),
            (_tr("Professional Performance Summary", lang), _tr("Executive Summary", lang)),
        ],
        kpi_cards=[
            (_tr("Total Students", lang), _fmt(report.get("total_students"))),
            (_tr("Average Total Score", lang), _fmt(report.get("avg_total_score"))),
            (_tr("On Level % (focus quarter)", lang), _fmt(report.get("exceeding_rate"), "%")),
            (_tr("Approaching full score", lang), str(dist_approach)),
            (_tr("Below Level", lang), str(dist_below)),
            (_tr("Students Needing Support", lang), str(support_count)),
        ],
        insight_triplet=[
            (_tr("Executive Summary", lang), _pdf_clamp_text(insights.get("analysis_performance") or "-", max_chars=200)),
            (_tr("Top Performers", lang), _tr("Professional Performance Summary", lang)),
            (_tr("Students Needing Support", lang), _pdf_clamp_text(insights.get("analysis_actions") or "-", max_chars=200)),
        ],
        insights=insights,
        lang=lang,
    )
    elements.append(PageBreak())
    elements.append(_pdf_engine_section_heading(_tr("Performance Overview", lang), lang, term_sub))
    elements.append(Spacer(1, 8))
    focus_q = q1 if rq == 1 else q2
    summary_data = [
        [_tr("Metric", lang), _tr("Value", lang)],
        [_tr("Scope", lang), scope_label],
        [_tr("Term", lang), _pdf_reporting_period_label(report, lang)],
        [_tr("Total Students", lang), _fmt(report.get("total_students"))],
        [_tr("Average Total Score", lang), _fmt(report.get("avg_total_score"))],
        [_tr("On Level % (focus quarter)", lang), _fmt(report.get("exceeding_rate"), "%")],
        [_tr("Avg quarter total (focus)", lang), _fmt(focus_q.get("avg_total"))],
        [_tr("Students with data (focus)", lang), _fmt(focus_q.get("total_with_data"))],
    ]
    elements.append(_pdf_wrap_card(_tr("Summary metrics", lang), _styled_table(summary_data, col_widths=[210, 320]), lang))
    elements.append(Spacer(1, 10))

    elements.append(Paragraph(_pdf_paragraph_text(_tr("Performance distribution (focus quarter)", lang), bold=True), section_style))
    distribution = report.get("distribution") or []
    dist_rows = [[_tr("Level", lang), _tr("Count", lang)]]
    for item in distribution:
        dist_rows.append([str(item.get("level", "")).replace("_", " ").title(), _fmt(item.get("count"))])
    if len(dist_rows) > 1:
        elements.append(_pdf_wrap_card(_tr("Performance distribution (focus quarter)", lang), _styled_table(dist_rows, col_widths=[260, 270]), lang))
    else:
        elements.append(_pdf_engine_empty_state(lang))
    elements.append(Spacer(1, 8))

    class_breakdown = report.get("class_breakdown", []) or []
    chart_cells: List[Any] = []
    if sum(int(item.get("count") or 0) for item in distribution) > 0:
        chart_cells.append(RLImage(create_distribution_chart(distribution), width=250, height=200))
    if any(int(item.get("student_count") or 0) > 0 for item in class_breakdown):
        chart_cells.append(RLImage(create_class_breakdown_chart(class_breakdown), width=250, height=190))
    if chart_cells:
        widths = [530 / len(chart_cells)] * len(chart_cells)
        chart_table = Table([chart_cells], colWidths=widths, hAlign="LEFT")
        chart_table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        elements.append(_pdf_wrap_card(_tr("Visual dashboard", lang), chart_table, lang))
    else:
        elements.append(_pdf_engine_empty_state(lang))
    elements.append(Spacer(1, 10))

    class_table_data = [[_tr("Class", lang), _tr("Students", lang)]]
    for item in class_breakdown:
        class_table_data.append([_fmt(item.get("class_name")), _fmt(item.get("student_count"))])
    if len(class_table_data) > 1:
        class_flowable = _styled_table(class_table_data, col_widths=[350, 180])
    else:
        class_flowable = _pdf_engine_empty_state(lang)
    elements.append(KeepTogether([
        Paragraph(_pdf_paragraph_text(_tr("Class breakdown", lang), bold=True), section_style),
        class_flowable,
    ]))
    top_performers = report.get("top_performers", []) or []
    elements.append(Spacer(1, 12))
    elements.append(_pdf_engine_section_heading(_tr("Detailed Analysis", lang), lang, term_sub))
    elements.append(Spacer(1, 8))
    elements.append(Paragraph(_pdf_paragraph_text(_tr("Top Performers", lang), bold=True), section_style))
    top_table_data = [[
        _tr("Student", lang), _tr("Class", lang), _tr("Quarter total (50)", lang),
        _tr("Total", lang), _tr("Marks breakdown", lang), _tr("Strengths", lang),
    ]]
    for student in top_performers:
        strengths = ", ".join(student.get("strengths") or []) or "-"
        breakdown = _focus_component_summary_text(student, int(report.get("semester", 1)), rq, lang)
        top_table_data.append(
            [
                _fmt(student.get("full_name")),
                _fmt(student.get("class_name")),
                _fmt(_pdf_focus_quarter_total(student, rq)),
                _fmt(student.get("total_score_normalized")),
                breakdown,
                strengths,
            ]
        )
    if len(top_table_data) == 1:
        top_table_data.append(["-", "-", "-", "-", "-", "-"])
    elements.append(_styled_table(top_table_data, col_widths=[110, 52, 48, 42, 165, 115]))
    elements.append(Spacer(1, 10))

    support_students = report.get("students_needing_support", []) or []
    elements.append(Paragraph(_pdf_paragraph_text(_tr("Students Needing Support", lang), bold=True), section_style))
    support_table_data = [[
        _tr("Student", lang), _tr("Class", lang), _tr("Quarter total (50)", lang),
        _tr("Performance", lang), _tr("Marks breakdown", lang), _tr("Areas to Improve", lang),
    ]]
    for student in support_students:
        weak_areas = ", ".join(student.get("weak_areas") or []) or "-"
        breakdown = _focus_component_summary_text(student, int(report.get("semester", 1)), rq, lang)
        support_table_data.append(
            [
                _fmt(student.get("full_name")),
                _fmt(student.get("class_name")),
                _fmt(_pdf_focus_quarter_total(student, rq)),
                _fmt(student.get("performance_label") or student.get("performance_level")),
                breakdown,
                weak_areas,
            ]
        )
    if len(support_table_data) == 1:
        support_table_data.append(["-", "-", "-", "-", "-", "-"])
    elements.append(_styled_table(support_table_data, col_widths=[110, 52, 48, 60, 140, 117]))

    insight_rows = [
        [_tr("Insight", lang), _tr("Details", lang)],
        [_tr("Strengths", lang), _pdf_clamp_text((insights.get("analysis_strengths") or "").strip() or "-", max_chars=320)],
        [_tr("Weaknesses", lang), _pdf_clamp_text((insights.get("analysis_weaknesses") or "").strip() or "-", max_chars=320)],
        [_tr("Student Performance", lang), _pdf_clamp_text((insights.get("analysis_performance") or "").strip() or "-", max_chars=320)],
        [_tr("Standout Data", lang), _pdf_clamp_text((insights.get("analysis_standout_data") or "").strip() or "-", max_chars=320)],
        [_tr("Recommended Actions", lang), _pdf_clamp_text((insights.get("analysis_actions") or "").strip() or "-", max_chars=320)],
        [_tr("Recommendations", lang), _pdf_clamp_text((insights.get("analysis_recommendations") or "").strip() or "-", max_chars=320)],
    ]
    elements.append(Spacer(1, 10))
    elements.append(Paragraph(_pdf_paragraph_text(_tr("Key Insights", lang), bold=True), section_style))
    elements.append(_styled_table(insight_rows, col_widths=[130, 380], repeat_header=True))

    doc.build(elements, onFirstPage=_pdf_engine_footer(lang, report_title), onLaterPages=_pdf_engine_footer(lang, report_title))
    pdf_value = buffer.getvalue()
    buffer.close()
    return pdf_value


def generate_analytics_dashboard_pdf(
    report: Dict[str, Any],
    scope: Any,
    overview: Dict[str, Any],
    class_summaries: List[Dict[str, Any]],
    selected_grade_labels: Optional[List[str]] = None,
    insights: Optional[Dict[str, str]] = None,
    lang: str = "en",
) -> bytes:
    """
    PDF for Analytics export: four dashboard charts (same palette as the web Visual Board),
    then the same metric tables as the standard report (without legacy pie/enrollment charts).
    """
    lang = _normalize_lang(lang)
    def _fmt(value: Any, suffix: str = "") -> str:
        if value is None or value == "":
            return "-"
        return f"{value}{suffix}"

    def _styled_table(data: List[List[Any]], col_widths: Optional[List[int]] = None, repeat_header: bool = True) -> Table:
        return _pdf_engine_styled_table(data, lang, col_widths, repeat_header)

    buffer = io.BytesIO()
    section_style = _pdf_engine_section_style(lang)

    scope_label = format_scope_label(scope)
    qn = overview.get("quarter") or 1
    q1o = overview.get("quarter1") or {}
    q2o = overview.get("quarter2") or {}
    selected_dist = list((q1o.get("distribution") if qn == 1 else q2o.get("distribution")) or [])
    selected_student = overview.get("selected_student") or {}
    is_student_scope = bool(selected_student)
    sem_o = int(overview.get("semester") or 1)
    qn_o = int(overview.get("quarter") or 1)
    focus_total = _pdf_focus_quarter_total(selected_student, qn_o) if is_student_scope else None
    has_student_data = is_student_scope and focus_total is not None
    has_class_data = any(item.get("avg_total_score") is not None for item in class_summaries)
    has_distribution = sum(int(item.get("count") or 0) for item in selected_dist) > 0
    has_scored_distribution = sum(
        int(item.get("count") or 0)
        for item in selected_dist
        if str(item.get("level")) != "no_data"
    ) > 0
    if is_student_scope:
        bar_buf = create_component_breakdown_bar_chart(selected_student, sem_o, qn_o, lang) if has_student_data else None
        donut_buf = create_component_breakdown_donut(selected_student, sem_o, qn_o, lang) if has_student_data else None
    else:
        bar_buf = create_analytics_class_avg_bar_chart(class_summaries) if has_class_data else None
        donut_buf = create_analytics_pass_donut(selected_dist) if has_distribution else None
    if is_student_scope:
        line_buf = create_analytics_quarter_focus_bar_chart(
            focus_total,
            (selected_student.get("full_name") or "Student")[:22],
            max_value=50.0,
            label_suffix="/50",
            legend_label="Quarter total (max 50)",
        ) if has_student_data else None
        area_buf = create_component_breakdown_area_chart(selected_student, sem_o, qn_o, lang) if has_student_data else None
    else:
        focus_rate = (q1o if qn_o == 1 else q2o).get("on_level_rate")
        line_buf = create_analytics_quarter_focus_bar_chart(
            focus_rate,
            _pdf_term_short_label({"semester": sem_o, "quarter": qn_o}),
        ) if focus_rate is not None and has_scored_distribution else None
        area_buf = (
            create_analytics_class_area_chart(class_summaries)
            if sum(item.get("avg_total_score") is not None for item in class_summaries) >= 2 else None
        )

    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=28, rightMargin=28, topMargin=36, bottomMargin=36)
    elements: List[Any] = []

    grade_labels = [str(label).strip() for label in (selected_grade_labels or []) if str(label).strip()]
    grade_subtitle = ", ".join(grade_labels) if grade_labels else scope_label
    term_subtitle = _pdf_reporting_period_label(report, lang)

    on_level_count = next((int(item.get("count") or 0) for item in selected_dist if str(item.get("level")) == "on_level"), 0)
    approach_count = next((int(item.get("count") or 0) for item in selected_dist if str(item.get("level")) == "approach"), 0)
    below_count = next((int(item.get("count") or 0) for item in selected_dist if str(item.get("level")) == "below"), 0)
    support_count = len(report.get("students_needing_support") or [])
    generated_on_text = datetime.now(REPORT_TIMEZONE).strftime("%Y-%m-%d %H:%M")
    insights = insights or {}

    # Product requirement: keep this title exact in exports.
    _build_pdf_premium_intro(
        elements,
        report_title=_tr("Analytics Report", lang),
        scope_line=grade_subtitle,
        term_line=term_subtitle,
        meta_rows=[
            (_tr("Scope", lang), scope_label),
            (_tr("Term", lang), term_subtitle),
            (_tr("Generated on", lang), generated_on_text),
            (_tr("Professional Performance Summary", lang), _tr("Visual dashboard", lang)),
        ],
        kpi_cards=[
            (_tr("Total Students", lang), _fmt(report.get("total_students"))),
            (_tr("Average Total Score", lang), _fmt(report.get("avg_total_score"))),
            (_tr("On Level % (focus quarter)", lang), _fmt(report.get("exceeding_rate"), "%")),
            (_tr("Approaching full score", lang), str(approach_count)),
            (_tr("Below Level", lang), str(below_count)),
            (_tr("Students Needing Support", lang), str(support_count)),
        ],
        insight_triplet=[
            (_tr("Strengths", lang), _pdf_clamp_text(insights.get("analysis_strengths") or "-", max_chars=200)),
            (_tr("Key Insights", lang), _pdf_clamp_text(insights.get("analysis_standout_data") or "-", max_chars=200)),
            (_tr("Student Performance", lang), _pdf_clamp_text(insights.get("analysis_performance") or "-", max_chars=200)),
        ],
        insights=insights,
        lang=lang,
    )
    elements.append(PageBreak())
    elements.append(_pdf_engine_section_heading(_tr("Performance Overview", lang), lang, term_subtitle))
    elements.append(Spacer(1, 8))
    no_data_count = next((int(item.get("count") or 0) for item in selected_dist if str(item.get("level")) == "no_data"), 0)
    levels_notes = [
        f"{_tr('On Level', lang)}: {on_level_count}",
        f"{_tr('Approaching full score', lang)}: {approach_count}",
        f"{_tr('Below Level', lang)}: {below_count}",
        f"{_tr('No Data', lang)}: {no_data_count}",
    ]
    if is_student_scope:
        donut_notes = [
            f"{label}: {_fmt(selected_student.get(key))}"
            for label, key in _focus_component_column_defs(sem_o, qn_o, lang)
        ]
        donut_title = _tr("Marks breakdown", lang)
        donut_subtitle = _tr("Student component profile", lang)
    else:
        donut_notes = levels_notes
        donut_title = _tr("Performance levels", lang)
        donut_subtitle = _tr("Distribution for selected term", lang)
    chart_panels: List[Any] = []
    if bar_buf is not None:
        chart_panels.append(_pdf_chart_panel(
            _tr("Average score by class", lang) if not is_student_scope else _tr("Marks breakdown", lang),
            _tr("Class mean total for the selected term", lang) if not is_student_scope else _tr("Student component profile", lang),
            bar_buf,
            lang=lang,
        ))
    if line_buf is not None:
        chart_panels.append(_pdf_chart_panel(
            _tr("On-level rate (selected quarter)", lang) if not is_student_scope else _tr("Quarter total achievement", lang),
            _tr("Cohort on-level percent for selected term", lang) if not is_student_scope else _tr("Quarter total out of 50", lang),
            line_buf,
            lang=lang,
        ))
    if len(chart_panels) == 2:
        elements.append(_pdf_side_by_side_panels(chart_panels[0], chart_panels[1]))
    elif chart_panels:
        elements.append(chart_panels[0])
    if donut_buf is not None:
        if chart_panels:
            elements.append(Spacer(1, 10))
        elements.append(_pdf_donut_split_panel(
            donut_title, donut_subtitle, donut_buf, donut_notes, lang=lang,
            panel_width=530, chart_width=220, chart_height=200,
        ))
    if area_buf is not None:
        if chart_panels or donut_buf is not None:
            elements.append(Spacer(1, 10))
        elements.append(_pdf_chart_panel(
            _tr("Class averages profile", lang) if not is_student_scope else _tr("Student marks profile", lang),
            _tr("How averages spread across groups", lang), area_buf, lang=lang,
            panel_width=530, chart_width=500, chart_height=150,
        ))
    if not chart_panels and donut_buf is None and area_buf is None:
        elements.append(_pdf_engine_empty_state(lang))
    elements.append(Spacer(1, 14))

    q1 = report.get("quarter1") or {}
    q2 = report.get("quarter2") or {}
    rq = int(report.get("quarter") or 1)
    focus_q = q1 if rq == 1 else q2
    summary_data = [
        [_tr("Metric", lang), _tr("Value", lang)],
        [_tr("Scope", lang), scope_label],
        [_tr("Term", lang), _pdf_reporting_period_label(report, lang)],
        [_tr("Total Students", lang), _fmt(report.get("total_students"))],
        [_tr("Average Total Score", lang), _fmt(report.get("avg_total_score"))],
        [_tr("On Level % (focus quarter)", lang), _fmt(report.get("exceeding_rate"), "%")],
        [_tr("Avg quarter total (focus)", lang), _fmt(focus_q.get("avg_total"))],
        [_tr("Students with data (focus)", lang), _fmt(focus_q.get("total_with_data"))],
    ]
    elements.append(
        KeepTogether(
            [
                Paragraph(_pdf_paragraph_text(_tr("Summary metrics", lang), bold=True), section_style),
                _pdf_wrap_card(_tr("Summary metrics", lang), _styled_table(summary_data, col_widths=[210, 320]), lang),
            ]
        )
    )
    elements.append(Spacer(1, 10))

    elements.append(Paragraph(_pdf_paragraph_text(_tr("Performance distribution (focus quarter)", lang), bold=True), section_style))
    distribution = report.get("distribution") or []
    dist_rows = [[_tr("Level", lang), _tr("Count", lang)]]
    for item in distribution:
        dist_rows.append([str(item.get("level", "")).replace("_", " ").title(), _fmt(item.get("count"))])
    if len(dist_rows) == 1:
        dist_rows.append([_tr("No Data", lang), "0"])
    elements.append(_pdf_wrap_card(_tr("Performance distribution (focus quarter)", lang), _styled_table(dist_rows, col_widths=[260, 270]), lang))
    elements.append(Spacer(1, 10))

    class_breakdown = report.get("class_breakdown", []) or []
    class_table_data = [[_tr("Class", lang), _tr("Students", lang)]]
    for item in class_breakdown:
        class_table_data.append([_fmt(item.get("class_name")), _fmt(item.get("student_count"))])
    if len(class_table_data) == 1:
        class_table_data.append(["-", "0"])
    elements.append(KeepTogether([
        Paragraph(_pdf_paragraph_text(_tr("Class breakdown", lang), bold=True), section_style),
        _styled_table(class_table_data, col_widths=[350, 180]),
    ]))
    top_performers = report.get("top_performers", []) or []
    support_students = report.get("students_needing_support", []) or []
    has_insights = any(str(value or "").strip() for value in insights.values())
    if top_performers or support_students or has_insights:
        elements.append(Spacer(1, 12))
        elements.append(_pdf_engine_section_heading(_tr("Detailed Analysis", lang), lang, term_subtitle))
        elements.append(Spacer(1, 8))
    top_table_data = [[
        _tr("Student", lang), _tr("Class", lang), _tr("Quarter total (50)", lang),
        _tr("Total", lang), _tr("Marks breakdown", lang), _tr("Strengths", lang),
    ]]
    for student in top_performers:
        strengths = ", ".join(student.get("strengths") or []) or "-"
        breakdown = _focus_component_summary_text(student, int(report.get("semester", 1)), rq, lang)
        top_table_data.append(
            [
                _fmt(student.get("full_name")),
                _fmt(student.get("class_name")),
                _fmt(_pdf_focus_quarter_total(student, rq)),
                _fmt(student.get("total_score_normalized")),
                breakdown,
                strengths,
            ]
        )
    if top_performers:
        elements.append(Paragraph(_pdf_paragraph_text(_tr("Top Performers", lang), bold=True), section_style))
        elements.append(_styled_table(top_table_data, col_widths=[110, 52, 48, 42, 165, 115]))
        elements.append(Spacer(1, 10))

    support_table_data = [[
        _tr("Student", lang), _tr("Class", lang), _tr("Quarter total (50)", lang),
        _tr("Performance", lang), _tr("Marks breakdown", lang), _tr("Areas to Improve", lang),
    ]]
    for student in support_students:
        weak_areas = ", ".join(student.get("weak_areas") or []) or "-"
        breakdown = _focus_component_summary_text(student, int(report.get("semester", 1)), rq, lang)
        support_table_data.append(
            [
                _fmt(student.get("full_name")),
                _fmt(student.get("class_name")),
                _fmt(_pdf_focus_quarter_total(student, rq)),
                _fmt(student.get("performance_label") or student.get("performance_level")),
                breakdown,
                weak_areas,
            ]
        )
    if support_students:
        elements.append(Paragraph(_pdf_paragraph_text(_tr("Students Needing Support", lang), bold=True), section_style))
        elements.append(_styled_table(support_table_data, col_widths=[110, 52, 48, 60, 140, 117]))

    insight_rows = [
        [_tr("Insight", lang), _tr("Details", lang)],
        [_tr("Strengths", lang), _pdf_clamp_text((insights.get("analysis_strengths") or "").strip() or "-", max_chars=320)],
        [_tr("Weaknesses", lang), _pdf_clamp_text((insights.get("analysis_weaknesses") or "").strip() or "-", max_chars=320)],
        [_tr("Student Performance", lang), _pdf_clamp_text((insights.get("analysis_performance") or "").strip() or "-", max_chars=320)],
        [_tr("Standout Data", lang), _pdf_clamp_text((insights.get("analysis_standout_data") or "").strip() or "-", max_chars=320)],
        [_tr("Recommended Actions", lang), _pdf_clamp_text((insights.get("analysis_actions") or "").strip() or "-", max_chars=320)],
        [_tr("Recommendations", lang), _pdf_clamp_text((insights.get("analysis_recommendations") or "").strip() or "-", max_chars=320)],
    ]
    if has_insights:
        elements.append(Spacer(1, 10))
        elements.append(Paragraph(_pdf_paragraph_text(_tr("Key Insights", lang), bold=True), section_style))
        elements.append(_styled_table(insight_rows, col_widths=[130, 380], repeat_header=True))

    doc.build(elements, onFirstPage=_pdf_engine_footer(lang, _tr("Analytics Report", lang)), onLaterPages=_pdf_engine_footer(lang, _tr("Analytics Report", lang)))
    pdf_value = buffer.getvalue()
    buffer.close()
    return pdf_value


def generate_reports_dashboard_pdf(
    report: Dict[str, Any],
    scope: Any,
    insights: Optional[Dict[str, str]] = None,
    report_type: str = "full",
    lang: str = "en",
) -> bytes:
    """
    PDF for Reports page export: four Visual Board charts (enrollment bars/area, donut, quarter line)
    using the same BOARD palette as the web, then the same metric tables as the standard grade report.

    report_type: \"full\" = all charts, student tables, and key insights. \"summary\" = headline metrics,
    enrollment + performance donut, distribution and class counts only (no per-student tables or insights).
    """
    is_summary = str(report_type or "full").lower() == "summary"
    lang = _normalize_lang(lang)
    def _fmt(value: Any, suffix: str = "") -> str:
        if value is None or value == "":
            return "-"
        return f"{value}{suffix}"

    def _styled_table(data: List[List[Any]], col_widths: Optional[List[int]] = None, repeat_header: bool = True) -> Table:
        return _pdf_engine_styled_table(data, lang, col_widths, repeat_header)

    buffer = io.BytesIO()
    section_style = _pdf_engine_section_style(lang)

    scope_label = format_scope_label(scope)
    sem = int(report.get("semester") or 1)
    qn = int(report.get("quarter") or 1)
    class_breakdown = report.get("class_breakdown", []) or []
    distribution = report.get("distribution") or []
    q1 = report.get("quarter1") or {}
    q2 = report.get("quarter2") or {}
    selected_student = report.get("selected_student") or {}
    is_student_scope = bool(selected_student)

    has_class_data = any(int(item.get("student_count") or 0) > 0 for item in class_breakdown)
    has_distribution = sum(int(item.get("count") or 0) for item in distribution) > 0
    has_scored_distribution = sum(
        int(item.get("count") or 0)
        for item in distribution
        if str(item.get("level")) != "no_data"
    ) > 0
    has_focus_rate = report.get("exceeding_rate") is not None and has_scored_distribution
    has_class_profile = sum(int(item.get("student_count") or 0) > 0 for item in class_breakdown) >= 2
    bar_buf = create_reports_enrollment_bar_chart(class_breakdown) if has_class_data else None
    donut_buf = create_analytics_pass_donut(distribution) if has_distribution else None
    line_buf = (
        create_analytics_quarter_focus_bar_chart(report.get("exceeding_rate"), _pdf_term_short_label(report))
        if not is_summary and has_focus_rate else None
    )
    area_buf = (
        create_reports_enrollment_area_chart(class_breakdown)
        if not is_summary and has_class_profile else None
    )

    term_sub = _pdf_reporting_period_label(report, lang)

    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=28, rightMargin=28, topMargin=36, bottomMargin=36)
    elements: List[Any] = []

    reports_title_key = "Report"  # "Reports" is rare in our label dict; reuse "Report".
    reports_title_text = _tr(reports_title_key, lang)
    if is_summary:
        reports_title_text = f"{reports_title_text} ({_tr('Summary metrics', lang)})"
    rq = qn
    focus_q = q1 if rq == 1 else q2
    dist_on_level = next((int(item.get("count") or 0) for item in distribution if str(item.get("level")) == "on_level"), 0)
    dist_approach = next((int(item.get("count") or 0) for item in distribution if str(item.get("level")) == "approach"), 0)
    dist_below = next((int(item.get("count") or 0) for item in distribution if str(item.get("level")) == "below"), 0)
    support_count = len(report.get("students_needing_support") or [])
    generated_on_text = datetime.now(REPORT_TIMEZONE).strftime("%Y-%m-%d %H:%M")
    insights = insights or {}

    _build_pdf_premium_intro(
        elements,
        report_title=reports_title_text,
        scope_line=scope_label,
        term_line=term_sub,
        meta_rows=[
            (_tr("Scope", lang), scope_label),
            (_tr("Term", lang), term_sub),
            (_tr("Generated on", lang), generated_on_text),
            (_tr("Report", lang), reports_title_text),
        ],
        kpi_cards=[
            (_tr("Total Students", lang), _fmt(report.get("total_students"))),
            (_tr("Average Total Score", lang), _fmt(report.get("avg_total_score"))),
            (_tr("On Level % (focus quarter)", lang), _fmt(report.get("exceeding_rate"), "%")),
            (_tr("Approaching full score", lang), str(dist_approach)),
            (_tr("Below Level", lang), str(dist_below)),
            (_tr("Students Needing Support", lang), str(support_count)),
        ],
        insight_triplet=[
            (_tr("Executive Summary", lang), _pdf_clamp_text(insights.get("analysis_strengths") or "-", max_chars=200)),
            (_tr("Key Insights", lang), _pdf_clamp_text(insights.get("analysis_standout_data") or "-", max_chars=200)),
            (_tr("Recommendations", lang), _pdf_clamp_text(insights.get("analysis_recommendations") or "-", max_chars=200)),
        ],
        insights=insights,
        lang=lang,
    )
    elements.append(PageBreak())
    elements.append(_pdf_engine_section_heading(_tr("Performance Overview", lang), lang, term_sub))
    elements.append(Spacer(1, 8))
    dist_no_data = next((int(item.get("count") or 0) for item in distribution if str(item.get("level")) == "no_data"), 0)
    notes = [
        f"{_tr('On Level', lang)}: {dist_on_level}",
        f"{_tr('Approaching full score', lang)}: {dist_approach}",
        f"{_tr('Below Level', lang)}: {dist_below}",
        f"{_tr('No Data', lang)}: {dist_no_data}",
    ]
    chart_count = 0
    if is_summary and bar_buf is not None:
        elements.append(
            _pdf_chart_panel(
                _tr("Students per class", lang),
                _tr("Enrollment by class section", lang),
                bar_buf,
                lang=lang,
                panel_width=530,
                chart_width=500,
                chart_height=150,
            )
        )
        chart_count += 1
    elif not is_summary and bar_buf is not None and line_buf is not None:
        elements.append(
            _pdf_side_by_side_panels(
                _pdf_chart_panel(
                    _tr("Students per class", lang),
                    _tr("Enrollment by class section", lang),
                    bar_buf,
                    lang=lang,
                ),
                _pdf_chart_panel(
                    _tr("On-level rate (selected quarter)", lang),
                    _tr("Cohort on-level percent for selected term", lang),
                    line_buf,
                    lang=lang,
                ),
            )
        )
        chart_count += 2
    elif not is_summary:
        lone_panel = None
        if bar_buf is not None:
            lone_panel = _pdf_chart_panel(
                _tr("Students per class", lang), _tr("Enrollment by class section", lang),
                bar_buf, lang=lang, panel_width=530, chart_width=500, chart_height=150,
            )
        elif line_buf is not None:
            lone_panel = _pdf_chart_panel(
                _tr("On-level rate (selected quarter)", lang),
                _tr("Cohort on-level percent for selected term", lang),
                line_buf, lang=lang, panel_width=530, chart_width=500, chart_height=150,
            )
        if lone_panel is not None:
            elements.append(lone_panel)
            chart_count += 1
    if donut_buf is not None:
        if chart_count:
            elements.append(Spacer(1, 10))
        elements.append(_pdf_donut_split_panel(
            _tr("Performance levels", lang),
            term_sub,
            donut_buf,
            notes,
            lang=lang,
            panel_width=530,
            chart_width=220,
            chart_height=200,
        ))
        chart_count += 1
    if area_buf is not None:
        if chart_count:
            elements.append(Spacer(1, 10))
        elements.append(
            _pdf_chart_panel(
                _tr("Class averages profile", lang),
                _tr("How averages spread across classes", lang),
                area_buf,
                lang=lang,
                panel_width=530,
                chart_width=500,
                chart_height=150,
            )
        )
        chart_count += 1
    if chart_count == 0:
        elements.append(_pdf_engine_empty_state(lang))
    elements.append(Spacer(1, 14))

    if is_student_scope:
        breakdown_rows = [[_tr("Student", lang), _tr("Class", lang), _tr("Quarter total (50)", lang)] + [label for label, _ in _focus_component_column_defs(sem, qn, lang)]]
        breakdown_rows.append(
            [
                _fmt(selected_student.get("full_name")),
                _fmt(selected_student.get("class_name")),
                _fmt(_pdf_focus_quarter_total(selected_student, qn)),
                *[_fmt(selected_student.get(key)) for _, key in _focus_component_column_defs(sem, qn, lang)],
            ]
        )
        elements.append(Paragraph(_pdf_paragraph_text(_tr("Marks breakdown", lang), bold=True), section_style))
        elements.append(_styled_table(breakdown_rows, col_widths=[100, 70, 62, 58, 58, 70, 60, 60]))
        elements.append(Spacer(1, 10))

    summary_data = [
        [_tr("Metric", lang), _tr("Value", lang)],
        [_tr("Scope", lang), scope_label],
        [_tr("Term", lang), _pdf_reporting_period_label(report, lang)],
        [_tr("Total Students", lang), _fmt(report.get("total_students"))],
        [_tr("Average Total Score", lang), _fmt(report.get("avg_total_score"))],
        [_tr("On Level % (focus quarter)", lang), _fmt(report.get("exceeding_rate"), "%")],
        [_tr("Avg quarter total (focus)", lang), _fmt(focus_q.get("avg_total"))],
        [_tr("Students with data (focus)", lang), _fmt(focus_q.get("total_with_data"))],
    ]
    elements.append(
        KeepTogether(
            [
                Paragraph(_pdf_paragraph_text(_tr("Summary metrics", lang), bold=True), section_style),
                _pdf_wrap_card(_tr("Summary metrics", lang), _styled_table(summary_data, col_widths=[210, 320]), lang),
            ]
        )
    )
    elements.append(Spacer(1, 10))

    elements.append(Paragraph(_pdf_paragraph_text(_tr("Performance distribution (focus quarter)", lang), bold=True), section_style))
    dist_rows = [[_tr("Level", lang), _tr("Count", lang)]]
    for item in distribution:
        dist_rows.append([str(item.get("level", "")).replace("_", " ").title(), _fmt(item.get("count"))])
    if len(dist_rows) == 1:
        dist_rows.append([_tr("No Data", lang), "0"])
    elements.append(_pdf_wrap_card(_tr("Performance distribution (focus quarter)", lang), _styled_table(dist_rows, col_widths=[260, 270]), lang))
    elements.append(Spacer(1, 10))

    class_table_data = [[_tr("Class", lang), _tr("Students", lang)]]
    for item in class_breakdown:
        class_table_data.append([_fmt(item.get("class_name")), _fmt(item.get("student_count"))])
    if len(class_table_data) == 1:
        class_table_data.append(["-", "0"])
    elements.append(KeepTogether([
        Paragraph(_pdf_paragraph_text(_tr("Class breakdown", lang), bold=True), section_style),
        _styled_table(class_table_data, col_widths=[350, 180]),
    ]))

    if not is_summary:
        top_performers = report.get("top_performers", []) or []
        support_students = report.get("students_needing_support", []) or []
        has_insights = any(str(value or "").strip() for value in insights.values())
        if top_performers or support_students or has_insights:
            elements.append(_pdf_engine_section_heading(_tr("Detailed Analysis", lang), lang, term_sub))
            elements.append(Spacer(1, 8))

        top_table_data = [[
            _tr("Student", lang), _tr("Class", lang), _tr("Quarter total (50)", lang),
            _tr("Total", lang), _tr("Marks breakdown", lang), _tr("Strengths", lang),
        ]]
        for student in top_performers:
            strengths = ", ".join(student.get("strengths") or []) or "-"
            breakdown = _focus_component_summary_text(student, int(report.get("semester", 1)), rq, lang)
            top_table_data.append(
                [
                    _fmt(student.get("full_name")),
                    _fmt(student.get("class_name")),
                    _fmt(_pdf_focus_quarter_total(student, rq)),
                    _fmt(student.get("total_score_normalized")),
                    breakdown,
                    strengths,
                ]
            )
        if top_performers:
            elements.append(Paragraph(_pdf_paragraph_text(_tr("Top Performers", lang), bold=True), section_style))
            elements.append(_styled_table(top_table_data, col_widths=[110, 52, 48, 42, 165, 115]))
            elements.append(Spacer(1, 10))

        support_table_data = [[
            _tr("Student", lang), _tr("Class", lang), _tr("Quarter total (50)", lang),
            _tr("Performance", lang), _tr("Marks breakdown", lang), _tr("Areas to Improve", lang),
        ]]
        for student in support_students:
            weak_areas = ", ".join(student.get("weak_areas") or []) or "-"
            breakdown = _focus_component_summary_text(student, int(report.get("semester", 1)), rq, lang)
            support_table_data.append(
                [
                    _fmt(student.get("full_name")),
                    _fmt(student.get("class_name")),
                    _fmt(_pdf_focus_quarter_total(student, rq)),
                    _fmt(student.get("performance_label") or student.get("performance_level")),
                    breakdown,
                    weak_areas,
                ]
            )
        if support_students:
            elements.append(Paragraph(_pdf_paragraph_text(_tr("Students Needing Support", lang), bold=True), section_style))
            elements.append(_styled_table(support_table_data, col_widths=[110, 52, 48, 60, 140, 117]))

        insight_rows = [
            [_tr("Insight", lang), _tr("Details", lang)],
            [_tr("Strengths", lang), _pdf_clamp_text((insights.get("analysis_strengths") or "").strip() or "-", max_chars=320)],
            [_tr("Weaknesses", lang), _pdf_clamp_text((insights.get("analysis_weaknesses") or "").strip() or "-", max_chars=320)],
            [_tr("Student Performance", lang), _pdf_clamp_text((insights.get("analysis_performance") or "").strip() or "-", max_chars=320)],
            [_tr("Standout Data", lang), _pdf_clamp_text((insights.get("analysis_standout_data") or "").strip() or "-", max_chars=320)],
            [_tr("Recommended Actions", lang), _pdf_clamp_text((insights.get("analysis_actions") or "").strip() or "-", max_chars=320)],
            [_tr("Recommendations", lang), _pdf_clamp_text((insights.get("analysis_recommendations") or "").strip() or "-", max_chars=320)],
        ]
        if has_insights:
            elements.append(Spacer(1, 10))
            elements.append(Paragraph(_pdf_paragraph_text(_tr("Key Insights", lang), bold=True), section_style))
            elements.append(_styled_table(insight_rows, col_widths=[130, 380], repeat_header=True))

    doc.build(elements, onFirstPage=_pdf_engine_footer(lang, reports_title_text), onLaterPages=_pdf_engine_footer(lang, reports_title_text))
    pdf_value = buffer.getvalue()
    buffer.close()
    return pdf_value


def generate_report_excel(report: Dict[str, Any], scope: Any, report_type: str = "full", lang: str = "en") -> bytes:
    buffer = io.BytesIO()
    scope_label = format_scope_label(scope)
    sem = int(report.get("semester", 1))
    rq = int(report.get("quarter") or 1)
    lang_code = _normalize_lang(lang)
    is_summary = str(report_type or "full").lower() == "summary"
    component_defs = _focus_component_column_defs(sem, rq, lang_code)
    selected_student = report.get("selected_student") or {}

    def _focus_total(stu: Dict[str, Any]) -> Any:
        return _pdf_focus_quarter_total(stu, rq)

    summary_df = pd.DataFrame([
        {
            "Scope": scope_label,
            "Term": _pdf_term_display_label(sem, rq, lang_code),
            "Total Students": report.get("total_students", 0),
            "Avg Total Score": report.get("avg_total_score"),
            "On-level %": report.get("exceeding_rate"),
        }
    ])
    if is_summary:
        distribution = report.get("distribution") or []
        dist_df = pd.DataFrame(
            [
                {
                    "Level": str(item.get("level", "")).replace("_", " ").title(),
                    "Count": item.get("count"),
                }
                for item in distribution
            ]
        )
        class_breakdown = report.get("class_breakdown", []) or []
        class_df = pd.DataFrame(
            [
                {"Class": item.get("class_name"), "Students": item.get("student_count")}
                for item in class_breakdown
            ]
        )
        with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
            summary_df.to_excel(writer, sheet_name="Overview", index=False)
            dist_df.to_excel(writer, sheet_name="Distribution", index=False)
            class_df.to_excel(writer, sheet_name="Classes", index=False)
            if selected_student:
                selected_df = pd.DataFrame([
                    {
                        "Student": selected_student.get("full_name"),
                        "Class": selected_student.get("class_name"),
                        "Quarter total (50)": _focus_total(selected_student),
                        "Performance": selected_student.get("performance_level_q2") if rq == 2 else selected_student.get("performance_level_q1"),
                        **{label: selected_student.get(key) for label, key in component_defs},
                    }
                ])
                selected_df.to_excel(writer, sheet_name="Selected Student", index=False)
        buffer.seek(0)
        return buffer.getvalue()

    top_df = pd.DataFrame([
        {
            "Student": student.get("full_name"),
            "Class": student.get("class_name"),
            "Quarter total (50)": _focus_total(student),
            "Total Score": student.get("total_score_normalized"),
            "Strengths": ", ".join(student.get("strengths") or []),
            **{label: student.get(key) for label, key in component_defs},
        }
        for student in report.get("top_performers", [])
    ])
    support_df = pd.DataFrame([
        {
            "Student": student.get("full_name"),
            "Class": student.get("class_name"),
            "Quarter total (50)": _focus_total(student),
            "Performance": student.get("performance_label"),
            "Areas to Improve": ", ".join(student.get("weak_areas") or []),
            **{label: student.get(key) for label, key in component_defs},
        }
        for student in report.get("students_needing_support", [])
    ])
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        summary_df.to_excel(writer, sheet_name="Summary", index=False)
        top_df.to_excel(writer, sheet_name="Top Performers", index=False)
        support_df.to_excel(writer, sheet_name="Support List", index=False)
        if selected_student:
            selected_df = pd.DataFrame([
                {
                    "Student": selected_student.get("full_name"),
                    "Class": selected_student.get("class_name"),
                    "Quarter total (50)": _focus_total(selected_student),
                    "Performance": selected_student.get("performance_level_q2") if rq == 2 else selected_student.get("performance_level_q1"),
                    **{label: selected_student.get(key) for label, key in component_defs},
                }
            ])
            selected_df.to_excel(writer, sheet_name="Selected Student", index=False)
    buffer.seek(0)
    return buffer.getvalue()


def generate_class_summary_pdf(class_summary: List[Dict[str, Any]]) -> bytes:
    buffer = io.BytesIO()
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    elements = [Paragraph("Class Summary Report (aligned with both quarters)", styles["Title"]), Spacer(1, 12)]
    table_data = [["Class", "Students", "Avg Total", "Q1 On Level %", "Q2 On Level %", "Need Support", "Top Performers"]]
    for item in class_summary:
        table_data.append([
            item.get("class_name"),
            item.get("student_count"),
            item.get("avg_total_score") or "-",
            f"{item.get('quarter1_on_level_rate', 0)}%",
            f"{item.get('quarter2_on_level_rate', 0)}%",
            item.get("students_needing_support_count", 0),
            item.get("top_performers_count", 0),
        ])
    table = Table(table_data, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
    ]))
    elements.append(table)
    doc.build(elements)
    pdf_value = buffer.getvalue()
    buffer.close()
    return pdf_value


def generate_class_summary_excel(class_summary: List[Dict[str, Any]]) -> bytes:
    buffer = io.BytesIO()
    class_df = pd.DataFrame([
        {
            "Class": item.get("class_name"),
            "Students": item.get("student_count"),
            "Avg Total": item.get("avg_total_score"),
            "Q1 On Level %": item.get("quarter1_on_level_rate", 0),
            "Q2 On Level %": item.get("quarter2_on_level_rate", 0),
            "Need Support": item.get("students_needing_support_count", 0),
            "Top Performers": item.get("top_performers_count", 0),
        }
        for item in class_summary
    ])
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        class_df.to_excel(writer, sheet_name="Class Summary", index=False)
    buffer.seek(0)
    return buffer.getvalue()


def generate_notifications_pdf(logs: List[Dict[str, Any]]) -> bytes:
    buffer = io.BytesIO()
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    elements = [Paragraph("Notification Log", styles["Title"]), Spacer(1, 12)]
    table_data = [["Type", "Message", "Recipient", "Status", "Time"]]
    for log in logs:
        table_data.append([
            log.get("event_type"),
            log.get("message"),
            log.get("recipient"),
            log.get("status"),
            log.get("created_at"),
        ])
    table = Table(table_data, hAlign="LEFT", colWidths=[70, 200, 90, 60, 80])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
    ]))
    elements.append(table)
    doc.build(elements)
    pdf_value = buffer.getvalue()
    buffer.close()
    return pdf_value


def generate_notifications_excel(logs: List[Dict[str, Any]]) -> bytes:
    buffer = io.BytesIO()
    df = pd.DataFrame([
        {
            "Type": log.get("event_type"),
            "Message": log.get("message"),
            "Recipient": log.get("recipient"),
            "Status": log.get("status"),
            "Time": log.get("created_at"),
        }
        for log in logs
    ])
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="Notifications", index=False)
    buffer.seek(0)
    return buffer.getvalue()


def get_sender_identity() -> SGEmail:
    sender_email = os.environ.get("SENDER_EMAIL", "")
    sender_name = os.environ.get("SENDER_NAME")
    if sender_name:
        return SGEmail(sender_email, sender_name)
    return SGEmail(sender_email)


async def get_admin_notification_recipients() -> List[str]:
    admins = await db.users.find({"role_name": "Admin", "active": True}, {"_id": 0, "email": 1}).to_list(50)
    recipients: List[str] = []
    for admin in admins:
        email = (admin.get("email") or "").strip()
        if email and email not in recipients:
            recipients.append(email)
    fallback = (os.environ.get("ADMIN_EMAIL") or "").strip()
    if fallback and fallback not in recipients:
        recipients.append(fallback)
    return recipients


def send_gmail_request_email(recipients: List[str], pending_user: Dict[str, Any]):
    api_key = os.environ.get("SENDGRID_API_KEY")
    if not api_key:
        raise RuntimeError("SENDGRID_API_KEY not configured")
    sender = get_sender_identity()
    subject = f"Gmail login approval required: {pending_user.get('name') or pending_user.get('email') or 'New user'}"
    html_content = (
        "<p>A new Gmail sign-in is waiting for admin approval.</p>"
        f"<p><strong>Name:</strong> {escape(str(pending_user.get('name') or ''))}</p>"
        f"<p><strong>Email:</strong> {escape(str(pending_user.get('email') or ''))}</p>"
        f"<p><strong>Requested at:</strong> {escape(str(pending_user.get('gmail_requested_at') or pending_user.get('created_at') or ''))}</p>"
        "<p>Open the website Settings page to approve or reject this Gmail account.</p>"
    )
    message = Mail(
        from_email=sender,
        to_emails=recipients,
        subject=subject,
        html_content=html_content,
    )
    sg = SendGridAPIClient(api_key)
    sg.send(message)


def send_report_email(recipients: List[str], report_pdf: bytes, report_excel: bytes, grade: int):
    api_key = os.environ.get("SENDGRID_API_KEY")
    if not api_key:
        raise RuntimeError("SENDGRID_API_KEY not configured")
    sender = get_sender_identity()
    subject = f"Weekly Grade {grade} Performance Report"
    html_content = "<p>Your weekly grade report is attached (PDF and Excel).</p>"
    message = Mail(
        from_email=sender,
        to_emails=recipients,
        subject=subject,
        html_content=html_content,
    )
    attachments = [
        Attachment(
            FileContent(base64.b64encode(report_pdf).decode()),
            FileName(f"grade_{grade}_report.pdf"),
            FileType("application/pdf"),
            Disposition("attachment"),
        ),
        Attachment(
            FileContent(base64.b64encode(report_excel).decode()),
            FileName(f"grade_{grade}_report.xlsx"),
            FileType("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            Disposition("attachment"),
        ),
    ]
    message.attachment = attachments
    sg = SendGridAPIClient(api_key)
    sg.send(message)


async def get_admin_name() -> str:
    admin = await db.users.find_one({"role_name": "Admin"}, {"_id": 0})
    return admin.get("name", "Administrator") if admin else "Administrator"


async def log_audit(action: str, target_user: Dict[str, Any]):
    editor_name = await get_admin_name()
    log = AuditLogRecord(
        target_user_id=target_user.get("id"),
        target_user_name=target_user.get("name"),
        action=action,
        editor_name=editor_name,
    )
    await db.audit_logs.insert_one(log.model_dump())


def normalize_phone_number(phone: Optional[str]) -> Optional[str]:
    if not phone:
        return None
    value = phone.strip()
    if value.startswith("+9660"):
        return "+966" + value[5:]
    if value.startswith("0") and len(value) == 10:
        return "+966" + value[1:]
    if value.startswith("00"):
        return "+" + value[2:]
    return value


DEFAULT_SMS_TEMPLATES = {
    "calendar_sync": {
        "ar": "تم تحديث التقويم الدراسي. عدد الأحداث: {count} بتاريخ {date}.",
        "en": "Academic calendar synced. Events: {count} on {date}.",
    },
    "promotion": {
        "ar": "تمت ترقية {count} طالبًا إلى {class_name}.",
        "en": "{count} students promoted to {class_name}.",
    },
    "student_transfer": {
        "ar": "تم نقل الطالب {student_name} إلى {class_name}.",
        "en": "Student {student_name} transferred to {class_name}.",
    },
    "student_delete": {
        "ar": "تم حذف الطالب {student_name} من {class_name}.",
        "en": "Student {student_name} deleted from {class_name}.",
    },
}


def render_sms_template(template: str, variables: Dict[str, Any]) -> str:
    text = template
    for key, value in variables.items():
        text = text.replace("{" + key + "}", str(value))
    return text


async def get_sms_templates() -> Dict[str, Dict[str, str]]:
    settings = await db.app_settings.find_one({"id": "sms_templates"}, {"_id": 0})
    if not settings:
        settings = {"id": "sms_templates", "templates": DEFAULT_SMS_TEMPLATES, "updated_at": iso_now()}
        await db.app_settings.insert_one(settings)
    return settings.get("templates", DEFAULT_SMS_TEMPLATES)


async def log_notification(event_type: str, message: str, recipient: str, status: str):
    log = NotificationLogRecord(
        event_type=event_type,
        message=message,
        recipient=recipient or "",
        status=status,
    )
    await db.notification_logs.insert_one(log.model_dump())


async def log_user_action(current_user: Dict[str, Any], action_type: str, message: str):
    """Log a user/teacher action for transparency and accountability. Records who performed what and when."""
    actor_name = current_user.get("name") or current_user.get("username") or current_user.get("email") or "Unknown"
    actor_role = current_user.get("role_name") or "User"
    full_message = f"{message} — Performed by {actor_name} ({actor_role})"
    await log_notification(f"action_{action_type}", full_message, actor_name, actor_role)


async def send_sms_notification(event_type: str, variables: Dict[str, Any]):
    templates = await get_sms_templates()
    template_set = templates.get(event_type, {})
    message_ar = render_sms_template(template_set.get("ar", ""), variables)
    message_en = render_sms_template(template_set.get("en", ""), variables)
    message = " | ".join([text for text in [message_ar, message_en] if text])
    if not message:
        message = f"Notification: {event_type}"
    sid = os.environ.get("TWILIO_ACCOUNT_SID")
    token = os.environ.get("TWILIO_AUTH_TOKEN")
    from_number = normalize_phone_number(os.environ.get("TWILIO_PHONE_NUMBER"))
    admin = await db.users.find_one({"role_name": "Admin"}, {"_id": 0})
    to_number = normalize_phone_number(admin.get("phone") if admin else None) or normalize_phone_number(
        os.environ.get("ADMIN_SMS_NUMBER")
    )
    if not sid or not token or not from_number or not to_number:
        logger.warning("SMS notification skipped: missing Twilio configuration")
        await log_notification(event_type, message, to_number or "", "skipped")
        return
    try:
        client = TwilioClient(sid, token)
        client.messages.create(body=message, from_=from_number, to=to_number)
        await log_notification(event_type, message, to_number, "sent")
    except Exception as exc:
        logger.error("SMS send failed: %s", exc)
        await log_notification(event_type, message, to_number or "", "failed")


SCHOOL_SECTION_INTERNATIONAL = "international"
SCHOOL_SECTION_ARABIC = "arabic"
# Students without a chosen position come after those who have one, alphabetically.
# Same default the startup migration gives to older records.
ROSTER_ORDER_UNSET = 100
SCHOOL_SECTIONS = {SCHOOL_SECTION_INTERNATIONAL, SCHOOL_SECTION_ARABIC}


def current_academic_year() -> str:
    """Return the August-based school year used by the application (for example 2026-2027)."""
    now = datetime.now(ZoneInfo("Asia/Riyadh"))
    start_year = now.year if now.month >= 8 else now.year - 1
    return f"{start_year}-{start_year + 1}"


def normalize_school_section(value: Optional[str]) -> str:
    normalized = str(value or SCHOOL_SECTION_INTERNATIONAL).strip().lower()
    if normalized not in SCHOOL_SECTIONS:
        raise HTTPException(status_code=422, detail="Invalid school section")
    return normalized


def school_section_query(value: Optional[str], academic_year: Optional[str] = None) -> Dict[str, Any]:
    """Mongo filter with safe legacy defaults for pre-section International records."""
    school_section = normalize_school_section(value)
    if school_section == SCHOOL_SECTION_INTERNATIONAL:
        section_filter: Dict[str, Any] = {
            "$or": [
                {"school_section": SCHOOL_SECTION_INTERNATIONAL},
                {"school_section": {"$exists": False}},
                {"school_section": None},
            ]
        }
    else:
        section_filter = {"school_section": SCHOOL_SECTION_ARABIC}
    if academic_year:
        year_filter = {
            "$or": [
                {"academic_year": academic_year},
                *([{"academic_year": {"$exists": False}}, {"academic_year": None}]
                  if school_section == SCHOOL_SECTION_INTERNATIONAL else []),
            ]
        }
        return {"$and": [section_filter, year_filter]}
    return section_filter


def record_school_section(record: Optional[Dict[str, Any]]) -> str:
    return str((record or {}).get("school_section") or SCHOOL_SECTION_INTERNATIONAL).lower()


class ClassBase(BaseModel):
    name: str
    grade: Optional[int] = None
    section: Optional[str] = None
    school_section: str = SCHOOL_SECTION_INTERNATIONAL
    academic_year: Optional[str] = None
    notes: Optional[str] = None
    # Arabic-section middle/secondary classes: teacher-chosen raw exam maximum
    # (15 or 20) each theory/practical raw score is scaled from before weighting.
    # Primary is always 10 and ignores this field entirely.
    exam_raw_max_override: Optional[float] = None


class ClassRecord(ClassBase):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    created_at: str = Field(default_factory=iso_now)
    updated_at: str = Field(default_factory=iso_now)


class ClassUpdate(BaseModel):
    name: Optional[str] = None
    grade: Optional[int] = None
    section: Optional[str] = None
    school_section: Optional[str] = None
    academic_year: Optional[str] = None
    notes: Optional[str] = None
    exam_raw_max_override: Optional[float] = None


class StudentBase(BaseModel):
    full_name: str
    # Optional name in the school's other language/script (e.g. an Arabic name for an
    # International-section student), so a score-sheet upload matches a student by
    # either name - the source test platform sometimes exports names in either script
    # for the same class, but full_name itself only ever holds one.
    alt_full_name: Optional[str] = None
    class_id: str
    class_name: str
    student_number: Optional[str] = None
    school_section: str = SCHOOL_SECTION_INTERNATIONAL
    academic_year: Optional[str] = None
    attendance: Optional[float] = None
    participation: Optional[float] = None
    behavior: Optional[float] = None
    homework: Optional[float] = None
    quiz1: Optional[float] = None
    quiz2: Optional[float] = None
    chapter_test1: Optional[float] = None
    chapter_test2: Optional[float] = None
    quiz3: Optional[float] = None
    quiz4: Optional[float] = None
    chapter_test1_practical: Optional[float] = None
    chapter_test2_practical: Optional[float] = None
    quarter1_practical: Optional[float] = None
    quarter1_theory: Optional[float] = None
    quarter2_practical: Optional[float] = None
    quarter2_theory: Optional[float] = None


class StudentRecord(StudentBase):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    created_at: str = Field(default_factory=iso_now)
    updated_at: str = Field(default_factory=iso_now)


class StudentCreate(BaseModel):
    full_name: str
    alt_full_name: Optional[str] = None
    class_id: str
    student_number: Optional[str] = None
    school_section: str = SCHOOL_SECTION_INTERNATIONAL
    academic_year: Optional[str] = None
    attendance: Optional[float] = None
    participation: Optional[float] = None
    behavior: Optional[float] = None
    homework: Optional[float] = None
    quiz1: Optional[float] = None
    quiz2: Optional[float] = None
    chapter_test1: Optional[float] = None
    chapter_test2: Optional[float] = None
    quiz3: Optional[float] = None
    quiz4: Optional[float] = None
    chapter_test1_practical: Optional[float] = None
    chapter_test2_practical: Optional[float] = None
    quarter1_practical: Optional[float] = None
    quarter1_theory: Optional[float] = None
    quarter2_practical: Optional[float] = None
    quarter2_theory: Optional[float] = None
    week_id: Optional[str] = None


class StudentUpdate(BaseModel):
    full_name: Optional[str] = None
    alt_full_name: Optional[str] = None
    class_id: Optional[str] = None
    student_number: Optional[str] = None
    school_section: Optional[str] = None
    academic_year: Optional[str] = None
    attendance: Optional[float] = None
    participation: Optional[float] = None
    behavior: Optional[float] = None
    homework: Optional[float] = None
    quiz1: Optional[float] = None
    quiz2: Optional[float] = None
    chapter_test1: Optional[float] = None
    chapter_test2: Optional[float] = None
    quiz3: Optional[float] = None
    quiz4: Optional[float] = None
    chapter_test1_practical: Optional[float] = None
    chapter_test2_practical: Optional[float] = None
    quarter1_practical: Optional[float] = None
    quarter1_theory: Optional[float] = None
    quarter2_practical: Optional[float] = None
    quarter2_theory: Optional[float] = None
    week_id: Optional[str] = None


class StudentTransferRequest(BaseModel):
    class_id: str


class PromotionRequest(BaseModel):
    from_class_id: str
    to_class_id: str


class WeekRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    semester: int  # 1 or 2
    quarter: int = 1  # 1 or 2 — full separation: S1Q1, S1Q2, S2Q1, S2Q2
    number: int
    label: str
    created_at: str = Field(default_factory=iso_now)


class WeekCreate(BaseModel):
    label: Optional[str] = None
    number: Optional[int] = None  # if set, insert at this position (shifts existing weeks)
    semester: int = 1
    quarter: int = 1  # 1 or 2


class StudentScoreRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    student_id: str
    week_id: str
    attendance: Optional[float] = None
    participation: Optional[float] = None
    behavior: Optional[float] = None
    homework: Optional[float] = None
    quiz1: Optional[float] = None
    quiz2: Optional[float] = None
    quiz3: Optional[float] = None
    quiz4: Optional[float] = None
    chapter_test1_practical: Optional[float] = None
    chapter_test2_practical: Optional[float] = None
    quarter1_practical: Optional[float] = None
    quarter1_theory: Optional[float] = None
    quarter2_practical: Optional[float] = None
    quarter2_theory: Optional[float] = None
    updated_at: str = Field(default_factory=iso_now)


class BulkScoreUpdate(BaseModel):
    id: str
    attendance: Optional[float] = None
    participation: Optional[float] = None
    behavior: Optional[float] = None
    homework: Optional[float] = None
    quiz1: Optional[float] = None
    quiz2: Optional[float] = None
    quiz3: Optional[float] = None
    quiz4: Optional[float] = None
    chapter_test1_practical: Optional[float] = None
    chapter_test2_practical: Optional[float] = None
    quarter1_practical: Optional[float] = None
    quarter1_theory: Optional[float] = None
    quarter2_practical: Optional[float] = None
    quarter2_theory: Optional[float] = None


class BulkScoresPayload(BaseModel):
    updates: List[BulkScoreUpdate]
    week_id: Optional[str] = None


ARABIC_CONTINUOUS_LIMITS: Dict[str, float] = {
    "performance_tasks": 10.0,
    "participation": 10.0,
    "interaction": 10.0,
    "attendance": 10.0,
}
ARABIC_EXAM_FIELDS = ("theory_test_1", "theory_test_2", "practical_test")
ARABIC_SCORE_FIELDS = (*ARABIC_CONTINUOUS_LIMITS.keys(), *ARABIC_EXAM_FIELDS)
# The /60 exam block: the better theory attempt carries /20 and the practical /40.
ARABIC_BEST_THEORY_WEIGHT = 20.0
ARABIC_PRACTICAL_WEIGHT = 40.0
ARABIC_THEORY_FIELDS = ("theory_test_1", "theory_test_2")
# Primary theory tests are written out of 20. They used to be out of 10, so every
# mark saved on the /20 scale carries a "<field>_raw_max" marker; a primary mark
# without one is an older /10 mark and is scaled when read, never rewritten.
ARABIC_PRIMARY_THEORY_RAW_MAX = 20.0
# One Arabic grading period covers a whole semester. Rows are still stored under
# the two original quarter keys, so marks recorded earlier stay exactly in place.
ARABIC_PERIOD_WEEKS = 19
ARABIC_STORAGE_QUARTERS = (1, 2)


def arabic_educational_stage_for_grade(grade: Any) -> str:
    """Return the canonical Arabic exam stage derived from classes.grade."""
    try:
        numeric_grade = int(grade)
    except (TypeError, ValueError):
        raise ValueError("Arabic classes require a numeric grade to determine the exam maximum")
    if numeric_grade < 1:
        raise ValueError("Arabic class grade must be a positive integer")
    if numeric_grade <= 6:
        return "primary"
    if numeric_grade <= 9:
        return "middle"
    return "secondary"


def arabic_exam_raw_max_for_grade(grade: Any, override: Optional[float] = None) -> float:
    """Raw max each theory/practical score is scaled from before weighting.

    Primary (grades 1-6) is always out of 10 and ignores any override.
    Middle/secondary classes default to 20 unless the class has an explicit
    exam_raw_max_override of 15 or 20 (teacher's own exam is out of 15 or 20).
    """
    if arabic_educational_stage_for_grade(grade) == "primary":
        return 10.0
    if override in (15, 15.0, 20, 20.0):
        return float(override)
    return 20.0


def arabic_theory_raw_max_for_grade(grade: Any, override: Optional[float] = None) -> float:
    """Raw maximum of a theory attempt; the practical keeps arabic_exam_raw_max_for_grade."""
    if arabic_educational_stage_for_grade(grade) == "primary":
        return ARABIC_PRIMARY_THEORY_RAW_MAX
    return arabic_exam_raw_max_for_grade(grade, override)


def arabic_theory_on_current_scale(
    score: Dict[str, Any], field: str, exam_raw_max: float, theory_raw_max: float
) -> Optional[float]:
    """Read one theory mark on today's scale without touching the stored value."""
    value = score.get(field)
    if value is None or theory_raw_max == exam_raw_max:
        return value
    stored_max = float(score.get(f"{field}_raw_max") or exam_raw_max)
    return round(float(value) * theory_raw_max / stored_max, 2)


def merge_arabic_period_scores(
    score_docs: List[Dict[str, Any]], exam_raw_max: float, theory_raw_max: float
) -> Dict[str, Any]:
    """Combine a semester's two stored rows field by field, for reading only.

    A recorded value always beats a blank one. If the same field was recorded in
    both rows the earlier row is shown and the field is reported in
    exam_conflicts, so nothing is averaged or dropped silently.
    """
    merged: Dict[str, Any] = {}
    conflicts: List[str] = []
    for doc in sorted(score_docs, key=lambda item: int(item.get("quarter") or 1)):
        for field in ARABIC_SCORE_FIELDS:
            value = (
                arabic_theory_on_current_scale(doc, field, exam_raw_max, theory_raw_max)
                if field in ARABIC_THEORY_FIELDS else doc.get(field)
            )
            if value is None:
                continue
            if merged.get(field) is None:
                merged[field] = value
            elif field in ARABIC_EXAM_FIELDS and float(merged[field]) != float(value):
                conflicts.append(field)
        for key in ("legacy_migration_status", "legacy_exam_backup"):
            if merged.get(key) is None and doc.get(key) is not None:
                merged[key] = doc[key]
    merged["exam_conflicts"] = conflicts
    return merged


def validate_arabic_exam_raw_max_override(grade: Any, override: Optional[float]) -> Optional[float]:
    """Reject a stored override that doesn't apply: primary has none, others must be 15 or 20."""
    if override is None:
        return None
    if arabic_educational_stage_for_grade(grade) == "primary":
        raise HTTPException(
            status_code=422,
            detail="exam_raw_max_override only applies to middle/secondary Arabic classes; primary is always out of 10",
        )
    if override not in (15, 15.0, 20, 20.0):
        raise HTTPException(status_code=422, detail="exam_raw_max_override must be 15 or 20")
    return float(override)


def validate_arabic_exam_values(
    values: Dict[str, Any], exam_raw_max: float, theory_raw_max: Optional[float] = None
) -> None:
    for field in ARABIC_EXAM_FIELDS:
        value = values.get(field)
        maximum = (theory_raw_max or exam_raw_max) if field in ARABIC_THEORY_FIELDS else exam_raw_max
        if value is not None and not 0 <= float(value) <= maximum:
            raise ValueError(f"{field} cannot exceed {maximum:g}")


def arabic_field_raw_max(row: Dict[str, Any], field: str) -> float:
    """Raw maximum behind one exam cell of a grading-payload row."""
    if field in ARABIC_THEORY_FIELDS and row.get("theory_raw_max"):
        return float(row["theory_raw_max"])
    return float(row.get("exam_raw_max") or 0)


def arabic_period_label(semester: int, lang: str = "en") -> str:
    second = int(semester or 1) == 2
    if _normalize_lang(lang) == "ar":
        return "الفترة الثانية (الفصل الدراسي الثاني)" if second else "الفترة الأولى (الفصل الدراسي الأول)"
    return "Period 2 (Semester 2)" if second else "Period 1 (Semester 1)"


def format_arabic_score(value: Any) -> str:
    if value is None:
        return "—"
    return f"{round(float(value), 1):g}"


class ArabicQuarterScoreInput(BaseModel):
    student_id: str
    performance_tasks: Optional[float] = Field(default=None, ge=0, le=10)
    participation: Optional[float] = Field(default=None, ge=0, le=10)
    interaction: Optional[float] = Field(default=None, ge=0, le=10)
    attendance: Optional[float] = Field(default=None, ge=0, le=10)
    theory_test_1: Optional[float] = Field(default=None, ge=0, le=20)
    theory_test_2: Optional[float] = Field(default=None, ge=0, le=20)
    practical_test: Optional[float] = Field(default=None, ge=0, le=20)


class ArabicQuarterScoresPayload(BaseModel):
    academic_year: str
    semester: int = Field(ge=1, le=2)
    # Accepted for older clients; an Arabic period is the whole semester.
    quarter: int = Field(default=1, ge=1, le=2)
    # The scale the client used for primary theory marks. A page loaded before the
    # move to /20 does not send it, and its marks are refused instead of misread.
    primary_theory_raw_max: Optional[float] = None
    updates: List[ArabicQuarterScoreInput]


class ArabicWeeklyScoreInput(BaseModel):
    student_id: str
    performance_tasks: Optional[float] = Field(default=None, ge=0, le=10)
    participation: Optional[float] = Field(default=None, ge=0, le=10)
    interaction: Optional[float] = Field(default=None, ge=0, le=10)
    attendance: Optional[float] = Field(default=None, ge=0, le=10)


class ArabicWeeklyScoresPayload(BaseModel):
    academic_year: str
    semester: int = Field(ge=1, le=2)
    # Accepted for older clients; the stored quarter follows the week number.
    quarter: int = Field(default=1, ge=1, le=2)
    week_number: int = Field(ge=1, le=ARABIC_PERIOD_WEEKS)
    updates: List[ArabicWeeklyScoreInput]


def arabic_period_week_numbers() -> List[int]:
    return list(range(1, ARABIC_PERIOD_WEEKS + 1))


def arabic_storage_quarter_for_week(week_number: int) -> int:
    """Quarter key a week is stored under: 1-9 stay in quarter 1, 10-19 in quarter 2."""
    if week_number not in arabic_period_week_numbers():
        raise ValueError(f"Week {week_number} is outside the Arabic period range 1-{ARABIC_PERIOD_WEEKS}")
    return 1 if week_number <= 9 else 2


def arabic_weekly_continuous_summary(score_docs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Average entered Arabic weekly /40 totals, matching International entered-week averaging."""
    week_totals: List[float] = []
    for score in score_docs:
        if not any(score.get(field) is not None for field in ARABIC_CONTINUOUS_LIMITS):
            continue
        total = sum(float(score.get(field) or 0) for field in ARABIC_CONTINUOUS_LIMITS)
        week_totals.append(round(min(max(total, 0), 40), 2))
    average = round(sum(week_totals) / len(week_totals), 2) if week_totals else None
    return {
        "continuous_total": average,
        "weeks_with_scores": len(week_totals),
        "week_totals": week_totals,
    }


def classify_arabic_weekly_total(total: Optional[float]) -> str:
    """Scale the International weekly /15 bands (13 and 10) to Arabic /40."""
    if total is None:
        return "no_data"
    if float(total) >= (13 / 15) * 40:
        return "on_level"
    if float(total) >= (10 / 15) * 40:
        return "approach"
    return "below"


def classify_arabic_quarter_total(total: Optional[float]) -> str:
    """Scale the International /50 quarter bands (46 and 43) to Arabic /100."""
    if total is None:
        return "no_data"
    if float(total) >= 92:
        return "on_level"
    if float(total) >= 86:
        return "approach"
    return "below"


def arabic_score_summary(
    score: Optional[Dict[str, Any]],
    exam_raw_max: float = 10.0,
    continuous_total_override: Optional[float] = None,
    continuous_has_data: Optional[bool] = None,
    theory_raw_max: Optional[float] = None,
) -> Dict[str, Any]:
    """Calculate the isolated Arabic /100 period, including the derived weekly /40 average."""
    source = score or {}
    theory_raw_max = theory_raw_max or exam_raw_max
    if exam_raw_max not in (10, 15, 20, 10.0, 15.0, 20.0):
        raise ValueError("Arabic exam raw maximum must be 10, 15, or 20")
    entered_fields = [key for key in ARABIC_SCORE_FIELDS if source.get(key) is not None]
    legacy_continuous_total = sum(float(source.get(key) or 0) for key in ARABIC_CONTINUOUS_LIMITS)
    if continuous_has_data is None:
        continuous_has_data = any(source.get(key) is not None for key in ARABIC_CONTINUOUS_LIMITS)
    continuous_total = (
        float(continuous_total_override)
        if continuous_has_data and continuous_total_override is not None
        else legacy_continuous_total
    )
    theory_values = [
        float(source[key]) for key in ("theory_test_1", "theory_test_2") if source.get(key) is not None
    ]
    best_theory_raw = max(theory_values) if theory_values else None
    practical_raw = float(source["practical_test"]) if source.get("practical_test") is not None else None
    best_theory_weighted = (
        best_theory_raw / theory_raw_max * ARABIC_BEST_THEORY_WEIGHT if best_theory_raw is not None else None
    )
    practical_weighted = (
        practical_raw / exam_raw_max * ARABIC_PRACTICAL_WEIGHT if practical_raw is not None else None
    )
    tests_total = (best_theory_weighted or 0) + (practical_weighted or 0)
    has_grades = bool(entered_fields or continuous_has_data)
    total = continuous_total + tests_total if has_grades else None
    completion = {key: source.get(key) is not None for key in ARABIC_EXAM_FIELDS}
    return {
        "continuous_total": continuous_total if has_grades else None,
        "tests_total": tests_total if has_grades else None,
        "quarter_total": total,
        "performance_level": classify_arabic_quarter_total(total),
        "exam_raw_max": exam_raw_max,
        "theory_raw_max": theory_raw_max,
        "best_theory_raw": best_theory_raw,
        "best_theory_weighted": best_theory_weighted,
        "practical_weighted": practical_weighted,
        "has_grades": has_grades,
        "all_tests_completed": all(completion.values()),
        "test_completion": completion,
        "test_completion_count": sum(1 for value in completion.values() if value),
        "test_completion_percentage": round(sum(1 for value in completion.values() if value) * 100 / 3, 1),
    }


def classify_legacy_arabic_practical(score: Dict[str, Any]) -> Dict[str, Any]:
    """Plan a non-destructive migration from the former two-practical model."""
    prior_status = score.get("legacy_migration_status")
    if prior_status == "manual_review" and score.get("practical_test") is not None:
        return {"status": "resolved_manual_review", "practical_test": score.get("practical_test")}
    if prior_status in {"migrated_unambiguous", "manual_review"}:
        return {"status": prior_status, "practical_test": score.get("practical_test")}
    first = score.get("practical_test_1")
    second = score.get("practical_test_2")
    present = [value for value in (first, second) if value is not None]
    if score.get("practical_test") is not None:
        return {"status": "already_new", "practical_test": score.get("practical_test")}
    if not present:
        return {"status": "no_legacy_practical", "practical_test": None}
    if len(present) == 1 or first == second:
        return {"status": "migrated_unambiguous", "practical_test": present[0]}
    return {"status": "manual_review", "practical_test": None}


async def migrate_legacy_arabic_exam_records() -> Dict[str, int]:
    """Preserve old fields, copy only unambiguous practical values, and flag conflicts."""
    query = {
        "school_section": SCHOOL_SECTION_ARABIC,
        "$or": [
            {"practical_test_1": {"$ne": None}},
            {"practical_test_2": {"$ne": None}},
            {"legacy_exam_model": "four_exam_v1"},
        ],
    }
    counts = {
        "examined": 0,
        "migrated_unambiguous": 0,
        "manual_review": 0,
        "resolved_manual_review": 0,
        "already_new": 0,
    }
    async for score in db.arabic_quarter_scores.find(query):
        counts["examined"] += 1
        plan = classify_legacy_arabic_practical(score)
        status = plan["status"]
        if status in counts:
            counts[status] += 1
        legacy_backup = {
            "theory_test_1": score.get("theory_test_1"),
            "theory_test_2": score.get("theory_test_2"),
            "practical_test_1": score.get("practical_test_1"),
            "practical_test_2": score.get("practical_test_2"),
        }
        changes: Dict[str, Any] = {
            "legacy_exam_model": "four_exam_v1",
            "legacy_exam_backup": legacy_backup,
            "legacy_migration_status": status,
            "legacy_migration_checked_at": iso_now(),
        }
        if status == "migrated_unambiguous":
            changes["practical_test"] = plan["practical_test"]
        await db.arabic_quarter_scores.update_one({"_id": score["_id"]}, {"$set": changes})
    return counts


class RoleBase(BaseModel):
    name: str
    description: Optional[str] = None
    permissions: List[str] = []


class RoleRecord(RoleBase):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    created_at: str = Field(default_factory=iso_now)
    updated_at: str = Field(default_factory=iso_now)


class RoleUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    permissions: Optional[List[str]] = None


class UserBase(BaseModel):
    name: str
    email: str
    username: Optional[str] = None
    role_id: str
    role_name: str
    active: bool = True
    auth_provider: str = "local"
    google_sub: Optional[str] = None
    gmail_approval_status: Optional[str] = None
    gmail_requested_at: Optional[str] = None
    gmail_approved_at: Optional[str] = None
    gmail_approved_by: Optional[str] = None
    avatar_base64: Optional[str] = None
    phone: Optional[str] = None
    subjects: List[str] = []
    assigned_class_ids: List[str] = []
    permissions: List[str] = []
    schedule: Dict[str, List[str]] = Field(default_factory=default_schedule)


class UserRecord(UserBase):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    created_at: str = Field(default_factory=iso_now)
    updated_at: str = Field(default_factory=iso_now)
    auth_version: int = 0
    password_hash: Optional[str] = Field(default=None, exclude=True)


class UserCreate(BaseModel):
    name: str
    email: str
    username: str
    password: str
    role_id: str
    active: Optional[bool] = True
    avatar_base64: Optional[str] = None
    phone: Optional[str] = None
    subjects: List[str] = []
    assigned_class_ids: List[str] = []
    permissions: Optional[List[str]] = None
    schedule: Optional[Dict[str, List[str]]] = None


class UserUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    role_id: Optional[str] = None
    active: Optional[bool] = None
    avatar_base64: Optional[str] = None
    phone: Optional[str] = None
    subjects: Optional[List[str]] = None
    assigned_class_ids: Optional[List[str]] = None
    permissions: Optional[List[str]] = None
    schedule: Optional[Dict[str, List[str]]] = None


class UserProfileUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    avatar_base64: Optional[str] = None
    phone: Optional[str] = None
    subjects: Optional[List[str]] = None
    assigned_class_ids: Optional[List[str]] = None
    schedule: Optional[Dict[str, List[str]]] = None


class TimetableUpdate(BaseModel):
    schedule: Dict[str, List[str]] = Field(default_factory=default_schedule)


class TeacherProfileUpdate(BaseModel):
    phone: Optional[str] = None
    subjects: Optional[List[str]] = None
    assigned_class_ids: Optional[List[str]] = None
    schedule: Optional[Dict[str, List[str]]] = None
    avatar_base64: Optional[str] = None


class AuthLogin(BaseModel):
    username: str
    password: str


class AuthGooglePayload(BaseModel):
    """Google ID token from frontend (e.g. Sign in with Google)."""
    id_token: str


class AuthToken(BaseModel):
    access_token: str
    token_type: str = "bearer"


class GmailPendingApprovalAction(BaseModel):
    note: Optional[str] = None


class ResetAllPasswordsPayload(BaseModel):
    secret: str
    new_password: str = "BabaMama1"


class SmsTemplatesPayload(BaseModel):
    templates: Dict[str, Dict[str, str]]


class PasswordUpdate(BaseModel):
    password: str


class PlanStep(BaseModel):
    title: str
    owner_role: Optional[str] = None
    due_date: Optional[str] = None
    completed: bool = False


class RemedialPlanBase(BaseModel):
    student_id: str
    student_name: str
    class_name: str
    focus_areas: List[str] = []
    strategies: List[str] = []
    status: str = "active"
    steps: List[PlanStep] = []


class RemedialPlanRecord(RemedialPlanBase):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    created_at: str = Field(default_factory=iso_now)
    updated_at: str = Field(default_factory=iso_now)


class RemedialPlanUpdate(BaseModel):
    focus_areas: Optional[List[str]] = None
    strategies: Optional[List[str]] = None
    status: Optional[str] = None
    steps: Optional[List[PlanStep]] = None


class RemedialReportExportRequest(BaseModel):
    source_type: Literal["baseline", "quarter_total", "quarter_exams", "semester_total"]
    source_id: Optional[str] = None
    school_section: Literal["international", "arabic"]
    academic_year: str = Field(pattern=r"^\d{4}-\d{4}$")
    semester: int = Field(ge=1, le=2)
    quarter: int = Field(ge=1, le=2)
    class_id: Optional[str] = None
    lang: Literal["en", "ar"] = "en"
    snapshot_id: str = Field(min_length=64, max_length=64)
    subject: str = Field(min_length=1, max_length=200)
    skill_weakness: str = Field(min_length=1, max_length=700)
    test_conducted_date: Optional[str] = Field(default=None, max_length=100)
    analysis_date: Optional[str] = Field(default=None, max_length=100)
    remedial_plan_date: str = Field(min_length=1, max_length=100)
    department: Optional[str] = Field(default=None, max_length=200)
    teacher_name: Optional[str] = Field(default=None, max_length=200)
    supervisor_name: Optional[str] = Field(default=None, max_length=200)


class RewardPlanBase(BaseModel):
    student_id: str
    student_name: str
    class_name: str
    title: str
    criteria: Optional[str] = None
    status: str = "proposed"
    steps: List[PlanStep] = []


class RewardPlanRecord(RewardPlanBase):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    created_at: str = Field(default_factory=iso_now)
    updated_at: str = Field(default_factory=iso_now)


class RewardPlanUpdate(BaseModel):
    title: Optional[str] = None
    criteria: Optional[str] = None
    status: Optional[str] = None
    steps: Optional[List[PlanStep]] = None


class RewardBadgeRequest(BaseModel):
    student_id: str
    student_name: Optional[str] = None
    performance: Optional[str] = None
    school_section: Literal["international", "arabic"] = "international"
    lang: Optional[Literal["en", "ar"]] = None


class RewardBadgeRemoveRequest(BaseModel):
    student_id: str


class RewardBadgeResponse(BaseModel):
    ok: bool = True
    certificate_url: Optional[str] = None


class ReportSettings(BaseModel):
    grade: int = 4
    report_type: str = "full"


class AuditLogRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    target_user_id: str
    target_user_name: str
    action: str
    editor_name: str
    timestamp: str = Field(default_factory=iso_now)


class CalendarEventRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    calendar_id: Optional[str] = None
    calendar_version: Optional[str] = None
    academic_year: Optional[str] = None
    hijri_year: Optional[str] = None
    semester: Optional[int] = None
    week_number: Optional[int] = None
    event_type: str = "event"
    title_ar: Optional[str] = None
    title_en: Optional[str] = None
    gregorian_start: Optional[str] = None
    gregorian_end: Optional[str] = None
    hijri_start: Optional[str] = None
    hijri_end: Optional[str] = None
    is_holiday: bool = False
    is_exam_period: bool = False
    source: Optional[str] = None
    source_document: Optional[str] = None
    verified: bool = False
    manual_review_note: Optional[str] = None
    # Backward-compatible display fields retained for pre-import calendar rows.
    title: Optional[str] = None
    date: Optional[str] = None
    details: Dict[str, Any] = Field(default_factory=dict)


class NotificationLogRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    event_type: str
    message: str
    recipient: str
    status: str
    created_at: str = Field(default_factory=iso_now)


@api_router.get("/")
async def root():
    return {"message": "EduTrack API is running"}


def _teacher_class_filter(current_user: Dict[str, Any]) -> Dict[str, Any]:
    """Return MongoDB query to restrict classes for teachers to assigned_class_ids only."""
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is None:
        return {}
    return {"id": {"$in": assigned}} if assigned else {"id": {"$in": []}}


def _teacher_assigned_class_ids(current_user: Optional[Dict[str, Any]]) -> Optional[List[str]]:
    """Return assigned class ids for teachers, or None for non-teachers."""
    role = ((current_user or {}).get("role_name") or "").strip().lower()
    if role != "teacher":
        return None
    assigned = (current_user or {}).get("assigned_class_ids")
    if not isinstance(assigned, list):
        assigned = list(assigned) if assigned else []
    return assigned


@api_router.get("/classes", response_model=List[ClassRecord])
async def get_classes(
    school_section: str = SCHOOL_SECTION_INTERNATIONAL,
    academic_year: Optional[str] = None,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    uid = current_user.get("id")
    normalized_section = normalize_school_section(school_section)

    async def _produce():
        query = {"$and": [_teacher_class_filter(current_user), school_section_query(normalized_section, academic_year)]}
        return await db.classes.find(query, {"_id": 0}).sort("grade", 1).to_list(200)

    return await cache_get_json(("classes_list", uid, normalized_section, academic_year or ""), CACHE_TTL_JSON, _produce)


@api_router.post("/classes", response_model=ClassRecord)
async def create_class(payload: ClassBase, current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    Admins can create any class.
    Teachers may also create classes; each newly created class is automatically assigned to
    the teacher who created it so they can immediately enroll students and record marks.
    """
    role = (current_user.get("role_name") or "").strip().lower()
    if role not in {"admin", "teacher"}:
        raise HTTPException(status_code=403, detail="Not allowed to create classes")
    data = payload.model_dump()
    data["school_section"] = normalize_school_section(data.get("school_section"))
    data["academic_year"] = data.get("academic_year") or current_academic_year()
    parsed = parse_class_name(payload.name)
    data["grade"] = data.get("grade") or parsed.get("grade")
    data["section"] = normalize_class_section(data.get("section")) or parsed.get("section")
    if data["school_section"] == SCHOOL_SECTION_ARABIC:
        try:
            data["grade"] = resolve_arabic_class_grade(data)
        except ValueError:
            raise HTTPException(status_code=422, detail="arabic_class_grade_required")
        data["exam_raw_max_override"] = validate_arabic_exam_raw_max_override(
            data["grade"], data.get("exam_raw_max_override")
        )
    else:
        data["exam_raw_max_override"] = None
    # Prevent duplicate: class with same normalized name (e.g. 5A, 5 A, 5a) already exists
    norm_name = _normalize_class_name_for_uniqueness(payload.name)
    if norm_name:
        all_classes = await db.classes.find(
            school_section_query(data["school_section"], data["academic_year"]),
            {"_id": 0, "id": 1, "name": 1},
        ).to_list(500)
        for c in all_classes:
            if _normalize_class_name_for_uniqueness(c.get("name", "")) == norm_name:
                raise HTTPException(
                    status_code=409,
                    detail="class_already_exists",
                    headers={"X-Existing-Class-Id": c["id"], "X-Existing-Class-Name": c.get("name", "")},
                )
    class_record = ClassRecord(**data)
    await db.classes.insert_one(class_record.model_dump())
    if role == "teacher":
        await db.users.update_one(
            {"id": current_user.get("id")},
            {"$addToSet": {"assigned_class_ids": class_record.id}},
        )
    await log_user_action(current_user, "class_add", f"Added class {class_record.name}")
    return class_record


@api_router.put("/classes/{class_id}", response_model=ClassRecord)
async def update_class(class_id: str, payload: ClassUpdate):
    existing = await db.classes.find_one({"id": class_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Class not found")
    update_data = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "school_section" in update_data:
        update_data["school_section"] = normalize_school_section(update_data["school_section"])
    if "name" in update_data and ("grade" not in update_data or "section" not in update_data):
        parsed = parse_class_name(update_data["name"])
        if parsed.get("grade") is not None:
            update_data.setdefault("grade", parsed["grade"])
        if parsed.get("section") is not None:
            update_data.setdefault("section", parsed["section"])
    if "section" in update_data:
        update_data["section"] = normalize_class_section(update_data["section"])
    prospective = {**existing, **update_data}
    if record_school_section(prospective) == SCHOOL_SECTION_ARABIC:
        try:
            update_data["grade"] = resolve_arabic_class_grade(prospective)
        except ValueError:
            raise HTTPException(status_code=422, detail="arabic_class_grade_required")
        if "exam_raw_max_override" in update_data:
            update_data["exam_raw_max_override"] = validate_arabic_exam_raw_max_override(
                update_data["grade"], update_data.get("exam_raw_max_override")
            )
    update_data["updated_at"] = iso_now()
    result = await db.classes.find_one_and_update({"id": class_id}, {"$set": update_data}, return_document=True)
    result.pop("_id", None)
    return result


@api_router.delete("/classes/{class_id}")
async def delete_class(class_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    class_doc = await db.classes.find_one({"id": class_id}, {"_id": 0})
    if not class_doc:
        raise HTTPException(status_code=404, detail="Class not found")
    students = await db.students.find({"class_id": class_id}, {"_id": 0, "id": 1}).to_list(5000)
    student_ids = [student["id"] for student in students]
    if student_ids:
        await db.student_scores.delete_many({"student_id": {"$in": student_ids}})
        await db.arabic_quarter_scores.delete_many({"student_id": {"$in": student_ids}})
        await db.arabic_weekly_scores.delete_many({"student_id": {"$in": student_ids}})
    await db.students.delete_many({"class_id": class_id})
    await db.users.update_many({}, {"$pull": {"assigned_class_ids": class_id}})
    await db.classes.delete_one({"id": class_id})
    class_name = class_doc.get("name", class_id)
    await log_user_action(current_user, "class_delete", f"Deleted class {class_name}")
    return {"status": "deleted"}


@api_router.delete("/classes")
async def delete_all_classes(
    school_section: str = Query(default=SCHOOL_SECTION_INTERNATIONAL),
    academic_year: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(require_admin),
):
    """Delete classes only in the explicitly selected school section/year."""
    scope = school_section_query(school_section, academic_year)
    classes = await db.classes.find(scope, {"_id": 0, "id": 1}).to_list(5000)
    class_ids = [item["id"] for item in classes]
    students = await db.students.find({"class_id": {"$in": class_ids}}, {"_id": 0, "id": 1}).to_list(50000)
    student_ids = [s["id"] for s in students]
    scores_deleted = 0
    if student_ids:
        scores_result = await db.student_scores.delete_many({"student_id": {"$in": student_ids}})
        scores_deleted = scores_result.deleted_count
    students_result = await db.students.delete_many({"class_id": {"$in": class_ids}})
    await db.arabic_quarter_scores.delete_many({"student_id": {"$in": student_ids}})
    await db.arabic_weekly_scores.delete_many({"student_id": {"$in": student_ids}})
    await db.users.update_many({}, {"$pull": {"assigned_class_ids": {"$in": class_ids}}})
    classes_result = await db.classes.delete_many({"id": {"$in": class_ids}})
    await log_user_action(
        current_user,
        "classes_delete_all",
        f"Deleted all classes: {classes_result.deleted_count} classes, {students_result.deleted_count} students, {scores_deleted} score records",
    )
    return {
        "status": "deleted",
        "classes_deleted": classes_result.deleted_count,
        "students_deleted": students_result.deleted_count,
        "scores_deleted": scores_deleted,
    }


@api_router.get("/weeks", response_model=List[WeekRecord])
async def list_weeks(
    semester: Optional[int] = Query(default=None),
    quarter: Optional[int] = Query(default=None, description="1 = weeks 1-9, 2 = weeks 10-18 (per semester)"),
):
    """Return weeks for the given semester and quarter only. Full separation: S1Q1, S1Q2, S2Q1, S2Q2 each have their own weeks. Never returns weeks from another quarter."""
    sem = semester if semester is not None else 1
    q = quarter if quarter in (1, 2) else 1
    if semester is not None:

        async def _produce():
            query = {"semester": sem, "quarter": q}
            all_weeks = await db.weeks.find(query, {"_id": 0}).sort("number", 1).to_list(200)
            for w in all_weeks:
                if "quarter" not in w or w["quarter"] not in (1, 2):
                    w["quarter"] = 1 if w.get("number", 1) <= 9 else 2
            return all_weeks

        return await cache_get_json(("weeks_sq", sem, q), CACHE_TTL_JSON, _produce)

    async def _produce_all():
        all_weeks = await db.weeks.find({"semester": {"$in": [1, 2]}}, {"_id": 0}).sort([("semester", 1), ("number", 1)]).to_list(200)
        for w in all_weeks:
            if "quarter" not in w or w["quarter"] not in (1, 2):
                w["quarter"] = 1 if w.get("number", 1) <= 9 else 2
        return all_weeks

    return await cache_get_json(("weeks_all",), CACHE_TTL_JSON, _produce_all)


@api_router.post("/weeks", response_model=WeekRecord)
async def create_week(payload: WeekCreate, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Create week in (semester, quarter). Q1 = numbers 1-9, Q2 = numbers 10-18. Optional number = insert at position (shifts existing)."""
    q = payload.quarter if payload.quarter in (1, 2) else 1
    query = {"semester": payload.semester, "quarter": q}
    max_number = 9 if q == 1 else 18
    min_number = 1 if q == 1 else 10

    if payload.number is not None:
        # Insert at specific position: validate range and shift existing weeks
        insert_num = min(max(payload.number, min_number), max_number)
        to_shift = await db.weeks.find({**query, "number": {"$gte": insert_num}}, {"_id": 0, "id": 1, "number": 1}).to_list(50)
        for w in sorted(to_shift, key=lambda x: x["number"], reverse=True):
            new_num = w["number"] + 1
            if new_num > max_number:
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot insert at position {insert_num}: would exceed max week number {max_number} for this quarter.",
                )
            await db.weeks.update_one({"id": w["id"]}, {"$set": {"number": new_num}})
        next_number = insert_num
    else:
        last_week = await db.weeks.find(query, {"_id": 0}).sort("number", -1).to_list(1)
        if q == 1:
            next_number = (last_week[0]["number"] + 1) if last_week else 1
            next_number = min(max(next_number, 1), 9)
        else:
            next_number = (last_week[0]["number"] + 1) if last_week and last_week[0].get("number", 0) >= 10 else 10
            next_number = min(max(next_number, 10), 18)

    label = (payload.label or "").strip() or f"Week {next_number}"
    week = WeekRecord(semester=payload.semester, quarter=q, number=next_number, label=label)
    await db.weeks.insert_one(week.model_dump())
    await log_user_action(current_user, "week_add", f"Added {label} (Semester {payload.semester}, Q{q})")
    return week


@api_router.delete("/weeks/{week_id}")
async def delete_week(
    week_id: str,
    semester: Optional[int] = Query(default=None),
    quarter: Optional[int] = Query(default=None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Delete a week only if it belongs to the given (semester, quarter). Prevents deleting a week from another quarter."""
    week_doc = await db.weeks.find_one({"id": week_id}, {"_id": 0, "semester": 1, "quarter": 1, "number": 1})
    if not week_doc:
        raise HTTPException(status_code=404, detail="Week not found")
    if semester is not None and quarter is not None:
        doc_quarter = week_doc.get("quarter")
        if doc_quarter not in (1, 2):
            doc_quarter = 1 if (week_doc.get("number", 1) <= 9) else 2
        if week_doc.get("semester") != semester or doc_quarter != quarter:
            raise HTTPException(
                status_code=403,
                detail="Week does not belong to the selected semester/quarter. Deletion refused to keep quarters separate.",
            )
    await db.weeks.delete_one({"id": week_id})
    await db.student_scores.delete_many({"week_id": week_id})
    wk_num = week_doc.get("number", "?")
    await log_user_action(current_user, "week_delete", f"Deleted week {wk_num}")
    return {"status": "deleted"}


@api_router.delete("/weeks")
async def delete_all_weeks(
    semester: int = Query(..., ge=1, le=2),
    quarter: int = Query(..., ge=1, le=2),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Delete all weeks for the given (semester, quarter) and their scores."""
    query = {"semester": semester, "quarter": quarter}
    quarter_weeks = await db.weeks.find(query, {"_id": 0, "id": 1}).to_list(200)
    if not quarter_weeks:
        all_sem = await db.weeks.find({"semester": semester}, {"_id": 0, "id": 1, "number": 1, "quarter": 1}).to_list(200)
        quarter_weeks = [w for w in all_sem if _week_quarter(w) == quarter]
    week_ids = [w["id"] for w in quarter_weeks]
    if not week_ids:
        return {"status": "deleted", "weeks_deleted": 0, "scores_deleted": 0, "message": "No weeks for this semester/quarter"}
    scores_result = await db.student_scores.delete_many({"week_id": {"$in": week_ids}})
    weeks_result = await db.weeks.delete_many({"id": {"$in": week_ids}})
    await log_user_action(current_user, "weeks_delete_all", f"Deleted all weeks (S{semester} Q{quarter}): {weeks_result.deleted_count} weeks, {scores_result.deleted_count} score records")
    return {"status": "deleted", "weeks_deleted": weeks_result.deleted_count, "scores_deleted": scores_result.deleted_count}


@api_router.delete("/classes/{class_id}/quarter-scores")
async def clear_class_quarter_scores(
    class_id: str,
    semester: int = Query(..., ge=1, le=2),
    quarter: int = Query(..., ge=1, le=2),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Clear all score records for this class for the given (semester, quarter) only. Use when a class has stale/wrong data and should show 'No Data' for that quarter."""
    class_doc = await db.classes.find_one({"id": class_id}, {"_id": 0})
    if not class_doc:
        raise HTTPException(status_code=404, detail="Class not found")
    if current_user.get("role_name") == "Teacher":
        assigned = current_user.get("assigned_class_ids", [])
        if assigned and class_id not in assigned:
            raise HTTPException(status_code=403, detail="Not allowed to clear scores for this class")
    query = {"semester": semester, "quarter": quarter}
    quarter_weeks = await db.weeks.find(query, {"_id": 0, "id": 1}).to_list(200)
    if not quarter_weeks:
        all_sem = await db.weeks.find({"semester": semester}, {"_id": 0, "id": 1, "number": 1, "quarter": 1}).to_list(200)
        quarter_weeks = [w for w in all_sem if _week_quarter(w) == quarter]
    week_ids = [w["id"] for w in quarter_weeks]
    students = await db.students.find({"class_id": class_id}, {"_id": 0, "id": 1}).to_list(5000)
    student_ids = [s["id"] for s in students]
    if not student_ids:
        return {"status": "cleared", "deleted": 0, "message": "No students in class"}
    if not week_ids:
        return {"status": "cleared", "deleted": 0, "message": "No weeks for this semester/quarter"}
    result = await db.student_scores.delete_many(
        {"student_id": {"$in": student_ids}, "week_id": {"$in": week_ids}}
    )
    class_name = class_doc.get("name", class_id)
    await log_user_action(current_user, "class_clear_scores", f"Cleared quarter scores for class {class_name} (S{semester} Q{quarter}): {result.deleted_count} records")
    return {"status": "cleared", "deleted": result.deleted_count}


@api_router.get("/students")
async def get_students(
    class_id: Optional[str] = Query(default=None),
    week_id: Optional[str] = Query(default=None),
    weekly_only: bool = False,
    school_section: str = SCHOOL_SECTION_INTERNATIONAL,
    academic_year: Optional[str] = None,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    query: Dict[str, Any] = school_section_query(school_section, academic_year)
    if current_user.get("role_name") == "Teacher":
        assigned = current_user.get("assigned_class_ids", [])
        if class_id and class_id not in assigned:
            return []
        query = {"$and": [query, {"class_id": {"$in": assigned} if assigned else {"$in": []}}]}
    if class_id:
        query = {"$and": [query, {"class_id": class_id}]}
    # sort_order lets us pin specific students above the default alphabetical order (lower sort_order wins).
    students = (
        await db.students.find(query, {"_id": 0})
        .sort([("sort_order", 1), ("full_name", 1)])
        .to_list(5000)
    )
    if week_id and students:
        student_ids = [student["id"] for student in students]
        scores = await db.student_scores.find(
            {"week_id": week_id, "student_id": {"$in": student_ids}}, {"_id": 0}
        ).to_list(5000)
        score_map = {score["student_id"]: score for score in scores}
        score_fields = [
            "attendance", "participation", "behavior", "homework",
            "quiz1", "quiz2", "quiz3", "quiz4",
            "chapter_test1_practical", "chapter_test2_practical",
            "quarter1_practical", "quarter1_theory", "quarter2_practical", "quarter2_theory",
            "chapter_test1", "chapter_test2",
        ]
        for student in students:
            for key in score_fields:
                student.pop(key, None)
            score = score_map.get(student["id"])
            if score:
                student["attendance"] = score.get("attendance")
                student["participation"] = score.get("participation")
                student["behavior"] = score.get("behavior")
                student["homework"] = score.get("homework")
                student["quiz1"] = score.get("quiz1")
                student["quiz2"] = score.get("quiz2")
                student["quiz3"] = score.get("quiz3")
                student["quiz4"] = score.get("quiz4")
                student["chapter_test1_practical"] = score.get("chapter_test1_practical")
                student["chapter_test2_practical"] = score.get("chapter_test2_practical")
                student["quarter1_practical"] = score.get("quarter1_practical")
                student["quarter1_theory"] = score.get("quarter1_theory")
                student["quarter2_practical"] = score.get("quarter2_practical")
                student["quarter2_theory"] = score.get("quarter2_theory")
        if weekly_only:
            return [enrich_student(student) for student in students]
        week_doc = await db.weeks.find_one({"id": week_id}, {"_id": 0})
        if week_doc:
            sem = week_doc.get("semester", 1)
            q = _week_quarter(week_doc)
            scores_by_student = await build_quarter_score_map_with_q1_spillover(student_ids, sem, q)
            for student in students:
                sw = scores_by_student.get(student["id"], {})
                totals = compute_quarter_totals(sw)
                student.update(totals)
                avg_9 = compute_avg_first_9_weeks(sw)
                avg_10_18 = compute_avg_weeks_10_18(sw)
                student["avg_first_9_weeks"] = avg_9
                student["avg_weeks_10_18"] = avg_10_18
                students_total_q1 = compute_students_total_for_assessment(sw, avg_first_9_weeks=avg_9, weeks_10_18=False)
                students_total_q2 = compute_students_total_for_assessment(sw, avg_weeks_10_18=avg_10_18, weeks_10_18=True)
                if q == 1:
                    # Quarter-wide quiz/chapter (not just the selected week) so Finals week matches Quizzes & Chapter page.
                    effective_q1 = _effective_scores_q1(sw)
                    student["quarter1_practical"] = effective_q1.get("quarter1_practical")
                    student["quarter1_theory"] = effective_q1.get("quarter1_theory")
                    student["total_marks_quiz_primary"] = effective_q1.get("quiz1")
                    student["total_marks_quiz_secondary"] = effective_q1.get("quiz2")
                    q1_best_quiz_candidates = [
                        v for v in (effective_q1.get("quiz1"), effective_q1.get("quiz2"))
                        if v is not None and not (isinstance(v, float) and pd.isna(v))
                    ]
                    q1_quarter_exam_fields = [
                        effective_q1.get("quarter1_practical"),
                        effective_q1.get("quarter1_theory"),
                    ]
                    student["total_marks_best_quiz"] = max(q1_best_quiz_candidates) if q1_best_quiz_candidates else None
                    student["total_marks_chapter_test"] = effective_q1.get("chapter_test1_practical")
                    student["total_marks_exam_practical"] = effective_q1.get("quarter1_practical")
                    student["total_marks_exam_theory"] = effective_q1.get("quarter1_theory")
                    student["total_marks_quarter_exams_total"] = (
                        round(
                            min(
                                20.0,
                                _safe_float_score(effective_q1.get("quarter1_practical"))
                                + _safe_float_score(effective_q1.get("quarter1_theory")),
                            ),
                            2,
                        )
                        if any(v is not None and not (isinstance(v, float) and pd.isna(v)) for v in q1_quarter_exam_fields)
                        else None
                    )
                    scores_dict_q1_eff = {
                        "quiz1": effective_q1.get("quiz1"),
                        "quiz2": effective_q1.get("quiz2"),
                        "chapter_test1_practical": effective_q1.get("chapter_test1_practical"),
                    }
                    res_q1 = compute_assessment_combined(
                        scores_dict_q1_eff,
                        avg_first_9_weeks=avg_9,
                        students_total_override=students_total_q1,
                    )
                    student["assessment_combined_total"] = res_q1.get("combined_total")
                    student["assessment_performance_level"] = res_q1.get("performance_level")
                    student["assessment_performance_label"] = res_q1.get("performance_label")
                    st_q1 = res_q1.get("students_total")
                    student["assessment_weekly_subtotal"] = st_q1
                    if res_q1.get("combined_total") is not None and st_q1 is not None:
                        student["assessment_marks_subtotal"] = round(
                            float(res_q1["combined_total"]) - float(st_q1), 2
                        )
                    else:
                        student["assessment_marks_subtotal"] = None
                    student["assessment_q2_combined_total"] = None
                    student["assessment_q2_performance_level"] = None
                    student["assessment_q2_performance_label"] = None
                    student["assessment_q2_weekly_subtotal"] = None
                    student["assessment_q2_marks_subtotal"] = None
                    res_final_q1 = compute_final_exams_combined(
                        effective_q1, avg_first_9_weeks=avg_9, quarter=1, students_total_override=students_total_q1
                    )
                    student["final_exams_combined_total"] = res_final_q1.get("combined_total")
                    student["final_exams_performance_level"] = res_final_q1.get("performance_level")
                    student["final_exams_performance_label"] = res_final_q1.get("performance_label")
                    student["final_exams_q2_combined_total"] = None
                    student["final_exams_q2_performance_level"] = None
                    student["final_exams_q2_performance_label"] = None
                else:
                    student["assessment_combined_total"] = None
                    student["assessment_performance_level"] = None
                    student["assessment_performance_label"] = None
                    student["assessment_weekly_subtotal"] = None
                    student["assessment_marks_subtotal"] = None
                    effective_q2 = _effective_scores_q2(sw)
                    student["quarter2_practical"] = effective_q2.get("quarter2_practical")
                    student["quarter2_theory"] = effective_q2.get("quarter2_theory")
                    student["total_marks_quiz_primary"] = effective_q2.get("quiz3")
                    student["total_marks_quiz_secondary"] = effective_q2.get("quiz4")
                    q2_best_quiz_candidates = [
                        v for v in (effective_q2.get("quiz3"), effective_q2.get("quiz4"))
                        if v is not None and not (isinstance(v, float) and pd.isna(v))
                    ]
                    q2_quarter_exam_fields = [
                        effective_q2.get("quarter2_practical"),
                        effective_q2.get("quarter2_theory"),
                    ]
                    student["total_marks_best_quiz"] = max(q2_best_quiz_candidates) if q2_best_quiz_candidates else None
                    student["total_marks_chapter_test"] = effective_q2.get("chapter_test2_practical")
                    student["total_marks_exam_practical"] = effective_q2.get("quarter2_practical")
                    student["total_marks_exam_theory"] = effective_q2.get("quarter2_theory")
                    student["total_marks_quarter_exams_total"] = (
                        round(
                            min(
                                20.0,
                                _safe_float_score(effective_q2.get("quarter2_practical"))
                                + _safe_float_score(effective_q2.get("quarter2_theory")),
                            ),
                            2,
                        )
                        if any(v is not None and not (isinstance(v, float) and pd.isna(v)) for v in q2_quarter_exam_fields)
                        else None
                    )
                    scores_dict_q2_eff = {
                        "quiz3": effective_q2.get("quiz3"),
                        "quiz4": effective_q2.get("quiz4"),
                        "chapter_test2_practical": effective_q2.get("chapter_test2_practical"),
                    }
                    res_q2 = compute_assessment_combined_q2(
                        scores_dict_q2_eff,
                        avg_weeks_10_18=avg_10_18,
                        students_total_override=students_total_q2,
                    )
                    student["assessment_q2_combined_total"] = res_q2.get("combined_total")
                    student["assessment_q2_performance_level"] = res_q2.get("performance_level")
                    student["assessment_q2_performance_label"] = res_q2.get("performance_label")
                    st_q2 = res_q2.get("students_total")
                    student["assessment_q2_weekly_subtotal"] = st_q2
                    if res_q2.get("combined_total") is not None and st_q2 is not None:
                        student["assessment_q2_marks_subtotal"] = round(
                            float(res_q2["combined_total"]) - float(st_q2), 2
                        )
                    else:
                        student["assessment_q2_marks_subtotal"] = None
                    res_final_q2 = compute_final_exams_combined(
                        effective_q2, avg_weeks_10_18=avg_10_18, quarter=2, students_total_override=students_total_q2
                    )
                    student["final_exams_combined_total"] = None
                    student["final_exams_performance_level"] = None
                    student["final_exams_performance_label"] = None
                    student["final_exams_q2_combined_total"] = res_final_q2.get("combined_total")
                    student["final_exams_q2_performance_level"] = res_final_q2.get("performance_level")
                    student["final_exams_q2_performance_label"] = res_final_q2.get("performance_label")
    return [enrich_student(student) for student in students]


@api_router.post("/students")
async def create_student(payload: StudentCreate, current_user: Dict[str, Any] = Depends(get_current_user)):
    if current_user.get("role_name") == "Teacher":
        assigned = current_user.get("assigned_class_ids") or []
        if payload.class_id not in assigned:
            raise HTTPException(status_code=403, detail="You can only add students to classes assigned to you.")
    class_doc = await db.classes.find_one({"id": payload.class_id}, {"_id": 0})
    if not class_doc:
        raise HTTPException(status_code=404, detail="Class not found")
    student_data = payload.model_dump()
    week_id = student_data.pop("week_id", None)
    requested_section = normalize_school_section(student_data.get("school_section"))
    class_section = record_school_section(class_doc)
    if requested_section != class_section:
        raise HTTPException(status_code=409, detail="Student and class must belong to the same school section")
    student_data["class_name"] = class_doc["name"]
    student_data["school_section"] = class_section
    student_data["academic_year"] = student_data.get("academic_year") or class_doc.get("academic_year") or current_academic_year()
    if class_section == SCHOOL_SECTION_ARABIC and week_id:
        raise HTTPException(status_code=409, detail="Arabic-section grades must use the quarter /100 grading endpoint")
    for field in [
        "attendance",
        "participation",
        "behavior",
        "homework",
        "quiz1",
        "quiz2",
        "quiz3",
        "quiz4",
        "chapter_test1_practical",
        "chapter_test2_practical",
        "quarter1_practical",
        "quarter1_theory",
        "quarter2_practical",
        "quarter2_theory",
    ]:
        student_data[field] = normalize_score(student_data.get(field))
    if student_data.get("chapter_test1_practical") is not None:
        student_data["chapter_test1"] = student_data.get("chapter_test1_practical")
    if student_data.get("chapter_test2_practical") is not None:
        student_data["chapter_test2"] = student_data.get("chapter_test2_practical")
    student_record = StudentRecord(**student_data)
    student_document = student_record.model_dump()
    if record_school_section(student_document) == SCHOOL_SECTION_ARABIC:
        student_document["sort_order"] = ROSTER_ORDER_UNSET
    await db.students.insert_one(student_document)
    if week_id:
        score = StudentScoreRecord(
            student_id=student_record.id,
            week_id=week_id,
            attendance=student_record.attendance,
            participation=student_record.participation,
            behavior=student_record.behavior,
            homework=student_record.homework,
            quiz1=student_record.quiz1,
            quiz2=student_record.quiz2,
            quiz3=student_record.quiz3,
            quiz4=student_record.quiz4,
            chapter_test1_practical=student_record.chapter_test1_practical,
            chapter_test2_practical=student_record.chapter_test2_practical,
            quarter1_practical=student_record.quarter1_practical,
            quarter1_theory=student_record.quarter1_theory,
            quarter2_practical=student_record.quarter2_practical,
            quarter2_theory=student_record.quarter2_theory,
        )
        await db.student_scores.insert_one(score.model_dump())
    await log_user_action(current_user, "student_add", f"Added student {student_record.full_name} to {class_doc.get('name', payload.class_id)}")
    return enrich_student(student_record.model_dump())


@api_router.put("/students/{student_id}")
async def update_student(student_id: str, payload: StudentUpdate, current_user: Dict[str, Any] = Depends(get_current_user)):
    update_data = {k: v for k, v in payload.model_dump(exclude_unset=True).items()}
    week_id = update_data.pop("week_id", None)
    existing_scope = await db.students.find_one({"id": student_id}, {"_id": 0, "school_section": 1})
    if week_id and record_school_section(existing_scope) == SCHOOL_SECTION_ARABIC:
        raise HTTPException(status_code=409, detail="Arabic-section grades must use the quarter /100 grading endpoint")
    if "class_id" in update_data:
        class_doc = await db.classes.find_one({"id": update_data["class_id"]}, {"_id": 0})
        if not class_doc:
            raise HTTPException(status_code=404, detail="Class not found")
        update_data["class_name"] = class_doc["name"]
        existing_student = await db.students.find_one({"id": student_id}, {"_id": 0, "school_section": 1})
        requested_section = normalize_school_section(update_data.get("school_section") or record_school_section(existing_student))
        class_section = record_school_section(class_doc)
        if requested_section != class_section:
            raise HTTPException(status_code=409, detail="Student and class must belong to the same school section")
        update_data["school_section"] = class_section
        update_data["academic_year"] = update_data.get("academic_year") or class_doc.get("academic_year") or current_academic_year()
    for field in [
        "attendance",
        "participation",
        "behavior",
        "homework",
        "quiz1",
        "quiz2",
        "quiz3",
        "quiz4",
        "chapter_test1_practical",
        "chapter_test2_practical",
        "quarter1_practical",
        "quarter1_theory",
        "quarter2_practical",
        "quarter2_theory",
    ]:
        if field in update_data:
            update_data[field] = normalize_score(update_data[field])
    if "chapter_test1_practical" in update_data:
        update_data["chapter_test1"] = update_data.get("chapter_test1_practical")
    if "chapter_test2_practical" in update_data:
        update_data["chapter_test2"] = update_data.get("chapter_test2_practical")
    update_data["updated_at"] = iso_now()
    score_fields_put = {
        "attendance", "participation", "behavior", "homework",
        "quiz1", "quiz2", "quiz3", "quiz4",
        "chapter_test1_practical", "chapter_test2_practical",
        "quarter1_practical", "quarter1_theory", "quarter2_practical", "quarter2_theory",
        "chapter_test1", "chapter_test2",
    }
    if week_id:
        student_update = {k: v for k, v in update_data.items() if k not in score_fields_put}
        result = await db.students.find_one_and_update({"id": student_id}, {"$set": student_update}, return_document=True)
        if not result:
            raise HTTPException(status_code=404, detail="Student not found")
        await db.student_scores.update_one(
            {"student_id": student_id, "week_id": week_id},
            {
                "$set": {
                    "attendance": update_data.get("attendance"),
                    "participation": update_data.get("participation"),
                    "behavior": update_data.get("behavior"),
                    "homework": update_data.get("homework"),
                    "quiz1": update_data.get("quiz1"),
                    "quiz2": update_data.get("quiz2"),
                    "quiz3": update_data.get("quiz3"),
                    "quiz4": update_data.get("quiz4"),
                    "chapter_test1_practical": update_data.get("chapter_test1_practical"),
                    "chapter_test2_practical": update_data.get("chapter_test2_practical"),
                    "quarter1_practical": update_data.get("quarter1_practical"),
                    "quarter1_theory": update_data.get("quarter1_theory"),
                    "quarter2_practical": update_data.get("quarter2_practical"),
                    "quarter2_theory": update_data.get("quarter2_theory"),
                    "updated_at": iso_now(),
                }
            },
            upsert=True,
        )
        score_doc = await db.student_scores.find_one({"student_id": student_id, "week_id": week_id}, {"_id": 0})
        if score_doc:
            for key in list(score_doc.keys()):
                if key != "student_id" and key != "week_id":
                    result[key] = score_doc.get(key)
    else:
        result = await db.students.find_one_and_update({"id": student_id}, {"$set": update_data}, return_document=True)
        if not result:
            raise HTTPException(status_code=404, detail="Student not found")
    result.pop("_id", None)
    name = result.get("full_name", student_id)
    await log_user_action(current_user, "student_update", f"Updated student {name}")
    return enrich_student(result)


@api_router.post("/students/bulk-scores")
async def bulk_update_scores(payload: BulkScoresPayload, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Bulk update scores in one DB round-trip for speed (no per-student round-trips)."""
    target_ids = [item.id for item in payload.updates]
    arabic_target = await db.students.find_one(
        {"id": {"$in": target_ids}, "school_section": SCHOOL_SECTION_ARABIC}, {"_id": 0, "id": 1}
    )
    if arabic_target:
        raise HTTPException(status_code=409, detail="Arabic-section grades must use the quarter /100 grading endpoint")
    score_field_names = {
        "attendance", "participation", "behavior", "homework",
        "quiz1", "quiz2", "quiz3", "quiz4",
        "chapter_test1_practical", "chapter_test2_practical",
        "quarter1_practical", "quarter1_theory", "quarter2_practical", "quarter2_theory",
        "updated_at",
    }
    operations = []
    for item in payload.updates:
        update_data = {
            k: normalize_score(v)
            for k, v in item.model_dump(exclude_unset=True).items()
            if k
            in {
                "attendance",
                "participation",
                "behavior",
                "homework",
                "quiz1",
                "quiz2",
                "quiz3",
                "quiz4",
                "chapter_test1_practical",
                "chapter_test2_practical",
                "quarter1_practical",
                "quarter1_theory",
                "quarter2_practical",
                "quarter2_theory",
            }
        }
        if not update_data:
            continue
        if "chapter_test1_practical" in update_data:
            update_data["chapter_test1"] = update_data.get("chapter_test1_practical")
        if "chapter_test2_practical" in update_data:
            update_data["chapter_test2"] = update_data.get("chapter_test2_practical")
        update_data["updated_at"] = iso_now()
        set_dict = {k: update_data[k] for k in score_field_names if k in update_data}
        if payload.week_id and set_dict:
            operations.append(
                UpdateOne(
                    {"student_id": item.id, "week_id": payload.week_id},
                    {"$set": set_dict},
                    upsert=True,
                )
            )
        else:
            operations.append(
                UpdateOne(
                    {"id": item.id},
                    {"$set": update_data},
                )
            )
    if not operations:
        return {"status": "updated", "updated": 0}
    collection = db.student_scores if payload.week_id else db.students
    result = await collection.bulk_write(operations)
    updated = (result.upserted_count or 0) + (result.modified_count or 0)
    scope = "week scores" if payload.week_id else "student records"
    await log_user_action(current_user, "scores_bulk_update", f"Bulk updated {updated} {scope}")
    return {"status": "updated", "updated": updated}


@api_router.get("/students/import-template")
async def download_import_template(
    week_id: Optional[str] = Query(default=None),
    class_id: Optional[str] = Query(default=None),
    view: Optional[str] = Query(default=None),
    semester: Optional[int] = Query(default=None),
    quarter: Optional[int] = Query(default=None),
    school_section: str = Query(default=SCHOOL_SECTION_INTERNATIONAL),
    academic_year: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Return an Excel template for the score sheet / student import.
    If view=assessment: columns match Assessment Marks page (Quiz 1, Quiz 2, Chapter Test 1 Practical, Total Score, Performance Level).
    If view=final_exams: columns match Final Exams + Assessment (1st Quarter Practical (10), 1st Quarter Theoretical (10), Total Score, Performance Level).
    Otherwise: Students page columns (Attendance, Participation, Behavior, Homework, Total Score, Performance Level).
    If class_id is provided, rows are pre-filled with student names and class; otherwise one empty row.
    """
    normalized_section = normalize_school_section(school_section)
    scoped_year = academic_year or current_academic_year()
    arabic_import_view = normalized_section == SCHOOL_SECTION_ARABIC
    view_lower = (view or "").lower()
    assessment_view = view_lower == "assessment"
    assessment_q2_view = view_lower == "assessment_q2"
    final_exams_view = view_lower == "final_exams"
    final_exams_q2_view = view_lower == "final_exams_q2"
    total_marks_view = view_lower == "total_marks"
    total_marks_q2_view = view_lower == "total_marks_q2"
    exam_practical_header, exam_theory_header = _quarter_exam_export_headers(
        semester, quarter, view_lower
    )
    if class_id:
        students = await get_students(
            class_id=class_id,
            week_id=None if arabic_import_view else week_id,
            school_section=normalized_section,
            academic_year=scoped_year,
            current_user=current_user,
        )
        if students:
            if arabic_import_view:
                template_rows = [
                    {"Student Name": s.get("full_name"), "Class": s.get("class_name")}
                    for s in students
                ]
            elif assessment_view:
                template_rows = [
                    {
                        "Student Name": s.get("full_name"),
                        "Class": s.get("class_name"),
                        "Quiz 1 (5)": "",
                        "Quiz 2 (5)": "",
                        "Chapter Test 1 (Practical) (10)": "",
                        "Total Score": "",
                        "Performance Level": "",
                    }
                    for s in students
                ]
            elif assessment_q2_view:
                template_rows = [
                    {
                        "Student Name": s.get("full_name"),
                        "Class": s.get("class_name"),
                        "Quiz 3 (5)": "",
                        "Quiz 4 (5)": "",
                        "Chapter Test 2 (Practical) (10)": "",
                        "Total Score": "",
                        "Performance Level": "",
                    }
                    for s in students
                ]
            elif final_exams_view:
                template_rows = [
                    {
                        "Student Name": s.get("full_name"),
                        "Class": s.get("class_name"),
                        exam_practical_header: "",
                        exam_theory_header: "",
                        "Total Score": "",
                        "Performance Level": "",
                    }
                    for s in students
                ]
            elif final_exams_q2_view:
                template_rows = [
                    {
                        "Student Name": s.get("full_name"),
                        "Class": s.get("class_name"),
                        exam_practical_header: "",
                        exam_theory_header: "",
                        "Total Score": "",
                        "Performance Level": "",
                    }
                    for s in students
                ]
            elif total_marks_view:
                template_rows = [
                    {
                        "Student Name": s.get("full_name"),
                        "Class": s.get("class_name"),
                        "Quiz 1 (5)": "",
                        "Quiz 2 (5)": "",
                        "Chapter Test 1 (Practical) (10)": "",
                        "Homework (5)": "",
                        "Attendance (2.5)": "",
                        "Participation (2.5)": "",
                        "Project (5)": "",
                        exam_practical_header: "",
                        exam_theory_header: "",
                        "Quarter Exams Total (20)": "",
                        "Total Marks (50)": "",
                    }
                    for s in students
                ]
            elif total_marks_q2_view:
                template_rows = [
                    {
                        "Student Name": s.get("full_name"),
                        "Class": s.get("class_name"),
                        "Quiz 3 (5)": "",
                        "Quiz 4 (5)": "",
                        "Chapter Test 2 (Practical) (10)": "",
                        "Homework (5)": "",
                        "Attendance (2.5)": "",
                        "Participation (2.5)": "",
                        "Project (5)": "",
                        exam_practical_header: "",
                        exam_theory_header: "",
                        "Quarter Exams Total (20)": "",
                        "Total Marks (50)": "",
                    }
                    for s in students
                ]
            else:
                template_rows = [
                    {
                        "Student Name": s.get("full_name"),
                        "Class": s.get("class_name"),
                        "Attendance (2.5)": "",
                        "Participation (2.5)": "",
                        "Project (5)": "",
                        "Homework (5)": "",
                        "Total Score": "",
                        "Performance Level": "",
                    }
                    for s in students
                ]
        else:
            if arabic_import_view:
                empty_row = {"Student Name": "", "Class": ""}
            elif assessment_view:
                empty_row = {"Student Name": "", "Class": "", "Quiz 1 (5)": "", "Quiz 2 (5)": "", "Chapter Test 1 (Practical) (10)": "", "Total Score": "", "Performance Level": ""}
            elif assessment_q2_view:
                empty_row = {"Student Name": "", "Class": "", "Quiz 3 (5)": "", "Quiz 4 (5)": "", "Chapter Test 2 (Practical) (10)": "", "Total Score": "", "Performance Level": ""}
            elif final_exams_view:
                empty_row = {"Student Name": "", "Class": "", exam_practical_header: "", exam_theory_header: "", "Total Score": "", "Performance Level": ""}
            elif final_exams_q2_view:
                empty_row = {"Student Name": "", "Class": "", exam_practical_header: "", exam_theory_header: "", "Total Score": "", "Performance Level": ""}
            elif total_marks_view:
                empty_row = {
                    "Student Name": "",
                    "Class": "",
                    "Quiz 1 (5)": "",
                    "Quiz 2 (5)": "",
                    "Chapter Test 1 (Practical) (10)": "",
                    "Homework (5)": "",
                    "Attendance (2.5)": "",
                    "Participation (2.5)": "",
                    "Project (5)": "",
                    exam_practical_header: "",
                    exam_theory_header: "",
                    "Quarter Exams Total (20)": "",
                    "Total Marks (50)": "",
                }
            elif total_marks_q2_view:
                empty_row = {
                    "Student Name": "",
                    "Class": "",
                    "Quiz 3 (5)": "",
                    "Quiz 4 (5)": "",
                    "Chapter Test 2 (Practical) (10)": "",
                    "Homework (5)": "",
                    "Attendance (2.5)": "",
                    "Participation (2.5)": "",
                    "Project (5)": "",
                    exam_practical_header: "",
                    exam_theory_header: "",
                    "Quarter Exams Total (20)": "",
                    "Total Marks (50)": "",
                }
            else:
                empty_row = {"Student Name": "", "Class": "", "Attendance (2.5)": "", "Participation (2.5)": "", "Project (5)": "", "Homework (5)": "", "Total Score": "", "Performance Level": ""}
            template_rows = [empty_row]
    else:
        if arabic_import_view:
            empty_row = {"Student Name": "", "Class": ""}
        elif assessment_view:
            empty_row = {"Student Name": "", "Class": "", "Quiz 1 (5)": "", "Quiz 2 (5)": "", "Chapter Test 1 (Practical) (10)": "", "Total Score": "", "Performance Level": ""}
        elif assessment_q2_view:
            empty_row = {"Student Name": "", "Class": "", "Quiz 3 (5)": "", "Quiz 4 (5)": "", "Chapter Test 2 (Practical) (10)": "", "Total Score": "", "Performance Level": ""}
        elif final_exams_view:
            empty_row = {"Student Name": "", "Class": "", exam_practical_header: "", exam_theory_header: "", "Total Score": "", "Performance Level": ""}
        elif final_exams_q2_view:
            empty_row = {"Student Name": "", "Class": "", exam_practical_header: "", exam_theory_header: "", "Total Score": "", "Performance Level": ""}
        elif total_marks_view:
            empty_row = {
                "Student Name": "",
                "Class": "",
                "Quiz 1 (5)": "",
                "Quiz 2 (5)": "",
                "Chapter Test 1 (Practical) (10)": "",
                "Homework (5)": "",
                "Attendance (2.5)": "",
                "Participation (2.5)": "",
                "Project (5)": "",
                exam_practical_header: "",
                exam_theory_header: "",
                "Quarter Exams Total (20)": "",
                "Total Marks (50)": "",
            }
        elif total_marks_q2_view:
            empty_row = {
                "Student Name": "",
                "Class": "",
                "Quiz 3 (5)": "",
                "Quiz 4 (5)": "",
                "Chapter Test 2 (Practical) (10)": "",
                "Homework (5)": "",
                "Attendance (2.5)": "",
                "Participation (2.5)": "",
                "Project (5)": "",
                exam_practical_header: "",
                exam_theory_header: "",
                "Quarter Exams Total (20)": "",
                "Total Marks (50)": "",
            }
        else:
            empty_row = {"Student Name": "", "Class": "", "Attendance (2.5)": "", "Participation (2.5)": "", "Project (5)": "", "Homework (5)": "", "Total Score": "", "Performance Level": ""}
        template_rows = [empty_row]
    df = pd.DataFrame(template_rows)
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
        df.to_excel(writer, index=False, sheet_name="Score Sheet")
        sheet = writer.sheets["Score Sheet"]
        center_fmt = writer.book.add_format({"align": "center"})
        for col in range(len(df.columns)):
            sheet.set_column(col, col, 16, center_fmt)
    buffer.seek(0)
    filename = "arabic_students_import_template.xlsx" if arabic_import_view else "student_score_sheet_template.xlsx"
    headers = {"Content-Disposition": f"attachment; filename={filename}"}
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


@api_router.get("/students/export")
async def export_students_marks(
    week_id: Optional[str] = Query(default=None),
    class_id: Optional[str] = Query(default=None),
    view: Optional[str] = Query(default=None),
    semester: Optional[int] = Query(default=None),
    quarter: Optional[int] = Query(default=None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    students = await get_students(class_id=class_id, week_id=week_id, current_user=current_user)
    view_lower = (view or "").lower()
    assessment_view = view_lower == "assessment"
    assessment_q2_view = view_lower == "assessment_q2"
    final_exams_view = view_lower == "final_exams"
    final_exams_q2_view = view_lower == "final_exams_q2"
    total_marks_view = view_lower == "total_marks"
    total_marks_q2_view = view_lower == "total_marks_q2"
    exam_practical_header, exam_theory_header = _quarter_exam_export_headers(
        semester, quarter, view_lower
    )
    export_rows = []
    def _plain_score_display(value):
        if value is None or (isinstance(value, float) and pd.isna(value)):
            return ""
        num = round(float(value), 2)
        return int(num) if float(num).is_integer() else num
    def _quarter_exam_total_display(practical, theory):
        values = [practical, theory]
        if all(v is None or (isinstance(v, float) and pd.isna(v)) for v in values):
            return ""
        practical_num = _safe_float_score(practical)
        theory_num = _safe_float_score(theory)
        total = min(20.0, max(0.0, practical_num + theory_num))
        total = round(total, 2)
        return int(total) if float(total).is_integer() else total
    for student in students:
        if assessment_view:
            combined = compute_assessment_combined(
                {
                    "attendance": student.get("attendance"),
                    "participation": student.get("participation"),
                    "behavior": student.get("behavior"),
                    "homework": student.get("homework"),
                    "quiz1": student.get("quiz1"),
                    "quiz2": student.get("quiz2"),
                    "chapter_test1_practical": student.get("chapter_test1_practical"),
                },
                avg_first_9_weeks=student.get("avg_first_9_weeks"),
            )
            total_display = f"{combined['combined_total']}/30" if combined.get("combined_total") is not None else ""
            export_rows.append(
                {
                    "Student Name": student.get("full_name"),
                    "Class": student.get("class_name"),
                    "Quiz 1 (5)": student.get("quiz1"),
                    "Quiz 2 (5)": student.get("quiz2"),
                    "Chapter Test 1 (Practical) (10)": student.get("chapter_test1_practical"),
                    "Total Score": total_display,
                    "Performance Level": combined.get("performance_label") or "No Data",
                }
            )
        elif assessment_q2_view:
            combined = compute_assessment_combined_q2(
                {
                    "attendance": student.get("attendance"),
                    "participation": student.get("participation"),
                    "behavior": student.get("behavior"),
                    "homework": student.get("homework"),
                    "quiz3": student.get("quiz3"),
                    "quiz4": student.get("quiz4"),
                    "chapter_test2_practical": student.get("chapter_test2_practical"),
                },
                avg_weeks_10_18=student.get("avg_weeks_10_18"),
            )
            total_display = f"{combined['combined_total']}/30" if combined.get("combined_total") is not None else ""
            export_rows.append(
                {
                    "Student Name": student.get("full_name"),
                    "Class": student.get("class_name"),
                    "Quiz 3 (5)": student.get("quiz3"),
                    "Quiz 4 (5)": student.get("quiz4"),
                    "Chapter Test 2 (Practical) (10)": student.get("chapter_test2_practical"),
                    "Total Score": total_display,
                    "Performance Level": combined.get("performance_label") or "No Data",
                }
            )
        elif final_exams_view:
            combined = compute_final_exams_combined(
                {
                    "attendance": student.get("attendance"),
                    "participation": student.get("participation"),
                    "behavior": student.get("behavior"),
                    "homework": student.get("homework"),
                    "quiz1": student.get("quiz1"),
                    "quiz2": student.get("quiz2"),
                    "chapter_test1_practical": student.get("chapter_test1_practical"),
                    "quarter1_practical": student.get("quarter1_practical"),
                    "quarter1_theory": student.get("quarter1_theory"),
                },
                avg_first_9_weeks=student.get("avg_first_9_weeks"),
            )
            total_display = _plain_score_display(combined.get("combined_total"))
            export_rows.append(
                {
                    "Student Name": student.get("full_name"),
                    "Class": student.get("class_name"),
                    exam_practical_header: student.get("quarter1_practical"),
                    exam_theory_header: student.get("quarter1_theory"),
                    "Total Score": total_display,
                    "Performance Level": combined.get("performance_label") or "No Data",
                    "Quarter Exams Total (20)": _quarter_exam_total_display(
                        student.get("quarter1_practical"),
                        student.get("quarter1_theory"),
                    ),
                }
            )
        elif final_exams_q2_view:
            combined = compute_final_exams_combined(
                {
                    "attendance": student.get("attendance"),
                    "participation": student.get("participation"),
                    "behavior": student.get("behavior"),
                    "homework": student.get("homework"),
                    "quiz1": student.get("quiz1"),
                    "quiz2": student.get("quiz2"),
                    "chapter_test1_practical": student.get("chapter_test1_practical"),
                    "quarter2_practical": student.get("quarter2_practical"),
                    "quarter2_theory": student.get("quarter2_theory"),
                },
                avg_weeks_10_18=student.get("avg_weeks_10_18"),
                quarter=2,
            )
            total_display = _plain_score_display(combined.get("combined_total"))
            export_rows.append(
                {
                    "Student Name": student.get("full_name"),
                    "Class": student.get("class_name"),
                    exam_practical_header: student.get("quarter2_practical"),
                    exam_theory_header: student.get("quarter2_theory"),
                    "Total Score": total_display,
                    "Performance Level": combined.get("performance_label") or "No Data",
                    "Quarter Exams Total (20)": _quarter_exam_total_display(
                        student.get("quarter2_practical"),
                        student.get("quarter2_theory"),
                    ),
                }
            )
        elif total_marks_view:
            total_display = _plain_score_display(student.get("final_exams_combined_total"))
            export_rows.append(
                {
                    "Student Name": student.get("full_name"),
                    "Class": student.get("class_name"),
                    "Quiz 1 (5)": _plain_score_display(student.get("total_marks_quiz_primary")),
                    "Quiz 2 (5)": _plain_score_display(student.get("total_marks_quiz_secondary")),
                    "Chapter Test 1 (Practical) (10)": _plain_score_display(student.get("total_marks_chapter_test")),
                    "Homework (5)": _plain_score_display(student.get("homework")),
                    "Attendance (2.5)": _plain_score_display(student.get("attendance")),
                    "Participation (2.5)": _plain_score_display(student.get("participation")),
                    "Project (5)": _plain_score_display(student.get("behavior")),
                    exam_practical_header: _plain_score_display(student.get("total_marks_exam_practical")),
                    exam_theory_header: _plain_score_display(student.get("total_marks_exam_theory")),
                    "Quarter Exams Total (20)": _plain_score_display(student.get("total_marks_quarter_exams_total")),
                    "Total Marks (50)": total_display,
                }
            )
        elif total_marks_q2_view:
            total_display = _plain_score_display(student.get("final_exams_q2_combined_total"))
            export_rows.append(
                {
                    "Student Name": student.get("full_name"),
                    "Class": student.get("class_name"),
                    "Quiz 3 (5)": _plain_score_display(student.get("total_marks_quiz_primary")),
                    "Quiz 4 (5)": _plain_score_display(student.get("total_marks_quiz_secondary")),
                    "Chapter Test 2 (Practical) (10)": _plain_score_display(student.get("total_marks_chapter_test")),
                    "Homework (5)": _plain_score_display(student.get("homework")),
                    "Attendance (2.5)": _plain_score_display(student.get("attendance")),
                    "Participation (2.5)": _plain_score_display(student.get("participation")),
                    "Project (5)": _plain_score_display(student.get("behavior")),
                    exam_practical_header: _plain_score_display(student.get("total_marks_exam_practical")),
                    exam_theory_header: _plain_score_display(student.get("total_marks_exam_theory")),
                    "Quarter Exams Total (20)": _plain_score_display(student.get("total_marks_quarter_exams_total")),
                    "Total Marks (50)": total_display,
                }
            )
        else:
            export_rows.append(
                {
                    "Student Name": student.get("full_name"),
                    "Class": student.get("class_name"),
                    "Attendance (2.5)": student.get("attendance"),
                    "Participation (2.5)": student.get("participation"),
                    "Project (5)": student.get("behavior"),
                    "Homework (5)": student.get("homework"),
                    "Total Score": student.get("total_score_raw") or student.get("total_score_normalized"),
                    "Performance Level": student.get("performance_label") or student.get("performance_level") or "No Data",
                }
            )
    df = pd.DataFrame(export_rows)
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
        df.to_excel(writer, index=False, sheet_name="Marks")
        sheet = writer.sheets["Marks"]
        center_fmt = writer.book.add_format({"align": "center"})
        for col in range(len(df.columns)):
            sheet.set_column(col, col, 16, center_fmt)
    buffer.seek(0)
    filename = (
        "assessment-marks.xlsx" if assessment_view
        else "assessment-marks-q2.xlsx" if assessment_q2_view
        else "final-exams-assessment.xlsx" if final_exams_view
        else "final-exams-assessment-q2.xlsx" if final_exams_q2_view
        else "total-marks.xlsx" if total_marks_view
        else "total-marks-q2.xlsx" if total_marks_q2_view
        else "students-marks.xlsx"
    )
    headers = {"Content-Disposition": f"attachment; filename={filename}"}
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


@api_router.post("/students/{student_id}/transfer")
async def transfer_student(student_id: str, payload: StudentTransferRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    class_doc = await db.classes.find_one({"id": payload.class_id}, {"_id": 0})
    if not class_doc:
        raise HTTPException(status_code=404, detail="Class not found")
    student_doc = await db.students.find_one({"id": student_id}, {"_id": 0})
    if not student_doc:
        raise HTTPException(status_code=404, detail="Student not found")
    if record_school_section(student_doc) != record_school_section(class_doc):
        raise HTTPException(status_code=409, detail="Students cannot be transferred between school sections")
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is not None and (student_doc.get("class_id") not in assigned or payload.class_id not in assigned):
        raise HTTPException(status_code=403, detail="Teachers may transfer students only between assigned classes")
    update_data = {
        "class_id": payload.class_id,
        "class_name": class_doc["name"],
        "updated_at": iso_now(),
    }
    if record_school_section(class_doc) == SCHOOL_SECTION_ARABIC:
        # A position taken from the old class list means nothing in the new one.
        update_data["sort_order"] = ROSTER_ORDER_UNSET
    result = await db.students.find_one_and_update(
        {"id": student_id}, {"$set": update_data}, return_document=True
    )
    if not result:
        raise HTTPException(status_code=404, detail="Student not found")
    result.pop("_id", None)
    await send_sms_notification(
        "student_transfer",
        {"student_name": result["full_name"], "class_name": class_doc["name"]},
    )
    await log_user_action(current_user, "student_transfer", f"Transferred {result['full_name']} to {class_doc['name']}")
    return enrich_student(result)


@api_router.post("/students/promote")
async def promote_students(payload: PromotionRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    promotion_settings = await get_promotion_settings()
    if not promotion_settings.get("enabled"):
        raise HTTPException(status_code=403, detail="Promotion is disabled")
    source_class = await db.classes.find_one({"id": payload.from_class_id}, {"_id": 0})
    target_class = await db.classes.find_one({"id": payload.to_class_id}, {"_id": 0})
    if not source_class or not target_class:
        raise HTTPException(status_code=404, detail="Class not found")
    if record_school_section(source_class) != record_school_section(target_class):
        raise HTTPException(status_code=409, detail="Students cannot be promoted between school sections")
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is not None and (payload.from_class_id not in assigned or payload.to_class_id not in assigned):
        raise HTTPException(status_code=403, detail="Teachers may promote students only between assigned classes")
    result = await db.students.update_many(
        {"class_id": payload.from_class_id},
        {"$set": {"class_id": payload.to_class_id, "class_name": target_class["name"], "updated_at": iso_now()}},
    )
    await send_sms_notification(
        "promotion",
        {"count": result.modified_count, "class_name": target_class["name"]},
    )
    await log_user_action(current_user, "promotion", f"Promoted {result.modified_count} students from {source_class['name']} to {target_class['name']}")
    return {"status": "promoted", "updated": result.modified_count}


@api_router.delete("/students")
async def delete_all_students(
    school_section: str = Query(default=SCHOOL_SECTION_INTERNATIONAL),
    academic_year: Optional[str] = Query(default=None),
    class_id: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(require_admin),
):
    """Delete students only from the selected section/year and optional exact class."""
    scope = school_section_query(school_section, academic_year)
    target_class = None
    if class_id:
        target_class = await db.classes.find_one(
            {"$and": [scope, {"id": class_id}]},
            {"_id": 0, "id": 1, "name": 1},
        )
        if not target_class:
            raise HTTPException(status_code=404, detail="student_delete_class_not_found")
        scope = {"$and": [scope, {"class_id": class_id}]}
    students = await db.students.find(scope, {"_id": 0, "id": 1}).to_list(50000)
    student_ids = [s["id"] for s in students]
    if not student_ids:
        return {
            "status": "deleted",
            "students_deleted": 0,
            "scores_deleted": 0,
            "arabic_scores_deleted": 0,
            "arabic_weekly_scores_deleted": 0,
            "target_class_id": class_id,
            "target_class_name": (target_class or {}).get("name"),
            "message": "No students to delete",
        }
    scores_result = await db.student_scores.delete_many({"student_id": {"$in": student_ids}})
    students_result = await db.students.delete_many({"id": {"$in": student_ids}})
    arabic_scores_result = await db.arabic_quarter_scores.delete_many({"student_id": {"$in": student_ids}})
    arabic_weekly_scores_result = await db.arabic_weekly_scores.delete_many({"student_id": {"$in": student_ids}})
    target_label = (target_class or {}).get("name") or f"{normalize_school_section(school_section)}/{academic_year or 'all years'}"
    await log_user_action(
        current_user,
        "students_delete_class" if class_id else "students_delete_all",
        f"Deleted {students_result.deleted_count} students from {target_label}: "
        f"{scores_result.deleted_count} International weekly, {arabic_weekly_scores_result.deleted_count} Arabic weekly, "
        f"and {arabic_scores_result.deleted_count} Arabic quarter score records",
    )
    return {
        "status": "deleted",
        "students_deleted": students_result.deleted_count,
        "scores_deleted": scores_result.deleted_count,
        "arabic_scores_deleted": arabic_scores_result.deleted_count,
        "arabic_weekly_scores_deleted": arabic_weekly_scores_result.deleted_count,
        "target_class_id": class_id,
        "target_class_name": (target_class or {}).get("name"),
    }


@api_router.delete("/students/{student_id}")
async def delete_student(student_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    student = await db.students.find_one({"id": student_id}, {"_id": 0})
    await db.students.delete_one({"id": student_id})
    await db.student_scores.delete_many({"student_id": student_id})
    await db.arabic_weekly_scores.delete_many({"student_id": student_id})
    await db.arabic_quarter_scores.delete_many({"student_id": student_id})
    if student:
        await send_sms_notification(
            "student_delete",
            {
                "student_name": student["full_name"],
                "class_name": student.get("class_name", "class"),
            },
        )
        await log_user_action(current_user, "student_delete", f"Deleted student {student['full_name']} ({student.get('class_name', '')})")
    return {"status": "deleted"}


@api_router.get("/roles", response_model=List[RoleRecord])
async def get_roles(current_user: Dict[str, Any] = Depends(require_admin)):
    roles = await db.roles.find({}, {"_id": 0}).sort("name", 1).to_list(200)
    return roles


@api_router.post("/roles", response_model=RoleRecord)
async def create_role(payload: RoleBase, current_user: Dict[str, Any] = Depends(require_admin)):
    role = RoleRecord(**payload.model_dump())
    await db.roles.insert_one(role.model_dump())
    return role


@api_router.put("/roles/{role_id}", response_model=RoleRecord)
async def update_role(role_id: str, payload: RoleUpdate, current_user: Dict[str, Any] = Depends(require_admin)):
    update_data = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    update_data["updated_at"] = iso_now()
    result = await db.roles.find_one_and_update({"id": role_id}, {"$set": update_data}, return_document=True)
    if not result:
        raise HTTPException(status_code=404, detail="Role not found")
    result.pop("_id", None)
    return result


@api_router.delete("/roles/{role_id}")
async def delete_role(role_id: str, current_user: Dict[str, Any] = Depends(require_admin)):
    await db.roles.delete_one({"id": role_id})
    return {"status": "deleted"}


@api_router.get("/users", response_model=List[UserRecord])
async def get_users(current_user: Dict[str, Any] = Depends(require_admin)):
    users = await db.users.find({}, {"_id": 0}).sort("name", 1).to_list(500)
    return users


@api_router.get("/gmail-pending-users", response_model=List[UserRecord])
async def get_gmail_pending_users(current_user: Dict[str, Any] = Depends(require_admin)):
    users = await db.users.find(
        {"gmail_approval_status": "pending"},
        {"_id": 0},
    ).sort("gmail_requested_at", -1).to_list(200)
    return users


@api_router.post("/users", response_model=UserRecord)
async def create_user(payload: UserCreate, current_user: Dict[str, Any] = Depends(require_admin)):
    role_doc = await db.roles.find_one({"id": payload.role_id}, {"_id": 0})
    if not role_doc:
        raise HTTPException(status_code=404, detail="Role not found")
    user_data = payload.model_dump()
    user_data["username"] = user_data.get("username", "").strip()
    if not user_data["username"]:
        raise HTTPException(status_code=400, detail="Username is required")
    if await db.users.find_one({"username": user_data.get("username")}, {"_id": 0}):
        raise HTTPException(status_code=400, detail="Username already exists")
    password = user_data.pop("password")
    user_data["password_hash"] = get_password_hash(password)
    user_data["role_name"] = role_doc["name"]
    user_data["auth_version"] = _coerce_auth_version(user_data.get("auth_version"))
    if user_data.get("permissions") is None:
        user_data["permissions"] = role_doc.get("permissions", [])
    user_data["schedule"] = normalize_schedule(user_data.get("schedule"))
    user = UserRecord(**user_data)
    insert_doc = user.model_dump()
    insert_doc["password_hash"] = user_data["password_hash"]
    await db.users.insert_one(insert_doc)
    return user


@api_router.put("/users/{user_id}", response_model=UserRecord)
async def update_user(user_id: str, payload: UserUpdate, current_user: Dict[str, Any] = Depends(require_admin)):
    update_data = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "password" in update_data:
        update_data["password_hash"] = get_password_hash(update_data.pop("password"))
    if "role_id" in update_data:
        role_doc = await db.roles.find_one({"id": update_data["role_id"]}, {"_id": 0})
        if not role_doc:
            raise HTTPException(status_code=404, detail="Role not found")
        update_data["role_name"] = role_doc["name"]
        if "permissions" not in update_data:
            update_data["permissions"] = role_doc.get("permissions", [])
    if "schedule" in update_data:
        update_data.update(current_international_timetable_fields(update_data.get("schedule")))
    update_data["updated_at"] = iso_now()
    result = await db.users.find_one_and_update({"id": user_id}, {"$set": update_data}, return_document=True)
    if not result:
        raise HTTPException(status_code=404, detail="User not found")
    result.pop("_id", None)
    await log_audit("User updated", result)
    return result


@api_router.post("/gmail-pending-users/{user_id}/approve", response_model=UserRecord)
async def approve_gmail_pending_user(
    user_id: str,
    payload: GmailPendingApprovalAction,
    current_user: Dict[str, Any] = Depends(require_admin),
):
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if (user.get("gmail_approval_status") or "").strip().lower() != "pending":
        raise HTTPException(status_code=400, detail="This Gmail account is no longer pending approval")
    if not (user.get("google_sub") or "").strip():
        raise HTTPException(status_code=400, detail="This Gmail request has no verified Google identity")
    now = iso_now()
    pure_google_account = (
        (user.get("auth_provider") or "local").strip().lower() == "google"
        and not user.get("password_hash")
    )
    update_data = {
        "gmail_approval_status": "approved",
        "gmail_approved_at": now,
        "gmail_approved_by": current_user.get("email") or current_user.get("name") or current_user.get("id"),
        "updated_at": now,
    }
    if pure_google_account:
        update_data["active"] = True
    await db.users.update_one({"id": user_id}, {"$set": update_data})
    result = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not result:
        raise HTTPException(status_code=404, detail="User not found")
    message = (
        f"Approved Gmail sign-in for {result.get('name') or ''} ({result.get('email') or ''})."
        + (f" Note: {payload.note.strip()}" if payload.note and payload.note.strip() else "")
    )
    await log_notification("gmail_login_approved", message, result.get("email") or "", "approved")
    await log_audit("Gmail account approved", result)
    return result


@api_router.post("/gmail-pending-users/{user_id}/reject", response_model=UserRecord)
async def reject_gmail_pending_user(
    user_id: str,
    payload: GmailPendingApprovalAction,
    current_user: Dict[str, Any] = Depends(require_admin),
):
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if (user.get("gmail_approval_status") or "").strip().lower() != "pending":
        raise HTTPException(status_code=400, detail="This Gmail account is no longer pending approval")
    if not (user.get("google_sub") or "").strip():
        raise HTTPException(status_code=400, detail="This Gmail request has no verified Google identity")
    now = iso_now()
    pure_google_account = (
        (user.get("auth_provider") or "local").strip().lower() == "google"
        and not user.get("password_hash")
    )
    update_data = {
        "gmail_approval_status": "rejected",
        "gmail_approved_at": now,
        "gmail_approved_by": current_user.get("email") or current_user.get("name") or current_user.get("id"),
        "updated_at": now,
    }
    if pure_google_account:
        update_data["active"] = False
    await db.users.update_one({"id": user_id}, {"$set": update_data})
    result = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not result:
        raise HTTPException(status_code=404, detail="User not found")
    message = (
        f"Rejected Gmail sign-in for {result.get('name') or ''} ({result.get('email') or ''})."
        + (f" Note: {payload.note.strip()}" if payload.note and payload.note.strip() else "")
    )
    await log_notification("gmail_login_rejected", message, result.get("email") or "", "rejected")
    await log_audit("Gmail account rejected", result)
    return result


@api_router.delete("/users/{user_id}")
async def delete_user(user_id: str, current_user: Dict[str, Any] = Depends(require_admin)):
    await db.users.delete_one({"id": user_id})
    return {"status": "deleted"}


@api_router.get("/users/{user_id}/audit", response_model=List[AuditLogRecord])
async def get_user_audit_logs(user_id: str, current_user: Dict[str, Any] = Depends(require_admin)):
    logs = await db.audit_logs.find({"target_user_id": user_id}, {"_id": 0}).sort("timestamp", -1).to_list(200)
    return logs


@api_router.get("/timetables/profile")
async def get_profile_timetable(
    school_section: str = SCHOOL_SECTION_INTERNATIONAL,
    academic_year: Optional[str] = None,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    section = normalize_school_section(school_section)
    year = normalize_timetable_academic_year(academic_year)
    user = await db.users.find_one({"id": current_user["id"]}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    schedule, legacy_fallback = resolve_user_timetable(user, section, year)
    return {
        "school_section": section,
        "academic_year": year,
        "schedule": schedule,
        "legacy_fallback": legacy_fallback,
    }


@api_router.put("/timetables/profile")
async def update_profile_timetable(
    payload: TimetableUpdate,
    school_section: str = SCHOOL_SECTION_INTERNATIONAL,
    academic_year: Optional[str] = None,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    section = normalize_school_section(school_section)
    year = normalize_timetable_academic_year(academic_year)
    key = timetable_storage_key(section, year)
    schedule = normalize_schedule(payload.schedule)
    now = iso_now()
    record = {
        "school_section": section,
        "academic_year": year,
        "schedule": schedule,
        "updated_at": now,
    }
    update_fields: Dict[str, Any] = {
        f"timetable_records.{key}": record,
        "updated_at": now,
    }
    # Keep legacy International timetable consumers working during the scoped migration.
    if section == SCHOOL_SECTION_INTERNATIONAL and year == current_academic_year():
        update_fields.update(current_international_timetable_fields(schedule, now))
    result = await db.users.update_one(
        {"id": current_user["id"]},
        {"$set": update_fields},
    )
    if not result.matched_count:
        raise HTTPException(status_code=404, detail="User not found")
    await log_user_action(
        current_user,
        "timetable_update",
        f"Updated {section} timetable for {year}",
    )
    return {
        "school_section": section,
        "academic_year": year,
        "schedule": schedule,
    }


@api_router.get("/users/profile", response_model=UserRecord)
async def get_user_profile(current_user: Dict[str, Any] = Depends(get_current_user)):
    user = await db.users.find_one({"id": current_user["id"]}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user["schedule"] = normalize_schedule(user.get("schedule"))
    return user


@api_router.put("/users/profile/update", response_model=UserRecord)
async def update_user_profile(
    payload: UserProfileUpdate,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    user = await db.users.find_one({"id": current_user["id"]}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    update_data = {
        k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None
    }
    if "name" in update_data:
        update_data["name"] = (update_data["name"] or "").strip()
        if not update_data["name"]:
            raise HTTPException(status_code=400, detail="Name is required")
    if "email" in update_data:
        update_data["email"] = (update_data["email"] or "").strip()
        if not update_data["email"]:
            raise HTTPException(status_code=400, detail="Email is required")
    if "username" in update_data:
        update_data["username"] = (update_data["username"] or "").strip()
        if not update_data["username"]:
            raise HTTPException(status_code=400, detail="Username is required")
        existing = await db.users.find_one(
            {"username": update_data["username"], "id": {"$ne": user["id"]}},
            {"_id": 0},
        )
        if existing:
            raise HTTPException(status_code=400, detail="Username already exists")
    if "phone" in update_data:
        update_data["phone"] = (update_data["phone"] or "").strip() or None
    password_changed = False
    if "password" in update_data:
        pwd = (update_data.pop("password") or "").strip()
        if pwd:
            password_changed = True
            update_data["password_hash"] = get_password_hash(pwd)
    if "schedule" in update_data:
        update_data.update(current_international_timetable_fields(update_data.get("schedule")))
    update_data["updated_at"] = iso_now()
    await db.users.update_one({"id": user["id"]}, {"$set": update_data})
    result = await db.users.find_one({"id": user["id"]}, {"_id": 0})
    if not result:
        raise HTTPException(status_code=404, detail="User not found")
    await log_audit("Profile updated", result)
    await log_user_action(current_user, "profile_update", "Updated profile/schedule")
    if current_user.get("role_name") == "Teacher" and password_changed:
        admin_recipients = await get_admin_notification_recipients()
        admin_label = ", ".join(admin_recipients) if admin_recipients else "Admin"
        teacher_identity = result.get("name") or result.get("username") or result.get("email") or result.get("id")
        message = (
            f"قام المعلم {teacher_identity} بتغيير كلمة مرور حسابه "
            f"(اسم المستخدم: {result.get('username') or '—'}، البريد: {result.get('email') or '—'}). / "
            f"Teacher {teacher_identity} changed their account password "
            f"(username: {result.get('username') or '—'}, email: {result.get('email') or '—'})."
        )
        await log_notification("password_change", message, admin_label, "info")
    return result


@api_router.get("/teachers")
async def list_teachers(current_user: Dict[str, Any] = Depends(require_admin)):
    teachers = await db.users.find({"role_name": "Teacher"}, {"_id": 0}).to_list(200)
    for teacher in teachers:
        teacher["schedule"] = normalize_schedule(teacher.get("schedule"))
    return teachers


@api_router.get("/teachers/{teacher_id}")
async def get_teacher_profile(teacher_id: str, current_user: Dict[str, Any] = Depends(require_admin)):
    teacher = await db.users.find_one({"id": teacher_id}, {"_id": 0})
    if not teacher:
        raise HTTPException(status_code=404, detail="Teacher not found")
    teacher["schedule"] = normalize_schedule(teacher.get("schedule"))
    assigned_classes = await db.classes.find({"id": {"$in": teacher.get("assigned_class_ids", [])}}, {"_id": 0}).to_list(200)
    class_performance = await _build_class_summary_list(assigned_classes)
    audit_logs = await db.audit_logs.find({"target_user_id": teacher_id}, {"_id": 0}).sort("timestamp", -1).to_list(100)
    return {
        "teacher": teacher,
        "assigned_classes": assigned_classes,
        "class_performance": class_performance,
        "audit_logs": audit_logs,
    }


@api_router.put("/teachers/{teacher_id}")
async def update_teacher_profile(teacher_id: str, payload: TeacherProfileUpdate, current_user: Dict[str, Any] = Depends(require_admin)):
    teacher = await db.users.find_one({"id": teacher_id}, {"_id": 0})
    if not teacher:
        raise HTTPException(status_code=404, detail="Teacher not found")
    update_data = {
        k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None
    }
    if "assigned_class_ids" in payload.model_dump(exclude_unset=True):
        update_data["assigned_class_ids"] = payload.assigned_class_ids if payload.assigned_class_ids is not None else []
    if "schedule" in update_data:
        update_data.update(current_international_timetable_fields(update_data.get("schedule")))
    update_data["updated_at"] = iso_now()
    await db.users.update_one({"id": teacher_id}, {"$set": update_data})
    updated = await db.users.find_one({"id": teacher_id}, {"_id": 0})
    if updated:
        await log_audit("Teacher profile updated", updated)
    return updated


@api_router.get("/remedial-plans", response_model=List[RemedialPlanRecord])
async def get_remedial_plans():
    plans = await db.remedial_plans.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)
    return plans


@api_router.post("/remedial-plans", response_model=RemedialPlanRecord)
async def create_remedial_plan(payload: RemedialPlanBase):
    plan = RemedialPlanRecord(**payload.model_dump())
    await db.remedial_plans.insert_one(plan.model_dump())
    return plan


@api_router.put("/remedial-plans/{plan_id}", response_model=RemedialPlanRecord)
async def update_remedial_plan(plan_id: str, payload: RemedialPlanUpdate):
    update_data = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    update_data["updated_at"] = iso_now()
    result = await db.remedial_plans.find_one_and_update({"id": plan_id}, {"$set": update_data}, return_document=True)
    if not result:
        raise HTTPException(status_code=404, detail="Remedial plan not found")
    result.pop("_id", None)
    return result


@api_router.put("/users/{user_id}/password", response_model=UserRecord)
async def reset_user_password(user_id: str, payload: PasswordUpdate, current_user: Dict[str, Any] = Depends(require_admin)):
    if not payload.password:
        raise HTTPException(status_code=400, detail="Password is required")
    result = await db.users.find_one_and_update(
        {"id": user_id},
        {"$set": {"password_hash": get_password_hash(payload.password)}},
        return_document=True,
    )
    if not result:
        raise HTTPException(status_code=404, detail="User not found")
    result.pop("_id", None)
    return result


@api_router.delete("/remedial-plans/{plan_id}")
async def delete_remedial_plan(plan_id: str):
    await db.remedial_plans.delete_one({"id": plan_id})
    return {"status": "deleted"}


def _remedial_source_label(
    source_type: str,
    school_section: str,
    semester: int,
    quarter: int,
    lang: str,
    baseline_title: Optional[str] = None,
) -> str:
    if source_type == "baseline":
        return baseline_title or (
            "الاختبار التشخيصي" if school_section == SCHOOL_SECTION_ARABIC and lang == "ar"
            else "الاختبار القبلي" if lang == "ar"
            else "Diagnostic Test" if school_section == SCHOOL_SECTION_ARABIC
            else "Pre-Test"
        )
    if school_section == SCHOOL_SECTION_ARABIC:
        period = arabic_period_label(semester, lang)
        if source_type == "quarter_exams":
            return f"اختبارات {period}" if lang == "ar" else f"{period} Tests"
        return f"إجمالي درجات {period}" if lang == "ar" else f"{period} Total"
    display_quarter = quarter + 2 if semester == 2 else quarter
    if lang == "ar":
        if source_type == "quarter_exams":
            return f"اختبارات الربع {display_quarter} النهائية"
        if source_type == "semester_total":
            return f"إجمالي الفصل الدراسي {semester}"
        return f"إجمالي درجات الربع {display_quarter}"
    if source_type == "quarter_exams":
        return f"Quarter {display_quarter} Final Tests"
    if source_type == "semester_total":
        return f"Semester {semester} Total"
    return f"Quarter {display_quarter} Total"


def _remedial_baseline_can_read(record: Dict[str, Any], current_user: Dict[str, Any]) -> bool:
    if (current_user.get("role_name") or "").strip() == "Admin":
        return True
    assigned = set(_teacher_assigned_class_ids(current_user) or [])
    return (
        (current_user.get("role_name") or "").strip() == "Teacher"
        and record.get("teacher_id") == current_user.get("id")
        and set(record.get("class_ids") or []).issubset(assigned)
    )


async def _build_remedial_baseline_snapshot(
    *,
    source_id: str,
    school_section: str,
    academic_year: str,
    semester: int,
    quarter: int,
    class_id: Optional[str],
    lang: str,
    current_user: Dict[str, Any],
) -> Dict[str, Any]:
    record = await db.baseline_assessments.find_one({"_id": source_id})
    if not record or not _remedial_baseline_can_read(record, current_user):
        raise HTTPException(status_code=404, detail="remedial_source_not_found")
    if (
        record_school_section(record) != school_section
        or record.get("academic_year") != academic_year
        or int(record.get("semester") or 0) != semester
        or (
            school_section != SCHOOL_SECTION_ARABIC
            and int(record.get("quarter") or 0) != quarter
        )
    ):
        raise HTTPException(status_code=409, detail="remedial_source_scope_mismatch")
    if class_id and class_id not in set(record.get("class_ids") or []):
        raise HTTPException(status_code=404, detail="remedial_class_not_found")
    scores = record.get("scores") or {}
    rows = [
        {
            **student,
            "score": scores.get(student.get("id")),
        }
        for student in (record.get("roster") or [])
    ]
    return build_remedial_snapshot(
        source_type="baseline",
        source_id=source_id,
        source_label=_remedial_source_label(
            "baseline", school_section, semester, quarter, lang, record.get("title")
        ),
        school_section=school_section,
        academic_year=academic_year,
        semester=semester,
        quarter=quarter,
        maximum=float(record.get("max_score") or 0),
        rows=rows,
        classes=record.get("classes") or [],
        class_id=class_id,
    )


async def _remedial_scoped_classes(
    school_section: str,
    academic_year: str,
    class_id: Optional[str],
    current_user: Dict[str, Any],
) -> List[Dict[str, Any]]:
    filters: List[Dict[str, Any]] = [school_section_query(school_section, academic_year)]
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is not None:
        if class_id and class_id not in assigned:
            return []
        filters.append({"id": {"$in": assigned} if assigned else {"$in": []}})
    if class_id:
        filters.append({"id": class_id})
    return await db.classes.find({"$and": filters}, {"_id": 0}).sort("grade", 1).to_list(500)


async def _build_remedial_fixed_snapshot(
    *,
    source_type: str,
    school_section: str,
    academic_year: str,
    semester: int,
    quarter: int,
    class_id: Optional[str],
    lang: str,
    current_user: Dict[str, Any],
) -> Dict[str, Any]:
    classes = await _remedial_scoped_classes(
        school_section, academic_year, class_id, current_user
    )
    class_ids = [item["id"] for item in classes]
    if class_id and not class_ids:
        raise HTTPException(status_code=404, detail="remedial_class_not_found")

    rows: List[Dict[str, Any]] = []
    maximum: float
    if school_section == SCHOOL_SECTION_ARABIC:
        # An Arabic period is the whole semester, so its total and the semester
        # total are the same /100 mark.
        payload = await build_arabic_grading_payload(
            academic_year, semester, quarter, class_id, current_user
        )
        classes = payload.get("classes") or classes
        for item in payload.get("students") or []:
            if source_type == "quarter_exams":
                has_exam = any(item.get(field) is not None for field in ARABIC_EXAM_FIELDS)
                score = item.get("tests_total") if has_exam else None
            else:
                score = item.get("quarter_total")
            rows.append({**item, "score": score})
        maximum = 60.0 if source_type == "quarter_exams" else 100.0
    else:
        students = await db.students.find(
            {
                "$and": [
                    school_section_query(SCHOOL_SECTION_INTERNATIONAL, academic_year),
                    {"class_id": {"$in": class_ids}},
                ]
            },
            {"_id": 0},
        ).sort([("class_name", 1), ("full_name", 1)]).to_list(10000)
        student_ids = [item["id"] for item in students]
        if source_type == "semester_total":
            score_maps = await asyncio.gather(
                build_quarter_score_map_with_q1_spillover(student_ids, semester, 1),
                build_quarter_score_map_with_q1_spillover(student_ids, semester, 2),
            )
            for item in students:
                q1 = _compute_cumulative_final_quarter(score_maps[0].get(item["id"], {}), 1).get("combined_total")
                q2 = _compute_cumulative_final_quarter(score_maps[1].get(item["id"], {}), 2).get("combined_total")
                rows.append({**item, "score": round(float(q1) + float(q2), 2) if q1 is not None and q2 is not None else None})
            maximum = 100.0
        else:
            score_map = await build_quarter_score_map_with_q1_spillover(student_ids, semester, quarter)
            for item in students:
                week_scores = score_map.get(item["id"], {})
                if source_type == "quarter_exams":
                    effective = _effective_scores_q1(week_scores) if quarter == 1 else _effective_scores_q2(week_scores)
                    fields = (
                        ("quarter1_practical", "quarter1_theory")
                        if quarter == 1
                        else ("quarter2_practical", "quarter2_theory")
                    )
                    has_exam = any(effective.get(field) is not None for field in fields)
                    score = (
                        round(min(sum(_safe_float_score(effective.get(field)) for field in fields), 20), 2)
                        if has_exam
                        else None
                    )
                else:
                    score = _compute_cumulative_final_quarter(week_scores, quarter).get("combined_total")
                rows.append({**item, "score": score})
            maximum = 20.0 if source_type == "quarter_exams" else 50.0

    return build_remedial_snapshot(
        source_type=source_type,
        source_id=None,
        source_label=_remedial_source_label(
            source_type, school_section, semester, quarter, lang
        ),
        school_section=school_section,
        academic_year=academic_year,
        semester=semester,
        quarter=None if source_type == "semester_total" else quarter,
        maximum=maximum,
        rows=rows,
        classes=classes,
        class_id=class_id,
    )


async def _build_remedial_report_snapshot(
    *,
    source_type: str,
    source_id: Optional[str],
    school_section: str,
    academic_year: str,
    semester: int,
    quarter: int,
    class_id: Optional[str],
    lang: str,
    current_user: Dict[str, Any],
) -> Dict[str, Any]:
    normalized_section = normalize_school_section(school_section)
    if source_type == "baseline":
        if not source_id:
            raise HTTPException(status_code=422, detail="remedial_source_id_required")
        return await _build_remedial_baseline_snapshot(
            source_id=source_id,
            school_section=normalized_section,
            academic_year=academic_year,
            semester=semester,
            quarter=quarter,
            class_id=class_id,
            lang=lang,
            current_user=current_user,
        )
    if source_type not in {"quarter_total", "quarter_exams", "semester_total"}:
        raise HTTPException(status_code=422, detail="remedial_source_invalid")
    return await _build_remedial_fixed_snapshot(
        source_type=source_type,
        school_section=normalized_section,
        academic_year=academic_year,
        semester=semester,
        quarter=quarter,
        class_id=class_id,
        lang=lang,
        current_user=current_user,
    )


@api_router.get("/remedial-reports/sources")
async def list_remedial_report_sources(
    school_section: str = Query(...),
    academic_year: str = Query(..., pattern=r"^\d{4}-\d{4}$"),
    semester: int = Query(..., ge=1, le=2),
    quarter: int = Query(..., ge=1, le=2),
    current_user: Dict[str, Any] = Depends(require_lesson_plan_access),
):
    normalized_section = normalize_school_section(school_section)
    classes = await _remedial_scoped_classes(
        normalized_section, academic_year, None, current_user
    )
    scoped_class_ids = [item["id"] for item in classes]
    maximums = {
        "quarter_total": 100 if normalized_section == SCHOOL_SECTION_ARABIC else 50,
        "quarter_exams": 60 if normalized_section == SCHOOL_SECTION_ARABIC else 20,
    }
    if normalized_section != SCHOOL_SECTION_ARABIC:
        maximums["semester_total"] = 100
    sources = [
        {
            "source_type": source_type,
            "source_id": None,
            "label_en": _remedial_source_label(source_type, normalized_section, semester, quarter, "en"),
            "label_ar": _remedial_source_label(source_type, normalized_section, semester, quarter, "ar"),
            "maximum": maximum,
            "class_ids": scoped_class_ids,
        }
        for source_type, maximum in maximums.items()
    ]
    baseline_query: Dict[str, Any] = {
        "school_section": normalized_section,
        "academic_year": academic_year,
        "semester": semester,
    }
    if normalized_section != SCHOOL_SECTION_ARABIC:
        baseline_query["quarter"] = quarter
    if (current_user.get("role_name") or "").strip() == "Teacher":
        baseline_query["teacher_id"] = current_user.get("id")
    records = await db.baseline_assessments.find(
        baseline_query,
        {"roster": 0, "scores": 0},
    ).sort("created_at", -1).to_list(1000)
    for record in records:
        if not _remedial_baseline_can_read(record, current_user):
            continue
        title = record.get("title") or _remedial_source_label(
            "baseline", normalized_section, semester, quarter, "en"
        )
        sources.insert(0, {
            "source_type": "baseline",
            "source_id": record.get("id") or record.get("_id"),
            "label_en": title,
            "label_ar": title,
            "maximum": record.get("max_score"),
            "test_date": record.get("test_date"),
            "class_ids": record.get("class_ids") or [],
        })
    return {"sources": sources, "classes": classes}


@api_router.get("/remedial-reports/preview")
async def preview_remedial_report(
    source_type: Literal["baseline", "quarter_total", "quarter_exams", "semester_total"],
    school_section: str = Query(...),
    academic_year: str = Query(..., pattern=r"^\d{4}-\d{4}$"),
    semester: int = Query(..., ge=1, le=2),
    quarter: int = Query(..., ge=1, le=2),
    source_id: Optional[str] = Query(default=None),
    class_id: Optional[str] = Query(default=None),
    lang: Literal["en", "ar"] = Query(default="en"),
    current_user: Dict[str, Any] = Depends(require_lesson_plan_access),
):
    return await _build_remedial_report_snapshot(
        source_type=source_type,
        source_id=source_id,
        school_section=school_section,
        academic_year=academic_year,
        semester=semester,
        quarter=quarter,
        class_id=class_id,
        lang=lang,
        current_user=current_user,
    )


@api_router.post("/remedial-reports/export.pdf")
async def export_remedial_report_pdf(
    payload: RemedialReportExportRequest,
    current_user: Dict[str, Any] = Depends(require_lesson_plan_access),
):
    snapshot = await _build_remedial_report_snapshot(
        source_type=payload.source_type,
        source_id=payload.source_id,
        school_section=payload.school_section,
        academic_year=payload.academic_year,
        semester=payload.semester,
        quarter=payload.quarter,
        class_id=payload.class_id,
        lang=payload.lang,
        current_user=current_user,
    )
    if snapshot["snapshot_id"] != payload.snapshot_id:
        raise HTTPException(status_code=409, detail="remedial_snapshot_conflict")
    # A report is still worth exporting when nobody scored below 50% - render_remedial_pdf
    # switches to praising the whole class and proposing enrichment work in that case.
    # Only block when there's no recorded score at all to report on.
    if not snapshot.get("stats", {}).get("scored"):
        raise HTTPException(status_code=409, detail="remedial_no_scored_students")
    details = payload.model_dump(
        include={
            "subject", "skill_weakness", "test_conducted_date", "analysis_date",
            "remedial_plan_date", "department", "teacher_name", "supervisor_name",
        }
    )
    content = await run_in_threadpool(render_remedial_pdf, snapshot, details, payload.lang)
    await log_user_action(
        current_user,
        "remedial_report_export",
        f"Exported {payload.school_section} {payload.source_type} remedial report for {len(snapshot['students'])} students",
    )
    filename = f"remedial-{payload.school_section}-{payload.academic_year}-s{payload.semester}.pdf"
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Remedial-Snapshot": snapshot["snapshot_id"],
        },
    )


@api_router.get("/rewards", response_model=List[RewardPlanRecord])
async def get_rewards():
    rewards = await db.rewards.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)
    return rewards


@api_router.post("/rewards", response_model=RewardPlanRecord)
async def create_reward(payload: RewardPlanBase):
    reward = RewardPlanRecord(**payload.model_dump())
    await db.rewards.insert_one(reward.model_dump())
    return reward


@api_router.put("/rewards/{reward_id}", response_model=RewardPlanRecord)
async def update_reward(reward_id: str, payload: RewardPlanUpdate):
    update_data = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    update_data["updated_at"] = iso_now()
    result = await db.rewards.find_one_and_update({"id": reward_id}, {"$set": update_data}, return_document=True)
    if not result:
        raise HTTPException(status_code=404, detail="Reward not found")
    result.pop("_id", None)
    return result


@api_router.delete("/rewards/{reward_id}")
async def delete_reward(reward_id: str):
    await db.rewards.delete_one({"id": reward_id})
    return {"status": "deleted"}


@api_router.post("/rewards/award-badge", response_model=RewardBadgeResponse)
async def reward_award_badge(payload: RewardBadgeRequest):
    normalized_perf = normalize_reward_performance(payload.performance)
    if normalized_perf not in {"advanced", "on_level"}:
        raise HTTPException(
            status_code=400,
            detail="Badge award is allowed only for On Level / Advanced students.",
        )
    event = {
        "id": str(uuid.uuid4()),
        "student_id": payload.student_id,
        "student_name": payload.student_name or "",
        "performance": normalized_perf,
        "action": "award_badge",
        "created_at": iso_now(),
    }
    await db.reward_events.insert_one(event)
    certificate_filename = build_branded_certificate_pdf(
        student_name=payload.student_name or "Student",
        performance=normalized_perf,
        award=(
            "شارة التميز" if normalized_perf == "advanced" else "شارة الإنجاز"
        ) if payload.school_section == SCHOOL_SECTION_ARABIC else (
            "Excellence Badge" if normalized_perf == "advanced" else "Achievement Badge"
        ),
        lang="ar" if payload.school_section == SCHOOL_SECTION_ARABIC else (payload.lang or "en"),
    )
    return RewardBadgeResponse(
        ok=True,
        certificate_url=f"/api/certificates/{certificate_filename}",
    )


@api_router.post("/rewards/remove-badge", response_model=RewardBadgeResponse)
async def reward_remove_badge(payload: RewardBadgeRemoveRequest):
    event = {
        "id": str(uuid.uuid4()),
        "student_id": payload.student_id,
        "action": "remove_badge",
        "created_at": iso_now(),
    }
    await db.reward_events.insert_one(event)
    return RewardBadgeResponse(ok=True)


@api_router.get("/rewards/badge-status")
async def get_badge_status():
    """Current badge holders, derived from each student's latest award/remove event.

    The frontend previously tracked badge state only in browser localStorage, so a
    badge awarded on one device/browser was invisible everywhere else. This makes
    the reward_events log the single source of truth.
    """
    pipeline = [
        {"$sort": {"created_at": 1}},
        {"$group": {"_id": "$student_id", "last_action": {"$last": "$action"}}},
        {"$match": {"last_action": "award_badge"}},
    ]
    docs = await db.reward_events.aggregate(pipeline).to_list(5000)
    return {"student_ids": [doc["_id"] for doc in docs]}


@app.get("/api/certificates/{filename}")
async def get_certificate_file(filename: str):
    safe_name = os.path.basename(filename)
    target_path = (CERTIFICATES_DIR / safe_name).resolve()
    if target_path.parent != CERTIFICATES_DIR.resolve():
        raise HTTPException(status_code=400, detail="Invalid certificate path")
    if not target_path.exists():
        raise HTTPException(status_code=404, detail="Certificate not found")
    return FileResponse(str(target_path), media_type="application/pdf", filename=safe_name)


def _arabic_scope_class_query(
    current_user: Dict[str, Any], academic_year: str, class_id: Optional[str] = None
) -> Dict[str, Any]:
    filters: List[Dict[str, Any]] = [school_section_query(SCHOOL_SECTION_ARABIC, academic_year)]
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is not None:
        if class_id and class_id not in assigned:
            return {"id": {"$in": []}}
        filters.append({"id": {"$in": assigned} if assigned else {"$in": []}})
    if class_id:
        filters.append({"id": class_id})
    return {"$and": filters}


@api_router.get("/arabic/weekly-scores")
async def get_arabic_weekly_scores(
    academic_year: str = Query(...),
    semester: int = Query(..., ge=1, le=2),
    quarter: int = Query(default=1, ge=1, le=2),
    week_number: int = Query(..., ge=1, le=ARABIC_PERIOD_WEEKS),
    class_id: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        storage_quarter = arabic_storage_quarter_for_week(week_number)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    classes = await db.classes.find(
        _arabic_scope_class_query(current_user, academic_year, class_id), {"_id": 0}
    ).sort("grade", 1).to_list(500)
    class_ids = [item["id"] for item in classes]
    students = await db.students.find(
        {
            "$and": [
                school_section_query(SCHOOL_SECTION_ARABIC, academic_year),
                {"class_id": {"$in": class_ids}},
            ]
        },
        {"_id": 0},
        # sort_order carries the school's own roster order, which is not alphabetical;
        # full_name only breaks ties between students sharing a sort_order.
    ).sort([("class_name", 1), ("sort_order", 1), ("full_name", 1)]).to_list(10000)
    student_ids = [item["id"] for item in students]
    score_scope = {
        "student_id": {"$in": student_ids},
        "academic_year": academic_year,
        "semester": semester,
        "quarter": {"$in": list(ARABIC_STORAGE_QUARTERS)},
    }
    current_score_docs = await db.arabic_weekly_scores.find(
        {**score_scope, "quarter": storage_quarter, "week_number": week_number},
        {"_id": 0, "student_id": 1, **{field: 1 for field in ARABIC_CONTINUOUS_LIMITS}},
    ).to_list(10000)
    current_scores = {score["student_id"]: score for score in current_score_docs}

    # Calculate period averages inside MongoDB so this screen does not transfer and
    # loop through every historical weekly document whenever a class is selected.
    entered_expression = {
        "$or": [
            {"$ne": [{"$ifNull": [f"${field}", None]}, None]}
            for field in ARABIC_CONTINUOUS_LIMITS
        ]
    }
    total_expression = {
        "$add": [
            {"$ifNull": [f"${field}", 0]}
            for field in ARABIC_CONTINUOUS_LIMITS
        ]
    }
    summary_docs = await db.arabic_weekly_scores.aggregate([
        {"$match": score_scope},
        {"$project": {
            "student_id": 1,
            "entered_total": {"$cond": [entered_expression, total_expression, None]},
            "entered": {"$cond": [entered_expression, 1, 0]},
        }},
        {"$group": {
            "_id": "$student_id",
            "continuous_total": {"$avg": "$entered_total"},
            "weeks_with_scores": {"$sum": "$entered"},
        }},
    ]).to_list(10000)
    summaries_by_student = {
        item["_id"]: {
            "continuous_total": (
                round(float(item["continuous_total"]), 2)
                if item.get("continuous_total") is not None
                else None
            ),
            "weeks_with_scores": int(item.get("weeks_with_scores") or 0),
        }
        for item in summary_docs
    }
    rows = []
    for student in students:
        current = current_scores.get(student["id"], {})
        weekly_summary = summaries_by_student.get(
            student["id"], {"continuous_total": None, "weeks_with_scores": 0}
        )
        current_total = (
            round(sum(float(current.get(field) or 0) for field in ARABIC_CONTINUOUS_LIMITS), 2)
            if any(current.get(field) is not None for field in ARABIC_CONTINUOUS_LIMITS)
            else None
        )
        rows.append({
            **student,
            **{field: current.get(field) for field in ARABIC_CONTINUOUS_LIMITS},
            "week_number": week_number,
            "week_total": current_total,
            "performance_level": classify_arabic_weekly_total(current_total),
            "quarter_continuous_average": weekly_summary["continuous_total"],
            "weeks_with_scores": weekly_summary["weeks_with_scores"],
        })
    return {
        "school_section": SCHOOL_SECTION_ARABIC,
        "academic_year": academic_year,
        "semester": semester,
        "quarter": quarter,
        "display_quarter": semester,
        "period": semester,
        "week_number": week_number,
        "week_numbers": arabic_period_week_numbers(),
        "classes": classes,
        "students": rows,
        "total_students": len(rows),
    }


@api_router.post("/arabic/weekly-scores/bulk")
async def save_arabic_weekly_scores(
    payload: ArabicWeeklyScoresPayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        storage_quarter = arabic_storage_quarter_for_week(payload.week_number)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    student_ids = [item.student_id for item in payload.updates]
    students = await db.students.find(
        {"id": {"$in": student_ids}},
        {"_id": 0, "id": 1, "class_id": 1, "school_section": 1, "academic_year": 1},
    ).to_list(10000)
    student_map = {item["id"]: item for item in students}
    assigned = _teacher_assigned_class_ids(current_user)
    operations: List[UpdateOne] = []
    for update in payload.updates:
        student = student_map.get(update.student_id)
        if not student or record_school_section(student) != SCHOOL_SECTION_ARABIC:
            raise HTTPException(status_code=409, detail="Arabic weekly scores require Arabic-section students")
        if student.get("academic_year") not in (None, payload.academic_year):
            raise HTTPException(status_code=409, detail="Student academic year does not match the weekly score scope")
        if assigned is not None and student.get("class_id") not in assigned:
            raise HTTPException(status_code=403, detail="Not allowed to edit this student's class")
        values = update.model_dump(exclude={"student_id"}, exclude_unset=True)
        operations.append(UpdateOne(
            {
                "student_id": update.student_id,
                "academic_year": payload.academic_year,
                "semester": payload.semester,
                "quarter": storage_quarter,
                "week_number": payload.week_number,
            },
            {
                "$set": {
                    **values,
                    "school_section": SCHOOL_SECTION_ARABIC,
                    "class_id": student.get("class_id"),
                    "academic_year": payload.academic_year,
                    "semester": payload.semester,
                    "quarter": storage_quarter,
                    "week_number": payload.week_number,
                    "updated_at": iso_now(),
                },
                "$setOnInsert": {"id": str(uuid.uuid4()), "student_id": update.student_id, "created_at": iso_now()},
            },
            upsert=True,
        ))
    if operations:
        await db.arabic_weekly_scores.bulk_write(operations, ordered=False)
    await log_user_action(
        current_user,
        "arabic_weekly_scores_save",
        f"Saved {len(operations)} Arabic weekly score rows ({payload.academic_year} S{payload.semester} W{payload.week_number})",
    )
    return {"status": "saved", "updated": len(operations)}


async def arabic_scopes_holding_marks(
    student_ids: List[str], academic_year: str
) -> List[Dict[str, Any]]:
    """Which period (semester) of this year actually hold marks for these students.

    Only consulted when the requested scope came back empty. A quarter nobody has
    been marked in looks exactly like lost data on screen, so the UI needs to be
    able to say where the marks really are instead of showing a blank table.
    """

    def pipeline(fields) -> List[Dict[str, Any]]:
        return [
            {"$match": {
                "student_id": {"$in": student_ids},
                "academic_year": academic_year,
                "school_section": SCHOOL_SECTION_ARABIC,
                # $ne: None also excludes an absent field, so a row that was created
                # and later cleared does not count as a mark.
                "$or": [{field: {"$ne": None}} for field in fields],
            }},
            {"$group": {
                "_id": {"semester": "$semester"},
                "students": {"$addToSet": "$student_id"},
            }},
        ]

    found: Dict[Any, set] = {}
    for collection, fields in (
        (db.arabic_quarter_scores, ARABIC_EXAM_FIELDS),
        (db.arabic_weekly_scores, tuple(ARABIC_CONTINUOUS_LIMITS)),
    ):
        for doc in await collection.aggregate(pipeline(fields)).to_list(50):
            found.setdefault(doc["_id"].get("semester"), set()).update(doc["students"])
    return sorted(
        (
            {
                "semester": semester,
                "quarter": 1,
                "display_quarter": semester,
                "student_count": len(ids),
            }
            for semester, ids in found.items()
            if semester in (1, 2) and ids
        ),
        key=lambda item: (-item["student_count"], item["semester"]),
    )


async def build_arabic_grading_payload(
    academic_year: str,
    semester: int,
    quarter: int,
    class_id: Optional[str],
    current_user: Dict[str, Any],
    student_id: Optional[str] = None,
) -> Dict[str, Any]:
    """One Arabic period (a whole semester) out of 100; `quarter` is accepted but not used."""
    classes = await db.classes.find(
        _arabic_scope_class_query(current_user, academic_year, class_id), {"_id": 0}
    ).sort("grade", 1).to_list(500)
    class_map = {item["id"]: item for item in classes}
    class_ids = [item["id"] for item in classes]
    student_scope: List[Dict[str, Any]] = [
        school_section_query(SCHOOL_SECTION_ARABIC, academic_year),
        {"class_id": {"$in": class_ids}},
    ]
    if student_id:
        student_scope.append({"id": student_id})
    students = await db.students.find(
        {"$and": student_scope},
        {"_id": 0},
        # sort_order carries the school's own roster order, which is not alphabetical;
        # full_name only breaks ties between students sharing a sort_order.
    ).sort([("class_name", 1), ("sort_order", 1), ("full_name", 1)]).to_list(10000)
    if student_id and not students:
        raise HTTPException(status_code=404, detail="arabic_report_student_not_found")
    student_class_ids = {item.get("class_id") for item in students}
    configuration_issues: List[Dict[str, Any]] = []
    for item in classes:
        try:
            grade = resolve_arabic_class_grade(item)
            item["grade"] = grade
            item["section"] = normalize_class_section(item.get("section")) or parse_class_name(item.get("name") or "").get("section")
            item["educational_stage"] = arabic_educational_stage_for_grade(grade)
            item["exam_raw_max"] = arabic_exam_raw_max_for_grade(grade, item.get("exam_raw_max_override"))
            item["theory_raw_max"] = arabic_theory_raw_max_for_grade(grade, item.get("exam_raw_max_override"))
        except ValueError:
            issue = {"code": "arabic_class_grade_required", "class_id": item["id"], "class_name": item.get("name", item["id"])}
            configuration_issues.append(issue)
            item.update(educational_stage=None, exam_raw_max=None, theory_raw_max=None, metadata_issue=issue["code"])
            # An empty legacy class must not break every Arabic dashboard. Once
            # students exist, however, scoring is impossible without a grade.
            if item["id"] in student_class_ids:
                raise HTTPException(status_code=409, detail="arabic_class_grade_required")
    student_ids = [item["id"] for item in students]
    score_docs = await db.arabic_quarter_scores.find(
        {
            "student_id": {"$in": student_ids},
            "academic_year": academic_year,
            "semester": semester,
            "quarter": {"$in": list(ARABIC_STORAGE_QUARTERS)},
            "school_section": SCHOOL_SECTION_ARABIC,
        },
        {"_id": 0},
    ).to_list(10000)
    scores_by_student: Dict[str, List[Dict[str, Any]]] = {}
    for score_doc in score_docs:
        scores_by_student.setdefault(score_doc["student_id"], []).append(score_doc)
    weekly_docs = await db.arabic_weekly_scores.find(
        {
            "student_id": {"$in": student_ids},
            "academic_year": academic_year,
            "semester": semester,
            "quarter": {"$in": list(ARABIC_STORAGE_QUARTERS)},
            "school_section": SCHOOL_SECTION_ARABIC,
        },
        {"_id": 0},
    ).to_list(100000)
    weekly_by_student: Dict[str, List[Dict[str, Any]]] = {}
    for weekly_score in weekly_docs:
        weekly_by_student.setdefault(weekly_score["student_id"], []).append(weekly_score)
    test_fields = list(ARABIC_EXAM_FIELDS)
    completion = {key: {"completed": 0, "missing": 0, "percentage": 0.0} for key in test_fields}
    rows: List[Dict[str, Any]] = []
    class_rollup: Dict[str, Dict[str, Any]] = {
        item["id"]: {
            "class_id": item["id"],
            "class_name": item.get("name", item["id"]),
            "student_count": 0,
            "students_with_grades": 0,
            "students_without_grades": 0,
            "tests_completed": 0,
            "tests_possible": 0,
            "quarter_total_sum": 0.0,
            "quarter_total_count": 0,
            "performance_distribution": {"on_level": 0, "approach": 0, "below": 0, "no_data": 0},
        }
        for item in classes
    }
    for student in students:
        class_doc = class_map[student["class_id"]]
        exam_raw_max = class_doc["exam_raw_max"]
        theory_raw_max = class_doc["theory_raw_max"]
        score = merge_arabic_period_scores(
            scores_by_student.get(student["id"], []), exam_raw_max, theory_raw_max
        )
        weekly_summary = arabic_weekly_continuous_summary(weekly_by_student.get(student["id"], []))
        weekly_has_data = weekly_summary["continuous_total"] is not None
        calculated = arabic_score_summary(
            score,
            exam_raw_max,
            continuous_total_override=weekly_summary["continuous_total"],
            continuous_has_data=weekly_has_data,
            theory_raw_max=theory_raw_max,
        )
        row = {
            **student,
            "educational_stage": class_doc["educational_stage"],
            **{key: score.get(key) for key in ARABIC_SCORE_FIELDS},
            "legacy_migration_status": score.get("legacy_migration_status"),
            "legacy_exam_backup": score.get("legacy_exam_backup"),
            "exam_conflicts": score["exam_conflicts"],
            "continuous_source": "weekly_average" if weekly_has_data else "legacy_quarter",
            "weeks_with_scores": weekly_summary["weeks_with_scores"],
            "week_totals": weekly_summary["week_totals"],
            **calculated,
        }
        rows.append(row)
        rollup = class_rollup[student["class_id"]]
        rollup["student_count"] += 1
        rollup["students_with_grades" if calculated["has_grades"] else "students_without_grades"] += 1
        rollup["tests_completed"] += calculated["test_completion_count"]
        rollup["tests_possible"] += 3
        rollup["performance_distribution"][calculated["performance_level"]] += 1
        if calculated["quarter_total"] is not None:
            rollup["quarter_total_sum"] += float(calculated["quarter_total"])
            rollup["quarter_total_count"] += 1
        for key in test_fields:
            bucket = completion[key]
            bucket["completed" if calculated["test_completion"][key] else "missing"] += 1
    total_students = len(rows)
    for bucket in completion.values():
        bucket["percentage"] = round(bucket["completed"] * 100 / total_students, 1) if total_students else 0.0
    for item in class_rollup.values():
        possible = item.pop("tests_possible")
        item["completion_percentage"] = round(item["tests_completed"] * 100 / possible, 1) if possible else 0.0
        total_sum = item.pop("quarter_total_sum")
        total_count = item.pop("quarter_total_count")
        item["average_total"] = round(total_sum / total_count, 2) if total_count else None
    with_grades = sum(1 for row in rows if row["has_grades"])
    performance_counts = {"on_level": 0, "approach": 0, "below": 0, "no_data": 0}
    for row in rows:
        performance_counts[row["performance_level"]] += 1
    scored_totals = [float(row["quarter_total"]) for row in rows if row["quarter_total"] is not None]
    all_tests = sum(row["test_completion_count"] for row in rows)
    migration_review_rows = [
        {"student_id": row["id"], "full_name": row.get("full_name"), "class_name": row.get("class_name")}
        for row in rows
        if row.get("legacy_migration_status") == "manual_review" and row.get("practical_test") is None
    ]
    # An empty period is indistinguishable from lost data on screen, and the
    # selected term lives in the browser, so two devices can disagree about it.
    marks_elsewhere = (
        await arabic_scopes_holding_marks(student_ids, academic_year)
        if total_students and not with_grades
        else []
    )
    return {
        "school_section": SCHOOL_SECTION_ARABIC,
        "academic_year": academic_year,
        "semester": semester,
        "quarter": quarter,
        "marks_elsewhere": [
            item for item in marks_elsewhere
            if item["semester"] != semester
        ],
        "display_quarter": semester,
        "period": semester,
        "weeks_in_period": ARABIC_PERIOD_WEEKS,
        "exam_conflicts": [
            {"student_id": row["id"], "full_name": row.get("full_name"), "class_name": row.get("class_name"), "fields": row["exam_conflicts"]}
            for row in rows if row["exam_conflicts"]
        ],
        "selected_student_id": student_id,
        "selected_student_name": rows[0].get("full_name") if student_id and rows else None,
        "classes": classes,
        "students": rows,
        "total_students": total_students,
        "students_with_grades": with_grades,
        "students_without_grades": total_students - with_grades,
        "test_completion": completion,
        "tests_completed": all_tests,
        "tests_missing": total_students * 3 - all_tests,
        "completion_percentage": round(all_tests * 100 / (total_students * 3), 1) if total_students else 0.0,
        "class_breakdown": list(class_rollup.values()),
        "average_total": round(sum(scored_totals) / len(scored_totals), 2) if scored_totals else None,
        "distribution": [
            {"level": "on_level", "count": performance_counts["on_level"]},
            {"level": "approach", "count": performance_counts["approach"]},
            {"level": "below", "count": performance_counts["below"]},
            {"level": "no_data", "count": performance_counts["no_data"]},
        ],
        "on_level_rate": round(performance_counts["on_level"] * 100 / total_students, 1) if total_students else 0.0,
        "students_needing_support": [row for row in rows if row["performance_level"] in {"approach", "below"}],
        "top_performers": sorted(
            [row for row in rows if row["quarter_total"] is not None],
            key=lambda row: float(row["quarter_total"]),
            reverse=True,
        )[:5],
        "migration": {
            "manual_review_count": len(migration_review_rows),
            "manual_review_students": migration_review_rows,
        },
        "configuration_issues": configuration_issues,
        "performance_thresholds": {"on_level": 92, "approach": 86, "below": 0},
    }


@api_router.get("/arabic/grades")
async def get_arabic_grades(
    academic_year: str = Query(...),
    semester: int = Query(..., ge=1, le=2),
    quarter: int = Query(default=1, ge=1, le=2),
    class_id: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    return await build_arabic_grading_payload(academic_year, semester, quarter, class_id, current_user)


async def arabic_exam_write_operations(
    values_by_student: Dict[str, Dict[str, Any]],
    academic_year: str,
    semester: int,
    theory_scale_by_student: Dict[str, Optional[float]],
) -> List[UpdateOne]:
    """Write each mark where that mark already lives, so a period never holds two copies.

    A mark recorded in the second stored row is corrected there; a new mark goes to
    the first row. Clearing blanks the field wherever it is recorded. Fields that
    were not sent are never touched.
    """
    existing: Dict[Tuple[str, int], Dict[str, Any]] = {}
    docs = await db.arabic_quarter_scores.find(
        {
            "student_id": {"$in": list(values_by_student)},
            "academic_year": academic_year,
            "semester": semester,
            "quarter": {"$in": list(ARABIC_STORAGE_QUARTERS)},
        },
        {"_id": 0},
    ).to_list(20000)
    for doc in docs:
        existing[(doc["student_id"], int(doc["quarter"]))] = doc
    operations: List[UpdateOne] = []
    for student_id, values in values_by_student.items():
        changes: Dict[int, Dict[str, Any]] = {}
        for field, value in values.items():
            holding = [
                quarter for quarter in ARABIC_STORAGE_QUARTERS
                if existing.get((student_id, quarter), {}).get(field) is not None
            ]
            if value is None:
                for quarter in holding:
                    changes.setdefault(quarter, {})[field] = None
                continue
            target = changes.setdefault(holding[0] if holding else 1, {})
            target[field] = value
            scale = theory_scale_by_student.get(student_id)
            if field in ARABIC_THEORY_FIELDS and scale is not None:
                target[f"{field}_raw_max"] = scale
        for quarter, fields in changes.items():
            operations.append(UpdateOne(
                {
                    "student_id": student_id,
                    "academic_year": academic_year,
                    "semester": semester,
                    "quarter": quarter,
                },
                {
                    "$set": {
                        **fields,
                        "school_section": SCHOOL_SECTION_ARABIC,
                        "academic_year": academic_year,
                        "semester": semester,
                        "quarter": quarter,
                        "updated_at": iso_now(),
                    },
                    "$setOnInsert": {"id": str(uuid.uuid4()), "student_id": student_id, "created_at": iso_now()},
                },
                upsert=True,
            ))
    return operations


@api_router.post("/arabic/grades/bulk")
async def save_arabic_grades(
    payload: ArabicQuarterScoresPayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    student_ids = [item.student_id for item in payload.updates]
    students = await db.students.find(
        {"id": {"$in": student_ids}}, {"_id": 0, "id": 1, "class_id": 1, "school_section": 1, "academic_year": 1}
    ).to_list(10000)
    student_map = {item["id"]: item for item in students}
    class_ids = sorted({item.get("class_id") for item in students if item.get("class_id")})
    class_docs = await db.classes.find(
        {"id": {"$in": class_ids}},
        {"_id": 0, "id": 1, "name": 1, "grade": 1, "school_section": 1, "exam_raw_max_override": 1},
    ).to_list(1000)
    class_map = {item["id"]: item for item in class_docs}
    assigned = _teacher_assigned_class_ids(current_user)
    values_by_student: Dict[str, Dict[str, Any]] = {}
    theory_scales: Dict[str, Optional[float]] = {}
    for update in payload.updates:
        student = student_map.get(update.student_id)
        if not student or record_school_section(student) != SCHOOL_SECTION_ARABIC:
            raise HTTPException(status_code=409, detail="Arabic grades can only be saved for Arabic-section students")
        if student.get("academic_year") not in (None, payload.academic_year):
            raise HTTPException(status_code=409, detail="Student academic year does not match the grading scope")
        if assigned is not None and student.get("class_id") not in assigned:
            raise HTTPException(status_code=403, detail="Not allowed to edit this student's class")
        values = update.model_dump(exclude={"student_id"}, exclude_unset=True)
        class_doc = class_map.get(student.get("class_id"))
        if not class_doc or record_school_section(class_doc) != SCHOOL_SECTION_ARABIC:
            raise HTTPException(status_code=409, detail="Arabic student's class metadata is missing or mismatched")
        try:
            class_grade = resolve_arabic_class_grade(class_doc)
            exam_raw_max = arabic_exam_raw_max_for_grade(class_grade, class_doc.get("exam_raw_max_override"))
            theory_raw_max = arabic_theory_raw_max_for_grade(class_grade, class_doc.get("exam_raw_max_override"))
        except ValueError:
            raise HTTPException(status_code=409, detail="arabic_class_grade_required")
        if (
            theory_raw_max != exam_raw_max
            and payload.primary_theory_raw_max != theory_raw_max
            and any(values.get(field) is not None for field in ARABIC_THEORY_FIELDS)
        ):
            raise HTTPException(
                status_code=409,
                detail="تم تحديث الموقع: الاختبار النظري أصبح من 20. حدّث الصفحة ثم أعد إدخال الدرجات. / The site was updated: theory tests are now out of 20. Refresh the page and enter the marks again.",
            )
        try:
            validate_arabic_exam_values(values, exam_raw_max, theory_raw_max)
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"{exc} for {class_doc.get('name', class_doc['id'])}"
            )
        values_by_student[update.student_id] = values
        theory_scales[update.student_id] = theory_raw_max if theory_raw_max != exam_raw_max else None
    operations = await arabic_exam_write_operations(
        values_by_student, payload.academic_year, payload.semester, theory_scales
    )
    if operations:
        await db.arabic_quarter_scores.bulk_write(operations, ordered=False)
    await log_user_action(current_user, "arabic_grades_save", f"Saved Arabic grades for {len(values_by_student)} students")
    return {"status": "saved", "updated": len(values_by_student)}


@api_router.delete("/arabic/grades")
async def clear_arabic_class_grades(
    academic_year: str = Query(...),
    semester: int = Query(..., ge=1, le=2),
    quarter: int = Query(default=1, ge=1, le=2),
    class_id: str = Query(..., min_length=1),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Delete one Arabic class's saved test marks for one whole period; weekly marks stay."""
    class_doc = await db.classes.find_one(
        {"$and": [school_section_query(SCHOOL_SECTION_ARABIC, academic_year), {"id": class_id}]},
        {"_id": 0, "id": 1, "name": 1},
    )
    if not class_doc:
        raise HTTPException(status_code=404, detail="arabic_grade_class_not_found")
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is not None and class_id not in assigned:
        raise HTTPException(status_code=403, detail="arabic_grade_clear_forbidden")
    students = await db.students.find(
        {
            "$and": [
                school_section_query(SCHOOL_SECTION_ARABIC, academic_year),
                {"class_id": class_id},
            ]
        },
        {"_id": 0, "id": 1},
    ).to_list(5000)
    student_ids = [student["id"] for student in students]
    deleted = 0
    if student_ids:
        result = await db.arabic_quarter_scores.delete_many(
            {
                "student_id": {"$in": student_ids},
                "academic_year": academic_year,
                "semester": semester,
                "quarter": {"$in": list(ARABIC_STORAGE_QUARTERS)},
            }
        )
        deleted = result.deleted_count
    await log_user_action(
        current_user,
        "arabic_grades_clear_class",
        f"Cleared {deleted} Arabic grade rows for {class_doc.get('name', class_id)} "
        f"({academic_year} S{semester})",
    )
    return {
        "status": "cleared",
        "grades_deleted": deleted,
        "students_in_scope": len(student_ids),
        "class_id": class_id,
        "class_name": class_doc.get("name", class_id),
    }


@api_router.post("/arabic/roster-order")
async def set_arabic_roster_order(
    academic_year: str = Form(...),
    class_id: str = Form(...),
    names: str = Form(default=""),
    apply: bool = Form(default=False),
    file: Optional[UploadFile] = File(default=None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Preview, then apply, the order of the Noor class list to one Arabic class.

    Only students.sort_order is ever written: no name, class or mark is changed.
    """
    classes = await db.classes.find(
        _arabic_scope_class_query(current_user, academic_year, class_id), {"_id": 0}
    ).to_list(1)
    if not classes:
        raise HTTPException(status_code=404, detail="roster_order_class_not_found")
    try:
        if file is not None:
            entries = await run_in_threadpool(read_roster_list, await file.read(), file.filename or "")
        else:
            entries = parse_roster_text(names)
    except ScoreSheetError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    students = await db.students.find(
        {"$and": [school_section_query(SCHOOL_SECTION_ARABIC, academic_year), {"class_id": class_id}]},
        {"_id": 0, "id": 1, "full_name": 1, "alt_full_name": 1, "student_number": 1, "sort_order": 1},
    ).sort([("sort_order", 1), ("full_name", 1)]).to_list(1000)
    plan = match_roster_order(entries, students)
    response = {**plan, "class_name": classes[0].get("name"), "applied": False}
    if not apply:
        return response
    if not plan["order"]:
        raise HTTPException(status_code=422, detail="roster_order_no_matches")
    if plan["duplicate_names"] or plan["ambiguous_names"]:
        raise HTTPException(status_code=409, detail="roster_order_needs_review")
    ordered_ids = [item["student_id"] for item in plan["order"]] + [item["student_id"] for item in plan["not_in_list"]]
    await db.students.bulk_write(
        [
            UpdateOne({"id": student_id, "class_id": class_id}, {"$set": {"sort_order": position}})
            for position, student_id in enumerate(ordered_ids, start=1)
        ],
        ordered=False,
    )
    await log_user_action(
        current_user,
        "arabic_roster_order",
        f"Set Noor order for {len(ordered_ids)} students in {classes[0].get('name', class_id)} ({academic_year})",
    )
    return {**response, "applied": True}


def generate_arabic_grades_excel(payload: Dict[str, Any], lang: str = "en") -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    is_ar = _normalize_lang(lang) == "ar"
    theory_maxima = {arabic_field_raw_max(row, "theory_test_1") for row in payload["students"]}
    theory_suffix = f"/{next(iter(theory_maxima)):g}" if len(theory_maxima) == 1 else ("(خام)" if is_ar else "(Raw)")
    labels = {
        "student": "الطالب" if is_ar else "Student",
        "class": "الفصل" if is_ar else "Class",
        "continuous_total": "متوسط أعمال السنة /40" if is_ar else "Continuous Average /40",
        "weeks_with_scores": "الأسابيع المرصودة" if is_ar else "Weeks Recorded",
        "exam_raw_max": "الحد الأعلى للعملي الخام" if is_ar else "Raw Practical Maximum",
        "theory_test_1": f"الاختبار النظري 1 {theory_suffix}" if is_ar else f"Theory Test 1 {theory_suffix}",
        "theory_test_2": f"الاختبار النظري 2 {theory_suffix}" if is_ar else f"Theory Test 2 {theory_suffix}",
        "practical_test": "الاختبار العملي (خام)" if is_ar else "Practical Test (Raw)",
        "best_theory_weighted": "أفضل نظري /20" if is_ar else "Best Theory /20",
        "practical_weighted": "العملي الموزون /40" if is_ar else "Practical Weighted /40",
        "tests_total": "إجمالي الاختبارات /60" if is_ar else "Exam Total /60",
        "quarter_total": "إجمالي الفترة /100" if is_ar else "Period Total /100",
        "legacy_migration_status": "حالة ترحيل النموذج السابق" if is_ar else "Legacy Migration Status",
    }
    wb = Workbook()
    ws = wb.active
    ws.title = f"{'الفترة' if is_ar else 'Period'} {payload['semester']}"
    ws.sheet_view.rightToLeft = is_ar
    headers = list(labels.keys())
    ws.append([labels[key] for key in headers])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="172554")
        cell.alignment = Alignment(horizontal="center")
    for row in payload["students"]:
        ws.append([
            row.get("full_name") if key == "student" else row.get("class_name") if key == "class" else row.get(key)
            for key in headers
        ])
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for column in ws.columns:
        ws.column_dimensions[column[0].column_letter].width = min(30, max(12, max(len(str(cell.value or "")) for cell in column) + 2))
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def generate_arabic_grades_pdf(payload: Dict[str, Any], lang: str = "en") -> bytes:
    code = _normalize_lang(lang)
    students = payload.get("students") or []
    scored = [row for row in students if row.get("quarter_total") is not None]
    fully_tested = [row for row in students if int(row.get("test_completion_count") or 0) == 3]
    incomplete = [
        row for row in students
        if int(row.get("test_completion_count") or 0) < 3
        or not row.get("has_grades", row.get("quarter_total") is not None)
    ]
    recorded_totals = [float(row["quarter_total"]) for row in scored]
    average_total = round(sum(recorded_totals) / len(recorded_totals), 2) if recorded_totals else None
    class_names = sorted({str(row.get("class_name") or "-") for row in students})
    class_scope = ", ".join(class_names) if class_names else "-"
    period_total_label = "إجمالي الفترة /100" if code == "ar" else "Period /100"
    semester_value = int(payload.get("semester") or 1)
    term_label = arabic_period_label(semester_value, code)
    generated_on = datetime.now(REPORT_TIMEZONE).strftime("%Y-%m-%d %H:%M")
    tests_completed = int(payload.get("tests_completed") or sum(int(row.get("test_completion_count") or 0) for row in students))
    tests_missing = int(payload.get("tests_missing") if payload.get("tests_missing") is not None else len(students) * 3 - tests_completed)
    class_breakdown = payload.get("class_breakdown") or []
    if not class_breakdown and students:
        for class_name in class_names:
            class_students = [row for row in students if str(row.get("class_name") or "-") == class_name]
            class_tests = sum(int(row.get("test_completion_count") or 0) for row in class_students)
            class_totals = [float(row["quarter_total"]) for row in class_students if row.get("quarter_total") is not None]
            class_breakdown.append({
                "class_name": class_name,
                "student_count": len(class_students),
                "students_with_grades": sum(row.get("quarter_total") is not None for row in class_students),
                "tests_completed": class_tests,
                "completion_percentage": round(class_tests * 100 / (len(class_students) * 3), 1) if class_students else 0,
                "average_total": round(sum(class_totals) / len(class_totals), 2) if class_totals else None,
            })

    distribution = payload.get("distribution") or []
    if not distribution:
        performance_counts = {"on_level": 0, "approach": 0, "below": 0, "no_data": 0}
        for row in students:
            level = row.get("performance_level")
            if level not in performance_counts:
                level = classify_arabic_quarter_total(row.get("quarter_total"))
            performance_counts[level] += 1
        distribution = [{"level": level, "count": performance_counts[level]} for level in performance_counts]

    component_averages = {
        "continuous": _arabic_report_average([row.get("continuous_total") for row in students]),
        "theory": _arabic_report_average([row.get("best_theory_weighted") for row in students]),
        "practical": _arabic_report_average([row.get("practical_weighted") for row in students]),
    }
    raw_test_averages: Dict[str, Optional[float]] = {}
    for field in ("theory_test_1", "theory_test_2", "practical_test"):
        normalized_values = [
            float(row[field]) * 100 / arabic_field_raw_max(row, field)
            for row in students
            if row.get(field) is not None and arabic_field_raw_max(row, field) > 0
        ]
        raw_test_averages[field] = _arabic_report_average(normalized_values)
    support_students = [
        row for row in students
        if (row.get("performance_level") or classify_arabic_quarter_total(row.get("quarter_total"))) in {"approach", "below"}
    ]
    top_student = max(scored, key=lambda row: float(row.get("quarter_total") or 0), default=None)
    selected_student_name = payload.get("selected_student_name")

    if code == "ar":
        performance_text = (
            f"بلغ متوسط الدرجات المرصودة {format_arabic_score(average_total)} من 100 لعدد {len(scored)} طالبًا."
            if average_total is not None else "لم تُرصد درجات كلية في الفترة المحددة."
        )
        completion_text = f"اكتمل رصد الاختبارات الثلاثة لعدد {len(fully_tested)} من أصل {len(students)} طالبًا."
        action_text = "استكمال الدرجات الناقصة ومراجعة سجلات الاختبارات قبل اعتماد التقرير النهائي."
        visual_copy = {
            "visual": "لوحة التحليل البصري",
            "distribution": "توزيع مستويات الأداء",
            "distribution_sub": "تصنيف الطلاب وفق حدود أداء القسم العربي.",
            "class_average": "متوسط الدرجة حسب الفصل",
            "class_average_sub": "متوسط إجمالي الفترة من 100 لكل فصل داخل النطاق.",
            "components": "توزيع الدرجة الموزونة",
            "components_sub": "أعمال السنة من 40، وأفضل اختبار نظري من 20، والاختبار العملي من 40.",
            "raw_tests": "أداء كل اختبار على حدة",
            "raw_tests_sub": "مقارنة الدرجات الخام كنسب مئوية لمراعاة اختلاف الحد الأعلى حسب المرحلة.",
            "contribution": "مساهمة مكونات الدرجة النهائية",
            "completion": "اكتمال الاختبارات حسب الفصل",
            "completion_sub": "نسبة الاختبارات الثلاثة المرصودة لكل فصل.",
            "student_totals": "إجمالي الطلاب من 100",
            "student_totals_sub": "أعلى اثنتي عشرة درجة مسجلة في نطاق التقرير.",
            "reading": "الشرح التحليلي التفصيلي",
            "indicator": "المؤشر",
            "details": "الشرح",
            "component_profile": "تحليل المكونات الموزونة",
            "raw_profile": "تحليل الاختبارات الخام",
            "follow_up": "المتابعة المطلوبة",
            "top_record": "أعلى درجة مسجلة",
            "scope_student": "الطالب المختار",
        }
    else:
        performance_text = (
            f"The recorded average is {format_arabic_score(average_total)}/100 across {len(scored)} students."
            if average_total is not None else "No period totals are recorded for the selected period."
        )
        completion_text = f"All three tests are complete for {len(fully_tested)} of {len(students)} students."
        action_text = "Complete missing entries and review test records before final report approval."
        visual_copy = {
            "visual": "Visual analysis board",
            "distribution": "Performance-level distribution",
            "distribution_sub": "Students classified using the Arabic-section performance bands.",
            "class_average": "Average total by class",
            "class_average_sub": "Average period total out of 100 for each class in scope.",
            "components": "Weighted score distribution",
            "components_sub": "Continuous /40, best theory /20, and practical /40.",
            "raw_tests": "Each test performance",
            "raw_tests_sub": "Raw scores normalized to percentages for fair comparison across stages.",
            "contribution": "Final-score component contribution",
            "completion": "Test completion by class",
            "completion_sub": "Percentage of the three exam scores recorded for each class.",
            "student_totals": "Student totals out of 100",
            "student_totals_sub": "Top twelve recorded totals in the report scope.",
            "reading": "Detailed analytical explanation",
            "indicator": "Indicator",
            "details": "Explanation",
            "component_profile": "Weighted component profile",
            "raw_profile": "Raw-test profile",
            "follow_up": "Required follow-up",
            "top_record": "Highest recorded total",
            "scope_student": "Selected student",
        }

    component_text = (
        f"{visual_copy['components']}: "
        f"{format_arabic_score(component_averages['continuous'])}/40, "
        f"{format_arabic_score(component_averages['theory'])}/20, "
        f"{format_arabic_score(component_averages['practical'])}/40."
    )
    raw_names = {
        "theory_test_1": "النظري 1" if code == "ar" else "Theory 1",
        "theory_test_2": "النظري 2" if code == "ar" else "Theory 2",
        "practical_test": "العملي" if code == "ar" else "Practical",
    }
    raw_text = ", ".join(
        f"{raw_names[field]}: {value:.1f}%" if value is not None else f"{raw_names[field]}: -"
        for field, value in raw_test_averages.items()
    )
    support_text = (
        f"يوجد {len(support_students)} طالبًا يحتاجون متابعة مركزة. {action_text}"
        if code == "ar"
        else f"{len(support_students)} students require focused follow-up. {action_text}"
    )
    top_text = (
        f"{top_student.get('full_name')} - {format_arabic_score(top_student.get('quarter_total'))}/100"
        if top_student else "-"
    )

    performance_chart = create_arabic_performance_donut(distribution, code)
    class_average_chart = create_arabic_class_metric_chart(class_breakdown, "average_total", code)
    component_chart = create_arabic_component_bar_chart(students, code)
    raw_tests_chart = create_arabic_raw_tests_chart(students, code)
    contribution_chart = create_arabic_component_donut(students, code)
    class_completion_chart = create_arabic_class_metric_chart(class_breakdown, "completion_percentage", code)
    student_totals_chart = create_arabic_student_totals_chart(students, code)

    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, rightMargin=28, leftMargin=28, topMargin=36, bottomMargin=36)
    story: List[Any] = []
    insights = {
        "analysis_performance": performance_text,
        "analysis_standout_data": completion_text,
        "analysis_actions": action_text,
        "analysis_recommendations": action_text,
    }
    _build_pdf_premium_intro(
        story,
        report_title=_tr("Arabic Section Grade Report", code),
        scope_line=_tr("Arabic Section", code),
        term_line=term_label,
        meta_rows=[
            (_tr("Academic Year", code), str(payload.get("academic_year") or "-")),
            (_tr("Term", code), term_label),
            (_tr("Classes Included", code), class_scope),
            *(([(visual_copy["scope_student"], str(selected_student_name))]) if selected_student_name else []),
            (_tr("Generated on", code), generated_on),
        ],
        kpi_cards=[
            (_tr("Total Students", code), str(len(students))),
            (_tr("Scored Students", code), str(len(scored))),
            (_tr("Average /100", code), format_arabic_score(average_total)),
            (_tr("Fully Tested", code), str(len(fully_tested))),
            (_tr("Tests Completed", code), str(tests_completed)),
            (_tr("Missing Scores", code), str(tests_missing)),
        ],
        insight_triplet=[
            (_tr("Executive Summary", code), performance_text),
            (_tr("Completion Overview", code), completion_text),
            (_tr("Recommended Actions", code), action_text),
        ],
        insights=insights,
        lang=code,
    )
    story.append(PageBreak())
    story.append(_pdf_engine_section_heading(visual_copy["visual"], code, term_label))
    story.append(Spacer(1, 8))
    story.append(_pdf_side_by_side_panels(
        _pdf_chart_panel(visual_copy["distribution"], visual_copy["distribution_sub"], performance_chart, lang=code),
        _pdf_chart_panel(visual_copy["class_average"], visual_copy["class_average_sub"], class_average_chart, lang=code),
    ))
    story.append(Spacer(1, 10))
    story.append(_pdf_side_by_side_panels(
        _pdf_chart_panel(visual_copy["components"], visual_copy["components_sub"], component_chart, lang=code),
        _pdf_chart_panel(visual_copy["raw_tests"], visual_copy["raw_tests_sub"], raw_tests_chart, lang=code),
    ))
    story.append(PageBreak())
    story.append(_pdf_engine_section_heading(visual_copy["visual"], code, visual_copy["reading"]))
    story.append(Spacer(1, 8))
    story.append(_pdf_side_by_side_panels(
        _pdf_chart_panel(visual_copy["contribution"], visual_copy["components_sub"], contribution_chart, lang=code),
        _pdf_chart_panel(visual_copy["completion"], visual_copy["completion_sub"], class_completion_chart, lang=code),
    ))
    story.append(Spacer(1, 10))
    story.append(_pdf_chart_panel(
        visual_copy["student_totals"], visual_copy["student_totals_sub"], student_totals_chart,
        lang=code, panel_width=530, chart_width=500, chart_height=255,
    ))
    story.append(PageBreak())
    story.append(_pdf_engine_section_heading(visual_copy["reading"], code, term_label))
    story.append(Spacer(1, 8))
    analytical_rows = [
        [visual_copy["indicator"], visual_copy["details"]],
        [_tr("Executive Summary", code), performance_text],
        [_tr("Completion Overview", code), completion_text],
        [visual_copy["component_profile"], component_text],
        [visual_copy["raw_profile"], raw_text],
        [visual_copy["top_record"], top_text],
        [visual_copy["follow_up"], support_text],
    ]
    story.append(_pdf_engine_styled_table(analytical_rows, code, [145, 385]))
    story.append(Spacer(1, 12))
    story.append(_pdf_engine_section_heading(_tr("Performance Overview", code), code, term_label))
    story.append(Spacer(1, 8))

    class_rows = [[
        _tr("Class", code), _tr("Students", code), _tr("Scored Students", code),
        _tr("Tests Completed", code), _tr("Completion Overview", code),
    ]]
    for item in class_breakdown:
        class_rows.append([
            item.get("class_name") or "-",
            item.get("student_count") or 0,
            item.get("students_with_grades") or 0,
            item.get("tests_completed") or 0,
            f"{item.get('completion_percentage') or 0}%",
        ])
    if len(class_rows) > 1:
        story.append(_pdf_engine_styled_table(class_rows, code, [150, 75, 95, 95, 115]))
    else:
        story.append(_pdf_engine_empty_state(code, _tr("No meaningful data is available for this section.", code)))

    story.append(PageBreak())
    story.append(_pdf_engine_section_heading(_tr("Detailed Analysis", code), code, period_total_label))
    story.append(Spacer(1, 8))
    if students:
        detail_header = [
            _tr("Student", code), _tr("Class", code), _tr("Continuous Assessment", code),
            "النظري 1" if code == "ar" else "Theory 1",
            "النظري 2" if code == "ar" else "Theory 2",
            "العملي" if code == "ar" else "Practical",
            "أفضل نظري /20" if code == "ar" else "Best Theory /20",
            "العملي الموزون /40" if code == "ar" else "Practical /40",
            _tr("Tests /60", code), period_total_label,
        ]
        detail_header[2] = "أعمال السنة /40" if code == "ar" else "Continuous /40"
        detail_body: List[List[Any]] = []
        for row in students:
            def raw_display(field: str) -> str:
                value = row.get(field)
                return "—" if value is None else f"{format_arabic_score(value)}/{arabic_field_raw_max(row, field):g}"

            detail_body.append([
                row.get("full_name") or "-",
                row.get("class_name") or "-",
                format_arabic_score(row.get("continuous_total")),
                raw_display("theory_test_1"),
                raw_display("theory_test_2"),
                raw_display("practical_test"),
                format_arabic_score(row.get("best_theory_weighted")),
                format_arabic_score(row.get("practical_weighted")),
                format_arabic_score(row.get("tests_total")),
                format_arabic_score(row.get("quarter_total")),
            ])
        for chunk_index in range(0, len(detail_body), 14):
            if chunk_index:
                story.append(PageBreak())
            story.append(_pdf_engine_styled_table(
                [detail_header] + detail_body[chunk_index:chunk_index + 14],
                code,
                [85, 45, 48, 36, 36, 45, 50, 50, 45, 50],
            ))
    else:
        story.append(_pdf_engine_empty_state(code, _tr("No Arabic scores have been entered for the selected period.", code)))

    top_rows = sorted(scored, key=lambda row: float(row.get("quarter_total") or 0), reverse=True)[:5]
    if top_rows:
        story.append(Spacer(1, 12))
        story.append(_pdf_engine_section_heading(_tr("Highest Recorded Totals", code), code))
        story.append(Spacer(1, 8))
        story.append(_pdf_engine_styled_table(
            [[_tr("Student", code), _tr("Class", code), period_total_label]]
            + [[row.get("full_name") or "-", row.get("class_name") or "-", format_arabic_score(row.get("quarter_total"))] for row in top_rows],
            code,
            [280, 130, 120],
        ))

    story.append(Spacer(1, 12))
    story.append(_pdf_engine_section_heading(_tr("Students Requiring Completion", code), code))
    story.append(Spacer(1, 8))
    if incomplete:
        story.append(_pdf_engine_styled_table(
            [[_tr("Student", code), _tr("Class", code), _tr("Tests Completed", code)]]
            + [[row.get("full_name") or "-", row.get("class_name") or "-", f"{row.get('test_completion_count', 0)}/3"] for row in incomplete],
            code,
            [280, 130, 120],
        ))
    else:
        story.append(_pdf_engine_empty_state(code, _tr("No students require score completion.", code)))

    doc.build(
        story,
        onFirstPage=_pdf_engine_footer(code, _tr("Arabic Section Grade Report", code)),
        onLaterPages=_pdf_engine_footer(code, _tr("Arabic Section Grade Report", code)),
    )
    return output.getvalue()


@api_router.get("/arabic/reports/export")
async def export_arabic_report(
    academic_year: str = Query(...),
    semester: int = Query(..., ge=1, le=2),
    quarter: int = Query(default=1, ge=1, le=2),
    class_id: Optional[str] = Query(default=None),
    student_id: Optional[str] = Query(default=None),
    format: str = Query(default="pdf"),
    lang: str = Query(default="en"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    payload = await build_arabic_grading_payload(
        academic_year, semester, quarter, class_id, current_user, student_id=student_id
    )
    fmt = format.strip().lower()
    content = generate_arabic_grades_excel(payload, lang) if fmt in {"excel", "xlsx"} else generate_arabic_grades_pdf(payload, lang)
    extension = "xlsx" if fmt in {"excel", "xlsx"} else "pdf"
    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if extension == "xlsx" else "application/pdf"
    scope_suffix = "-student" if student_id else ""
    filename = f"arabic-section-{academic_year}-period{semester}{scope_suffix}.{extension}"
    return StreamingResponse(io.BytesIO(content), media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def build_summary(students: List[Dict[str, Any]], classes: List[Dict[str, Any]]) -> Dict[str, Any]:
    # Quarter totals come from _enrich_student_single_quarter. Never fall back to enrich_student():
    # that uses weekly behavioral scores only (max 15) and mislabels students as "below".
    enriched: List[Dict[str, Any]] = []
    for student in students:
        if student.get("semester_total") is not None:
            enriched.append(student)
            continue
        pl = student.get("performance_level")
        if pl in ("on_level", "approach", "below", "no_data"):
            enriched.append(student)
        else:
            enriched.append(
                {
                    **student,
                    "performance_level": "no_data",
                    "performance_label": "No Data",
                    "total_score_normalized": None,
                }
            )
    counts = {"on_level": 0, "approach": 0, "below": 0, "no_data": 0}
    total_scores = []
    quiz_scores = []
    chapter_scores = []
    for student in enriched:
        level = student["performance_level"]
        counts[level] = counts.get(level, 0) + 1
        if student["total_score_normalized"] is not None:
            total_scores.append(student["total_score_normalized"])
        # Use inclusive (cumulative) quiz/chapter when set (Dashboard/Analytics) so empty weeks reduce averages
        if student.get("avg_quiz_inclusive") is not None:
            quiz_scores.append(student["avg_quiz_inclusive"])
        elif student.get("quiz1") is not None or student.get("quiz2") is not None:
            q1 = float(student["quiz1"]) if student.get("quiz1") is not None else 0
            q2 = float(student["quiz2"]) if student.get("quiz2") is not None else 0
            quiz_scores.append(max(q1, q2))
        if student.get("avg_chapter_inclusive") is not None:
            chapter_scores.append(student["avg_chapter_inclusive"])
        elif student.get("chapter_test1") is not None:
            chapter_scores.append(student["chapter_test1"])
        elif student.get("chapter_test2") is not None:
            chapter_scores.append(student["chapter_test2"])
    total_with_data = len(enriched) - counts.get("no_data", 0)
    total_no_data = counts.get("no_data", 0)
    on_level_rate = round((counts.get("on_level", 0) / len(enriched)) * 100, 1) if enriched else 0
    students_needing_support = [s for s in enriched if include_in_need_support_list(s)]
    # Dashboard: full marks or 49+/50 (excellence tier); sorted by class then name.
    top_performers = sorted(
        [s for s in enriched if is_top_performer_total(s.get("total_score_normalized"))],
        key=lambda s: (_class_sort_key(s.get("class_name") or ""), (s.get("full_name") or "").lower()),
    )
    class_counts: Dict[str, int] = {}
    for student in enriched:
        class_counts[student["class_name"]] = class_counts.get(student["class_name"], 0) + 1
    students_per_class = [
        {"class_name": name, "count": count}
        for name, count in sorted(class_counts.items(), key=lambda x: _class_sort_key(x[0]))
    ]
    distribution = [
        {"level": "on_level", "count": counts["on_level"]},
        {"level": "approach", "count": counts["approach"]},
        {"level": "below", "count": counts["below"]},
        {"level": "no_data", "count": counts["no_data"]},
    ]
    return {
        "total_students": len(enriched),
        "students_with_data": total_with_data,
        "students_no_data": total_no_data,
        "classes_count": len(classes),
        "avg_quiz_score": average(quiz_scores),
        "avg_chapter_score": average(chapter_scores),
        "avg_total_score": average(total_scores),
        "exceeding_rate": on_level_rate,
        "on_level_rate": on_level_rate,
        "distribution": distribution,
        "counts": counts,
        "students_needing_support": students_needing_support,
        "top_performers": top_performers,
        "students_per_class": students_per_class,
    }


def _analytics_student_query(
    class_id: Optional[str],
    student_id: Optional[str],
    current_user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    query: Dict[str, Any] = school_section_query(SCHOOL_SECTION_INTERNATIONAL)
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is not None:
        query = {"$and": [query, {"class_id": {"$in": assigned} if assigned else {"$in": []}}]}
    if class_id:
        if assigned is not None and class_id not in assigned:
            return {"class_id": {"$in": []}}
        query = {"$and": [query, {"class_id": class_id}]}
    if student_id:
        query = {"$and": [query, {"id": student_id}]}
    return query


async def _analytics_scope_classes(
    class_id: Optional[str],
    students: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if class_id:
        return await db.classes.find({"id": class_id}, {"_id": 0}).to_list(200)
    class_ids = sorted({s.get("class_id") for s in students if s.get("class_id")})
    if not class_ids:
        return []
    return await db.classes.find({"id": {"$in": class_ids}}, {"_id": 0}).to_list(200)


async def _compute_analytics_summary(
    class_id: Optional[str],
    student_id: Optional[str],
    semester: Optional[int],
    quarter: Optional[int],
    current_user: Optional[Dict[str, Any]] = None,
):
    """Summary for Dashboard: one (semester, quarter) only. S1/S2 and Q1/Q2 isolated."""
    student_query = _analytics_student_query(class_id, student_id, current_user)
    students = await db.students.find(student_query, {"_id": 0}).to_list(5000)
    classes = await _analytics_scope_classes(class_id, students)
    sem = semester or 1
    q = quarter or 1
    if students:
        scores_by_student = await build_quarter_score_map_with_q1_spillover([s["id"] for s in students], sem, q)
        for student in students:
            sw = scores_by_student.get(student["id"], {})
            _enrich_student_single_quarter(student, sw, q)
            eff = _effective_scores_q1(sw) if q == 1 else _effective_scores_q2(sw)
            if q == 1:
                a, b = eff.get("quiz1"), eff.get("quiz2")
                if a is None and b is None:
                    student["avg_quiz_inclusive"] = None
                else:
                    student["avg_quiz_inclusive"] = max(float(a or 0), float(b or 0))
                student["avg_chapter_inclusive"] = eff.get("chapter_test1_practical")
            else:
                a, b = eff.get("quiz3"), eff.get("quiz4")
                if a is None and b is None:
                    student["avg_quiz_inclusive"] = None
                else:
                    student["avg_quiz_inclusive"] = max(float(a or 0), float(b or 0))
                student["avg_chapter_inclusive"] = eff.get("chapter_test2_practical")
    return build_summary(students, classes)


@api_router.get("/analytics/summary")
async def get_analytics_summary(
    class_id: Optional[str] = Query(default=None),
    student_id: Optional[str] = Query(default=None),
    semester: Optional[int] = Query(default=1),
    quarter: Optional[int] = Query(default=1),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Summary for Dashboard: one (semester, quarter) only. Cached briefly; invalidated on writes."""
    try:
        sem = semester or 1
        q = quarter or 1
        uid = current_user.get("id")

        async def _produce():
            return await _compute_analytics_summary(class_id, student_id, semester, quarter, current_user)

        return await cache_get_json(("analytics_summary", uid, class_id, student_id, sem, q), CACHE_TTL_JSON, _produce)
    except Exception as e:
        logger.exception("Analytics summary failed")
        raise HTTPException(status_code=500, detail=f"Failed to load analytics summary: {str(e)}")


@api_router.get("/analytics/missed-quizzes")
async def get_missed_quiz_students(
    class_id: Optional[str] = Query(default=None),
    semester: Optional[int] = Query(default=1),
    quarter: Optional[int] = Query(default=1),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """
    Returns students who have no quiz attempt recorded for the target quiz week in the selected (semester, quarter).
    Q1 -> week 4, fields quiz1/quiz2
    Q2 -> week 16, fields quiz3/quiz4
    """
    sem = semester or 1
    q = quarter or 1
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is not None and class_id and class_id not in assigned:
        return {
            "semester": sem,
            "quarter": q,
            "quiz_fields": ["quiz3", "quiz4"] if q == 2 else ["quiz1", "quiz2"],
            "week": None,
            "total_students": 0,
            "submitted_count": 0,
            "missed_count": 0,
            "students": [],
        }
    if assigned is not None:
        student_query = {"class_id": class_id} if class_id else {"class_id": {"$in": assigned}}
        class_query = {"id": class_id} if class_id else {"id": {"$in": assigned}}
    else:
        student_query = {"class_id": class_id} if class_id else {}
        class_query = {"id": class_id} if class_id else {}
    student_query = {"$and": [student_query, school_section_query(SCHOOL_SECTION_INTERNATIONAL)]}
    class_query = {"$and": [class_query, school_section_query(SCHOOL_SECTION_INTERNATIONAL)]}
    students = await db.students.find(
        student_query, {"_id": 0, "id": 1, "full_name": 1, "class_id": 1, "class_name": 1}
    ).to_list(5000)
    classes = await db.classes.find(class_query, {"_id": 0, "id": 1, "name": 1}).to_list(200)
    class_id_to_name = {c["id"]: c.get("name", c["id"]) for c in classes}
    for s in students:
        s["class_name"] = s.get("class_name") or class_id_to_name.get(s.get("class_id"), "")

    target_week_number = 16 if q == 2 else 4
    quiz_fields = ("quiz3", "quiz4") if q == 2 else ("quiz1", "quiz2")
    week_doc = await db.weeks.find_one(
        {"semester": sem, "quarter": q, "number": target_week_number},
        {"_id": 0, "id": 1, "number": 1, "label": 1},
    )
    if not week_doc:
        # Fallback for older week data that may miss quarter field.
        week_doc = await db.weeks.find_one(
            {"semester": sem, "number": target_week_number},
            {"_id": 0, "id": 1, "number": 1, "label": 1},
        )
    if not week_doc:
        return {
            "semester": sem,
            "quarter": q,
            "quiz_fields": list(quiz_fields),
            "week": None,
            "total_students": len(students),
            "submitted_count": 0,
            "missed_count": 0,
            "students": [],
        }

    student_ids = [s["id"] for s in students]
    score_docs = await db.student_scores.find(
        {"week_id": week_doc["id"], "student_id": {"$in": student_ids}},
        {"_id": 0, "student_id": 1, quiz_fields[0]: 1, quiz_fields[1]: 1},
    ).to_list(5000)
    score_map = {d["student_id"]: d for d in score_docs}

    def _has_quiz_attempt(doc: Optional[Dict[str, Any]]) -> bool:
        if not doc:
            return False
        for key in quiz_fields:
            if _is_meaningful_score(doc.get(key)):
                return True
        return False

    missed_students = []
    for s in students:
        score_doc = score_map.get(s["id"])
        if _has_quiz_attempt(score_doc):
            continue
        missed_students.append(
            {
                "id": s["id"],
                "full_name": s.get("full_name", ""),
                "class_id": s.get("class_id"),
                "class_name": s.get("class_name", ""),
            }
        )

    submitted_count = len(students) - len(missed_students)
    return {
        "semester": sem,
        "quarter": q,
        "quiz_fields": list(quiz_fields),
        "week": week_doc,
        "total_students": len(students),
        "submitted_count": submitted_count,
        "missed_count": len(missed_students),
        "students": missed_students,
    }


@api_router.get("/analytics/missed-assessments")
async def get_missed_assessment_students(
    class_id: Optional[str] = Query(default=None),
    semester: Optional[int] = Query(default=1),
    quarter: Optional[int] = Query(default=1),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """
    Returns missed-attempt detection for quiz, chapter test, final practical, and final theory
    within the selected (semester, quarter).

    Teachers may enter quiz / chapter / final marks on ANY week of the quarter, so we mirror
    the same per-quarter score aggregation that powers the dashboard averages. A student is
    flagged as missing for a group ONLY if no meaningful value exists for that group's fields
    across every week of the selected quarter (plus the Q1-final spillover from Q2 weeks, the
    same rule used by _effective_scores_q1). Semester 1 and Semester 2 and their quarters stay
    independent.
    """
    sem = semester or 1
    q = quarter or 1
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is not None and class_id and class_id not in assigned:
        return {
            "semester": sem,
            "quarter": q,
            "total_students": 0,
            "quiz_fields": ["quiz3", "quiz4"] if q == 2 else ["quiz1", "quiz2"],
            "week": None,
            "submitted_count": 0,
            "missed_count": 0,
            "students": [],
            "groups": {},
        }
    if assigned is not None:
        student_query = {"class_id": class_id} if class_id else {"class_id": {"$in": assigned}}
        class_query = {"id": class_id} if class_id else {"id": {"$in": assigned}}
    else:
        student_query = {"class_id": class_id} if class_id else {}
        class_query = {"id": class_id} if class_id else {}
    student_query = {"$and": [student_query, school_section_query(SCHOOL_SECTION_INTERNATIONAL)]}
    class_query = {"$and": [class_query, school_section_query(SCHOOL_SECTION_INTERNATIONAL)]}
    students = await db.students.find(
        student_query, {"_id": 0, "id": 1, "full_name": 1, "class_id": 1, "class_name": 1}
    ).to_list(5000)
    classes = await db.classes.find(class_query, {"_id": 0, "id": 1, "name": 1}).to_list(200)
    class_id_to_name = {c["id"]: c.get("name", c["id"]) for c in classes}
    for s in students:
        s["class_name"] = s.get("class_name") or class_id_to_name.get(s.get("class_id"), "")

    student_ids = [s["id"] for s in students]

    if q == 2:
        group_fields: Dict[str, List[str]] = {
            "quiz": ["quiz3", "quiz4"],
            "chapter_test": ["chapter_test2_practical"],
            "final_practical": ["quarter2_practical"],
            "final_theory": ["quarter2_theory"],
        }
    else:
        group_fields = {
            "quiz": ["quiz1", "quiz2"],
            "chapter_test": ["chapter_test1_practical"],
            "final_practical": ["quarter1_practical"],
            "final_theory": ["quarter1_theory"],
        }

    scores_by_student = await build_quarter_score_map_with_q1_spillover(student_ids, sem, q)

    def _student_has_attempt(student_id: str, fields: List[str]) -> bool:
        week_map = scores_by_student.get(student_id) or {}
        for week_doc in week_map.values():
            if not isinstance(week_doc, dict):
                continue
            for field in fields:
                if _is_meaningful_score(week_doc.get(field)):
                    return True
        return False

    groups: Dict[str, Dict[str, Any]] = {}
    for name, fields in group_fields.items():
        missed_students: List[Dict[str, Any]] = []
        for student in students:
            if _student_has_attempt(student["id"], fields):
                continue
            missed_students.append(
                {
                    "id": student["id"],
                    "full_name": student.get("full_name", ""),
                    "class_id": student.get("class_id"),
                    "class_name": student.get("class_name", ""),
                }
            )

        submitted_count = len(students) - len(missed_students)
        groups[name] = {
            "name": name,
            "fields": list(fields),
            "weeks": [],
            "submitted_count": submitted_count,
            "missed_count": len(missed_students),
            "students": missed_students,
        }

    quiz_group = groups["quiz"]

    return {
        "semester": sem,
        "quarter": q,
        "total_students": len(students),
        "quiz_fields": quiz_group["fields"],
        "week": None,
        "submitted_count": quiz_group["submitted_count"],
        "missed_count": quiz_group["missed_count"],
        "students": quiz_group["students"],
        "groups": groups,
    }


async def _compute_analytics_overview(
    class_id: Optional[str],
    student_id: Optional[str],
    semester: Optional[int],
    quarter: Optional[int],
    current_user: Optional[Dict[str, Any]] = None,
):
    """
    Analytics overview for the selected semester. Returns insights for BOTH quarter 1 and quarter 2
    independently so the Analytics page can show each quarter's distribution and compare Q1 vs Q2.
    Struggling/excelling lists use the currently selected quarter (q).
    """
    student_query = _analytics_student_query(class_id, student_id, current_user)
    students = await db.students.find(student_query, {"_id": 0}).to_list(5000)
    classes = await _analytics_scope_classes(class_id, students)
    sem = semester or 1
    q = quarter or 1
    if not students:
        return {
            "total_students": 0,
            "classes_count": len(classes),
            "semester": sem,
            "quarter": q,
            "quarter1": _empty_quarter_summary(),
            "quarter2": _empty_quarter_summary(),
            "struggling_students": [],
            "excelling_students": [],
            "students_per_class": [],
            "selected_student": None,
        }
    class_id_to_name = {c["id"]: c.get("name", c["id"]) for c in classes}
    for s in students:
        s["class_name"] = class_id_to_name.get(s.get("class_id"), s.get("class_name", ""))
    student_ids = [s["id"] for s in students]
    scores_q1 = await build_quarter_score_map_with_q1_spillover(student_ids, sem, 1)
    scores_q2 = await build_quarter_score_map_with_q1_spillover(student_ids, sem, 2)
    for student in students:
        sw1 = scores_q1.get(student["id"], {})
        sw2 = scores_q2.get(student["id"], {})
        insights = compute_student_insights(sw1 if q == 1 else sw2, q)
        student["weak_areas"] = insights["weak_areas"]
        student["strengths"] = insights["strengths"]
        _enrich_student_single_quarter(student, sw1, 1)
        q1_total = student.get("quarter1_total")
        q1_level = student.get("performance_level_q1")
        qc1 = student.get("quizzes_chapter_total_q1")
        q1_focus_snapshot = _focus_component_snapshot(student)
        _enrich_student_single_quarter(student, sw2, 2)
        student["quarter1_total"] = q1_total
        student["performance_level_q1"] = q1_level
        student["quizzes_chapter_total_q1"] = qc1
        if q == 1:
            for key, value in q1_focus_snapshot.items():
                student[key] = value
        student["performance_level"] = student.get("performance_level_q2") if q == 2 else q1_level
        student["semester_total"] = student.get("quarter2_total") if q == 2 else q1_total
        student["total_score_normalized"] = student.get("semester_total")
    # Quarter 1 distribution (from each student's Q1 level/total)
    counts_q1 = {"on_level": 0, "approach": 0, "below": 0, "no_data": 0}
    totals_q1: List[float] = []
    for s in students:
        level = s.get("performance_level_q1", "no_data")
        counts_q1[level] = counts_q1.get(level, 0) + 1
        if s.get("quarter1_total") is not None:
            totals_q1.append(float(s["quarter1_total"]))
    with_data_q1 = len(students) - counts_q1.get("no_data", 0)
    quarter1 = {
        "distribution": [
            {"level": "on_level", "count": counts_q1["on_level"]},
            {"level": "approach", "count": counts_q1["approach"]},
            {"level": "below", "count": counts_q1["below"]},
            {"level": "no_data", "count": counts_q1["no_data"]},
        ],
        "avg_total": round(sum(totals_q1) / len(totals_q1), 2) if totals_q1 else None,
        "on_level_rate": round((counts_q1["on_level"] / len(students)) * 100, 1) if students else 0,
        "total_with_data": with_data_q1,
    }
    # Quarter 2 distribution
    counts_q2 = {"on_level": 0, "approach": 0, "below": 0, "no_data": 0}
    totals_q2: List[float] = []
    for s in students:
        level = s.get("performance_level_q2", "no_data")
        counts_q2[level] = counts_q2.get(level, 0) + 1
        if s.get("quarter2_total") is not None:
            totals_q2.append(float(s["quarter2_total"]))
    with_data_q2 = len(students) - counts_q2.get("no_data", 0)
    quarter2 = {
        "distribution": [
            {"level": "on_level", "count": counts_q2["on_level"]},
            {"level": "approach", "count": counts_q2["approach"]},
            {"level": "below", "count": counts_q2["below"]},
            {"level": "no_data", "count": counts_q2["no_data"]},
        ],
        "avg_total": round(sum(totals_q2) / len(totals_q2), 2) if totals_q2 else None,
        "on_level_rate": round((counts_q2["on_level"] / len(students)) * 100, 1) if students else 0,
        "total_with_data": with_data_q2,
    }
    struggling_students = [
        {
            "id": s["id"],
            "full_name": s.get("full_name") or f"{s.get('first_name', '')} {s.get('last_name', '')}".strip(),
            "class_name": s.get("class_name") or "",
            "class_id": s.get("class_id"),
            "quarter1_total": s.get("quarter1_total"),
            "quarter2_total": s.get("quarter2_total"),
            "quizzes_chapter_total_q1": s.get("quizzes_chapter_total_q1"),
            "quizzes_chapter_total_q2": s.get("quizzes_chapter_total_q2"),
            "performance_level_q1": s.get("performance_level_q1"),
            "performance_level_q2": s.get("performance_level_q2"),
            "weak_areas": s.get("weak_areas") or [],
            **_focus_component_snapshot(s),
        }
        for s in students
        if include_in_need_support_list(s)
    ]
    excelling_students = [
        {
            "id": s["id"],
            "full_name": s.get("full_name") or f"{s.get('first_name', '')} {s.get('last_name', '')}".strip(),
            "class_name": s.get("class_name") or "",
            "class_id": s.get("class_id"),
            "quarter1_total": s.get("quarter1_total"),
            "quarter2_total": s.get("quarter2_total"),
            "quizzes_chapter_total_q1": s.get("quizzes_chapter_total_q1"),
            "quizzes_chapter_total_q2": s.get("quizzes_chapter_total_q2"),
            "performance_level_q1": s.get("performance_level_q1"),
            "performance_level_q2": s.get("performance_level_q2"),
            "strengths": s.get("strengths") or [],
            **_focus_component_snapshot(s),
        }
        for s in students
        if s.get("performance_level") == "on_level"
    ]
    class_counts_map: Dict[str, int] = {}
    for s in students:
        cn = s.get("class_name") or "Unknown"
        class_counts_map[cn] = class_counts_map.get(cn, 0) + 1
    students_per_class = [
        {"class_name": name, "count": count}
        for name, count in sorted(class_counts_map.items(), key=lambda x: _class_sort_key(x[0]))
    ]
    selected_student = None
    if len(students) == 1:
        student = students[0]
        selected_student = {
            "id": student["id"],
            "full_name": student.get("full_name") or f"{student.get('first_name', '')} {student.get('last_name', '')}".strip(),
            "class_id": student.get("class_id"),
            "class_name": student.get("class_name") or "",
            "quarter1_total": student.get("quarter1_total"),
            "quarter2_total": student.get("quarter2_total"),
            "performance_level_q1": student.get("performance_level_q1"),
            "performance_level_q2": student.get("performance_level_q2"),
            "weak_areas": student.get("weak_areas") or [],
            "strengths": student.get("strengths") or [],
            **_focus_component_snapshot(student),
        }
    return {
        "total_students": len(students),
        "classes_count": len(classes),
        "semester": sem,
        "quarter": q,
        "quarter1": quarter1,
        "quarter2": quarter2,
        "struggling_students": struggling_students,
        "excelling_students": excelling_students,
        "students_per_class": students_per_class,
        "selected_student": selected_student,
    }


@api_router.get("/analytics/overview")
async def get_analytics_overview(
    class_id: Optional[str] = Query(default=None),
    student_id: Optional[str] = Query(default=None),
    semester: Optional[int] = Query(default=1),
    quarter: Optional[int] = Query(default=1),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    sem = semester or 1
    q = quarter or 1
    uid = current_user.get("id")

    async def _produce():
        return await _compute_analytics_overview(class_id, student_id, semester, quarter, current_user)

    return await cache_get_json(("analytics_overview", uid, class_id, student_id, sem, q), CACHE_TTL_JSON, _produce)


def overview_to_pdf_report(overview: Dict[str, Any]) -> Dict[str, Any]:
    """
    Map get_analytics_overview payload to the shape expected by generate_report_pdf / generate_report_excel
    so exports match the Analytics page (same semester, quarter, and optional class scope).
    """
    q = overview.get("quarter") or 1
    q1 = overview.get("quarter1") or {}
    q2 = overview.get("quarter2") or {}
    selected = q1 if q == 1 else q2
    dist = list(selected.get("distribution") or [])

    def map_top(s: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "full_name": s.get("full_name"),
            "class_name": s.get("class_name"),
            "quarter1_total": s.get("quarter1_total"),
            "quarter2_total": s.get("quarter2_total"),
            "quizzes_chapter_total_q1": s.get("quizzes_chapter_total_q1"),
            "quizzes_chapter_total_q2": s.get("quizzes_chapter_total_q2"),
            "total_score_normalized": (s.get("quarter2_total") if q == 2 else s.get("quarter1_total")),
            "strengths": s.get("strengths") or [],
            **_focus_component_snapshot(s),
        }

    def map_support(s: Dict[str, Any]) -> Dict[str, Any]:
        pl = s.get("performance_level_q1") if q == 1 else s.get("performance_level_q2")
        return {
            "full_name": s.get("full_name"),
            "class_name": s.get("class_name"),
            "quarter1_total": s.get("quarter1_total"),
            "quarter2_total": s.get("quarter2_total"),
            "quizzes_chapter_total_q1": s.get("quizzes_chapter_total_q1"),
            "quizzes_chapter_total_q2": s.get("quizzes_chapter_total_q2"),
            "performance_level": pl,
            "performance_label": pl,
            "weak_areas": s.get("weak_areas") or [],
            **_focus_component_snapshot(s),
        }

    class_breakdown = [
        {"class_name": row["class_name"], "student_count": row["count"]}
        for row in (overview.get("students_per_class") or [])
    ]

    return {
        "total_students": overview.get("total_students", 0),
        "avg_total_score": selected.get("avg_total"),
        "exceeding_rate": selected.get("on_level_rate"),
        "distribution": dist,
        "quarter1": q1,
        "quarter2": q2,
        "semester": overview.get("semester", 1),
        "quarter": q,
        "class_breakdown": class_breakdown,
        "top_performers": [map_top(s) for s in (overview.get("excelling_students") or [])],
        "students_needing_support": [map_support(s) for s in (overview.get("struggling_students") or [])],
        "selected_student": overview.get("selected_student"),
    }


def _empty_quarter_summary() -> Dict[str, Any]:
    return {
        "distribution": [
            {"level": "on_level", "count": 0},
            {"level": "approach", "count": 0},
            {"level": "below", "count": 0},
            {"level": "no_data", "count": 0},
        ],
        "avg_total": None,
        "on_level_rate": 0,
        "total_with_data": 0,
    }


async def _build_class_summary_list(
    classes: List[Dict[str, Any]], semester: int = 1, quarter: int = 1
) -> List[Dict[str, Any]]:
    """
    Build class performance summary for one (semester, quarter) only. Full separation S1Q1, S1Q2, S2Q1, S2Q2.
    """
    if not classes:
        return []
    class_ids = [c["id"] for c in classes]
    students = await db.students.find({"class_id": {"$in": class_ids}}, {"_id": 0}).to_list(5000)
    if not students:
        return [
            {
                "class_id": c["id"],
                "class_name": c["name"],
                "grade": c.get("grade"),
                "section": c.get("section"),
                "student_count": 0,
                "avg_quiz_score": None,
                "avg_chapter_score": None,
                "avg_total_score": None,
                "distribution": {"on_level": 0, "approach": 0, "below": 0, "no_data": 0},
                "quarter1_on_level_rate": 0,
                "quarter2_on_level_rate": 0,
                "quarter1_avg_total": None,
                "quarter2_avg_total": None,
                "students_needing_support_count": 0,
                "top_performers_count": 0,
            }
            for c in classes
        ]
    # Build both Q1 and Q2 so each class shows insights for each quarter independently
    student_ids = [s["id"] for s in students]
    scores_q1 = await build_quarter_score_map_with_q1_spillover(student_ids, semester, 1)
    scores_q2 = await build_quarter_score_map_with_q1_spillover(student_ids, semester, 2)
    for student in students:
        sw1 = scores_q1.get(student["id"], {})
        sw2 = scores_q2.get(student["id"], {})
        _enrich_student_single_quarter(student, sw1, 1)
        q1_total = student.get("quarter1_total")
        q1_level = student.get("performance_level_q1")
        qc1 = student.get("quizzes_chapter_total_q1")
        _enrich_student_single_quarter(student, sw2, 2)
        student["quarter1_total"] = q1_total
        student["performance_level_q1"] = q1_level
        student["quizzes_chapter_total_q1"] = qc1
        student["performance_level"] = student.get("performance_level_q2") if quarter == 2 else q1_level
        student["semester_total"] = student.get("quarter2_total") if quarter == 2 else q1_total
        student["total_score_normalized"] = student.get("semester_total")
    student_map: Dict[str, List[Dict[str, Any]]] = {}
    for student in students:
        student_map.setdefault(student["class_id"], []).append(student)
    summaries = []
    for class_item in classes:
        class_students = student_map.get(class_item["id"], [])
        # Q1 stats
        q1_totals = [float(s["quarter1_total"]) for s in class_students if s.get("quarter1_total") is not None]
        q1_on_level = sum(1 for s in class_students if s.get("performance_level_q1") == "on_level")
        q1_with_data = sum(1 for s in class_students if s.get("performance_level_q1") != "no_data")
        q1_rate = round((q1_on_level / q1_with_data) * 100, 1) if q1_with_data else 0
        q1_avg = round(sum(q1_totals) / len(q1_totals), 2) if q1_totals else None
        # Q2 stats
        q2_totals = [float(s["quarter2_total"]) for s in class_students if s.get("quarter2_total") is not None]
        q2_on_level = sum(1 for s in class_students if s.get("performance_level_q2") == "on_level")
        q2_with_data = sum(1 for s in class_students if s.get("performance_level_q2") != "no_data")
        q2_rate = round((q2_on_level / q2_with_data) * 100, 1) if q2_with_data else 0
        q2_avg = round(sum(q2_totals) / len(q2_totals), 2) if q2_totals else None
        # Current quarter (selected) for distribution and avg_total_score
        quarter_totals = [float(s["semester_total"]) for s in class_students if s.get("semester_total") is not None]
        counts = {"on_level": 0, "approach": 0, "below": 0, "no_data": 0}
        needing_support = 0
        top_performers = 0
        for s in class_students:
            level = s.get("performance_level", "no_data")
            counts[level] = counts.get(level, 0) + 1
            if include_in_need_support_list(s):
                needing_support += 1
            if level == "on_level":
                top_performers += 1
        avg_total = round(sum(quarter_totals) / len(quarter_totals), 2) if quarter_totals else None
        summaries.append({
            "class_id": class_item["id"],
            "class_name": class_item["name"],
            "grade": class_item.get("grade"),
            "section": class_item.get("section"),
            "student_count": len(class_students),
            "avg_quiz_score": None,
            "avg_chapter_score": None,
            "avg_total_score": avg_total,
            "distribution": counts,
            "quarter1_on_level_rate": q1_rate,
            "quarter2_on_level_rate": q2_rate,
            "quarter1_avg_total": q1_avg,
            "quarter2_avg_total": q2_avg,
            "students_needing_support_count": needing_support,
            "top_performers_count": top_performers,
        })
    return summaries


async def _compute_classes_summary_payload(
    current_user: Dict[str, Any],
    semester: Optional[int],
    quarter: Optional[int],
):
    class_query = {"$and": [_teacher_class_filter(current_user), school_section_query(SCHOOL_SECTION_INTERNATIONAL)]}
    classes = await db.classes.find(class_query, {"_id": 0}).sort("grade", 1).to_list(200)
    summaries = await _build_class_summary_list(classes, semester or 1, quarter or 1)
    return sorted(summaries, key=lambda x: _class_sort_key(x.get("class_name") or ""))


@api_router.get("/classes/summary")
async def get_class_summary(
    current_user: Dict[str, Any] = Depends(get_current_user),
    semester: Optional[int] = Query(default=1),
    quarter: Optional[int] = Query(default=1),
):
    try:
        uid = current_user.get("id")
        sem = semester or 1
        q = quarter or 1

        async def _produce():
            return await _compute_classes_summary_payload(current_user, semester, quarter)

        return await cache_get_json(("classes_summary", uid, sem, q), CACHE_TTL_JSON, _produce)
    except Exception as e:
        logger.exception("Classes summary failed")
        raise HTTPException(status_code=500, detail=f"Failed to load classes: {str(e)}")


def _worst_performance_level(level1: str, level2: str) -> str:
    """Return the worse of two performance levels (no_data < below < approach < on_level)."""
    order = {"no_data": 0, "below": 1, "approach": 2, "on_level": 3}
    return level1 if order.get(level1, 0) <= order.get(level2, 0) else level2


def _overall_performance_level(level_q1: str, level_q2: str) -> str:
    """When one quarter has no_data, use the other; when both have data use worst. So full marks in one quarter show on_level."""
    if level_q1 == "no_data":
        return level_q2
    if level_q2 == "no_data":
        return level_q1
    return _worst_performance_level(level_q1, level_q2)


async def _compute_grade_report(
    grade: int,
    semester: Optional[int],
    quarter: Optional[int],
    current_user: Optional[Dict[str, Any]] = None,
):
    """Grade report for one (semester, quarter) only. Full separation S1Q1, S1Q2, S2Q1, S2Q2."""
    sem = semester or 1
    q = quarter or 1
    class_query: Dict[str, Any] = {"$and": [{"grade": grade}, school_section_query(SCHOOL_SECTION_INTERNATIONAL)]}
    assigned = _teacher_assigned_class_ids(current_user)
    if assigned is not None:
        class_query = {"$and": [class_query, {"id": {"$in": assigned} if assigned else {"$in": []}}]}
    classes = await db.classes.find(class_query, {"_id": 0}).to_list(200)
    class_ids = [c["id"] for c in classes]
    students = await db.students.find({"class_id": {"$in": class_ids}}, {"_id": 0}).to_list(5000)
    class_id_to_name = {c["id"]: c.get("name", c["id"]) for c in classes}
    for s in students:
        s["class_name"] = class_id_to_name.get(s.get("class_id"), s.get("class_name", ""))
        s["full_name"] = s.get("full_name") or f"{s.get('first_name', '')} {s.get('last_name', '')}".strip()

    if not students:
        return {
            "grade": grade,
            "semester": sem,
            "quarter": q,
            "total_students": 0,
            "classes_count": len(classes),
            "avg_total_score": None,
            "exceeding_rate": 0,
            "distribution": [
                {"level": "on_level", "count": 0},
                {"level": "approach", "count": 0},
                {"level": "below", "count": 0},
                {"level": "no_data", "count": 0},
            ],
            "quarter1": _empty_quarter_summary(),
            "quarter2": _empty_quarter_summary(),
            "top_performers": [],
            "students_needing_support": [],
            "class_breakdown": [{"class_name": c["name"], "student_count": 0} for c in classes],
        }

    scores_by_student = await build_quarter_score_map_with_q1_spillover([s["id"] for s in students], sem, q)
    for student in students:
        sw = scores_by_student.get(student["id"], {})
        insights = compute_student_insights(sw, q)
        student["weak_areas"] = insights["weak_areas"]
        student["strengths"] = insights["strengths"]
        _enrich_student_single_quarter(student, sw, q)

    report_level_counts = {"on_level": 0, "approach": 0, "below": 0, "no_data": 0}
    quarter_totals: List[float] = []
    for s in students:
        report_level_counts[s["performance_level"]] = report_level_counts.get(s["performance_level"], 0) + 1
        if s.get("semester_total") is not None:
            quarter_totals.append(float(s["semester_total"]))

    total_with_data = len(students) - report_level_counts.get("no_data", 0)
    on_level_count = report_level_counts["on_level"]
    exceeding_rate = round((on_level_count / len(students)) * 100, 1) if students else 0
    avg_total = round(sum(quarter_totals) / len(quarter_totals), 2) if quarter_totals else None

    quarter_summary = {
        "distribution": [
            {"level": "on_level", "count": report_level_counts["on_level"]},
            {"level": "approach", "count": report_level_counts["approach"]},
            {"level": "below", "count": report_level_counts["below"]},
            {"level": "no_data", "count": report_level_counts["no_data"]},
        ],
        "avg_total": avg_total,
        "on_level_rate": exceeding_rate,
        "total_with_data": total_with_data,
    }
    empty = _empty_quarter_summary()
    quarter1 = quarter_summary if q == 1 else empty
    quarter2 = quarter_summary if q == 2 else empty
    distribution = quarter_summary["distribution"]

    students_needing_support = [
        {
            "id": s["id"],
            "full_name": s.get("full_name", ""),
            "class_name": s.get("class_name", ""),
            "class_id": s.get("class_id"),
            "quarter1_total": s.get("quarter1_total"),
            "quarter2_total": s.get("quarter2_total"),
            "performance_level": s.get("performance_level"),
            "performance_label": s.get("performance_label"),
            "performance_level_q1": s.get("performance_level_q1"),
            "performance_level_q2": s.get("performance_level_q2"),
            "weak_areas": s.get("weak_areas") or [],
            **_focus_component_snapshot(s),
        }
        for s in students
        if include_in_need_support_list(s)
    ]
    top_sorted = sorted(
        [
            s
            for s in students
            if s.get("performance_level") == "on_level" or is_top_performer_total(s.get("total_score_normalized"))
        ],
        key=lambda s: (-float(s.get("semester_total") or 0), (s.get("full_name") or "").lower()),
    )
    top_performers = [
        {
            "id": s["id"],
            "full_name": s.get("full_name", ""),
            "class_name": s.get("class_name", ""),
            "class_id": s.get("class_id"),
            "quarter1_total": s.get("quarter1_total"),
            "quarter2_total": s.get("quarter2_total"),
            "total_score_normalized": s.get("total_score_normalized"),
            "semester_total": s.get("semester_total"),
            "performance_level_q1": s.get("performance_level_q1"),
            "performance_level_q2": s.get("performance_level_q2"),
            "strengths": s.get("strengths") or [],
            **_focus_component_snapshot(s),
        }
        for s in top_sorted
    ]
    students_by_class: Dict[str, List[Dict[str, Any]]] = {}
    for student in students:
        students_by_class.setdefault(student["class_id"], []).append(student)
    class_breakdown = []
    for class_item in classes:
        class_students = students_by_class.get(class_item["id"], [])
        class_totals = [float(s["semester_total"]) for s in class_students if s.get("semester_total") is not None]
        class_level_counts = {"on_level": 0, "approach": 0, "below": 0, "no_data": 0}
        for student in class_students:
            level = student.get("performance_level", "no_data")
            class_level_counts[level] = class_level_counts.get(level, 0) + 1
        class_breakdown.append(
            {
                "class_name": class_item["name"],
                "student_count": len(class_students),
                "avg_total_score": round(sum(class_totals) / len(class_totals), 2) if class_totals else None,
                "distribution": class_level_counts,
            }
        )
    return {
        "grade": grade,
        "semester": sem,
        "quarter": q,
        "total_students": len(students),
        "classes_count": len(classes),
        "avg_total_score": avg_total,
        "exceeding_rate": exceeding_rate,
        "distribution": distribution,
        "quarter1": quarter1,
        "quarter2": quarter2,
        "top_performers": top_performers,
        "students_needing_support": students_needing_support,
        "class_breakdown": class_breakdown,
    }


async def get_grade_report_data(
    grade: int,
    semester: Optional[int] = None,
    quarter: Optional[int] = None,
    current_user: Optional[Dict[str, Any]] = None,
):
    sem = semester or 1
    q = quarter or 1
    uid = (current_user or {}).get("id")

    async def _produce():
        return await _compute_grade_report(grade, semester, quarter, current_user)

    return await cache_get_json(("grade_report", uid, grade, sem, q), CACHE_TTL_JSON, _produce)


@api_router.get("/reports/grade")
async def get_grade_report(
    grade: int = Query(...),
    semester: Optional[int] = Query(default=1),
    quarter: Optional[int] = Query(default=1),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Grade report for one (semester, quarter) only. Cached briefly; invalidated on writes."""
    return await get_grade_report_data(grade, semester, quarter, current_user)


async def get_report_settings() -> Dict[str, Any]:
    settings = await db.report_settings.find_one({"id": "weekly_report"}, {"_id": 0})
    if not settings:
        settings = {
            "id": "weekly_report",
            "grade": 4,
            "report_type": "full",
            "updated_at": iso_now(),
        }
        await db.report_settings.insert_one(settings)
        # Return the settings without MongoDB _id
        return settings
    return settings


@api_router.get("/reports/settings")
async def fetch_report_settings():
    return await get_report_settings()


@api_router.post("/reports/settings")
async def update_report_settings(payload: ReportSettings):
    update_data = payload.model_dump()
    update_data["updated_at"] = iso_now()
    await db.report_settings.update_one(
        {"id": "weekly_report"},
        {"$set": {"id": "weekly_report", **update_data}},
        upsert=True,
    )
    return {"status": "scheduled", **update_data}


async def get_promotion_settings() -> Dict[str, Any]:
    settings = await db.app_settings.find_one({"id": "promotion"}, {"_id": 0})
    if not settings:
        settings = {"id": "promotion", "enabled": False, "updated_at": iso_now()}
        await db.app_settings.insert_one(settings)
    return settings


@api_router.get("/settings/promotion")
async def fetch_promotion_settings(current_user: Dict[str, Any] = Depends(require_admin)):
    return await get_promotion_settings()


@api_router.post("/settings/promotion")
async def update_promotion_settings(payload: Dict[str, bool], current_user: Dict[str, Any] = Depends(require_admin)):
    enabled = bool(payload.get("enabled"))
    settings = {"id": "promotion", "enabled": enabled, "updated_at": iso_now()}
    await db.app_settings.update_one({"id": "promotion"}, {"$set": settings}, upsert=True)
    return settings


async def _resolve_academic_calendar(academic_year: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if academic_year:
        return await db.academic_calendars.find_one({"academic_year": academic_year}, {"_id": 0})
    calendars = await db.academic_calendars.find({}, {"_id": 0}).sort("academic_year_start", -1).to_list(200)
    today = datetime.now(ZoneInfo("Asia/Riyadh")).date().isoformat()
    return select_calendar_for_date(calendars, today)


@api_router.get("/calendar/years")
async def list_calendar_years(current_user: Dict[str, Any] = Depends(require_admin)):
    active = await _resolve_academic_calendar()
    calendars = await db.academic_calendars.find({}, {"_id": 0}).sort("academic_year_start", -1).to_list(200)
    return {
        "active_academic_year": (active or {}).get("academic_year"),
        "calendars": calendars,
    }


@api_router.get("/calendar/events", response_model=List[CalendarEventRecord])
async def get_calendar_events(
    academic_year: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(require_admin),
):
    calendar = await _resolve_academic_calendar(academic_year)
    if not calendar:
        return []
    events = await db.calendar_events.find(
        {"calendar_version": calendar["active_version"]}, {"_id": 0}
    ).sort([("semester", 1), ("gregorian_start", 1), ("week_number", 1)]).to_list(1000)
    return events


@api_router.get("/calendar/status")
async def get_calendar_status(
    academic_year: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(require_admin),
):
    calendar = await _resolve_academic_calendar(academic_year)
    return calendar or {"academic_year": academic_year, "imported_at": None, "status": "not_imported"}


@api_router.post("/calendar/import")
async def import_calendar_pdf(
    file: UploadFile = File(...),
    current_user: Dict[str, Any] = Depends(require_admin),
):
    filename = Path(file.filename or "calendar.pdf").name
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only approved PDF calendar files can be imported")
    content = await file.read()
    if not content or len(content) > 15 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Calendar PDF must be between 1 byte and 15 MB")
    try:
        parsed = await asyncio.to_thread(parse_anjal_calendar_pdf, content, filename)
    except CalendarImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    metadata = parsed["calendar"]
    calendar_id = metadata["id"]
    calendar_version = str(uuid.uuid4())
    imported_at = iso_now()
    events = []
    for source_event in parsed["events"]:
        event = CalendarEventRecord(
            **source_event,
            calendar_id=calendar_id,
            calendar_version=calendar_version,
            title=source_event["title_en"],
            date=source_event.get("gregorian_start"),
        ).model_dump()
        events.append(event)

    # Parse and validate fully before writing. A new immutable event version is inserted
    # first; only after that succeeds is the academic year's active pointer changed.
    await db.calendar_events.insert_many(events)
    try:
        calendar_record = {
            **metadata,
            "active_version": calendar_version,
            "imported_at": imported_at,
            "updated_at": imported_at,
            "imported_by": current_user.get("id"),
            "imported_by_name": current_user.get("name"),
        }
        await db.academic_calendars.update_one(
            {"id": calendar_id}, {"$set": calendar_record}, upsert=True
        )
    except Exception:
        await db.calendar_events.delete_many({"calendar_version": calendar_version})
        raise
    return {
        "status": "imported",
        "academic_year": metadata["academic_year"],
        "hijri_year": metadata["hijri_year"],
        "count": len(events),
        "teaching_week_count": metadata["teaching_week_count"],
        "manual_review_count": metadata["manual_review_count"],
    }


@api_router.get("/notifications", response_model=List[NotificationLogRecord])
async def get_notifications(event_type: Optional[str] = Query(None), current_user: Dict[str, Any] = Depends(require_admin)):
    query: Dict[str, Any] = {}
    if event_type:
        query["event_type"] = event_type
    logs = await db.notification_logs.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)
    return logs


@api_router.delete("/notifications")
async def remove_all_notifications(current_user: Dict[str, Any] = Depends(require_admin)):
    """Remove all notification logs."""
    result = await db.notification_logs.delete_many({})
    return {"status": "ok", "deleted_count": result.deleted_count}


@api_router.get("/notifications/export")
async def export_notifications(format: str = Query("pdf"), event_type: Optional[str] = Query(None), current_user: Dict[str, Any] = Depends(require_admin)):
    query: Dict[str, Any] = {}
    if event_type:
        query["event_type"] = event_type
    logs = await db.notification_logs.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)
    if format == "excel":
        content = generate_notifications_excel(logs)
        filename = "notifications.xlsx"
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        content = generate_notifications_pdf(logs)
        filename = "notifications.pdf"
        media_type = "application/pdf"
    headers = {"Content-Disposition": f"attachment; filename={filename}"}
    return StreamingResponse(io.BytesIO(content), media_type=media_type, headers=headers)


@api_router.get("/notifications/templates")
async def fetch_sms_templates(current_user: Dict[str, Any] = Depends(require_admin)):
    templates = await get_sms_templates()
    return {"templates": templates}


@api_router.post("/notifications/templates")
async def update_sms_templates(payload: SmsTemplatesPayload, current_user: Dict[str, Any] = Depends(require_admin)):
    templates = payload.templates
    settings = {"id": "sms_templates", "templates": templates, "updated_at": iso_now()}
    await db.app_settings.update_one({"id": "sms_templates"}, {"$set": settings}, upsert=True)
    return {"status": "updated", "templates": templates}


# One-time recovery credentials (must be configured in env to enable recovery flow).
RECOVERY_PASSWORD = (os.environ.get("RECOVERY_PASSWORD") or "").strip()
RECOVERY_ID = (os.environ.get("RECOVERY_ID") or "").strip()


@auth_router.post("/login", response_model=AuthToken)
async def login(payload: AuthLogin):
    try:
        # Read at request time (Render/env updates always visible; avoids stale module-level cache).
        recovery_id = (os.environ.get("RECOVERY_ID") or "").strip()
        recovery_password = (os.environ.get("RECOVERY_PASSWORD") or "").strip()

        identifier = payload.username.strip()
        if not identifier:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Username required")
        pattern = f"^{re.escape(identifier)}$"
        user = await db.users.find_one(
            {
                "$or": [
                    {"username": {"$regex": pattern, "$options": "i"}},
                    {"email": {"$regex": pattern, "$options": "i"}},
                    {"id": identifier},
                ]
            },
            {"_id": 0},
        )

        if not user:
            if recovery_id and recovery_password and identifier == recovery_id and payload.password.strip() == recovery_password:
                admin_role = await db.roles.find_one({"name": "Admin"}, {"_id": 0})
                if not admin_role:
                    admin_role = {
                        "id": str(uuid.uuid4()),
                        "name": "Admin",
                        "description": "Full access",
                        "permissions": ["all"],
                    }
                    await db.roles.insert_one(admin_role)
                new_user = {
                    "id": recovery_id,
                    "name": "Administrator",
                    "email": f"{recovery_id}@school.local",
                    "username": recovery_id,
                    "role_id": admin_role["id"],
                    "role_name": admin_role["name"],
                    "active": True,
                    "auth_provider": "local",
                    "permissions": admin_role.get("permissions", ["all"]),
                    "auth_version": 0,
                    "password_hash": get_password_hash(recovery_password),
                    "created_at": iso_now(),
                    "updated_at": iso_now(),
                }
                await db.users.insert_one(new_user)
                auth_version = await _bump_user_auth_version(new_user["id"])
                token = create_access_token({"sub": new_user["id"], "role": new_user["role_name"], "av": auth_version, "provider": "local"})
                return AuthToken(access_token=token)
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

        # Only verify against stored password. Do not overwrite with recovery password
        # when the user has already set a password (e.g. via profile settings).
        password_ok = False
        raw_hash = user.get("password_hash")
        stored_hash = raw_hash.strip() if isinstance(raw_hash, str) else (str(raw_hash).strip() if raw_hash is not None else "")
        try:
            if stored_hash and verify_password(payload.password, stored_hash):
                password_ok = True
        except Exception:
            logger.warning("Password verify failed for user id=%s (malformed hash?)", user.get("id"))
            password_ok = False
        if not password_ok and recovery_password and not stored_hash and payload.password.strip() == recovery_password:
            # One-time recovery: user has no password set yet, set it and log in
            new_hash = get_password_hash(recovery_password)
            await db.users.update_one({"id": user["id"]}, {"$set": {"password_hash": new_hash}})
            password_ok = True

        if not password_ok:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
        uid = user.get("id")
        role_name = (user.get("role_name") or "").strip()
        if not uid or not role_name:
            logger.warning("Login user missing id or role_name: keys=%s", list(user.keys()))
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account profile is incomplete. Contact an administrator.",
            )
        if not user.get("active", True):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account is inactive. Contact an administrator.",
            )
        auth_version = await _bump_user_auth_version(uid)
        token = create_access_token({"sub": uid, "role": role_name, "av": auth_version, "provider": "local"})
        return AuthToken(access_token=token)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Login failed: %s", e)
        if os.environ.get("RENDER"):
            detail = (
                "Login temporarily unavailable. Check Render logs, MongoDB Atlas (Network Access, MONGO_URL), "
                "and that RECOVERY_ID/RECOVERY_PASSWORD are set on Render if the database has no users yet."
            )
        else:
            detail = (
                "Database or server temporarily unavailable. Keep Start_App.bat open and try again in a moment."
            )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail,
        )


async def _notify_gmail_approval_request(pending_user: Dict[str, Any]) -> None:
    admin_recipients = await get_admin_notification_recipients()
    admin_label = ", ".join(admin_recipients) if admin_recipients else "Admin"
    website_message = (
        f"طلب تسجيل دخول جديد عبر Gmail من {pending_user.get('name') or ''} "
        f"({pending_user.get('email') or ''}). راجعه في الإعدادات قبل السماح بالدخول. / "
        f"New Gmail sign-in request from {pending_user.get('name') or ''} "
        f"({pending_user.get('email') or ''}). Review it in Settings before allowing access."
    )
    await log_notification("gmail_login_request", website_message, admin_label, "pending")
    if admin_recipients:
        try:
            send_gmail_request_email(admin_recipients, pending_user)
            await log_notification(
                "gmail_login_request_email",
                website_message,
                ", ".join(admin_recipients),
                "sent",
            )
        except Exception as exc:
            logger.error("Failed to send Gmail approval email: %s", exc)
            await log_notification(
                "gmail_login_request_email",
                website_message,
                ", ".join(admin_recipients),
                "failed",
            )
    else:
        await log_notification("gmail_login_request_email", website_message, "", "skipped")


async def _queue_existing_gmail_user(
    user: Dict[str, Any],
    google_sub: str,
    verified_email: str,
    verified_name: str,
) -> Dict[str, Any]:
    """Require first-use/re-linked Gmail approval without disabling local password access."""
    now = iso_now()
    auth_provider = (user.get("auth_provider") or "local").strip().lower()
    pure_google_account = auth_provider == "google" and not user.get("password_hash")
    update_data: Dict[str, Any] = {
        "google_sub": google_sub,
        "gmail_approval_status": "pending",
        "gmail_requested_at": now,
        "gmail_approved_at": None,
        "gmail_approved_by": None,
        "updated_at": now,
    }
    if pure_google_account:
        update_data["active"] = False
    await db.users.update_one({"id": user["id"]}, {"$set": update_data})
    pending_user = {
        **user,
        **update_data,
        "email": verified_email or user.get("email"),
        "name": verified_name or user.get("name"),
    }
    await _notify_gmail_approval_request(pending_user)
    return pending_user


@auth_router.post("/google", response_model=AuthToken)
async def login_google(payload: AuthGooglePayload):
    """
    Sign in with Google (Gmail) only after explicit Admin approval.
    New accounts and first-time Gmail links to existing local users are queued and receive no token.
    """
    if not _GOOGLE_AUTH_AVAILABLE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google sign-in is not configured. Install google-auth and set GOOGLE_CLIENT_ID.",
        )
    client_id = (os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
    if not client_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google sign-in is not configured. Set GOOGLE_CLIENT_ID in the server environment.",
        )
    id_token_str = (payload.id_token or "").strip()
    if not id_token_str:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="id_token is required")
    try:
        idinfo = google_id_token.verify_oauth2_token(
            id_token_str, google_requests.Request(), client_id
        )
    except Exception as e:
        logger.warning("Google token verification failed: %s", e)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Google sign-in token")
    email = (idinfo.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Google account has no email")
    if idinfo.get("email_verified") not in {True, "true"}:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Google email is not verified")
    name = (idinfo.get("name") or email.split("@")[0] or "Teacher").strip()
    google_sub = idinfo.get("sub") or ""
    if not google_sub:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Google account identity is incomplete")

    user = await db.users.find_one(
        {
            "$or": [
                {"google_sub": google_sub},
                {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}},
                {"username": email},
            ]
        },
        {"_id": 0},
    )
    if user:
        gmail_status = (user.get("gmail_approval_status") or "").strip().lower()
        if gmail_status == "pending":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your Gmail sign-in is waiting for admin approval. Please wait until the administrator approves your account.",
            )
        if gmail_status == "rejected":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your Gmail sign-in request was rejected by the administrator. Please contact the admin for help.",
            )
        linked_sub = (user.get("google_sub") or "").strip()
        if gmail_status != "approved" or (linked_sub and linked_sub != google_sub):
            await _queue_existing_gmail_user(user, google_sub, email, name)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your Gmail sign-in request was sent to the administrator. Please wait for approval before logging in.",
            )
        if not user.get("active", True):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This Gmail account is inactive. Contact an administrator.",
            )
        update_data: Dict[str, Any] = {}
        if not linked_sub:
            update_data["google_sub"] = google_sub
        if email and (user.get("email") or "").strip().lower() != email:
            update_data["email"] = email
        if name and user.get("name") != name:
            update_data["name"] = name
        if update_data:
            update_data["updated_at"] = iso_now()
            await db.users.update_one({"id": user["id"]}, {"$set": update_data})
            user.update(update_data)
        auth_version = await _bump_user_auth_version(user["id"])
        token = create_access_token({"sub": user["id"], "role": user["role_name"], "av": auth_version, "provider": "google"})
        return AuthToken(access_token=token)
    teacher_role = await db.roles.find_one({"name": "Teacher"}, {"_id": 0})
    if not teacher_role:
        teacher_role = {
            "id": str(uuid.uuid4()),
            "name": "Teacher",
            "description": "Manage classes and students",
            "permissions": ["students:view", "scores:edit", "remedial:manage", "reports:view", "timetable:manage"],
        }
        await db.roles.insert_one(teacher_role)
    teacher_permissions = teacher_role.get("permissions", ["students:view", "scores:edit", "remedial:manage", "reports:view", "timetable:manage"])
    new_id = str(uuid.uuid4())
    username = email.split("@")[0][:50] or f"teacher_{new_id[:8]}"
    existing = await db.users.find_one({"username": username}, {"_id": 0})
    if existing:
        username = f"{username}_{new_id[:8]}"
    new_user = {
        "id": new_id,
        "name": name,
        "email": email,
        "username": username,
        "role_id": teacher_role["id"],
        "role_name": "Teacher",
        "active": False,
        "auth_provider": "google",
        "google_sub": google_sub,
        "gmail_approval_status": "pending",
        "gmail_requested_at": iso_now(),
        "gmail_approved_at": None,
        "gmail_approved_by": None,
        "permissions": teacher_permissions,
        "auth_version": 0,
        "password_hash": None,
        "created_at": iso_now(),
        "updated_at": iso_now(),
        "avatar_base64": None,
        "phone": None,
        "subjects": [],
        "assigned_class_ids": [],
        "schedule": default_schedule(),
    }
    await db.users.insert_one(new_user)
    await _notify_gmail_approval_request(new_user)
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Your Gmail sign-in request was sent to the administrator. Please wait for approval before logging in.",
    )


@auth_router.post("/reset-all-passwords")
async def reset_all_passwords(payload: ResetAllPasswordsPayload):
    """One-time reset: set every user's password. Requires RESET_PASSWORD_SECRET in .env. Remove that env var after use."""
    expected = os.environ.get("RESET_PASSWORD_SECRET")
    if not expected or payload.secret != expected:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid or missing secret")
    pwd = (payload.new_password or "").strip()
    if not pwd:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password required")
    new_hash = get_password_hash(pwd)
    result = await db.users.update_many({}, {"$set": {"password_hash": new_hash}})
    return {"status": "ok", "updated_count": result.modified_count, "message": f"All users can now log in with the new password."}


@auth_router.get("/me", response_model=UserRecord)
async def get_me(current_user: Dict[str, Any] = Depends(get_current_user)):
    return current_user


@api_router.get("/reports/grade/export")
async def export_grade_report(
    grade: int = Query(...),
    format: str = Query("pdf"),
    report_type: str = Query("full"),
    semester: Optional[int] = Query(default=1),
    quarter: Optional[int] = Query(default=1),
    analysis_strengths: Optional[str] = Query(default=None),
    analysis_weaknesses: Optional[str] = Query(default=None),
    analysis_performance: Optional[str] = Query(default=None),
    analysis_standout_data: Optional[str] = Query(default=None),
    analysis_actions: Optional[str] = Query(default=None),
    analysis_recommendations: Optional[str] = Query(default=None),
    lang: Optional[str] = Query(default="en"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    sem = semester or 1
    q = quarter or 1
    fmt = (format or "pdf").lower()
    lang_code = _normalize_lang(lang)
    cache_key = (
        "grade_export",
        fmt,
        (report_type or "full").lower(),
        grade,
        sem,
        q,
        analysis_strengths or "",
        analysis_weaknesses or "",
        analysis_performance or "",
        analysis_standout_data or "",
        analysis_actions or "",
        analysis_recommendations or "",
        lang_code,
        current_user.get("id"),
    )

    rt = (report_type or "full").lower()

    async def _produce():
        summary = await get_grade_report_data(grade, semester, quarter, current_user)
        if fmt == "excel":
            return generate_report_excel(summary, grade, report_type=rt, lang=lang_code)
        insights = {
            "analysis_strengths": analysis_strengths or "",
            "analysis_weaknesses": analysis_weaknesses or "",
            "analysis_performance": analysis_performance or "",
            "analysis_standout_data": analysis_standout_data or "",
            "analysis_actions": analysis_actions or "",
            "analysis_recommendations": analysis_recommendations or "",
        }
        return generate_reports_dashboard_pdf(summary, grade, insights=insights, report_type=rt, lang=lang_code)

    try:
        content = await cache_get_bytes(cache_key, CACHE_TTL_PDF, _produce)
    except Exception as exc:
        logger.exception(
            "Report export failed",
            extra={
                "format": fmt,
                "grade": grade,
                "semester": sem,
                "quarter": q,
                "report_type": rt,
                "user_id": current_user.get("id"),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Report export failed: {type(exc).__name__}. Please retry.",
        )
    display_q = _display_quarter_number(sem, q)
    fn_base = f"grade_{grade}_s{sem}_q{display_q}_{rt}_report"
    if fmt == "excel":
        filename = f"{fn_base}.xlsx"
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        filename = f"{fn_base}.pdf"
        media_type = "application/pdf"
    headers = {"Content-Disposition": f"attachment; filename={filename}"}
    return StreamingResponse(io.BytesIO(content), media_type=media_type, headers=headers)


@api_router.get("/analytics/summary/export")
async def export_analytics_summary(
    format: str = Query("pdf"),
    semester: Optional[int] = Query(default=1),
    quarter: Optional[int] = Query(default=1),
    class_id: Optional[str] = Query(default=None),
    student_id: Optional[str] = Query(default=None),
    analysis_strengths: Optional[str] = Query(default=None),
    analysis_weaknesses: Optional[str] = Query(default=None),
    analysis_performance: Optional[str] = Query(default=None),
    analysis_standout_data: Optional[str] = Query(default=None),
    analysis_actions: Optional[str] = Query(default=None),
    analysis_recommendations: Optional[str] = Query(default=None),
    lang: Optional[str] = Query(default="en"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """
    PDF/Excel aligned with GET /analytics/overview (same semester, quarter, optional class filter).
    """
    sem = semester or 1
    q = quarter or 1
    fmt = (format or "pdf").lower()
    lang_code = _normalize_lang(lang)
    cache_key = (
        "analytics_export",
        fmt,
        sem,
        q,
        class_id or "",
        student_id or "",
        analysis_strengths or "",
        analysis_weaknesses or "",
        analysis_performance or "",
        analysis_standout_data or "",
        analysis_actions or "",
        analysis_recommendations or "",
        lang_code,
        current_user.get("id"),
    )

    async def _produce():
        def _grade_label_for_value(grade_value: Any) -> Optional[str]:
            try:
                gv = int(grade_value)
            except (TypeError, ValueError):
                return None
            return f"{_tr('Grade', lang_code)} {gv}"

        overview = await _compute_analytics_overview(class_id, student_id, semester, quarter, current_user)
        summary = overview_to_pdf_report(overview)
        selected_student = overview.get("selected_student") or {}
        selected_grade_labels: List[str] = []
        if selected_student:
            selected_class_grade: Optional[int] = None
            selected_class_id = selected_student.get("class_id")
            if selected_class_id:
                selected_class = await db.classes.find_one({"id": selected_class_id}, {"_id": 0, "grade": 1, "name": 1})
                if selected_class:
                    selected_class_grade = selected_class.get("grade")
                    if selected_class_grade is None:
                        parsed = parse_class_name(selected_class.get("name") or "")
                        selected_class_grade = parsed.get("grade")
            grade_label = _grade_label_for_value(selected_class_grade)
            if grade_label:
                selected_grade_labels = [grade_label]
            focus_total = selected_student.get("quarter2_total") if q == 2 else selected_student.get("quarter1_total")
            class_summaries = [
                {
                    "class_name": selected_student.get("full_name") or "Student",
                    "avg_total_score": focus_total,
                }
            ]
        else:
            # Excel export does not need PDF chart scaffolding data; skip extra DB work.
            if fmt == "excel":
                class_summaries = []
            else:
                class_query = {"id": class_id} if class_id else {}
                classes_for_charts = await db.classes.find(class_query, {"_id": 0}).to_list(200)
                grade_numbers: set[int] = set()
                for cls in classes_for_charts:
                    grade_val = cls.get("grade")
                    if grade_val is None:
                        grade_val = parse_class_name(cls.get("name") or "").get("grade")
                    try:
                        if grade_val is not None:
                            grade_numbers.add(int(grade_val))
                    except (TypeError, ValueError):
                        continue
                selected_grade_labels = [
                    f"{_tr('Grade', lang_code)} {gv}"
                    for gv in sorted(grade_numbers)
                ]
                class_summaries = await _build_class_summary_list(classes_for_charts, sem, q)
                class_summaries = sorted(class_summaries, key=lambda x: _class_sort_key(x.get("class_name") or ""))
        scope_label = f"Analytics · {_pdf_term_display_label(sem, q, lang_code)}"
        if class_id:
            cls = await db.classes.find_one({"id": class_id}, {"_id": 0, "name": 1})
            cname = (cls or {}).get("name") or class_id
            scope_label = f"{scope_label} · {cname}"
        if student_id:
            student = await db.students.find_one({"id": student_id}, {"_id": 0, "full_name": 1})
            student_name = (student or {}).get("full_name") or student_id
            scope_label = f"{scope_label} · {student_name}"
        if fmt == "excel":
            return generate_report_excel(summary, scope_label, lang=lang_code)
        insights = {
            "analysis_strengths": analysis_strengths or "",
            "analysis_weaknesses": analysis_weaknesses or "",
            "analysis_performance": analysis_performance or "",
            "analysis_standout_data": analysis_standout_data or "",
            "analysis_actions": analysis_actions or "",
            "analysis_recommendations": analysis_recommendations or "",
        }
        return generate_analytics_dashboard_pdf(
            summary,
            scope_label,
            overview,
            class_summaries,
            selected_grade_labels=selected_grade_labels,
            insights=insights,
            lang=lang_code,
        )

    try:
        content = await cache_get_bytes(cache_key, CACHE_TTL_PDF, _produce)
    except Exception as exc:
        logger.exception(
            "Analytics export failed",
            extra={
                "format": fmt,
                "semester": sem,
                "quarter": q,
                "class_id": class_id,
                "student_id": student_id,
                "user_id": current_user.get("id"),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Analytics export failed: {type(exc).__name__}. Please retry.",
        )
    fn_base = f"analytics_s{sem}_q{_display_quarter_number(sem, q)}"
    if class_id:
        cid = "".join(c for c in class_id if c.isalnum())[:24] or "class"
        fn_base = f"{fn_base}_{cid}"
    if student_id:
        sid = "".join(c for c in student_id if c.isalnum())[:24] or "student"
        fn_base = f"{fn_base}_{sid}"
    if fmt == "excel":
        filename = f"{fn_base}.xlsx"
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        filename = f"{fn_base}.pdf"
        media_type = "application/pdf"
    headers = {"Content-Disposition": f"attachment; filename={filename}"}
    return StreamingResponse(io.BytesIO(content), media_type=media_type, headers=headers)


@api_router.get("/classes/summary/export")
async def export_classes_summary(
    current_user: Dict[str, Any] = Depends(get_current_user),
    format: str = Query("pdf"),
    semester: Optional[int] = Query(default=1),
    quarter: Optional[int] = Query(default=1),
):
    sem = semester or 1
    q = quarter or 1
    fmt = (format or "pdf").lower()
    cache_key = ("classes_export", current_user.get("id"), fmt, sem, q)

    async def _produce():
        class_summary = await _compute_classes_summary_payload(current_user, semester, quarter)
        if fmt == "excel":
            return generate_class_summary_excel(class_summary)
        return generate_class_summary_pdf(class_summary)

    content = await cache_get_bytes(cache_key, CACHE_TTL_PDF, _produce)
    if fmt == "excel":
        filename = "class_summary.xlsx"
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        filename = "class_summary.pdf"
        media_type = "application/pdf"
    headers = {"Content-Disposition": f"attachment; filename={filename}"}
    return StreamingResponse(io.BytesIO(content), media_type=media_type, headers=headers)


@api_router.post("/import/excel")
async def import_excel(
    file: UploadFile = File(...),
    week_id: Optional[str] = Query(default=None),
    school_section: str = Query(default=SCHOOL_SECTION_INTERNATIONAL),
    academic_year: Optional[str] = Query(default=None),
    class_id: Optional[str] = Query(default=None),
    dry_run: bool = Query(default=False),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    normalized_section = normalize_school_section(school_section)
    scoped_year = academic_year or current_academic_year()
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")
    target_class_doc = None
    if class_id:
        target_class_doc = await db.classes.find_one(
            {"$and": [school_section_query(normalized_section, scoped_year), {"id": class_id}]},
            {"_id": 0},
        )
        if not target_class_doc:
            raise HTTPException(status_code=404, detail="student_import_target_class_not_found")
        if current_user.get("role_name") == "Teacher" and class_id not in current_user.get("assigned_class_ids", []):
            raise HTTPException(status_code=403, detail="student_import_target_class_forbidden")
    elif normalized_section == SCHOOL_SECTION_ARABIC:
        raise HTTPException(status_code=422, detail="student_import_class_required")
    if dry_run and not target_class_doc:
        raise HTTPException(status_code=422, detail="student_import_preview_requires_class")
    content = await file.read()
    alias_map = {
        "student_name": [
            "studentname",
            "student",
            "fullname",
            "name",
            "studentfullname",
            "الطالب",
            "اسم",
            "الاسم",
            "اسمالطالب",
            "اسم_الطالب",
            "اسم الطالب",
            "الاسمالكامل",
            "الاسم الكامل",
        ],
        "student_number": [
            "studentid",
            "studentnumber",
            "studentno",
            "idnumber",
            "nationalid",
            "رقمالهوية",
            "رقم الهوية",
            "الهوية",
            "رقمالطالب",
            "رقم الطالب",
        ],
        "class_name": [
            "class",
            "classname",
            "classroom",
            "الصف",
        ],
        "grade": ["grade", "level", "year", "المستوى", "المرحلة"],
        "section": ["section", "الشعبة", "الفصل"],
        "attendance": ["attendance", "attendance25", "حضور"],
        "participation": ["participation", "participation25", "مشاركة"],
        "behavior": ["behavior", "behavior5", "project", "project5", "projects", "مشروع", "سلوك"],
        "homework": ["homework", "homework5", "واجبات", "واجب"],
        "quiz1": ["quiz1", "quiz15", "q1", "quizone", "اختبار1", "كويز1", "اختبارقصير1", "اختبار قصير 1"],
        "quiz2": ["quiz2", "quiz25", "q2", "quiztwo", "اختبار2", "كويز2", "اختبارقصير2", "اختبار قصير 2"],
        "quiz3": ["quiz3", "quiz35", "q3", "quizthree", "اختبار3", "كويز3", "اختبارقصير3", "اختبار قصير 3"],
        "quiz4": ["quiz4", "quiz45", "q4", "quizfour", "اختبار4", "كويز4", "اختبارقصير4", "اختبار قصير 4"],
        "chapter_test1_practical": [
            "chaptertest1practical",
            "chaptertest1practical10",
            "ct1practical",
            "اختبارالفصل1عملي",
            "اختبار فصل 1 عملي",
        ],
        "chapter_test2_practical": [
            "chaptertest2practical",
            "chaptertest2practical1010",
            "ct2practical",
            "اختبارالفصل2عملي",
            "اختبار فصل 2 عملي",
        ],
        "chapter_test1": ["chaptertest1", "ct1", "اختبارالفصل1", "اختبار فصل 1"],
        "chapter_test2": ["chaptertest2", "ct2", "اختبارالفصل2", "اختبار فصل 2"],
        "quarter1_practical": [
            "quarter1practical",
            "q1practical",
            "practicalq1",
            "1stquarterpracticalexam10",
            "3rdquarterpracticalexam10",
            "اختبارعملي1",
            "اختبار عملي 1",
            "عملي 1",
            "اختبار عملي ربع اول",
            "اختبار عملي الربع الاول",
            "اختبار عملي ربع ثالث",
            "اختبار عملي الربع الثالث",
        ],
        "quarter1_theory": [
            "quarter1theory",
            "q1theory",
            "theoryq1",
            "1stquartertheoreticalexam10",
            "3rdquartertheoreticalexam10",
            "اختبارنظري1",
            "اختبار نظري 1",
            "نظري 1",
            "اختبار نظري ربع اول",
            "اختبار نظري الربع الاول",
            "اختبار نظري ربع ثالث",
            "اختبار نظري الربع الثالث",
        ],
        "quarter2_practical": [
            "quarter2practical",
            "q2practical",
            "practicalq2",
            "2ndquarterpracticalexam10",
            "4thquarterpracticalexam10",
            "اختبارعملي2",
            "اختبار عملي 2",
            "عملي 2",
            "اختبار عملي ربع ثاني",
            "اختبار عملي الربع الثاني",
            "اختبار عملي ربع رابع",
            "اختبار عملي الربع الرابع",
        ],
        "quarter2_theory": [
            "quarter2theory",
            "q2theory",
            "theoryq2",
            "2ndquartertheoreticalexam10",
            "4thquartertheoreticalexam10",
            "اختبارنظري2",
            "اختبار نظري 2",
            "نظري 2",
            "اختبار نظري ربع ثاني",
            "اختبار نظري الربع الثاني",
            "اختبار نظري ربع رابع",
            "اختبار نظري الربع الرابع",
        ],
    }

    def normalize_header(value: Any) -> str:
        return re.sub(r"[^\w\d]+", "", str(value).lower())

    alias_map_normalized = {
        key: [normalize_header(alias) for alias in aliases]
        for key, aliases in alias_map.items()
    }

    best_sheet = file.filename
    best_header_row = 0
    best_score = -1
    is_csv = file.filename.lower().endswith(".csv")
    if is_csv:
        preview = pd.read_csv(io.BytesIO(content), header=None, nrows=10)
        for idx, row in preview.iterrows():
            normalized_row = [normalize_header(val) for val in row if pd.notna(val)]
            if not normalized_row:
                continue
            matches = 0
            for aliases in alias_map_normalized.values():
                if any(alias in normalized_row for alias in aliases):
                    matches += 1
            if matches > best_score:
                best_score = matches
                best_header_row = idx
        df = pd.read_csv(io.BytesIO(content), header=best_header_row)
    else:
        try:
            engine = "xlrd" if file.filename.lower().endswith(".xls") else None
            xl = pd.ExcelFile(io.BytesIO(content), engine=engine)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid Excel file: {exc}")
        best_sheet = xl.sheet_names[0]
        for sheet in xl.sheet_names:
            preview = xl.parse(sheet, header=None, nrows=10)
            for idx, row in preview.iterrows():
                normalized_row = [normalize_header(val) for val in row if pd.notna(val)]
                if not normalized_row:
                    continue
                matches = 0
                for aliases in alias_map_normalized.values():
                    if any(alias in normalized_row for alias in aliases):
                        matches += 1
                if matches > best_score:
                    best_score = matches
                    best_sheet = sheet
                    best_header_row = idx
        df = xl.parse(best_sheet, header=best_header_row)
    df.columns = [str(col).strip() for col in df.columns]
    normalized_cols = {normalize_header(col): col for col in df.columns}
    column_lookup: Dict[str, str] = {}
    for key, aliases in alias_map_normalized.items():
        for alias in aliases:
            if alias in normalized_cols:
                column_lookup[key] = normalized_cols[alias]
                break
    # Preserve the legacy headerless International import fallback. Arabic
    # enrollment is fail-closed because its UI supplies an exact target class.
    if normalized_section == SCHOOL_SECTION_INTERNATIONAL:
        if "student_name" not in column_lookup and len(df.columns):
            column_lookup["student_name"] = df.columns[0]
        if "class_name" not in column_lookup and len(df.columns) >= 2:
            if not (column_lookup.get("grade") and column_lookup.get("section")):
                column_lookup["class_name"] = df.columns[1]
    # Detect name vs class by content so column order does not matter (e.g. Class | Name or Name | Class)
    def value_looks_like_class(val: Any) -> bool:
        if pd.isna(val):
            return False
        s = str(val).strip()
        if not s:
            return False
        parsed = parse_class_name(s)
        return parsed.get("grade") is not None and parsed.get("section") is not None

    if len(df.columns) >= 2:
        sample = df.head(100)
        class_scores: Dict[str, int] = {}
        for col in df.columns:
            count = sum(1 for _, v in sample[col].items() if value_looks_like_class(v))
            class_scores[col] = count
        # Column with most class-like values is the class column; the other (or first non-class) is name
        best_class_col = max(class_scores, key=class_scores.get) if class_scores else None
        if best_class_col and class_scores.get(best_class_col, 0) >= 1:
            column_lookup["class_name"] = best_class_col
            if len(df.columns) == 2:
                other = next(c for c in df.columns if c != best_class_col)
                if other != column_lookup.get("student_number"):
                    column_lookup["student_name"] = other
            elif "student_name" not in column_lookup:
                # Multiple columns: use first column that isn't the class column as name
                for c in df.columns:
                    if c != best_class_col and c != column_lookup.get("student_number"):
                        column_lookup["student_name"] = c
                        break

    if column_lookup.get("grade") and column_lookup.get("section"):
        column_lookup.pop("class_name", None)

    classes = await db.classes.find(school_section_query(normalized_section, scoped_year), {"_id": 0}).to_list(200)

    def normalize_class_name(value: str) -> str:
        """Return a Unicode-safe import key; Arabic text must never collapse to an empty key."""
        parsed = parse_class_name(str(value or ""))
        if parsed.get("grade") is not None and parsed.get("section"):
            return f"{parsed['grade']}{parsed['section']}"
        cleaned = unicodedata.normalize("NFKC", str(value or "")).strip().upper()
        cleaned = re.sub(r"[^\w\d]+", "", cleaned, flags=re.UNICODE)
        if cleaned.startswith("G") and cleaned[1:].isdigit():
            cleaned = cleaned[1:]
        return cleaned

    class_map = {normalize_class_name(cls["name"]): cls for cls in classes}
    created_classes = 0
    inferred_class_name = None
    if not target_class_doc:
        for candidate in [file.filename, best_sheet]:
            if not candidate:
                continue
            parsed_candidate = parse_class_name(Path(str(candidate)).stem)
            if parsed_candidate.get("grade") is not None and parsed_candidate.get("section"):
                inferred_class_name = f"{parsed_candidate['grade']}{parsed_candidate['section']}"
                break
    default_class_doc = target_class_doc
    if inferred_class_name and not default_class_doc:
        default_class_doc = class_map.get(normalize_class_name(inferred_class_name))
        if not default_class_doc:
            parsed = parse_class_name(inferred_class_name)
            class_record = ClassRecord(
                name=inferred_class_name,
                grade=parsed.get("grade"),
                section=parsed.get("section"),
                school_section=normalized_section,
                academic_year=scoped_year,
            )
            await db.classes.insert_one(class_record.model_dump())
            default_class_doc = class_record.model_dump()
            class_map[normalize_class_name(inferred_class_name)] = default_class_doc
            created_classes += 1
    created_students = 0
    updated_students = 0
    repaired_students = 0
    existing_students_docs = await db.students.find(
        school_section_query(normalized_section, scoped_year),
        {"_id": 0, "id": 1, "full_name": 1, "class_id": 1, "student_number": 1},
    ).to_list(20000)
    existing_student_map: Dict[tuple, Dict[str, Any]] = {}
    existing_number_map: Dict[str, Optional[Dict[str, Any]]] = {}
    legacy_numeric_name_map: Dict[str, Optional[Dict[str, Any]]] = {}
    for s in existing_students_docs:
        name_key = (s.get("full_name") or "").strip().lower()
        class_key = s.get("class_id")
        if name_key and class_key:
            existing_student_map[(name_key, class_key)] = s
        stored_number = str(s.get("student_number") or "").strip()
        if stored_number:
            existing_number_map[stored_number] = s if stored_number not in existing_number_map else None
        if re.fullmatch(r"\d{5,}", name_key):
            legacy_numeric_name_map[name_key] = s if name_key not in legacy_numeric_name_map else None
    if "student_name" not in column_lookup:
        raise HTTPException(status_code=400, detail="student_import_name_column_required")
    # Class can come from: class column, grade+section columns, or filename (e.g. 5A.xlsx). No strict requirement here.

    def normalize_student_number(value: Any) -> Optional[str]:
        if value is None or pd.isna(value):
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            numeric = float(value)
            if numeric != numeric:
                return None
            return str(int(numeric)) if numeric.is_integer() else str(value).strip()
        text = str(value).strip().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
        return re.sub(r"\.0$", "", text) or None

    def looks_like_student_name(value: str) -> bool:
        return bool(re.search(r"[^\W\d_]", value, flags=re.UNICODE))

    # A selected target class is authoritative. Validate the complete sheet before
    # the first write so a bad header or conflicting class cannot partially import.
    if target_class_doc:
        validation_errors: List[str] = []
        seen_student_numbers: set[str] = set()
        target_class_key = normalize_class_name(target_class_doc.get("name") or "")
        for excel_index, row in df.iterrows():
            raw_name = row.get(column_lookup["student_name"])
            if raw_name is None or pd.isna(raw_name) or not str(raw_name).strip():
                continue
            name = str(raw_name).strip()
            row_number = int(excel_index) + best_header_row + 2
            if not looks_like_student_name(name):
                validation_errors.append(f"row {row_number}: student name is numeric or invalid")
            student_number = normalize_student_number(row.get(column_lookup.get("student_number")))
            if student_number:
                if student_number in seen_student_numbers:
                    validation_errors.append(f"row {row_number}: duplicate student number {student_number}")
                seen_student_numbers.add(student_number)
                if student_number in existing_number_map and existing_number_map[student_number] is None:
                    validation_errors.append(f"row {row_number}: student number matches multiple records")
                if student_number in legacy_numeric_name_map and legacy_numeric_name_map[student_number] is None:
                    validation_errors.append(f"row {row_number}: legacy numeric name matches multiple records")

            sheet_class_key = None
            if column_lookup.get("grade") and column_lookup.get("section"):
                grade_value = _normalize_excel_grade(row.get(column_lookup["grade"]))
                section_value = _normalize_excel_section(row.get(column_lookup["section"]))
                if grade_value is not None or section_value:
                    if grade_value is None or not section_value:
                        validation_errors.append(f"row {row_number}: incomplete class information")
                    else:
                        sheet_class_key = normalize_class_name(f"{grade_value}{section_value}")
            elif column_lookup.get("class_name"):
                raw_class = row.get(column_lookup["class_name"])
                if raw_class is not None and pd.notna(raw_class) and str(raw_class).strip():
                    parsed_class = parse_class_name(str(raw_class).strip())
                    if parsed_class.get("grade") is None or not parsed_class.get("section"):
                        validation_errors.append(f"row {row_number}: invalid class value")
                    else:
                        sheet_class_key = normalize_class_name(str(raw_class).strip())
            if sheet_class_key and sheet_class_key != target_class_key:
                validation_errors.append(
                    f"row {row_number}: class conflicts with selected class {target_class_doc.get('name')}"
                )
        if validation_errors:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "student_import_validation_failed",
                    "message": "; ".join(validation_errors[:8]),
                },
            )

    processed_rows = 0
    skipped_rows = 0
    for _, row in df.iterrows():
        student_name = row.get(column_lookup["student_name"])
        if pd.isna(student_name):
            skipped_rows += 1
            continue
        student_name = str(student_name).strip()
        if not student_name:
            skipped_rows += 1
            continue
        if not looks_like_student_name(student_name):
            skipped_rows += 1
            continue

        student_number = normalize_student_number(row.get(column_lookup.get("student_number")))

        class_doc = target_class_doc

        if not target_class_doc and column_lookup.get("grade") and column_lookup.get("section"):
            gv = _normalize_excel_grade(row.get(column_lookup["grade"]))
            sv = _normalize_excel_section(row.get(column_lookup["section"]))
            if gv is not None and sv:
                combined = f"{gv}{sv}"
                class_doc = class_map.get(normalize_class_name(combined))
                if not class_doc:
                    class_record = ClassRecord(name=combined, grade=gv, section=sv, school_section=normalized_section, academic_year=scoped_year)
                    await db.classes.insert_one(class_record.model_dump())
                    class_doc = class_record.model_dump()
                    class_map[normalize_class_name(combined)] = class_doc
                    created_classes += 1

        if not target_class_doc and not class_doc and column_lookup.get("class_name"):
            raw_class = row.get(column_lookup["class_name"])
            if raw_class is not None and pd.notna(raw_class):
                cn = str(raw_class).strip().upper()
                if cn:
                    class_doc = class_map.get(normalize_class_name(cn))
                    if not class_doc:
                        parsed = parse_class_name(cn)
                        if parsed.get("grade") is not None and parsed.get("section"):
                            new_class_name = f"{parsed['grade']}{parsed['section']}"
                            class_doc = class_map.get(normalize_class_name(new_class_name))
                            if not class_doc:
                                class_record = ClassRecord(
                                    name=new_class_name,
                                    grade=parsed["grade"],
                                    section=parsed["section"],
                                    school_section=normalized_section,
                                    academic_year=scoped_year,
                                )
                                await db.classes.insert_one(class_record.model_dump())
                                class_doc = class_record.model_dump()
                                class_map[normalize_class_name(new_class_name)] = class_doc
                                created_classes += 1

        if not class_doc and default_class_doc:
            class_doc = default_class_doc

        if not class_doc:
            skipped_rows += 1
            continue
        identity_payload = {
            "full_name": student_name,
            "class_id": class_doc["id"],
            "class_name": class_doc["name"],
            "school_section": normalized_section,
            "academic_year": scoped_year,
        }
        if student_number:
            identity_payload["student_number"] = student_number
        payload = {
            **identity_payload,
            "attendance": normalize_score(row.get(column_lookup.get("attendance"))),
            "participation": normalize_score(row.get(column_lookup.get("participation"))),
            "behavior": normalize_score(row.get(column_lookup.get("behavior"))),
            "homework": normalize_score(row.get(column_lookup.get("homework"))),
            "quiz1": normalize_score(row.get(column_lookup.get("quiz1"))),
            "quiz2": normalize_score(row.get(column_lookup.get("quiz2"))),
            "quiz3": normalize_score(row.get(column_lookup.get("quiz3"))),
            "quiz4": normalize_score(row.get(column_lookup.get("quiz4"))),
            "chapter_test1_practical": normalize_score(
                row.get(column_lookup.get("chapter_test1_practical"))
                or row.get(column_lookup.get("chapter_test1"))
            ),
            "chapter_test2_practical": normalize_score(
                row.get(column_lookup.get("chapter_test2_practical"))
                or row.get(column_lookup.get("chapter_test2"))
            ),
            "quarter1_practical": normalize_score(row.get(column_lookup.get("quarter1_practical"))),
            "quarter1_theory": normalize_score(row.get(column_lookup.get("quarter1_theory"))),
            "quarter2_practical": normalize_score(row.get(column_lookup.get("quarter2_practical"))),
            "quarter2_theory": normalize_score(row.get(column_lookup.get("quarter2_theory"))),
        }
        payload["chapter_test1"] = payload.get("chapter_test1_practical")
        payload["chapter_test2"] = payload.get("chapter_test2_practical")
        # Store Quiz 1 and Quiz 2 exactly as in the file. The Assessment Marks total still uses max(quiz1, quiz2) + chapter test for the combined score.
        existing = None
        repairs_legacy_numeric_name = False
        if student_number and student_number in existing_number_map:
            existing = existing_number_map[student_number]
        elif (
            student_number
            and normalized_section == SCHOOL_SECTION_ARABIC
            and target_class_doc
            and student_number in legacy_numeric_name_map
        ):
            existing = legacy_numeric_name_map[student_number]
            repairs_legacy_numeric_name = existing is not None
        if not existing:
            existing = existing_student_map.get((student_name.strip().lower(), class_doc["id"]))
        if not existing:
            # Enroll new student from Excel row
            source_payload = identity_payload if normalized_section == SCHOOL_SECTION_ARABIC else payload
            create_data = {k: source_payload[k] for k in source_payload if k in StudentRecord.model_fields}
            new_record = StudentRecord(**create_data)
            if not dry_run:
                new_document = new_record.model_dump()
                if normalized_section == SCHOOL_SECTION_ARABIC:
                    new_document["sort_order"] = ROSTER_ORDER_UNSET
                await db.students.insert_one(new_document)
            created_students += 1
            student_id = new_record.id
            preview_record = {
                "id": new_record.id,
                "full_name": student_name,
                "class_id": class_doc["id"],
                "student_number": student_number,
            }
            existing_student_map[(student_name.strip().lower(), class_doc["id"])] = preview_record
            if student_number:
                existing_number_map[student_number] = preview_record
            if not dry_run and normalized_section == SCHOOL_SECTION_INTERNATIONAL and week_id:
                score_fields = [
                    "attendance", "participation", "behavior", "homework",
                    "quiz1", "quiz2", "quiz3", "quiz4",
                    "chapter_test1_practical", "chapter_test2_practical",
                    "quarter1_practical", "quarter1_theory", "quarter2_practical", "quarter2_theory",
                ]
                def _has_value(v):
                    if v is None:
                        return False
                    if isinstance(v, float) and pd.isna(v):
                        return False
                    return True
                fields_in_file = [k for k in score_fields if k in column_lookup]
                set_fields = {k: payload.get(k) for k in fields_in_file if _has_value(payload.get(k))}
                set_fields["updated_at"] = iso_now()
                if set_fields:
                    await db.student_scores.update_one(
                        {"student_id": student_id, "week_id": week_id},
                        {"$set": set_fields},
                        upsert=True,
                    )
            processed_rows += 1
            continue
        update_payload = identity_payload if normalized_section == SCHOOL_SECTION_ARABIC else payload
        update_payload["updated_at"] = iso_now()
        if not dry_run:
            await db.students.update_one({"id": existing["id"]}, {"$set": update_payload})
        updated_students += 1
        if repairs_legacy_numeric_name:
            repaired_students += 1
        student_id = existing["id"]
        if not dry_run and normalized_section == SCHOOL_SECTION_INTERNATIONAL and week_id:
            # Only update score fields that (1) have a column in this file and (2) have a value.
            # This prevents e.g. Students template (with empty quiz columns) from overwriting assessment marks.
            score_fields = [
                "attendance", "participation", "behavior", "homework",
                "quiz1", "quiz2", "quiz3", "quiz4",
                "chapter_test1_practical", "chapter_test2_practical",
                "quarter1_practical", "quarter1_theory", "quarter2_practical", "quarter2_theory",
            ]

            def _has_value(v):
                if v is None:
                    return False
                if isinstance(v, float) and pd.isna(v):
                    return False
                return True

            # Only touch fields that the uploaded file actually has a column for
            fields_in_file = [k for k in score_fields if k in column_lookup]
            set_fields = {k: payload.get(k) for k in fields_in_file if _has_value(payload.get(k))}
            set_fields["updated_at"] = iso_now()
            if set_fields:
                await db.student_scores.update_one(
                    {"student_id": student_id, "week_id": week_id},
                    {"$set": set_fields},
                    upsert=True,
                )
        processed_rows += 1
    if processed_rows == 0:
        raise HTTPException(
            status_code=400,
            detail="student_import_validation_failed",
        )
    if not dry_run:
        await log_user_action(
            current_user,
            "import_excel",
            f"Imported Excel to {normalized_section}/{scoped_year}: {created_students} created, "
            f"{updated_students} updated ({repaired_students} repaired), "
            f"{created_classes} classes created, {skipped_rows} skipped",
        )
    return {
        "created_students": created_students,
        "updated_students": updated_students,
        "repaired_students": repaired_students,
        "created_classes": created_classes,
        "processed_rows": processed_rows,
        "skipped_rows": skipped_rows,
        "school_section": normalized_section,
        "academic_year": scoped_year,
        "target_class_id": target_class_doc.get("id") if target_class_doc else None,
        "target_class_name": target_class_doc.get("name") if target_class_doc else None,
        "dry_run": dry_run,
    }


@api_router.post("/score-sheet/import")
async def import_score_sheet(
    file: UploadFile = File(...),
    context: Literal["international_quiz", "arabic_theory"] = Query(...),
    target: str = Query(...),
    apply: bool = Query(default=False),
    week_id: Optional[str] = Query(default=None),
    academic_year: Optional[str] = Query(default=None),
    semester: Optional[int] = Query(default=None, ge=1, le=2),
    quarter: Optional[int] = Query(default=None, ge=1, le=2),
    class_id: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Preview/apply one external submission-grade column to one explicit attempt.

    This endpoint never creates students/classes and never imports practical or
    shaded metadata columns. The same file is previewed before the UI confirms
    an apply request.
    """
    if context == "international_quiz":
        if not week_id or not academic_year or semester is None or quarter is None:
            raise HTTPException(status_code=422, detail="score_sheet_missing_scope")
        allowed = ("quiz1", "quiz2") if quarter == 1 else ("quiz3", "quiz4")
        if target not in allowed:
            raise HTTPException(status_code=422, detail="score_sheet_invalid_target")
        week_doc = await db.weeks.find_one({"id": week_id}, {"_id": 0, "semester": 1, "quarter": 1, "number": 1})
        if not week_doc or week_doc.get("semester", 1) != semester or _week_quarter(week_doc) != quarter:
            raise HTTPException(status_code=409, detail="score_sheet_week_scope_mismatch")
        assigned = _teacher_assigned_class_ids(current_user)
        if class_id and assigned is not None and class_id not in assigned:
            raise HTTPException(status_code=403, detail="score_sheet_forbidden")
        roster = await get_students(
            class_id=class_id,
            week_id=week_id,
            school_section=SCHOOL_SECTION_INTERNATIONAL,
            academic_year=academic_year,
            current_user=current_user,
        )
        max_score_for = lambda _student: 5.0
        current_score_for = lambda student: student.get(target)
    else:
        if not academic_year or semester is None or quarter is None:
            raise HTTPException(status_code=422, detail="score_sheet_missing_scope")
        if target not in ("theory_test_1", "theory_test_2"):
            raise HTTPException(status_code=422, detail="score_sheet_invalid_target")
        payload = await build_arabic_grading_payload(academic_year, semester, quarter, class_id, current_user)
        roster = payload.get("students") or []
        max_score_for = lambda student: arabic_field_raw_max(student, target)
        current_score_for = lambda student: student.get(target)

    try:
        parsed = await run_in_threadpool(read_score_sheet, await file.read(), file.filename or "")
    except ScoreSheetError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    summary, matches = match_score_rows(parsed["rows"], roster, max_score_for, current_score_for)
    response = {**summary, "context": context, "target": target, "sheet_name": parsed["sheet_name"]}
    if not apply:
        return response
    if not matches:
        raise HTTPException(status_code=422, detail="score_sheet_no_matches")

    changed = [
        item for item in matches
        if item["current"] is None or float(item["current"]) != item["score"]
    ]
    if context == "international_quiz":
        operations = [
            UpdateOne(
                {"student_id": item["student_id"], "week_id": week_id},
                {"$set": {target: item["score"], "updated_at": iso_now()}},
                upsert=True,
            )
            for item in changed
        ]
        collection = db.student_scores
    else:
        roster_by_id = {student["id"]: student for student in roster}

        def stored_scale(student: Dict[str, Any]) -> Optional[float]:
            theory_max = arabic_field_raw_max(student, target)
            return theory_max if theory_max != float(student["exam_raw_max"]) else None

        operations = await arabic_exam_write_operations(
            {item["student_id"]: {target: item["score"]} for item in changed},
            academic_year,
            semester,
            {item["student_id"]: stored_scale(roster_by_id[item["student_id"]]) for item in changed},
        )
        collection = db.arabic_quarter_scores
    if operations:
        await collection.bulk_write(operations, ordered=False)
    await log_user_action(
        current_user,
        "score_sheet_import",
        f"Imported {len(changed)} {context}/{target} scores; {summary['unmatched_count']} unmatched, {summary['invalid_count']} invalid",
    )
    return {**response, "imported_count": len(changed)}


@api_router.post("/lesson-plan/preview-word")
async def preview_lesson_plan_word(
    word_file: UploadFile = File(...),
    current_user: Dict[str, Any] = Depends(require_lesson_plan_access),
):
    try:
        filename = ensure_docx_file(word_file.filename or "")
        content = await word_file.read()
        template_data = extract_docx_template(content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("Lesson plan Word preview failed")
        raise HTTPException(status_code=500, detail=f"Failed to preview Word file: {exc}")

    return {
        "filename": filename,
        "paragraph_count": template_data["paragraph_count"],
        "table_count": template_data["table_count"],
        "editable_block_count": len(template_data["non_empty_blocks"]),
        "preview_text": template_data["preview_text"],
        "preview_html": template_data["preview_html"],
        "table_previews": template_data["table_previews"],
    }


@api_router.post("/lesson-plan/preview-pdf")
async def preview_lesson_plan_pdf(
    pdf_file: UploadFile = File(...),
    current_user: Dict[str, Any] = Depends(require_lesson_plan_access),
):
    try:
        filename = ensure_pdf_file(pdf_file.filename or "")
        content = await pdf_file.read()
        pdf_data = extract_pdf_text(content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("Lesson plan PDF preview failed")
        raise HTTPException(status_code=500, detail=f"Failed to preview PDF file: {exc}")

    if not pdf_data["text"]:
        raise HTTPException(
            status_code=400,
            detail="The uploaded PDF does not contain selectable text. Please use a text-based PDF for the first version of Lesson Plan Generator.",
        )

    return {
        "filename": filename,
        "page_count": pdf_data["page_count"],
        "text_length": len(pdf_data["text"]),
        "preview_text": pdf_data["preview_text"],
    }


@api_router.post("/lesson-plan/generate")
async def generate_lesson_plan(
    word_file: UploadFile = File(...),
    pdf_file: UploadFile = File(...),
    current_user: Dict[str, Any] = Depends(require_lesson_plan_access),
):
    try:
        word_filename = ensure_docx_file(word_file.filename or "")
        pdf_filename = ensure_pdf_file(pdf_file.filename or "")
        word_content = await word_file.read()
        pdf_content = await pdf_file.read()
        template_data = extract_docx_template(word_content)
        pdf_data = extract_pdf_text(pdf_content)
        if not pdf_data["text"]:
            raise HTTPException(
                status_code=400,
                detail="The uploaded PDF does not contain selectable text. Please use a text-based PDF for the first version of Lesson Plan Generator.",
            )
        ai_result = generate_lesson_plan_replacements(
            pdf_data["text"],
            template_data["non_empty_blocks"],
        )
        if not ai_result["replacements"]:
            raise HTTPException(
                status_code=502,
                detail="The AI model returned no editable lesson-plan replacements. Try a clearer PDF or a more structured Word template.",
            )
        generated_content, updated_blocks = apply_replacements_to_document(
            word_content,
            ai_result["replacements"],
        )
        base_name = Path(word_filename).stem
        saved = save_generated_docx(
            current_user.get("id") or "user",
            f"{base_name}-generated.docx",
            generated_content,
        )
        await log_user_action(
            current_user,
            "generate_lesson_plan",
            f"Generated lesson plan from {word_filename} using {pdf_filename}",
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        logger.exception("Lesson plan generation failed")
        raise HTTPException(status_code=500, detail=f"Lesson plan generation failed: {exc}")

    return {
        "generated_document_id": saved["document_id"],
        "generated_filename": saved["filename"],
        "model": ai_result["model"],
        "provider": ai_result["provider"],
        "summary": ai_result["summary"],
        "updated_blocks": updated_blocks,
        "replacement_count": len(ai_result["replacements"]),
        "source_pdf_pages": pdf_data["page_count"],
        "template_blocks": len(template_data["non_empty_blocks"]),
    }


@api_router.get("/lesson-plan/generated/{document_id}")
async def download_generated_lesson_plan(
    document_id: str,
    current_user: Dict[str, Any] = Depends(require_lesson_plan_access),
):
    user_prefix = sanitize_filename(current_user.get("id") or "user", "user").replace(".", "-")
    safe_document_id = sanitize_filename(document_id, "document")
    if not safe_document_id.startswith(f"{user_prefix}-"):
        raise HTTPException(status_code=404, detail="Generated lesson plan not found")

    path = LESSON_PLAN_OUTPUT_DIR / f"{safe_document_id}.docx"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Generated lesson plan not found")
    metadata_path = LESSON_PLAN_OUTPUT_DIR / f"{safe_document_id}.json"
    download_name = path.name
    if metadata_path.exists():
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            download_name = metadata.get("filename") or download_name
        except Exception:
            download_name = path.name

    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=download_name,
    )


async def send_weekly_admin_reports():
    try:
        settings = await get_report_settings()
        grade = int(settings.get("grade", 4))
        summary = await get_grade_report_data(grade)
        report_pdf = generate_reports_dashboard_pdf(summary, grade)
        report_excel = generate_report_excel(summary, grade)
        admins = await db.users.find({"role_name": "Admin", "active": True}, {"_id": 0}).to_list(200)
        recipients = [admin["email"] for admin in admins if admin.get("email")]
        if recipients:
            send_report_email(recipients, report_pdf, report_excel, grade)
    except Exception as exc:
        logger.error("Weekly report email failed: %s", exc)


@app.on_event("startup")
async def start_scheduler():
    if not scheduler.running:
        scheduler.start()
    scheduler.add_job(
        send_weekly_admin_reports,
        CronTrigger(day_of_week="sun", hour=8, minute=0, timezone=REPORT_TIMEZONE),
        id="weekly_admin_report",
        replace_existing=True,
    )


@app.on_event("startup")
async def seed_defaults():
    try:
        # Test MongoDB connection
        await client.admin.command('ping')
        logger.info("MongoDB connection successful")
    except Exception as e:
        logger.error(f"MongoDB connection failed: {e}")
        logger.error("Please check your MONGO_URL in .env file and ensure MongoDB Atlas is accessible")
        return  # Don't proceed if connection fails
    
    try:
        # Performance: ensure key indexes exist for frequent reads/writes.
        await db.students.create_index([("id", 1)])
        await db.students.create_index([("class_id", 1)])
        await db.students.create_index([("full_name", 1), ("class_id", 1)])
        await db.students.create_index([("school_section", 1), ("academic_year", 1), ("class_id", 1)])
        await db.student_scores.create_index([("student_id", 1)])
        await db.student_scores.create_index([("week_id", 1)])
        await db.student_scores.create_index([("student_id", 1), ("week_id", 1)])
        await db.weeks.create_index([("id", 1)])
        await db.weeks.create_index([("semester", 1), ("quarter", 1), ("number", 1)])
        await db.classes.create_index([("id", 1)])
        await db.classes.create_index([("name", 1)])
        await db.classes.create_index([("school_section", 1), ("academic_year", 1), ("grade", 1)])
        await db.arabic_quarter_scores.create_index(
            [("student_id", 1), ("academic_year", 1), ("semester", 1), ("quarter", 1)], unique=True
        )
        await db.arabic_weekly_scores.create_index(
            [("student_id", 1), ("academic_year", 1), ("semester", 1), ("quarter", 1), ("week_number", 1)],
            unique=True,
        )
        await db.arabic_weekly_scores.create_index(
            [("school_section", 1), ("academic_year", 1), ("semester", 1), ("quarter", 1), ("class_id", 1)]
        )
        await db.academic_calendars.create_index([("academic_year", 1)], unique=True)
        await db.academic_calendars.create_index([("academic_year_start", -1)])
        await db.calendar_events.create_index([("calendar_version", 1), ("semester", 1), ("gregorian_start", 1)])
        await db.users.create_index([("id", 1)])
        await db.users.create_index([("role_name", 1)])
        await db.reward_events.create_index([("student_id", 1), ("created_at", 1)])
        # Isolated baseline records: Mongo _id is the unique record identifier.
        await db.baseline_assessments.create_index([
            ("school_section", 1), ("academic_year", 1), ("semester", 1),
            ("quarter", 1), ("teacher_id", 1), ("created_at", -1),
        ])
        await db.users.update_many({"auth_version": {"$exists": False}}, {"$set": {"auth_version": 0}})
        # Backward-compatible school-section migration: every pre-feature record remains International.
        legacy_year = current_academic_year()
        await db.classes.update_many(
            {"school_section": {"$exists": False}},
            {"$set": {"school_section": SCHOOL_SECTION_INTERNATIONAL, "academic_year": legacy_year}},
        )
        await db.students.update_many(
            {"school_section": {"$exists": False}},
            {"$set": {"school_section": SCHOOL_SECTION_INTERNATIONAL, "academic_year": legacy_year}},
        )
        arabic_class_migration = await migrate_arabic_class_metadata()
        if arabic_class_migration["updated"] or arabic_class_migration["unresolved"]:
            logger.warning("Arabic class-metadata migration audit: %s", arabic_class_migration)
        arabic_migration = await migrate_legacy_arabic_exam_records()
        if arabic_migration["examined"]:
            logger.warning("Arabic exam-model migration audit: %s", arabic_migration)

        if await db.classes.count_documents({}) == 0:
            default_classes = []
            for grade in range(4, 9):
                for section in ["A", "B"]:
                    name = f"{grade}{section}"
                    default_classes.append(
                        ClassRecord(name=name, grade=grade, section=section).model_dump()
                    )
            await db.classes.insert_many(default_classes)
        if await db.roles.count_documents({}) == 0:
            roles = [
                RoleRecord(name="Admin", description="Full access", permissions=["all"]).model_dump(),
                RoleRecord(
                    name="Teacher",
                    description="Manage classes and students",
                    permissions=["students:view", "scores:edit", "remedial:manage", "reports:view", "timetable:manage"],
                ).model_dump(),
                RoleRecord(name="Counselor", description="Remedial and rewards", permissions=["remedial", "rewards", "reports"]).model_dump(),
            ]
            await db.roles.insert_many(roles)
        await db.weeks.update_many({"semester": {"$exists": False}}, {"$set": {"semester": 1}})
        # Migration: set quarter on existing weeks (1-9 -> Q1, 10-18 -> Q2) for full S1Q1/S1Q2/S2Q1/S2Q2 separation
        async for doc in db.weeks.find({"$or": [{"quarter": {"$exists": False}}, {"quarter": {"$nin": [1, 2]}}]}, {"_id": 1, "number": 1}):
            q = 1 if (doc.get("number", 1) <= 9) else 2
            await db.weeks.update_one({"_id": doc["_id"]}, {"$set": {"quarter": q}})
        existing_weeks = await db.weeks.find({}, {"_id": 0, "number": 1, "semester": 1, "quarter": 1}).to_list(500)
        existing_map = {}
        for week in existing_weeks:
            sem = week.get("semester", 1)
            q = week.get("quarter", 1 if week.get("number", 1) <= 9 else 2)
            existing_map.setdefault((sem, q), set()).add(week.get("number"))
        weeks_to_insert = []
        for semester in [1, 2]:
            for quarter in [1, 2]:
                lo, hi = (1, 9) if quarter == 1 else (10, 18)
                existing_numbers = existing_map.get((semester, quarter), set())
                for i in range(lo, hi + 1):
                    if i not in existing_numbers:
                        weeks_to_insert.append(
                            WeekRecord(semester=semester, quarter=quarter, number=i, label=f"Week {i}").model_dump()
                        )
        if weeks_to_insert:
            await db.weeks.insert_many(weeks_to_insert)
        if await db.users.count_documents({}) == 0:
            admin_role = await db.roles.find_one({"name": "Admin"}, {"_id": 0})
            if admin_role:
                admin_user = UserRecord(
                    name="Administrator",
                    email="admin@school.local",
                    username="admin",
                    role_id=admin_role["id"],
                    role_name=admin_role["name"],
                    active=True,
                    auth_provider="local",
                    permissions=admin_role.get("permissions", []),
                    auth_version=0,
                    password_hash=get_password_hash("Admin@123"),
                )
                await db.users.insert_one(admin_user.model_dump())
        admin_user = await db.users.find_one({"role_name": "Admin"}, {"_id": 0})
        if admin_user:
            updates = {}
            if not admin_user.get("username"):
                updates["username"] = "admin"
            if not admin_user.get("password_hash"):
                updates["password_hash"] = get_password_hash("Admin@123")
            if updates:
                await db.users.update_one({"id": admin_user["id"]}, {"$set": updates})
        # Remove legacy sample student "Sara Ali" (4A) if present – was never a real student
        sample_students = await db.students.find(
            {"full_name": "Sara Ali", "class_name": "4A"}, {"_id": 0, "id": 1}
        ).to_list(10)
        for s in sample_students:
            sid = s.get("id")
            if sid:
                await db.student_scores.delete_many({"student_id": sid})
                await db.students.delete_one({"id": sid})
                logger.info("Removed legacy sample student Sara Ali (4A)")

        # Migration: default every student's sort_order to 100 so alphabetical order is preserved
        # unless a student is explicitly pinned with a lower value.
        await db.students.update_many(
            {"sort_order": {"$exists": False}}, {"$set": {"sort_order": 100}}
        )
        # Pin "Satam Bander Alyouef" (a.k.a. Sattam Bandar Al Youssef) to the top of class 8A.
        # Spelling in the DB varies (Satam/Sattam, Bander/Bandar, Alyouef/Al Youssef) so we match
        # loosely on the normalized name: strip non-letters, lowercase, and look for "satam" + "bande"/"banda" + "you".
        class_8a_students = await db.students.find(
            {"class_name": "8A"}, {"_id": 0, "id": 1, "full_name": 1}
        ).to_list(500)
        for stu in class_8a_students:
            normalized = re.sub(r"[^a-z]", "", (stu.get("full_name") or "").lower())
            if "satam" in normalized and ("bande" in normalized or "banda" in normalized) and "you" in normalized:
                await db.students.update_one(
                    {"id": stu["id"]}, {"$set": {"sort_order": 0}}
                )
                logger.info(
                    f"Pinned student '{stu.get('full_name')}' (8A) to top of class via sort_order=0"
                )
    except Exception as e:
        logger.error(f"Error during database seeding: {e}")
        logger.warning("Continuing without seeding defaults. Some features may not work correctly.")


from baseline_assessments import make_router as make_baseline_router
api_router.include_router(make_baseline_router(db, get_current_user, school_section_query))

app.include_router(auth_router)
app.include_router(api_router)

_cors_origins_raw = os.environ.get("CORS_ORIGINS", "*").strip()
_extra_frontend_origins = [
    os.environ.get("FRONTEND_URL", "").strip(),
    os.environ.get("PUBLIC_FRONTEND_URL", "").strip(),
    # Allow the Render frontend URL listed in CORS_ORIGINS (comma-separated if multiple).
    "https://al-anjal-follow-up-record.onrender.com",
]
if _cors_origins_raw == "*":
    _cors_origins = ["*"]
else:
    _cors_origins = []
    for origin in [o.strip() for o in _cors_origins_raw.split(",") if o.strip()] + _extra_frontend_origins:
        if origin and origin not in _cors_origins:
            _cors_origins.append(origin)
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()
