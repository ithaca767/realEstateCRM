import os
import logging
import re
import secrets
import csv
import io
import json
import requests
import smtplib
import tempfile

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from email.message import EmailMessage

from version import APP_VERSION
from functools import wraps
from datetime import date, datetime, timedelta, time, timezone
from math import ceil
from typing import Optional, Dict, Any
from zoneinfo import ZoneInfo
from version import TERMS_VERSION

from cryptography.fernet import Fernet

from services.ai_prompts_v110 import SYSTEM_PROMPT_V110, INSTRUCTION_PROMPT_V110
from services.ai_parsers import parse_engagement_summary_output, AIParseError
from services.ai_guard import ensure_ai_allowed_and_reset_if_needed, increment_ai_usage_on_success, AIGuardError

from services.email_sync.gmail_importer import import_last_messages_gmail
from services.email_sync.dispatcher import sync_email_account
from services.email_sync.read import list_messages_for_contact

from engagements import list_engagements_for_contact
from engagements import insert_engagement
from attention import list_attention_items
from activity_engine import list_dashboard_snapshot_items
from calendar_activity import list_calendar_items
from calendar_feed import (
    create_calendar_feed_token,
    resolve_calendar_feed_token,
)
from calendar_ics import serialize_calendar

from push_subscriptions import (
    save_push_subscription,
    deactivate_push_subscription,
)

from services.integrations.activepipe import (
    emit_single_contact_csv,
    ACTIVEPIPE_HEADERS_BASIC,
    ACTIVEPIPE_HEADERS_EXTENDED,
    build_activepipe_row,
)

NY = ZoneInfo("America/New_York")

def get_user_tz():
    # Account-specific display/calendar timezone.
    # Outside an authenticated request, preserve the historical New York default.
    if not has_request_context() or not current_user.is_authenticated:
        return NY

    timezone_name = getattr(current_user, "timezone_name", None) or "America/New_York"

    try:
        return ZoneInfo(timezone_name)
    except Exception:
        return NY

def normalize_utc_instant(dt):
    if not dt:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt.astimezone(get_user_tz())

def format_local_datetime_input(value):
    """
    Format a datetime for an HTML datetime-local input in the current user's
    account timezone.

    Aware datetimes are converted as instants. Naive datetimes preserve
    existing wall-time semantics.
    """
    if not value:
        return ""

    if value.tzinfo is not None:
        value = value.astimezone(get_user_tz())

    return value.strftime("%Y-%m-%dT%H:%M")


def parse_local_datetime_input(value):
    """
    Parse an HTML datetime-local value as wall time in the current user's
    account timezone.

    Returns an aware datetime, or None for a blank value.
    """
    raw = (value or "").strip()
    if not raw:
        return None

    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=get_user_tz())

    return parsed.astimezone(get_user_tz())


def normalize_followup_due(due_dt):
    if not due_dt:
        return None
    if due_dt.tzinfo is None:
        return due_dt.replace(tzinfo=get_user_tz())
    return due_dt.astimezone(get_user_tz())


APP_ENV = os.getenv("APP_ENV", "LOCAL").upper()

from flask import (
    Flask,
    request,
    redirect,
    url_for,
    render_template,
    render_template_string,
    jsonify,
    Response,
    make_response,
    session,
    flash,
    abort,
    has_request_context,
)

from flask_login import (
    LoginManager,
    UserMixin,
    login_user,
    logout_user,
    login_required,
    current_user,
)

from tasks import (
    TASK_STATUSES,
    list_tasks_for_user,
    get_task,
    create_task,
    update_task,
    complete_task,
    snooze_task,
    reopen_task,
    cancel_task,
    delete_task,
)

import urllib.parse
from urllib.parse import urlparse, urljoin

from werkzeug.security import generate_password_hash
from werkzeug.security import check_password_hash
from werkzeug.utils import secure_filename

import psycopg2
from psycopg2.extras import RealDictCursor, DictCursor

# =========================
# AI / Transcription Config
# =========================

ALLOWED_TRANSCRIPTION_EXTENSIONS = {
    "mp3", "mp4", "mpeg", "mpga", "m4a", "wav", "webm"
}

MAX_TRANSCRIPTION_UPLOAD_MB = 50


def allowed_transcription_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_TRANSCRIPTION_EXTENSIONS
    )

app = Flask(__name__)

app.config["MAX_CONTENT_LENGTH"] = (
    MAX_TRANSCRIPTION_UPLOAD_MB * 1024 * 1024
)

@app.template_filter("phone_display")
def phone_display_filter(v):
    return format_phone_display(v or "")
    
@app.context_processor
def inject_app_globals():
    return {
        "APP_VERSION": APP_VERSION,
        "APP_ENV": APP_ENV,
    }
    
@app.route("/api/ai/engagements/summarize", methods=["POST"])
@login_required
def api_ai_engagements_summarize():
    """
    Summarize an engagement transcript or notes using OpenAI.

    Canon rules:
      - user-initiated
      - no auto-save
      - guard enforced (global + per-user + limits)
      - returns structured output only
    """
    payload = request.get_json(silent=True) or {}

    engagement_id = payload.get("engagement_id")
    if engagement_id is not None:
        try:
            engagement_id = int(engagement_id)
        except Exception:
            return jsonify({
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": "engagement_id must be an integer."
                }
            }), 400

    transcript_value = payload.get("transcript")

    if transcript_value is not None and not isinstance(transcript_value, str):
        return jsonify({
            "ok": False,
            "error": {
                "code": "invalid_request",
                "message": "Transcript must be text."
            }
        }), 400

    transcript_override = (transcript_value or "").strip()

    # Must provide either engagement_id or transcript text
    if engagement_id is None and not transcript_override:
        return jsonify({
            "ok": False,
            "error": {
                "code": "invalid_request",
                "message": "Provide engagement_id or transcript."
            }
        }), 400

    conn = get_db()
    try:
        cur = conn.cursor()

        # Guard: global flag, per-user opt-in, resets, limits.
        # This SELECT uses FOR UPDATE internally, so keep this in the same transaction.
        usage = ensure_ai_allowed_and_reset_if_needed(conn, current_user.id)

        transcript_text = transcript_override
        contact_id = None

        if engagement_id is not None:
            # Validate ownership even when draft transcript text is supplied.
            cur.execute(
                """
                SELECT id, contact_id, transcript_raw, notes
                FROM engagements
                WHERE id = %s AND user_id = %s
                """,
                (engagement_id, current_user.id),
            )
            row = cur.fetchone()

            if not row:
                return jsonify({
                    "ok": False,
                    "error": {
                        "code": "not_found",
                        "message": "Engagement not found."
                    }
                }), 404

            contact_id = row.get("contact_id")

            if not transcript_text:
                transcript_text = (row.get("transcript_raw") or "").strip()
                if not transcript_text:
                    transcript_text = (row.get("notes") or "").strip()

            if not transcript_text:
                return jsonify({
                    "ok": False,
                    "error": {
                        "code": "empty_transcript",
                        "message": "No transcript or notes found for this engagement."
                    }
                }), 400

        # Call OpenAI (import inside route to avoid boot-time dependency)
        try:
            from services.openai_client import (
                call_summarize_model,
                OpenAIMissingDependencyError,
                AITranscriptTooLongError,
            )
        except Exception:
            # Extremely defensive: if import fails for any reason, treat as unavailable
            conn.rollback()
            return jsonify({
                "ok": False,
                "error": {
                    "code": "ai_unavailable",
                    "message": "AI is unavailable on this server."
                }
            }), 503

        try:
            raw_text = call_summarize_model(
                system_prompt=SYSTEM_PROMPT_V110,
                instruction_prompt=INSTRUCTION_PROMPT_V110,
                user_transcript=transcript_text,
            )
        except AITranscriptTooLongError as e:
            conn.rollback()
            return jsonify({
                "ok": False,
                "error": {
                    "code": "transcript_too_long",
                    "message": str(e)
                }
            }), 400

        except OpenAIMissingDependencyError:
            conn.rollback()
            return jsonify({
                "ok": False,
                "error": {
                    "code": "ai_dependency_missing",
                    "message": "AI is unavailable on this server."
                }
            }), 503

        # Parse into structured output
        parsed = parse_engagement_summary_output(raw_text)

        # Increment usage only on success (v1.1.0: count requests, no spend tracking)
        increment_ai_usage_on_success(conn, current_user.id, add_spend_cents=0)

        conn.commit()

        return jsonify({
            "ok": True,
            "data": {
                "engagement_id": engagement_id,
                "contact_id": contact_id,
                "one_sentence_summary": parsed["one_sentence_summary"],
                "crm_narrative_summary": parsed["crm_narrative_summary"],
                "suggested_follow_up_items": parsed["suggested_follow_up_items"],
                "usage": {
                    "daily_requests_used": usage.daily_requests_used + 1,
                    "daily_request_limit": usage.daily_request_limit,
                    "monthly_spend_cents": usage.monthly_spend_cents,
                    "monthly_cap_cents": usage.monthly_cap_cents,
                }
            }
        }), 200

    except AIGuardError as e:
        conn.rollback()
        return jsonify({
            "ok": False,
            "error": {
                "code": e.code,
                "message": e.message
            }
        }), 403

    except AIParseError as e:
        conn.rollback()
        return jsonify({
            "ok": False,
            "error": {
                "code": "ai_parse_error",
                "message": str(e)
            }
        }), 502

    except Exception as e:
        conn.rollback()
    
        # Safe: do not log transcript_text or raw_text.
        logging.exception(
            "AI summarize failed (user_id=%s, engagement_id=%s)",
            getattr(current_user, "id", None),
            engagement_id,
        )
    
        return jsonify({
            "ok": False,
            "error": {
                "code": "ai_request_failed",
                "message": "AI request failed."
            }
        }), 500

    finally:
        try:
            conn.close()
        except Exception:
            pass

@app.route("/api/ai/transcribe", methods=["POST"])
@login_required
def api_ai_transcribe():
    """
    User-initiated audio transcription.
    No audio is retained.
    No transcript is saved automatically.
    """
    audio_file = request.files.get("audio_file")

    if not audio_file or audio_file.filename == "":
        return jsonify({
            "ok": False,
            "error": {
                "code": "invalid_request",
                "message": "Please choose an audio file."
            }
        }), 400

    if not allowed_transcription_file(audio_file.filename):
        return jsonify({
            "ok": False,
            "error": {
                "code": "unsupported_file_type",
                "message": "Unsupported audio file type."
            }
        }), 400

    filename = secure_filename(audio_file.filename)
    suffix = os.path.splitext(filename)[1]

    temp_path = None
    conn = get_db()

    try:
        # Reuse existing AI guard and counters.
        usage = ensure_ai_allowed_and_reset_if_needed(conn, current_user.id)

        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            audio_file.save(temp_file.name)
            temp_path = temp_file.name

        file_size = os.path.getsize(temp_path)
        max_bytes = MAX_TRANSCRIPTION_UPLOAD_MB * 1024 * 1024

        if file_size > max_bytes:
            conn.rollback()
            return jsonify({
                "ok": False,
                "error": {
                    "code": "file_too_large",
                    "message": f"Audio file must be {MAX_TRANSCRIPTION_UPLOAD_MB} MB or smaller."
                }
            }), 413

        try:
            from services.openai_client import (
                call_transcription_model,
                OpenAIMissingDependencyError,
            )
        except Exception:
            conn.rollback()
            return jsonify({
                "ok": False,
                "error": {
                    "code": "ai_unavailable",
                    "message": "AI is unavailable on this server."
                }
            }), 503

        try:
            transcript = call_transcription_model(
                file_path=temp_path,
                filename=filename,
            )
        except OpenAIMissingDependencyError:
            conn.rollback()
            return jsonify({
                "ok": False,
                "error": {
                    "code": "ai_dependency_missing",
                    "message": "AI is unavailable on this server."
                }
            }), 503

        increment_ai_usage_on_success(conn, current_user.id, add_spend_cents=0)
        conn.commit()

        return jsonify({
            "ok": True,
            "data": {
                "transcript": transcript,
                "usage": {
                    "daily_requests_used": usage.daily_requests_used + 1,
                    "daily_request_limit": usage.daily_request_limit,
                    "monthly_spend_cents": usage.monthly_spend_cents,
                    "monthly_cap_cents": usage.monthly_cap_cents,
                }
            }
        }), 200

    except AIGuardError as e:
        conn.rollback()
        return jsonify({
            "ok": False,
            "error": {
                "code": e.code,
                "message": e.message
            }
        }), 403

    except Exception as e:
        conn.rollback()
        app.logger.exception(
            "AI transcription failed (user_id=%s)",
            getattr(current_user, "id", None),
        )

        error_text = str(e)

        if "Empty transcription" in error_text:
            error_code = "empty_transcription"
            error_message = (
                "No speech was detected in the audio file. "
                "Please try a clearer or longer recording."
            )
        else:
            error_code = "transcription_failed"
            error_message = "Transcription failed. Please check audio file and try again."

        return jsonify({
            "ok": False,
            "error": {
                "code": error_code,
                "message": error_message
            }
        }), 500

    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                app.logger.warning("Could not delete temporary transcription file.")

        try:
            conn.close()
        except Exception:
            pass
            
# --- Security & session config ---
SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    # Fail fast so you remember to set this in Render / .env
    raise RuntimeError("SECRET_KEY environment variable is required")

app.secret_key = SECRET_KEY

# Cookie settings
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

# In production (e.g., Render), force HTTPS-only cookies if FLASK_ENV=production
if os.environ.get("FLASK_ENV") == "production":
    app.config["SESSION_COOKIE_SECURE"] = True

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"



PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
app.config["PUBLIC_BASE_URL"] = PUBLIC_BASE_URL

def _email_token_cipher() -> Fernet:
    key = (os.environ.get("EMAIL_TOKEN_ENCRYPTION_KEY") or "").strip()
    if not key:
        raise RuntimeError("EMAIL_TOKEN_ENCRYPTION_KEY is not set")
    return Fernet(key.encode("utf-8"))

def encrypt_token(value: str) -> str:
    if not value:
        return None
    return _email_token_cipher().encrypt(value.encode("utf-8")).decode("utf-8")

def decrypt_token(value_enc: str) -> str:
    if not value_enc:
        return None
    return _email_token_cipher().decrypt(value_enc.encode("utf-8")).decode("utf-8")
                            
@app.context_processor
def inject_current_year():
    return {"current_year": datetime.now(get_user_tz()).year}

DATABASE_URL = os.environ.get("DATABASE_URL")
SHORTCUT_API_KEY = os.environ.get("SHORTCUT_API_KEY")  # optional shared secret

def get_db():
    # Pick DB based on environment
    if APP_ENV == "PROD":
        db_url = os.getenv("PROD_DATABASE_URL") or os.getenv("DATABASE_URL")
    else:
        db_url = os.getenv("LOCAL_DATABASE_URL") or os.getenv("DATABASE_URL")

    if not db_url:
        raise RuntimeError(f"Database URL is not set for APP_ENV={APP_ENV}")

    # Normalize scheme for psycopg2 (some providers still use postgres://)
    if db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql://", 1)

    # Safety stop: never allow local environment to connect to production DB
    if APP_ENV != "PROD":
        # Block common prod indicators. Adjust if your prod URL differs.
        if "realestatecrm_db" in db_url or "render.com" in db_url or "10.22." in db_url:
            raise RuntimeError("Safety stop: LOCAL environment cannot connect to production database.")

    return psycopg2.connect(db_url, cursor_factory=RealDictCursor)

class User(UserMixin):
    def __init__(self, row):
        self.id = row["id"]
        self.email = row["email"]
        self.first_name = row.get("first_name")
        self.last_name = row.get("last_name")
        self.role = row.get("role", "owner")
        self._is_active = row.get("is_active", True)
        self.ai_premium_enabled = bool(row.get("ai_premium_enabled", False))
        self.email_sync_enabled = bool(row.get("email_sync_enabled", False))  # NEW
        self.timezone_name = row.get("timezone_name") or "America/New_York"

    def get_id(self):
        return str(self.id)

    def is_active(self):
        return bool(self._is_active)
        
@app.template_filter("fmt_date")
def fmt_date(value):
    if not value:
        return "—"

    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).date().strftime("%b %-d, %Y")
        except Exception:
            return value

    if isinstance(value, datetime):
        return value.date().strftime("%b %-d, %Y")

    if isinstance(value, date):
        return value.strftime("%b %-d, %Y")

    return str(value)


@app.template_filter("fmt_dt")
def fmt_dt(value):
    if not value:
        return "—"

    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except Exception: 
            return value

    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=NY)
        else:
            value = value.astimezone(get_user_tz())

        return value.strftime("%b %-d, %Y %-I:%M %p")

    return str(value)

def owner_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(401)
        if (getattr(current_user, "role", None) or "").strip().lower() != "owner":
            abort(403)
        return f(*args, **kwargs)
    return wrapper

def require_email_sync(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not getattr(current_user, "email_sync_enabled", False):
            abort(403)
        return fn(*args, **kwargs)
    return wrapper
    
def normalize_url(value):
    v = (value or "").strip()
    if not v:
        return None
    # If it already has a scheme (http://, https://, etc.), keep it
    if "://" in v:
        return v
    return f"https://{v}"

def parse_12h_time_to_24h(hour_str, minute_str, ampm_str, default_hour=9, default_minute=0):
    hour_str = (hour_str or "").strip()
    minute_str = (minute_str or "").strip()
    ampm = (ampm_str or "").strip().upper()

    if not hour_str or not minute_str or ampm not in ("AM", "PM"):
        return default_hour, default_minute

    hour12 = int(hour_str)
    minute = int(minute_str)

    if ampm == "AM":
        hour24 = 0 if hour12 == 12 else hour12
    else:  # PM
        hour24 = 12 if hour12 == 12 else hour12 + 12

    return hour24, minute
from utils.token_helpers import build_link
from utils.auth_tokens_db import (
    create_user_invite,
    get_valid_invite_by_raw_token,
    consume_invite,
    revoke_invite,
    create_password_reset,
    get_valid_password_reset_by_raw_token,
    consume_password_reset,
    revoke_all_password_resets_for_user,
)

@login_manager.user_loader
def load_user(user_id):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, email, first_name, last_name, role, is_active,
               ai_premium_enabled, email_sync_enabled, timezone_name
        FROM users
        WHERE id = %s
        """,
        (user_id,),
    )
    row = cur.fetchone()
    cur.close()
    conn.close()
    return User(row) if row else None
    
def generate_public_token() -> str:
    return secrets.token_urlsafe(24)

def is_safe_url(target: str) -> bool:
    if not target:
        return False

    host_url = urlparse(request.host_url)
    redirect_url = urlparse(urljoin(request.host_url, target))

    return (
        redirect_url.scheme in ("http", "https")
        and host_url.netloc == redirect_url.netloc
    )

def truthy_checkbox(value):
    return value in ("on", "true", "1", "yes")

def normalize_email(email: str) -> str:
    return (email or "").strip().lower()

def normalize_phone(phone: Optional[str]) -> Optional[str]:
    """
    Normalize a US phone number to E.164 (+1##########) when possible.
    Returns None for blank input so DB stores NULL.
    For non-US / unrecognized lengths, returns trimmed original string.
    """
    s = (phone or "").strip()
    if not s:
        return None

    has_plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)

    # US: 10 digits or 11 starting with 1
    if len(digits) == 11 and digits.startswith("1"):
        return "+1" + digits[1:]
    if len(digits) == 10:
        return "+1" + digits

    # If user included + and we have digits, keep it like +<digits>
    if has_plus and digits:
        return "+" + digits

    # Fallback: keep as typed (trimmed)
    return s

def format_phone_display(phone: str) -> str:
    """
    Display US E.164 +1########## as 732-555-1212.
    Otherwise return the trimmed original.
    """
    s = (phone or "").strip()
    m = re.fullmatch(r"\+1(\d{10})", s)
    if not m:
        return s

    d = m.group(1)
    return f"{d[0:3]}-{d[3:6]}-{d[6:10]}"

def parse_int_or_none(value):
    """
    Convert a form field to an int, or return None if blank/invalid.
    """
    if value is None:
        return None

    s = str(value).strip()
    if not s:
        return None

    # Optional: support "500,000" style input
    s = s.replace(",", "")

    try:
        return int(s)
    except ValueError:
        return None

def get_professionals_for_dropdown(user_id: int, category=None):
    """
    Return a list of professionals for dropdowns.
    Excludes blacklist. Orders by grade priority and then by name.
    If category is given (for example 'Attorney'), filters to that category.
    Scoped by user_id for multi-tenant safety.
    """
    conn = get_db()
    cur = conn.cursor()

    try:
        base_sql = """
            SELECT id, name, company, phone, email, category, grade
            FROM professionals
            WHERE user_id = %s
              AND grade != %s
        """
        params = [user_id, 'blacklist']

        if category:
            base_sql += " AND category = %s"
            params.append(category)

        base_sql += """
            ORDER BY
                CASE grade
                    WHEN 'core' THEN 1
                    WHEN 'preferred' THEN 2
                    WHEN 'vetting' THEN 3
                    ELSE 4
                END,
                name
        """

        cur.execute(base_sql, params)
        return cur.fetchall()

    finally:
        cur.close()
        conn.close()

GMAIL_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GMAIL_TOKEN_URL = "https://oauth2.googleapis.com/token"

GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "openid",
]

MS_TENANT_ID = (os.getenv("MS_OAUTH_TENANT_ID") or "").strip()
if not MS_TENANT_ID:
    raise RuntimeError("MS_OAUTH_TENANT_ID is required for Outlook OAuth (single-tenant)")

# Single-tenant endpoints
MS_OAUTH_AUTH_URL = f"https://login.microsoftonline.com/{MS_TENANT_ID}/oauth2/v2.0/authorize"
MS_OAUTH_TOKEN_URL = f"https://login.microsoftonline.com/{MS_TENANT_ID}/oauth2/v2.0/token"

MS_GRAPH_ME_URL = "https://graph.microsoft.com/v1.0/me"
MS_SCOPES = [
    "offline_access",
    "User.Read",
    "Mail.Read",
]
        
def oauth_consume_state(conn, user_id: int, provider: str, state: str) -> Optional[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE oauth_states
               SET consumed_at = NOW()
             WHERE user_id = %s
               AND provider = %s
               AND state = %s
               AND consumed_at IS NULL
               AND created_at >= NOW() - (%s || ' minutes')::interval
         RETURNING id, redirect_path, created_at
            """,
            (user_id, provider, state, OAUTH_STATE_TTL_MINUTES),
        )
        row = cur.fetchone()
    return row

@app.route("/privacy")
def privacy():
    return render_template("legal/privacy.html", hide_nav=True)

@app.route("/terms")
def terms():
    return render_template("legal/terms.html", hide_nav=True)
    
@app.post("/request-access")
def request_access():
    # Basic honeypot spam check
    company = (request.form.get("company") or "").strip()
    if company:
        return redirect("/?cta=spam#request-access")

    name = (request.form.get("name") or "").strip()
    email = (request.form.get("email") or "").strip()
    brokerage = (request.form.get("brokerage") or "").strip()

    if not name or not email:
        return redirect("/?cta=fail#request-access")

    # Configure via env vars so creds never appear in code or logs
    SMTP_HOST = os.getenv("CTA_SMTP_HOST", "").strip()          # e.g. smtp.office365.com
    SMTP_PORT = int(os.getenv("CTA_SMTP_PORT", "587"))          # usually 587
    SMTP_USER = os.getenv("CTA_SMTP_USER", "").strip()          # a licensed mailbox user
    SMTP_PASS = os.getenv("CTA_SMTP_PASS", "").strip()          # password (or app password if applicable)
    TO_ADDR = "joinulysses@ithacacom.com"

    # If not configured, fail gracefully
    if not (SMTP_HOST and SMTP_USER and SMTP_PASS):
        return redirect("/?cta=fail#request-access")

    try:
        msg = EmailMessage()
        msg["Subject"] = "Ulysses Early Access Request"
        msg["From"] = SMTP_USER
        msg["To"] = TO_ADDR

        body = (
            "New early-access request:\n\n"
            f"Name: {name}\n"
            f"Email: {email}\n"
            f"Brokerage: {brokerage}\n\n"
            "Sent from public_home request form.\n"
        )
        msg.set_content(body)

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)

        return redirect("/?cta=ok#request-access")

    except Exception:
        # Do not print credentials or full connection strings
        return redirect("/?cta=fail#request-access")
                
@app.route("/integrations/email")
@login_required
@require_email_sync
def integrations_email():
    if not getattr(current_user, "email_sync_enabled", False):
        abort(403)

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, provider, primary_email, sync_enabled, last_sync_at, is_primary
            FROM email_accounts
            WHERE user_id = %s
            ORDER BY is_primary DESC, id DESC
            """,
            (current_user.id,),
        )
        accounts = cur.fetchall()
    finally:
        conn.close()

    return render_template("integrations_email.html", accounts=accounts)
    
@app.post("/integrations/email/set-primary/<int:email_account_id>")
@login_required
@require_email_sync
def integrations_email_set_primary(email_account_id: int):
    conn = get_db()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id
                    FROM email_accounts
                    WHERE id = %s AND user_id = %s
                    """,
                    (email_account_id, current_user.id),
                )
                if not cur.fetchone():
                    abort(404)

                cur.execute(
                    """
                    UPDATE email_accounts
                    SET is_primary = FALSE, updated_at = now()
                    WHERE user_id = %s AND is_primary = TRUE
                    """,
                    (current_user.id,),
                )
                cur.execute(
                    """
                    UPDATE email_accounts
                    SET is_primary = TRUE, updated_at = now()
                    WHERE id = %s AND user_id = %s
                    """,
                    (email_account_id, current_user.id),
                )

        flash("Default email account updated.", "success")
        return redirect(url_for("integrations_email"))
    finally:
        conn.close()
        
        
@app.route("/email/sync/<int:contact_id>", methods=["GET"])
@login_required
@require_email_sync
def email_sync_now(contact_id: int):
    if not getattr(current_user, "email_sync_enabled", False):
        abort(403)

    conn = get_db()
    try:
        cur = conn.cursor()

        # Tenant-safe contact existence check
        cur.execute(
            "SELECT id FROM contacts WHERE id = %s AND user_id = %s",
            (contact_id, current_user.id),
        )
        if not cur.fetchone():
            abort(404)

        # Choose primary enabled email account (provider-agnostic)
        cur.execute(
            """
            SELECT id, provider
            FROM email_accounts
            WHERE user_id = %s
              AND sync_enabled = TRUE
            ORDER BY is_primary DESC, updated_at DESC, id DESC
            LIMIT 1
            """,
            (current_user.id,),
        )
        acct = cur.fetchone()
        if not acct:
            flash("No email account connected or sync is disabled.", "warning")
            return redirect(url_for("edit_contact", contact_id=contact_id) + "#emails")
        
        email_account_id = int(acct["id"])
        provider = acct["provider"]
        
        # Dispatch by provider (Gmail now, Outlook later)
        
        # Optional: allow manual override from querystring
        limit_param = (request.args.get("limit") or "").strip()
        try:
            limit = int(limit_param) if limit_param else 25
        except ValueError:
            limit = 25
        limit = max(1, min(limit, 500))  # guardrails

        stats = sync_email_account(
            conn,
            user_id=current_user.id,
            email_account_id=email_account_id,
            limit=limit,
        )        
        flash(
            f"Email sync complete ({provider}). Imported {stats.get('imported_messages', 0)} messages and created {stats.get('links_created', 0)} links.",
            "success",
        )
        return redirect(url_for("edit_contact", contact_id=contact_id) + "#emails")

    except Exception as e:
        conn.rollback()
        flash(f"Email sync failed: {e}", "danger")
        return redirect(url_for("edit_contact", contact_id=contact_id) + "#emails")
    finally:
        conn.close()

@app.route("/email/message/<int:message_id>", methods=["GET"])
@login_required
@require_email_sync
def email_message_detail(message_id: int):
    if not getattr(current_user, "email_sync_enabled", False):
        abort(403)

    contact_id = request.args.get("contact_id", type=int)

    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM email_messages
            WHERE id = %s AND user_id = %s
            """,
            (message_id, current_user.id),
        )
        msg = cur.fetchone()
        if not msg:
            abort(404)

        cur.execute(
            """
            SELECT
              l.id,
              l.contact_id,
              l.match_type,
              l.matched_email,
              c.first_name,
              c.last_name
            FROM email_message_links l
            JOIN contacts c
              ON c.id = l.contact_id
             AND c.user_id = l.user_id
            WHERE l.user_id = %s
              AND l.email_message_id = %s
            ORDER BY l.match_type ASC, c.last_name ASC, c.first_name ASC
            """,
            (current_user.id, message_id),
        )
        links = cur.fetchall() or []

        return render_template(
            "email_message_detail.html",
            msg=msg,
            links=links,
            contact_id=contact_id,
            active_page="contacts",
        )
    finally:
        conn.close()

OAUTH_STATE_TTL_MINUTES = 30

def oauth_consume_state(conn, user_id: int, provider: str, state: str) -> Optional[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE oauth_states
               SET consumed_at = NOW()
             WHERE user_id = %s
               AND provider = %s
               AND state = %s
               AND consumed_at IS NULL
               AND created_at >= NOW() - (%s || ' minutes')::interval
         RETURNING id, redirect_path, created_at
            """,
            (user_id, provider, state, OAUTH_STATE_TTL_MINUTES),
        )
        row = cur.fetchone()
    return row
    
def oauth_consume_state_any_user(conn, provider: str, state: str) -> Optional[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE oauth_states
               SET consumed_at = NOW()
             WHERE provider = %s
               AND state = %s
               AND consumed_at IS NULL
               AND created_at >= NOW() - (%s || ' minutes')::interval
         RETURNING id, user_id, redirect_path, created_at
            """,
            (provider, state, OAUTH_STATE_TTL_MINUTES),
        )
        return cur.fetchone()    

from typing import Optional
import secrets

def oauth_create_state(conn, user_id: int, provider: str, redirect_path: Optional[str] = None) -> str:
    state = secrets.token_urlsafe(32)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO oauth_states (user_id, provider, state, redirect_path)
            VALUES (%s, %s, %s, %s)
            """,
            (user_id, provider, state, redirect_path),
        )
    return state
    
@app.route("/oauth/outlook/start")
@login_required
@require_email_sync
def oauth_outlook_start():
    try:
        if not getattr(current_user, "email_sync_enabled", False):
            abort(403)

        client_id = (os.getenv("MS_OAUTH_CLIENT_ID") or "").strip()
        tenant_id = (os.getenv("MS_OAUTH_TENANT_ID") or "").strip()
        redirect_uri = (os.getenv("MS_OAUTH_REDIRECT_URI") or "").strip()
        secret_present = bool(os.getenv("MS_OAUTH_CLIENT_SECRET"))

        auth_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize"

        app.logger.info(
            "Outlook start config: client_id=%s tenant_id=%s redirect_uri=%s secret_present=%s auth_host=%s",
            ("set" if client_id else "MISSING"),
            ("set" if tenant_id else "MISSING"),
            (redirect_uri or "MISSING"),
            secret_present,
            auth_url,
        )

        if not client_id or not tenant_id or not redirect_uri:
            abort(500)

        conn = get_db()
        try:
            state = oauth_create_state(conn, current_user.id, "outlook")
            conn.commit()
        finally:
            conn.close()

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "response_mode": "query",
            "scope": " ".join(MS_SCOPES),
            "state": state,
            "prompt": "select_account",
        }
        return redirect(auth_url + "?" + urllib.parse.urlencode(params))

    except Exception:
        app.logger.exception("Outlook start failed (user_id=%s)", getattr(current_user, "id", None))
        raise
                            
@app.route("/oauth/outlook/callback")
@login_required
@require_email_sync
def oauth_outlook_callback():
    # Safe: never log full querystring or code
    app.logger.info(
        "Outlook callback HIT (args keys=%s)",
        sorted(list(request.args.keys()))
    )

    # If Microsoft sent an error, handle it first
    error = request.args.get("error")
    error_desc = request.args.get("error_description")
    if error:
        msg = f"Outlook connect failed: {error}"
        if error_desc:
            msg += f" - {error_desc}"
        flash(msg, "danger")
        return redirect(url_for("integrations_email"))

    try:
        received_state = request.args.get("state")
        if not received_state:
            flash("Outlook connect failed: missing OAuth state.", "danger")
            return redirect(url_for("integrations_email"))

        code = request.args.get("code")
        if not code:
            flash("Outlook connect failed: missing authorization code.", "danger")
            return redirect(url_for("integrations_email"))

        tenant_id = (os.getenv("MS_OAUTH_TENANT_ID") or "").strip()
        client_id = (os.getenv("MS_OAUTH_CLIENT_ID") or "").strip()
        client_secret = (os.getenv("MS_OAUTH_CLIENT_SECRET") or "").strip()
        redirect_uri = (os.getenv("MS_OAUTH_REDIRECT_URI") or "").strip()

        if not tenant_id or not client_id or not client_secret or not redirect_uri:
            flash("Outlook OAuth is not configured (missing MS_OAUTH_* env vars).", "danger")
            return redirect(url_for("integrations_email"))

        # Single-tenant URLs (no /common)
        token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"

        # DB-backed state validation (single-use, TTL limited) for *this* user
        conn = get_db()
        try:
            ok = oauth_consume_state(conn, current_user.id, "outlook", received_state)
            if not ok:
                conn.commit()
                flash(
                    "Outlook connect failed: invalid or expired state. Please click Connect Outlook again.",
                    "danger",
                )
                return redirect(url_for("integrations_email"))
            conn.commit()
        finally:
            conn.close()

        # Exchange authorization code for tokens
        token_resp = requests.post(
            token_url,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "scope": " ".join(MS_SCOPES),
            },
            timeout=20,
        )

        if token_resp.status_code != 200:
            app.logger.error("Outlook token exchange failed: status=%s body=%s", token_resp.status_code, token_resp.text[:2000])
            flash("Outlook connect failed: token exchange failed.", "danger")
            return redirect(url_for("integrations_email"))

        token_json = token_resp.json()
        access_token = token_json.get("access_token")
        refresh_token = token_json.get("refresh_token")
        expires_in = token_json.get("expires_in")

        if not access_token:
            flash("Outlook connect failed: missing access token.", "danger")
            return redirect(url_for("integrations_email"))

        expires_at = None
        if expires_in:
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))

        # Fetch mailbox identity
        me_resp = requests.get(
            MS_GRAPH_ME_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=20,
        )

        if me_resp.status_code != 200:
            app.logger.error("Outlook graph /me failed: status=%s body=%s", me_resp.status_code, me_resp.text[:2000])
            flash("Outlook connect failed: could not fetch /me.", "danger")
            return redirect(url_for("integrations_email"))

        me = me_resp.json() or {}
        ms_user_id = (me.get("id") or "").strip()
        primary_email = (me.get("mail") or me.get("userPrincipalName") or "").strip().lower()

        if not primary_email or not ms_user_id:
            flash("Outlook connect failed: could not determine mailbox identity.", "danger")
            return redirect(url_for("integrations_email"))

        # Insert/update email account for the logged-in user
        conn = get_db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO email_accounts
                      (
                        user_id,
                        provider,
                        primary_email,
                        provider_account_id,
                        access_token_enc,
                        refresh_token_enc,
                        token_expires_at,
                        sync_enabled,
                        is_primary,
                        created_at,
                        updated_at
                      )
                    VALUES
                      (
                        %s,
                        'outlook',
                        %s,
                        %s,
                        %s,
                        %s,
                        %s,
                        TRUE,
                        CASE
                          WHEN NOT EXISTS (
                            SELECT 1 FROM email_accounts
                            WHERE user_id = %s AND is_primary = TRUE
                          )
                          THEN TRUE
                          ELSE FALSE
                        END,
                        NOW(),
                        NOW()
                      )
                    ON CONFLICT (user_id, provider, lower(primary_email))
                    DO UPDATE SET
                      provider_account_id = EXCLUDED.provider_account_id,
                      access_token_enc = EXCLUDED.access_token_enc,
                      refresh_token_enc = COALESCE(
                          EXCLUDED.refresh_token_enc,
                          email_accounts.refresh_token_enc
                      ),
                      token_expires_at = EXCLUDED.token_expires_at,
                      updated_at = NOW();
                    """,
                    (
                        current_user.id,
                        primary_email,
                        ms_user_id,
                        encrypt_token(access_token),
                        encrypt_token(refresh_token) if refresh_token else None,
                        expires_at,
                        current_user.id,
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        flash("Outlook connected.", "success")
        return redirect(url_for("integrations_email"))

    except Exception:
        app.logger.exception("Outlook callback failed (user_id=%s)", getattr(current_user, "id", None))
        flash("Outlook connect failed: unexpected error.", "danger")
        return redirect(url_for("integrations_email"))
                        
@app.route("/oauth/gmail/start")
@login_required
@require_email_sync
def oauth_gmail_start():
    if not getattr(current_user, "email_sync_enabled", False):
        abort(403)

    client_id = (os.environ.get("GMAIL_OAUTH_CLIENT_ID") or "").strip()
    redirect_uri = (os.environ.get("GMAIL_OAUTH_REDIRECT_URI") or "").strip()
    if not client_id or not redirect_uri:
        abort(500)

    state = secrets.token_urlsafe(32)
    session["gmail_oauth_state"] = state

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(GMAIL_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "include_granted_scopes": "true",
    }
    return redirect(GMAIL_AUTH_URL + "?" + urllib.parse.urlencode(params))

@app.route("/integrations/email/gmail/import", methods=["POST"])
@login_required
@require_email_sync
def gmail_import_messages():
    if not getattr(current_user, "email_sync_enabled", False):
        return ("Email sync is disabled.", 403)

    email_account_id = (
        request.form.get("email_account_id", type=int)
        or request.args.get("email_account_id", type=int)
    )
    
    limit = (
        request.form.get("limit", type=int)
        or request.args.get("limit", type=int)
        or 25
    )
    
    if email_account_id <= 0:
        return ("Missing email_account_id.", 400)
    if limit < 1 or limit > 200:
        return ("Invalid limit (1-200).", 400)

    conn = get_db()
    try:
        stats = import_last_messages_gmail(
            conn,
            user_id=current_user.id,
            email_account_id=email_account_id,
            limit=limit,
        )
        return jsonify({"ok": True, "stats": stats})
    except Exception as e:
        return jsonify({
            "ok": False,
            "error": str(e)[:300],
            "error_type": type(e).__name__,
            "error_repr": repr(e)[:300],
        }), 500
    finally:
        try:
            conn.close()
        except Exception:
            pass            
            
@app.route("/oauth/gmail/callback")
@login_required
@require_email_sync
def oauth_gmail_callback():
    if not getattr(current_user, "email_sync_enabled", False):
        abort(403)

    expected_state = session.get("gmail_oauth_state")
    received_state = request.args.get("state")
    if not expected_state or received_state != expected_state:
        abort(400)

    code = request.args.get("code")
    if not code:
        abort(400)

    client_id = (os.environ.get("GMAIL_OAUTH_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("GMAIL_OAUTH_CLIENT_SECRET") or "").strip()
    redirect_uri = (os.environ.get("GMAIL_OAUTH_REDIRECT_URI") or "").strip()

    token_resp = requests.post(
        GMAIL_TOKEN_URL,
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=20,
    )
    if token_resp.status_code != 200:
        abort(400)

    token_json = token_resp.json()
    access_token = token_json.get("access_token")
    refresh_token = token_json.get("refresh_token")
    expires_in = token_json.get("expires_in")

    if not access_token:
        abort(400)

    expires_at = None
    if expires_in:
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))

    # Get the authenticated email address
    userinfo_resp = requests.get(
        "https://openidconnect.googleapis.com/v1/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=20,
    )
    userinfo = userinfo_resp.json()
    primary_email = (userinfo.get("email") or "").strip().lower()
    if not primary_email:
        abort(400)

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO email_accounts
              (
                user_id,
                provider,
                primary_email,
                access_token_enc,
                refresh_token_enc,
                token_expires_at,
                sync_enabled,
                is_primary,
                created_at,
                updated_at
              )
            VALUES
              (
                %s,
                'gmail',
                %s,
                %s,
                %s,
                %s,
                TRUE,
                CASE
                  WHEN NOT EXISTS (
                    SELECT 1 FROM email_accounts
                    WHERE user_id = %s AND is_primary = TRUE
                  )
                  THEN TRUE
                  ELSE FALSE
                END,
                NOW(),
                NOW()
              )
            ON CONFLICT (user_id, provider, lower(primary_email))
            DO UPDATE SET
              access_token_enc = EXCLUDED.access_token_enc,
              refresh_token_enc = COALESCE(EXCLUDED.refresh_token_enc, email_accounts.refresh_token_enc),
              token_expires_at = EXCLUDED.token_expires_at,
              updated_at = NOW();
            """,
            (
                current_user.id,
                primary_email,
                encrypt_token(access_token),
                encrypt_token(refresh_token) if refresh_token else None,
                expires_at,
                current_user.id,  # <-- for CASE subquery
            ),
        )
        conn.commit()
    finally:
        conn.close()

    session.pop("gmail_oauth_state", None)
    flash("Gmail connected.", "success")
    return redirect(url_for("integrations_email"))
    
def init_db():
    if APP_ENV == "PROD":
        raise RuntimeError("init_db() is disabled in production.")
    conn = get_db()
    cur = conn.cursor()
    try:
        
        # Ensure base contacts table exists
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS contacts (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT,
                phone TEXT,
                lead_type TEXT,
                pipeline_stage TEXT,
                price_min INTEGER,
                price_max INTEGER,
                target_area TEXT,
                source TEXT,
                priority TEXT,
                last_contacted TEXT,
                next_follow_up TEXT,
                notes TEXT
            )
            """
        )
        conn.commit()
    
        # Schema upgrades for contacts (safe to re-run)
        schema_updates = [
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS first_name TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS last_name TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS current_address TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS current_city TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS current_state TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS current_zip TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS subject_address TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS subject_city TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS subject_state TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS subject_zip TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS next_follow_up_time TEXT",
        ]
    
        for stmt in schema_updates:
            try:
                cur.execute(stmt)
                conn.commit()
            except Exception as e:
                print("Schema update skipped:", e)
    
        # Interactions table for engagement log
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS interactions (
                id SERIAL PRIMARY KEY,
                contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                happened_at DATE,
                notes TEXT
            )
            """
        )
        conn.commit()
    
        # Schema upgrades for interactions
        try:
            cur.execute(
                "ALTER TABLE interactions ADD COLUMN IF NOT EXISTS time_of_day TEXT"
            )
            conn.commit()
        except Exception as e:
            print("Interaction schema update skipped:", e)
    
        # # Related contacts table (associated contacts)
        # cur.execute(
        #     """
        #     CREATE TABLE IF NOT EXISTS related_contacts (
        #         id SERIAL PRIMARY KEY,
        #         contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
        #         related_name TEXT NOT NULL,
        #         relationship TEXT,
        #         email TEXT,
        #         phone TEXT,
        #         notes TEXT
        #     )
        #     """
        # )
        # conn.commit()
    
        # Buyer profiles table
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS buyer_profiles (
                id SERIAL PRIMARY KEY,
                contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
                timeframe TEXT,
                min_price INTEGER,
                max_price INTEGER,
                areas TEXT,
                property_types TEXT,
                preapproval_status TEXT,
                lender_name TEXT,
                referral_source TEXT,
                notes TEXT
            )
            """
        )
        
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS buyer_properties (
                id SERIAL PRIMARY KEY,
                buyer_profile_id INTEGER NOT NULL REFERENCES buyer_profiles(id) ON DELETE CASCADE,
                address_line TEXT,
                city TEXT,
                state TEXT,
                postal_code TEXT,
                offer_status TEXT CHECK (
                    offer_status IN (
                        'considering',
                        'accepted',
                        'lost',
                        'attorney review',
                        'under contract'
                    )
                ),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()
    
    
        # Upgrades for buyer_profiles (property type, documents checklist, professionals)
        buyer_profile_upgrades = [
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS property_type TEXT",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS cis_signed BOOLEAN",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_agreement_signed BOOLEAN",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS wire_fraud_notice_signed BOOLEAN",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS dual_agency_consent_signed BOOLEAN",
    
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_attorney_name TEXT",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_attorney_email TEXT",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_attorney_phone TEXT",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_attorney_referred BOOLEAN",
    
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_lender_email TEXT",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_lender_phone TEXT",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_lender_referred BOOLEAN",
    
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_inspector_name TEXT",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_inspector_email TEXT",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_inspector_phone TEXT",
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS buyer_inspector_referred BOOLEAN",
    
            "ALTER TABLE buyer_profiles ADD COLUMN IF NOT EXISTS other_professionals TEXT"
        ]
    
        for stmt in buyer_profile_upgrades:
            try:
                cur.execute(stmt)
                conn.commit()
            except Exception as e:
                print("buyer_profiles schema update skipped:", e)
    
        # Seller profiles table
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS seller_profiles (
                id SERIAL PRIMARY KEY,
                contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
                timeframe TEXT,
                motivation TEXT,
                estimated_price INTEGER,
                property_address TEXT,
                condition_notes TEXT,
                referral_source TEXT,
                notes TEXT
            )
            """
        )
        conn.commit()
    
        # Upgrades for seller_profiles (property type + professionals)
        seller_profile_upgrades = [
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS property_type TEXT",
    
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_attorney_name TEXT",
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_attorney_email TEXT",
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_attorney_phone TEXT",
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_attorney_referred BOOLEAN",
    
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_lender_name TEXT",
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_lender_email TEXT",
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_lender_phone TEXT",
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_lender_referred BOOLEAN",
    
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_inspector_name TEXT",
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_inspector_email TEXT",
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_inspector_phone TEXT",
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS seller_inspector_referred BOOLEAN",
    
            "ALTER TABLE seller_profiles ADD COLUMN IF NOT EXISTS other_professionals TEXT"
        ]
    
        for stmt in seller_profile_upgrades:
            try:
                cur.execute(stmt)
                conn.commit()
            except Exception as e:
                print("seller_profiles schema update skipped:", e)
    
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS professionals (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                company TEXT,
                phone TEXT,
                email TEXT,
                category TEXT,          -- Attorney, Lender, Inspector, Contractor, etc
                grade TEXT NOT NULL,    -- core, preferred, vetting, blacklist
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()
    finally:
        try:
            cur.close()
        except Exception:
            pass
        conn.close()

def delete_engagement(conn, user_id: int, engagement_id: int) -> bool:
    """
    Tenant-safe engagement delete.

    Preference order:
      1) Soft delete using common columns if present
      2) Fall back to hard delete if no soft-delete columns exist

    Returns True if an engagement row was affected.
    """
    cur = conn.cursor()

    # Detect which columns exist (so we can soft-delete without guessing your schema)
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'engagements'
        """
    )
    cols = {r["column_name"] for r in cur.fetchall()}

    # Build a soft-delete UPDATE if possible
    set_clauses = []
    params = []

    if "deleted_at" in cols:
        set_clauses.append("deleted_at = NOW()")
    if "is_deleted" in cols:
        set_clauses.append("is_deleted = TRUE")
    if "is_archived" in cols:
        set_clauses.append("is_archived = TRUE")
    if "archived_at" in cols:
        set_clauses.append("archived_at = NOW()")
    if "engagement_state" in cols:
        # Use a conservative state name; adjust if your app uses a different canonical value
        set_clauses.append("engagement_state = 'archived'")

    if set_clauses:
        sql = f"""
            UPDATE engagements
            SET {", ".join(set_clauses)}
            WHERE id = %s AND user_id = %s
            RETURNING id
        """
        params = [engagement_id, user_id]
        cur.execute(sql, params)
        row = cur.fetchone()
        conn.commit()
        return row is not None

    # Fallback: hard delete (relies on FK constraints being OK, ideally ON DELETE CASCADE)
    cur.execute(
        """
        DELETE FROM engagements
        WHERE id = %s AND user_id = %s
        RETURNING id
        """,
        (engagement_id, user_id),
    )

    # After successful delete or soft-delete
    cur.execute(
        """
        DELETE FROM search_index
        WHERE user_id = %s AND object_type = 'engagement' AND object_id = %s
        """,
        (user_id, engagement_id),
    )

    row = cur.fetchone()
    conn.commit()
    return row is not None
    
def get_contact_associations(conn, user_id, contact_id):
    """
    Symmetric associations for a contact:
    if current contact is primary, other is related, and vice versa.
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
          ca.id,
          ca.relationship_type,
          ca.notes,

          CASE
            WHEN ca.contact_id_primary = %s THEN ca.contact_id_related
            ELSE ca.contact_id_primary
          END AS other_contact_id,

          COALESCE(
            NULLIF(TRIM(c.name), ''),
            NULLIF(TRIM(CONCAT_WS(' ', c.first_name, c.last_name)), ''),
            '(Unnamed)'
          ) AS other_name,

          c.email AS other_email,
          c.phone AS other_phone

        FROM contact_associations ca
        JOIN contacts c
          ON c.id = CASE
            WHEN ca.contact_id_primary = %s THEN ca.contact_id_related
            ELSE ca.contact_id_primary
          END
         AND c.user_id = %s

        WHERE ca.user_id = %s
          AND (ca.contact_id_primary = %s OR ca.contact_id_related = %s)

        ORDER BY other_name ASC
        """,
        (contact_id, contact_id, user_id, user_id, contact_id, contact_id),
    )
    return cur.fetchall()

def update_contact_association(
    conn,
    user_id,
    assoc_id,
    contact_id,
    relationship_type=None,
    notes=None,
):
    """
    Update an association only when it belongs to the current user
    and includes the current contact on either side.
    """
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE contact_associations
        SET relationship_type = %s,
            notes = %s,
            updated_at = NOW()
        WHERE id = %s
          AND user_id = %s
          AND (contact_id_primary = %s OR contact_id_related = %s)
        """,
        (
            relationship_type,
            notes,
            assoc_id,
            user_id,
            contact_id,
            contact_id,
        ),
    )
    return cur.rowcount == 1


def get_primary_email_account(conn, user_id):
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM email_accounts
            WHERE user_id = %s AND sync_enabled = true
            ORDER BY is_primary DESC, created_at DESC, id DESC
            LIMIT 1
            """,
            (user_id,),
        )
        return cur.fetchone()

def create_contact_association(conn, user_id, contact_id_a, contact_id_b, relationship_type=None):
    """
    Store once in canonical ordering so A-B and B-A are the same row.
    """
    if contact_id_a == contact_id_b:
        raise ValueError("Cannot associate a contact with itself.")

    primary_id = min(contact_id_a, contact_id_b)
    related_id = max(contact_id_a, contact_id_b)

    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO contact_associations (user_id, contact_id_primary, contact_id_related, relationship_type)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (user_id, contact_id_primary, contact_id_related)
        DO UPDATE SET relationship_type = EXCLUDED.relationship_type,
                      updated_at = NOW()
        RETURNING id
        """,
        (user_id, primary_id,   related_id, relationship_type),
    )
    row = cur.fetchone()
    return row["id"] if row and isinstance(row, dict) else (row[0] if row else None)


LEAD_TYPES = [
    "Buyer",
    "Seller",
    "Landlord",
    "Tenant",
    "Investor",
    "Probate / Estate",
    "Sphere",
    "Other",
]

PIPELINE_STAGES = [
    "New lead",
    "Nurture",
    "Active",
    "Under contract",
    "Closed",
    "Past Client / Relationship",
    "Lost",
]

PRIORITIES = [
    "Hot",
    "Warm",
    "Cold",
]

SOURCES = [
    "Referral",
    "Online",
    "Open house",
    "Sign call",
    "Attorney / CPA",
    "Farming",
    "Sphere",
    "Other",
]

TRANSACTION_STATUSES = [
    ("draft", "Draft"),
    ("coming_soon", "Coming Soon"),
    ("active", "Active"),
    ("attorney_review", "Attorney Review"),
    ("pending_uc", "Pending / Under Contract"),
    ("closed", "Closed"),
    ("temp_off_market", "Temporarily Off Market"),
    ("withdrawn", "Withdrawn"),
    ("canceled", "Canceled"),
    ("expired", "Expired"),
]

LISTING_STATUSES = [
    ("draft", "Draft"),
    ("coming_soon", "Coming Soon"),
    ("active", "Active"),
    ("under_contract", "Under Contract"),
    ("back_on_market", "Back on Market"),
    ("withdrawn", "Withdrawn"),
    ("expired", "Expired"),
    ("closed", "Closed"),
]

OFFER_STATUSES = [
    ("draft", "Draft"),
    ("submitted", "Submitted"),
    ("countered", "Countered"),
    ("accepted", "Accepted"),
    ("rejected", "Rejected"),
    ("withdrawn", "Withdrawn"),
    ("under_contract", "Under Contract"),
    ("closed", "Closed"),
]

LISTING_STATUS_VALUES = {v for v, _ in LISTING_STATUSES}
OFFER_STATUS_VALUES = {v for v, _ in OFFER_STATUSES}

SHOWING_TYPES = {"buyer", "listing"}
SHOWING_STATUSES = {"scheduled", "completed", "canceled", "no_show"}
SHOWING_INTEREST_LEVELS = {
    "very_interested",
    "interested",
    "neutral",
    "not_interested",
}

BASE_TEMPLATE = """
<!doctype html>
<html>
<head>
    <title>Ulysses CRM</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link
      href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css"
      rel="stylesheet"
    >
    <style>
      body {
        background-color: #6eb8f9;
      }
      .card-add {
        border-top: 4px solid #198754;
      }
      .card-add .card-header {
        background-color: rgba(25, 135, 84, 0.08);
        font-weight: 600;
      }
      .card-edit {
        border-top: 4px solid #0d6efd;
      }
      .card-edit .card-header {
        background-color: rgba(13, 110, 253, 0.08);
        font-weight: 600;
      }
      .card-followups .card-header {
        font-weight: 600;
      }
      @media (max-width: 576px) {
        .nav-pipe {
          display: none;
        }
      }
    </style>
</head>
<body>

<nav class="navbar navbar-expand-md navbar-light bg-white shadow-sm border-bottom sticky-top">
  <div class="container-fluid py-2" style="font-size: 0.9rem;">
    
    <!-- Logo -->
    <a href="{{ url_for('dashboard') }}" class="navbar-brand d-flex align-items-center text-dark">
      <img
        src="{{ url_for('static', filename='ulysses-logo.svg') }}"
        alt="Ulysses CRM"
        style="height: 50px;"
        class="me-2"
      >
    </a>

    <!-- Hamburger button -->
    <button class="navbar-toggler" type="button"
            data-bs-toggle="collapse"
            data-bs-target="#mainNav"
            aria-controls="mainNav"
            aria-expanded="false"
            aria-label="Toggle navigation">
      <span class="navbar-toggler-icon"></span>
    </button>

    <!-- Collapsible nav links -->
    <div class="collapse navbar-collapse" id="mainNav">
      <ul class="navbar-nav ms-0 ms-md-2">

        <li class="nav-item">
          <a href="{{ url_for('dashboard') }}"
             class="nav-link {% if active_page == 'dashboard' %}fw-semibold{% endif %}">
            Dashboard
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('contacts') }}"
             class="nav-link {% if active_page == 'contacts' %}fw-semibold{% endif %}">
            Contacts
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('followups') }}"
             class="nav-link {% if active_page == 'followups' %}fw-semibold{% endif %}">
            Follow Up Dashboard
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('followups_ics') }}"
             class="nav-link"
             target="_blank">
            Calendar Feed
          </a>
        </li>

      </ul>
    </div>
  </div>
</nav>

<div class="container py-4">

    <!-- Add Contact form -->
    <div id="add-contact" class="card card-add mb-4">
        <div class="card-header">
            Add New Contact
        </div>
        <div class="card-body bg-white">
            <form method="post" action="{{ url_for('add_contact') }}">
                <div class="row g-3">
                    <div class="col-md-3">
                        <label class="form-label">First Name *</label>
                        <input name="first_name" class="form-control" required>
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Last Name</label>
                        <input name="last_name" class="form-control">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Email</label>
                        <input name="email" type="email" class="form-control">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Phone</label>
                        <input name="phone" class="form-control">
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Lead Type</label>
                        <select name="lead_type" class="form-select">
                            <option value="">Select...</option>
                            {% for t in lead_types %}
                                <option value="{{ t }}">{{ t }}</option>
                            {% endfor %}
                        </select>
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Pipeline Stage</label>
                        <select name="pipeline_stage" class="form-select">
                            <option value="">Select...</option>
                            {% for s in pipeline_stages %}
                                <option value="{{ s }}">{{ s }}</option>
                            {% endfor %}
                        </select>
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Priority</label>
                        <select name="priority" class="form-select">
                            <option value="">Select...</option>
                            {% for p in priorities %}
                                <option value="{{ p }}">{{ p }}</option>
                            {% endfor %}
                        </select>
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Source</label>
                        <select name="source" class="form-select">
                            <option value="">Select...</option>
                            {% for s in sources %}
                                <option value="{{ s }}">{{ s }}</option>
                            {% endfor %}
                        </select>
                    </div>

                                        <!-- Current address -->
                    <div class="col-12 mt-3">
                        <h6 class="fw-bold mb-2">Current Address</h6>
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Street Address</label>
                        <input name="current_address" class="form-control" placeholder="123 Main St">
                    </div>

                    <div class="col-md-2 col-6">
                        <label class="form-label">City</label>
                        <input name="current_city" class="form-control" placeholder="Keyport">
                    </div>
                    <div class="col-md-2 col-3">
                        <label class="form-label">State</label>
                        <input name="current_state" class="form-control" placeholder="NJ">
                    </div>
                    <div class="col-md-2 col-3">
                        <label class="form-label">ZIP</label>
                        <input name="current_zip" class="form-control" placeholder="07735">
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Last Contacted</label>
                        <input name="last_contacted" type="date" class="form-control" value="{{ today }}">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Next Follow Up (Date)</label>
                        <input name="next_follow_up" type="date" class="form-control">
                    </div>

                    <div class="col-md-2">
                        <label class="form-label">Follow Up Hour</label>
                        <select name="next_follow_up_hour" class="form-select">
                            <option value="">HH</option>
                            {% for h in range(1,13) %}
                                <option value="{{ h }}">{{ h }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div class="col-md-2">
                        <label class="form-label">Follow Up Minute</label>
                        <select name="next_follow_up_minute" class="form-select">
                            <option value="">MM</option>
                            {% for m in ["00", "15", "30", "45"] %}
                                <option value="{{ m }}">{{ m }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div class="col-md-2">
                        <label class="form-label">AM / PM</label>
                        <select name="next_follow_up_ampm" class="form-select">
                            <option value="">AM / PM</option>
                            <option value="AM">AM</option>
                            <option value="PM">PM</option>
                        </select>
                    </div>

                    <div class="col-12">
                        <label class="form-label">Notes</label>
                        <textarea name="notes" class="form-control" rows="2"
                         placeholder="Motivation, timing, specific needs..."></textarea>
                    </div>
                </div>
                <button class="btn btn-success mt-3" type="submit">Add Contact</button>
            </form>
        </div>
    </div>

    <!-- Filters -->
    <div class="card mb-3">
        <div class="card-header fw-bold">
            Filters
        </div>
        <div class="card-body bg-white">
            <form class="row g-3 mb-0" method="get" action="{{ url_for('contacts') }}">
                <div class="col-md-3">
                    <input type="text" name="q" value="{{ request.args.get('q','') }}" class="form-control"
                           placeholder="Search name, email, phone">
                </div>
                <div class="col-md-2">
                    <select name="lead_type" class="form-select">
                        <option value="">Lead Type</option>
                        {% for t in lead_types %}
                            <option value="{{ t }}" {% if request.args.get('lead_type') == t %}selected{% endif %}>{{ t }}</option>
                        {% endfor %}
                    </select>
                </div>
                <div class="col-md-2">
                    <select name="pipeline_stage" class="form-select">
                        <option value="">Stage</option>
                        {% for s in pipeline_stages %}
                            <option value="{{ s }}" {% if request.args.get('pipeline_stage') == s %}selected{% endif %}>{{ s }}</option>
                        {% endfor %}
                    </select>
                </div>
                <div class="col-md-2">
                    <select name="priority" class="form-select">
                        <option value="">Priority</option>
                        {% for p in priorities %}
                            <option value="{{ p }}" {% if request.args.get('priority') == p %}selected{% endif %}>{{ p }}</option>
                        {% endfor %}
                    </select>
                </div>
                <div class="col-md-3">
                    <input type="text" name="target_area" value="{{ request.args.get('target_area','') }}" class="form-control"
                           placeholder="Filter by area">
                </div>
                <div class="col-md-3">
                    <button class="btn btn-outline-secondary" type="submit">Apply Filters</button>
                    <a href="{{ url_for('contacts') }}" class="btn btn-link">Clear</a>
                </div>
            </form>
        </div>
    </div>

    <!-- Contacts list -->
    <div class="card">
        <div class="card-header fw-bold">
            Contacts ({{ contacts|length }})
        </div>
        <div class="list-group list-group-flush bg-white">
            {% for c in contacts %}
                <div class="list-group-item">
                    <!-- Top row: name + quick status -->
                    <div class="d-flex justify-content-between align-items-start flex-wrap">
                        <div class="me-3">
                            <a href="{{ url_for('edit_contact', contact_id=c['id']) }}"
                               class="fw-semibold text-decoration-none">
                                {% if c["first_name"] or c["last_name"] %}
                                    {{ (c["first_name"] or "") ~ (" " if c["first_name"] and c["last_name"] else "") ~ (c["last_name"] or "") }}
                                {% else %}
                                    {{ c["name"] }}
                                {% endif %}
                            </a>
                            <div class="small text-muted mt-1">
                                {% if c["lead_type"] %}{{ c["lead_type"] }}{% endif %}
                                {% if c["lead_type"] and c["pipeline_stage"] %} · {% endif %}
                                {% if c["pipeline_stage"] %}{{ c["pipeline_stage"] }}{% endif %}
                            </div>
                        </div>
                        <div class="text-end small mt-2 mt-sm-0">
                            {% if c["priority"] %}
                                {% if c["priority"] == "Hot" %}
                                    <span class="badge bg-danger">Hot</span>
                                {% elif c["priority"] == "Warm" %}
                                    <span class="badge bg-warning text-dark">Warm</span>
                                {% elif c["priority"] == "Cold" %}
                                    <span class="badge bg-secondary">Cold</span>
                                {% else %}
                                    <span class="badge bg-secondary">{{ c["priority"] }}</span>
                                {% endif %}
                            {% endif %}
                            {% if c["next_follow_up"] %}
                                <div class="mt-1">
                                    <strong>Next:</strong>
                                    {{ c["next_follow_up"] }}
                                    {% if c["next_follow_up_time"] %}
                                        {{ c["next_follow_up_time"] }}
                                    {% endif %}
                                </div>
                            {% endif %}
                            {% if c["last_contacted"] %}
                                <div class="text-muted mt-1">
                                    Last: {{ c["last_contacted"] }}
                                </div>
                            {% endif %}
                        </div>
                    </div>

                    <!-- Middle rows: price, area, source -->
                    <div class="row small mt-2">
                        <div class="col-md-4 mb-1">
                            {% if c["price_min"] or c["price_max"] %}
                                <strong>Price:</strong>
                                {% if c["price_min"] %}${{ "{:,}".format(c["price_min"]) }}{% endif %}
                                {% if c["price_min"] and c["price_max"] %} – {% endif %}
                                {% if c["price_max"] %}${{ "{:,}".format(c["price_max"]) }}{% endif %}
                            {% endif %}
                        </div>
                        <div class="col-md-4 mb-1">
                            {% if c["target_area"] %}
                                <strong>Area:</strong> {{ c["target_area"] }}
                            {% endif %}
                        </div>
                        <div class="col-md-4 mb-1">
                            {% if c["source"] %}
                                <strong>Source:</strong> {{ c["source"] }}
                            {% endif %}
                        </div>
                    </div>

                    <!-- Addresses -->
                    <div class="row small mt-1">
                        <div class="col-md-6 mb-1">
                            {% if c["current_address"] or c["current_city"] or c["current_state"] or c["current_zip"] %}
                                <strong>Current:</strong>
                                {{ c["current_address"] or "" }}
                                {% if c["current_city"] %}, {{ c["current_city"] }}{% endif %}
                                {% if c["current_state"] %}, {{ c["current_state"] }}{% endif %}
                                {% if c["current_zip"] %} {{ c["current_zip"] }}{% endif %}
                            {% endif %}
                        </div>
                        <div class="col-md-6 mb-1">
                            {% if c["subject_address"] or c["subject_city"] or c["subject_state"] or c["subject_zip"] %}
                                <strong>Subject:</strong>
                                {{ c["subject_address"] or "" }}
                                {% if c["subject_city"] %}, {{ c["subject_city"] }}{% endif %}
                                {% if c["subject_state"] %}, {{ c["subject_state"] }}{% endif %}
                                {% if c["subject_zip"] %} {{ c["subject_zip"] }}{% endif %}
                            {% endif %}
                        </div>
                    </div>

                    <!-- Notes -->
                    {% if c["notes"] %}
                        <div class="small mt-2">
                            <strong>Notes:</strong> {{ c["notes"] }}
                        </div>
                    {% endif %}

                    <!-- Actions -->
                    <div class="mt-2 d-flex flex-wrap gap-1">
                    
                        {% if c["phone"] %}
                            <a href="tel:{{ c['phone'] }}"
                               class="btn btn-sm btn-outline-success">
                                Call
                            </a>
                    
                            <a href="sms:{{ c['phone'] }}"
                               class="btn btn-sm btn-outline-secondary">
                                Text
                            </a>
                        {% endif %}
                    
                        {% if c["email"] %}
                            <a href="mailto:{{ c['email'] }}"
                               class="btn btn-sm btn-outline-info">
                                Email
                            </a>
                        {% endif %}
                    
                        <a href="{{ url_for('edit_contact', contact_id=c['id']) }}"
                           class="btn btn-sm btn-outline-primary">
                            Edit
                        </a>

                        <a href="{{ url_for('buyer_profile', contact_id=c['id']) }}"
                           class="btn btn-sm {% if c['has_buyer_profile'] %}btn-primary fw-semibold{% else %}btn-outline-dark{% endif %}">
                            {% if c['has_buyer_profile'] %}
                                <i class="bi bi-person-check me-1"></i> Committed Buyer Sheet
                            {% else %}
                                Commit as Buyer
                            {% endif %}
                        </a>

                        <a href="{{ url_for('seller_profile', contact_id=c['id']) }}"
                           class="btn btn-sm {% if c['has_seller_profile'] %}btn-success fw-semibold{% else %}btn-outline-dark{% endif %}">
                            {% if c['has_seller_profile'] %}
                                <i class="bi bi-house-check me-1"></i> Committed Seller Sheet
                            {% else %}
                                Commit as Seller
                            {% endif %}
                        </a>
                                            
                        <a href="{{ url_for('delete_contact', contact_id=c['id']) }}"
                           class="btn btn-sm btn-outline-danger"
                           onclick="return confirm('Delete this contact?');">
                            Delete
                        </a>
                    </div>
                </div>
            {% else %}
                <div class="list-group-item text-center text-muted">
                    No contacts yet.
                </div>
            {% endfor %}
        </div>
    </div>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""

EDIT_TEMPLATE = """
<!doctype html>
<html>
<head>
    <title>Ulysses CRM - Edit Contact</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link
      href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css"
      rel="stylesheet"
    >
    <style>
      body {
        background-color: #6eb8f9;
      }
      .card-edit {
        border-top: 4px solid #0d6efd;
      }
      .card-edit .card-header {
        background-color: rgba(13, 110, 253, 0.08);
        font-weight: 600;
      }
      .card-engagement .card-header {
        font-weight: 600;
      }
      @media (max-width: 576px) {
        .nav-pipe {
          display: none;
        }
      }

    </style>
</head>
<body>

<nav class="navbar navbar-expand-md navbar-light bg-white shadow-sm border-bottom sticky-top">
  <div class="container-fluid py-2" style="font-size: 0.9rem;">
    
    <!-- Logo -->
    <a href="{{ url_for('dashboard') }}" class="navbar-brand d-flex align-items-center text-dark">
      <img
        src="{{ url_for('static', filename='ulysses-logo.svg') }}"
        alt="Ulysses CRM"
        style="height: 50px;"
        class="me-2"
      >
    </a>

    <!-- Hamburger button -->
    <button class="navbar-toggler" type="button"
            data-bs-toggle="collapse"
            data-bs-target="#mainNav"
            aria-controls="mainNav"
            aria-expanded="false"
            aria-label="Toggle navigation">
      <span class="navbar-toggler-icon"></span>
    </button>

    <!-- Collapsible nav links -->
    <div class="collapse navbar-collapse" id="mainNav">
      <ul class="navbar-nav ms-0 ms-md-2">

        <li class="nav-item">
          <a href="{{ url_for('dashboard') }}"
             class="nav-link {% if active_page == 'dashboard' %}fw-semibold{% endif %}">
            Dashboard
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('contacts') }}"
             class="nav-link {% if active_page == 'contacts' %}fw-semibold{% endif %}">
            Contacts
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('followups') }}"
             class="nav-link {% if active_page == 'followups' %}fw-semibold{% endif %}">
            Follow Up Dashboard
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('followups_ics') }}"
             class="nav-link"
             target="_blank">
            Calendar Feed
          </a>
        </li>

      </ul>
    </div>
  </div>
</nav>

<div class="container py-4">

    <!-- Edit Contact card -->
    <div class="card card-edit mb-4">
        <div class="card-header">
            Edit Contact
        </div>
        <div class="card-body bg-white">
            <form method="post">
                <div class="row g-3">
                    <div class="col-md-3">
                        <label class="form-label">First Name *</label>
                        <input name="first_name" class="form-control" required value="{{ c['first_name'] or '' }}">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Last Name</label>
                        <input name="last_name" class="form-control" value="{{ c['last_name'] or '' }}">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Email</label>
                        <input name="email" type="email" class="form-control" value="{{ c['email'] or '' }}">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Phone</label>
                        <input name="phone" class="form-control" value="{{ c['phone'] or '' }}">
                    </div>

                    <!-- Quick actions row -->
                    <div class="col-12 d-flex flex-wrap gap-2">
                        {% if c["phone"] %}
                            <a href="tel:{{ c['phone'] }}" class="btn btn-sm btn-outline-secondary">
                                Call
                            </a>
                            <a href="sms:{{ c['phone'] }}" class="btn btn-sm btn-outline-secondary">
                                Text
                            </a>
                        {% endif %}
                        {% if c["email"] %}
                            <a href="mailto:{{ c['email'] }}" class="btn btn-sm btn-outline-secondary">
                                Email
                            </a>
                        {% endif %}

                        <a href="{{ url_for('buyer_profile', contact_id=c['id']) }}"
                           class="btn btn-sm {% if c['has_buyer_profile'] %}btn-primary fw-semibold{% else %}btn-outline-dark{% endif %}">
                            {% if c['has_buyer_profile'] %}
                                <i class="bi bi-person-check me-1"></i> Committed Buyer Sheet
                            {% else %}
                                Commit as Buyer
                            {% endif %}
                        </a>

                        <a href="{{ url_for('seller_profile', contact_id=c['id']) }}"
                           class="btn btn-sm {% if c['has_seller_profile'] %}btn-success fw-semibold{% else %}btn-outline-dark{% endif %}">
                            {% if c['has_seller_profile'] %}
                                <i class="bi bi-house-check me-1"></i> Committed Seller Sheet
                            {% else %}
                                Commit as Seller
                            {% endif %}
                        </a>
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Lead Type</label>
                        <select name="lead_type" class="form-select">
                            <option value="">Select...</option>
                            {% for t in lead_types %}
                                <option value="{{ t }}" {% if c['lead_type'] == t %}selected{% endif %}>{{ t }}</option>
                            {% endfor %}
                        </select>
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Pipeline Stage</label>
                        <select name="pipeline_stage" class="form-select">
                            <option value="">Select...</option>
                            {% for s in pipeline_stages %}
                                <option value="{{ s }}" {% if c['pipeline_stage'] == s %}selected{% endif %}>{{ s }}</option>
                            {% endfor %}
                        </select>
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Priority</label>
                        <select name="priority" class="form-select">
                            <option value="">Select...</option>
                            {% for p in priorities %}
                                <option value="{{ p }}" {% if c['priority'] == p %}selected{% endif %}>{{ p }}</option>
                            {% endfor %}
                        </select>
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Source</label>
                        <select name="source" class="form-select">
                            <option value="">Select...</option>
                            {% for s in sources %}
                                <option value="{{ s }}" {% if c['source'] == s %}selected{% endif %}>{{ s }}</option>
                            {% endfor %}
                        </select>
                    </div>

                    <div class="col-12 mt-3">
                        <h6 class="fw-bold mb-2">Subject Property</h6>
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Street Address</label>
                        <input name="subject_address" class="form-control" value="{{ c['subject_address'] or '' }}">
                    </div>

                    <div class="col-md-2 col-6">
                        <label class="form-label">City</label>
                        <input name="subject_city" class="form-control" value="{{ c['subject_city'] or '' }}">
                    </div>
                    <div class="col-md-2 col-3">
                        <label class="form-label">State</label>
                        <input name="subject_state" class="form-control" value="{{ c['subject_state'] or '' }}">
                    </div>
                    <div class="col-md-2 col-3">
                        <label class="form-label">ZIP</label>
                        <input name="subject_zip" class="form-control" value="{{ c['subject_zip'] or '' }}">
                    </div>

                    <div class="col-12 mt-3">
                        <h6 class="fw-bold mb-2">Current Address</h6>
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Street Address</label>
                        <input name="current_address" class="form-control" value="{{ c['current_address'] or '' }}">
                    </div>

                    <div class="col-md-2 col-6">
                        <label class="form-label">City</label>
                        <input name="current_city" class="form-control" value="{{ c['current_city'] or '' }}">
                    </div>
                    <div class="col-md-2 col-3">
                        <label class="form-label">State</label>
                        <input name="current_state" class="form-control" value="{{ c['current_state'] or '' }}">
                    </div>
                    <div class="col-md-2 col-3">
                        <label class="form-label">ZIP</label>
                        <input name="current_zip" class="form-control" value="{{ c['current_zip'] or '' }}">
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Last Contacted</label>
                        <input name="last_contacted" type="date" class="form-control"
                               value="{{ c['last_contacted'] or '' }}">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Next Follow Up (Date)</label>
                        <input name="next_follow_up" type="date" class="form-control"
                               value="{{ c['next_follow_up'] or '' }}">
                    </div>

                    <div class="col-md-2">
                        <label class="form-label">Follow Up Hour</label>
                        <select name="next_follow_up_hour" class="form-select">
                            <option value="">HH</option>
                            {% for h in range(1,13) %}
                                <option value="{{ h }}" {% if next_time_hour == h %}selected{% endif %}>{{ h }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div class="col-md-2">
                        <label class="form-label">Follow Up Minute</label>
                        <select name="next_follow_up_minute" class="form-select">
                            <option value="">MM</option>
                            {% for m in ["00", "15", "30", "45"] %}
                                <option value="{{ m }}" {% if next_time_minute == m %}selected{% endif %}>{{ m }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div class="col-md-2">
                        <label class="form-label">AM / PM</label>
                        <select name="next_follow_up_ampm" class="form-select">
                            <option value="">AM / PM</option>
                            <option value="AM" {% if next_time_ampm == "AM" %}selected{% endif %}>AM</option>
                            <option value="PM" {% if next_time_ampm == "PM" %}selected{% endif %}>PM</option>
                        </select>
                    </div>

                    <div class="col-12">
                        <label class="form-label">Notes</label>
                        <textarea name="notes" class="form-control" rows="3">{{ c['notes'] or '' }}</textarea>
                    </div>
                </div>
                <button class="btn btn-primary mt-3" type="submit">Save Changes</button>
                <a href="{{ url_for('contacts') }}" class="btn btn-secondary mt-3">Cancel</a>
            </form>
        </div>
    </div>

    <!-- Engagement Log -->
    <div class="card card-engagement">
        <div class="card-header">
            Engagement Log
        </div>
        <div class="card-body bg-white">
            <form method="post" action="{{ url_for('add_interaction', contact_id=c['id']) }}">
                <div class="row g-3 align-items-end">
                    <div class="col-md-3">
                        <label class="form-label">Type</label>
                        <select name="kind" class="form-select" required>
                            <option value="Call">Phone Call</option>
                            <option value="Text">Text Message</option>
                            <option value="Email">Email</option>
                            <option value="Meeting">Meeting</option>
                            <option value="Other">Other</option>
                        </select>
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Date</label>
                        <input name="happened_at" type="date" class="form-control" value="{{ today }}">
                    </div>
                    <div class="col-md-2">
                        <label class="form-label">Time (Optional)</label>
                        <select name="time_hour" class="form-select">
                            <option value="">Hour</option>
                            {% for h in range(1,13) %}
                                <option value="{{ h }}">{{ h }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div class="col-md-2">
                        <label class="form-label">&nbsp;</label>
                        <select name="time_minute" class="form-select">
                            <option value="">Minute</option>
                            {% for m in ["00", "15", "30", "45"] %}
                                <option value="{{ m }}">{{ m }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div class="col-md-2">
                        <label class="form-label">&nbsp;</label>
                        <select name="time_ampm" class="form-select">
                            <option value="">AM / PM</option>
                            <option value="AM">AM</option>
                            <option value="PM">PM</option>
                        </select>
                    </div>
                    <div class="col-12">
                        <label class="form-label">Notes</label>
                        <input name="notes" class="form-control" placeholder="Summary of the conversation or message">
                    </div>
                    <div class="col-12">
                        <button class="btn btn-outline-primary mt-2" type="submit">Save Interaction</button>
                    </div>
                </div>
            </form>
            
            {% if c['archived_at'] %}
              <div class="alert alert-warning d-flex justify-content-between align-items-center">
                <div>
                  <strong>This contact is archived.</strong>
                  It is excluded from dashboards, active lists, follow-ups, and task defaults.
                </div>
                <form method="post" action="{{ url_for('unarchive_contact', contact_id=c['id']) }}" class="mb-0">
                  <button type="submit" class="btn btn-sm btn-success">Unarchive</button>
                </form>
              </div>
            {% endif %}

            <hr>

            {% if interactions and interactions|length > 0 %}
                <div class="table-responsive">
                    <table class="table table-sm table-striped mb-0">
                        <thead class="table-light">
                            <tr>
                                <th>Date</th>
                                <th>Time</th>
                                <th>Type</th>
                                <th>Notes</th>
                                <th style="width: 80px;">Actions</th>
                            </tr>
                        </thead>
                        <tbody>
                        {% for i in interactions %}
                            <tr>
                                <td>{{ i["happened_at"] or "" }}</td>
                                <td>{{ i["time_of_day"] or "" }}</td>
                                <td>{{ i["kind"] }}</td>
                                <td>{{ i["notes"] or "" }}</td>
                                <td>
                                    <a href="{{ url_for('delete_interaction', interaction_id=i['id']) }}"
                                       class="btn btn-sm btn-outline-danger"
                                       onclick="return confirm('Delete this interaction?');">
                                        Delete
                                    </a>
                                </td>
                            </tr>
                        {% endfor %}
                        </tbody>
                    </table>
                </div>
            {% else %}
                <p class="mb-0 text-muted">No interactions logged yet.</p>
            {% endif %}
        </div>
    </div>
    <!-- Associated Contacts -->
    <div class="card mt-4">
        <div class="card-header">
            Associated Contacts
        </div>
        <div class="card-body bg-white">

            <!-- Add associated contact form -->
            <form method="post" action="{{ url_for('add_related', contact_id=c['id']) }}">
                <div class="row g-3 align-items-end">
                    <div class="col-md-3">
                        <label class="form-label">Name *</label>
                        <input name="related_name" class="form-control" required>
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Relationship</label>
                        <input name="relationship" class="form-control" placeholder="Spouse, brother, partner">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Email</label>
                        <input name="related_email" type="email" class="form-control">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label">Phone</label>
                        <input name="related_phone" class="form-control">
                    </div>
                    <div class="col-12">
                        <label class="form-label">Notes</label>
                        <input name="related_notes" class="form-control" placeholder="Any helpful context">
                    </div>
                    <div class="col-12">
                        <button class="btn btn-outline-primary mt-2" type="submit">
                            Add Associated Contact
                        </button>
                    </div>
                </div>
            </form>

            <hr>

            {% if related_contacts and related_contacts|length > 0 %}
                <div class="table-responsive">
                    <table class="table table-sm table-striped mb-0">
                        <thead class="table-light">
                            <tr>
                                <th>Name</th>
                                <th>Relationship</th>
                                <th>Email</th>
                                <th>Phone</th>
                                <th>Notes</th>
                                <th style="width: 80px;">Actions</th>
                            </tr>
                        </thead>
                        <tbody>
                        {% for r in related_contacts %}
                            <tr>
                                <td>{{ r["related_name"] }}</td>
                                <td>{{ r["relationship"] or "" }}</td>
                                <td>{{ r["email"] or "" }}</td>
                                <td>{{ r["phone"] or "" }}</td>
                                <td>{{ r["notes"] or "" }}</td>
                                <td>
                                    <a href="{{ url_for('delete_related', related_id=r['id']) }}"
                                       class="btn btn-sm btn-outline-danger"
                                       onclick="return confirm('Delete this associated contact?');">
                                        Delete
                                    </a>
                                </td>
                            </tr>
                        {% endfor %}
                        </tbody>
                    </table>
                </div>
            {% else %}
                <p class="mb-0 text-muted">No associated contacts yet.</p>
            {% endif %}
        </div>
    </div>
</div>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""

BUYER_TEMPLATE = """
<!doctype html>
<html>
<head>
    <title>Ulysses CRM - Buyer Profile</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link
      href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css"
      rel="stylesheet"
    >
    <style>
      body {
        background-color: #6eb8f9;
      }
      .card-edit {
        border-top: 4px solid #0d6efd;
      }
      .card-edit .card-header {
        background-color: rgba(13, 110, 253, 0.08);
        font-weight: 600;
      }
    </style>
</head>
<body>

<nav class="navbar navbar-expand-md navbar-light bg-white shadow-sm border-bottom sticky-top">
  <div class="container-fluid py-2" style="font-size: 0.9rem;">
    <a href="{{ url_for('dashboard') }}" class="navbar-brand d-flex align-items-center text-dark">
      <img
        src="{{ url_for('static', filename='ulysses-logo.svg') }}"
        alt="Ulysses CRM"
        style="height: 50px;"
        class="me-2"
      >
    </a>

    <button class="navbar-toggler" type="button"
            data-bs-toggle="collapse"
            data-bs-target="#mainNav"
            aria-controls="mainNav"
            aria-expanded="false"
            aria-label="Toggle navigation">
      <span class="navbar-toggler-icon"></span>
    </button>

    <div class="collapse navbar-collapse" id="mainNav">
      <ul class="navbar-nav ms-0 ms-md-2">
        <li class="nav-item">
          <a href="{{ url_for('dashboard') }}"
             class="nav-link {% if active_page == 'dashboard' %}fw-semibold{% endif %}">
            Dashboard
          </a>
        </li>
        <li class="nav-item">
          <a href="{{ url_for('contacts') }}"
             class="nav-link {% if active_page == 'contacts' %}fw-semibold{% endif %}">
            Contacts
          </a>
        </li>
        <li class="nav-item">
          <a href="{{ url_for('followups') }}"
             class="nav-link {% if active_page == 'followups' %}fw-semibold{% endif %}">
            Follow Up Dashboard
          </a>
        </li>
        <li class="nav-item">
          <a href="{{ url_for('followups_ics') }}"
             class="nav-link"
             target="_blank">
            Calendar Feed
          </a>
        </li>
      </ul>
    </div>
  </div>
</nav>

<div class="container py-4">

    <div class="mb-3">
        <h2 class="mb-0">Buyer Profile</h2>
        <div class="text-muted">
            {{ contact_name }}
            {% if contact_email %} · {{ contact_email }}{% endif %}
            {% if contact_phone %} · {{ contact_phone }}{% endif %}
        </div>
    </div>

    <div class="card card-edit">
        <div class="card-header">
            Buyer Details
        </div>
        <div class="card-body bg-white">
            <form method="post">
                <div class="row g-3">

                    <div class="col-md-4">
                        <label class="form-label">Property Type</label>
                        <select name="property_type" class="form-select">
                            <option value="">Select...</option>
                            <option value="Residential"
                              {% if bp and bp['property_type'] == 'Residential' %}selected{% endif %}>
                              Residential
                            </option>
                            <option value="Commercial"
                              {% if bp and bp['property_type'] == 'Commercial' %}selected{% endif %}>
                              Commercial
                            </option>
                        </select>
                    </div>

                    <div class="col-md-4">
                        <label class="form-label">Timeframe</label>
                        <input name="timeframe" class="form-control"
                               placeholder="Next 3 months"
                               value="{{ bp['timeframe'] if bp else '' }}">
                    </div>

                    <div class="col-md-4">
                        <label class="form-label">Pre-Approval Status</label>
                        <input name="preapproval_status" class="form-control"
                               placeholder="Pre-approved, needs lender, etc."
                               value="{{ bp['preapproval_status'] if bp else '' }}">
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Min Price</label>
                        <input name="min_price" type="number" class="form-control"
                               value="{{ bp['min_price'] if bp and bp['min_price'] is not none else '' }}">
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Max Price</label>
                        <input name="max_price" type="number" class="form-control"
                               value="{{ bp['max_price'] if bp and bp['max_price'] is not none else '' }}">
                    </div>

                    <div class="col-12">
                        <label class="form-label">Preferred Areas</label>
                        <input name="areas" class="form-control"
                               placeholder="Keyport, Hazlet, Netflix zone"
                               value="{{ bp['areas'] if bp else '' }}">
                    </div>

                    <div class="col-12">
                        <label class="form-label">Property Types</label>
                        <input name="property_types" class="form-control"
                               placeholder="Single family, condo, mixed-use, etc."
                               value="{{ bp['property_types'] if bp else '' }}">
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Lender Name</label>
                        <input name="lender_name" class="form-control"
                               value="{{ bp['lender_name'] if bp else '' }}">
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Lender Email</label>
                        <input name="buyer_lender_email" class="form-control"
                               value="{{ bp['buyer_lender_email'] if bp else '' }}">
                    </div>

                    <div class="col-md-3">
                        <label class="form-label">Lender Phone</label>
                        <input name="buyer_lender_phone" class="form-control"
                               value="{{ bp['buyer_lender_phone'] if bp else '' }}">
                    </div>

                    <div class="col-12">
                        <div class="form-check">
                            <input class="form-check-input"
                                   type="checkbox"
                                   name="buyer_lender_referred"
                                   id="buyer_lender_referred"
                                   {% if bp and bp['buyer_lender_referred'] %}checked{% endif %}>
                            <label class="form-check-label" for="buyer_lender_referred">
                                Lender referred by me
                            </label>
                        </div>
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Referral Source</label>
                        <input name="referral_source" class="form-control"
                               placeholder="Who sent them to you?"
                               value="{{ bp['referral_source'] if bp else '' }}">
                    </div>

                    <div class="col-12">
                        <label class="form-label">Notes</label>
                        <textarea name="notes" class="form-control" rows="3"
                                  placeholder="Motivation, non-negotiables, etc.">{{ bp['notes'] if bp else '' }}</textarea>
                    </div>

                    <div class="col-12 mt-3">
                        <h6 class="fw-bold mb-2">Required Buyer Documents Checklist</h6>

                        <div class="form-check">
                            <input
                              class="form-check-input"
                              type="checkbox"
                              name="cis_signed"
                              id="cis_signed"
                              {% if bp and bp['cis_signed'] %}checked{% endif %}
                            >
                            <label class="form-check-label" for="cis_signed">
                                Consumer Information Statement signed?
                            </label>
                        </div>

                        <div class="form-check">
                            <input
                              class="form-check-input"
                              type="checkbox"
                              name="buyer_agreement_signed"
                              id="buyer_agreement_signed"
                              {% if bp and bp['buyer_agreement_signed'] %}checked{% endif %}
                            >
                            <label class="form-check-label" for="buyer_agreement_signed">
                                Buyer's Agency Agreement signed?
                            </label>
                        </div>

                        <div class="form-check">
                            <input
                              class="form-check-input"
                              type="checkbox"
                              name="wire_fraud_notice_signed"
                              id="wire_fraud_notice_signed"
                              {% if bp and bp['wire_fraud_notice_signed'] %}checked{% endif %}
                            >
                            <label class="form-check-label" for="wire_fraud_notice_signed">
                                Wire Fraud Notice signed?
                            </label>
                        </div>

                        <div class="form-check">
                            <input
                              class="form-check-input"
                              type="checkbox"
                              name="dual_agency_consent_signed"
                              id="dual_agency_consent_signed"
                              {% if bp and bp['dual_agency_consent_signed'] %}checked{% endif %}
                            >
                            <label class="form-check-label" for="dual_agency_consent_signed">
                                Informed Consent to Dual Agency signed?
                            </label>
                        </div>
                    </div>

                    <div class="col-12 mt-4">
                        <h6 class="fw-bold mb-2">Professionals</h6>
                    </div>

                    <div class="col-md-4">
                        <label class="form-label">Attorney Name</label>
                        <input name="buyer_attorney_name" class="form-control"
                               value="{{ bp['buyer_attorney_name'] if bp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Attorney Email</label>
                        <input name="buyer_attorney_email" class="form-control"
                               value="{{ bp['buyer_attorney_email'] if bp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Attorney Phone</label>
                        <input name="buyer_attorney_phone" class="form-control"
                               value="{{ bp['buyer_attorney_phone'] if bp else '' }}">
                    </div>
                    <div class="col-12">
                        <div class="form-check">
                            <input class="form-check-input"
                                   type="checkbox"
                                   name="buyer_attorney_referred"
                                   id="buyer_attorney_referred"
                                   {% if bp and bp['buyer_attorney_referred'] %}checked{% endif %}>
                            <label class="form-check-label" for="buyer_attorney_referred">
                                Attorney referred by me
                            </label>
                        </div>
                    </div>

                    <div class="col-md-4">
                        <label class="form-label">Home Inspector Name</label>
                        <input name="buyer_inspector_name" class="form-control"
                               value="{{ bp['buyer_inspector_name'] if bp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Home Inspector Email</label>
                        <input name="buyer_inspector_email" class="form-control"
                               value="{{ bp['buyer_inspector_email'] if bp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Home Inspector Phone</label>
                        <input name="buyer_inspector_phone" class="form-control"
                               value="{{ bp['buyer_inspector_phone'] if bp else '' }}">
                    </div>
                    <div class="col-12">
                        <div class="form-check">
                            <input class="form-check-input"
                                   type="checkbox"
                                   name="buyer_inspector_referred"
                                   id="buyer_inspector_referred"
                                   {% if bp and bp['buyer_inspector_referred'] %}checked{% endif %}>
                            <label class="form-check-label" for="buyer_inspector_referred">
                                Home inspector referred by me
                            </label>
                        </div>
                    </div>

                    <div class="col-12">
                        <label class="form-label">Other Professionals</label>
                        <textarea name="other_professionals"
                                  class="form-control"
                                  rows="2"
                                  placeholder="Title company, contractor, etc.">{{ bp['other_professionals'] if bp else '' }}</textarea>
                    </div>

                </div>
                <button class="btn btn-primary mt-3" type="submit">Save Buyer Profile</button>
                <a href="{{ url_for('edit_contact', contact_id=contact_id) }}" class="btn btn-secondary mt-3">
                    Back to Contact
                </a>
            </form>
        </div>
    </div>

</div>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""

SELLER_TEMPLATE = """
<!doctype html>
<html>
<head>
    <title>Ulysses CRM - Seller Profile</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link
      href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css"
      rel="stylesheet"
    >
    <style>
      body {
        background-color: #6eb8f9;
      }
      .card-edit {
        border-top: 4px solid #0d6efd;
      }
      .card-edit .card-header {
        background-color: rgba(13, 110, 253, 0.08);
        font-weight: 600;
      }
    </style>
</head>
<body>

<nav class="navbar navbar-expand-md navbar-light bg-white shadow-sm border-bottom sticky-top">
  <div class="container-fluid py-2" style="font-size: 0.9rem;">
    <a href="{{ url_for('dashboard') }}" class="navbar-brand d-flex align-items-center text-dark">
      <img
        src="{{ url_for('static', filename='ulysses-logo.svg') }}"
        alt="Ulysses CRM"
        style="height: 50px;"
        class="me-2"
      >
    </a>

    <button class="navbar-toggler" type="button"
            data-bs-toggle="collapse"
            data-bs-target="#mainNav"
            aria-controls="mainNav"
            aria-expanded="false"
            aria-label="Toggle navigation">
      <span class="navbar-toggler-icon"></span>
    </button>

    <div class="collapse navbar-collapse" id="mainNav">
      <ul class="navbar-nav ms-0 ms-md-2">
        <li class="nav-item">
          <a href="{{ url_for('dashboard') }}"
             class="nav-link {% if active_page == 'dashboard' %}fw-semibold{% endif %}">
            Dashboard
          </a>
        </li>
        <li class="nav-item">
          <a href="{{ url_for('contacts') }}"
             class="nav-link {% if active_page == 'contacts' %}fw-semibold{% endif %}">
            Contacts
          </a>
        </li>
        <li class="nav-item">
          <a href="{{ url_for('followups') }}"
             class="nav-link {% if active_page == 'followups' %}fw-semibold{% endif %}">
            Follow Up Dashboard
          </a>
        </li>
        <li class="nav-item">
          <a href="{{ url_for('followups_ics') }}"
             class="nav-link"
             target="_blank">
            Calendar Feed
          </a>
        </li>
      </ul>
    </div>
  </div>
</nav>

<div class="container py-4">

    <div class="mb-3">
        <h2 class="mb-0">Seller Profile</h2>
        <div class="text-muted">
            {{ contact_name }}
            {% if contact_email %} · {{ contact_email }}{% endif %}
            {% if contact_phone %} · {{ contact_phone }}{% endif %}
        </div>
    </div>

    <div class="card card-edit">
        <div class="card-header">
            Seller Details
        </div>
        <div class="card-body bg-white">
            <form method="post">
                <div class="row g-3">

                    <div class="col-md-4">
                        <label class="form-label">Property Type</label>
                        <select name="property_type" class="form-select">
                            <option value="">Select...</option>
                            <option value="Residential"
                              {% if sp and sp['property_type'] == 'Residential' %}selected{% endif %}>
                              Residential
                            </option>
                            <option value="Commercial"
                              {% if sp and sp['property_type'] == 'Commercial' %}selected{% endif %}>
                              Commercial
                            </option>
                        </select>
                    </div>

                    <div class="col-md-4">
                        <label class="form-label">Timeframe</label>
                        <input name="timeframe" class="form-control"
                               placeholder="Next 3-6 months"
                               value="{{ sp['timeframe'] if sp else '' }}">
                    </div>

                    <div class="col-md-4">
                        <label class="form-label">Motivation</label>
                        <input name="motivation" class="form-control"
                               placeholder="Downsizing, relocating, estate, etc."
                               value="{{ sp['motivation'] if sp else '' }}">
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Estimated Price</label>
                        <input name="estimated_price" type="number" class="form-control"
                               value="{{ sp['estimated_price'] if sp and sp['estimated_price'] is not none else '' }}">
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Property Address</label>
                        <input name="property_address" class="form-control"
                               placeholder="123 Main St, Keyport NJ"
                               value="{{ sp['property_address'] if sp else '' }}">
                    </div>

                    <div class="col-12">
                        <label class="form-label">Condition / Notes</label>
                        <textarea name="condition_notes" class="form-control" rows="3"
                                  placeholder="Repairs, updates, known issues, etc.">{{ sp['condition_notes'] if sp else '' }}</textarea>
                    </div>

                    <div class="col-md-6">
                        <label class="form-label">Referral Source</label>
                        <input name="referral_source" class="form-control"
                               placeholder="Who sent them to you?"
                               value="{{ sp['referral_source'] if sp else '' }}">
                    </div>

                    <div class="col-12">
                        <label class="form-label">Additional Notes</label>
                        <textarea name="notes" class="form-control" rows="3">{{ sp['notes'] if sp else '' }}</textarea>
                    </div>

                    <div class="col-12 mt-4">
                        <h6 class="fw-bold mb-2">Professionals</h6>
                    </div>

                    <div class="col-md-4">
                        <label class="form-label">Attorney Name</label>
                        <input name="seller_attorney_name" class="form-control"
                               value="{{ sp['seller_attorney_name'] if sp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Attorney Email</label>
                        <input name="seller_attorney_email" class="form-control"
                               value="{{ sp['seller_attorney_email'] if sp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Attorney Phone</label>
                        <input name="seller_attorney_phone" class="form-control"
                               value="{{ sp['seller_attorney_phone'] if sp else '' }}">
                    </div>
                    <div class="col-12">
                        <div class="form-check">
                            <input class="form-check-input"
                                   type="checkbox"
                                   name="seller_attorney_referred"
                                   id="seller_attorney_referred"
                                   {% if sp and sp['seller_attorney_referred'] %}checked{% endif %}>
                            <label class="form-check-label" for="seller_attorney_referred">
                                Attorney referred by me
                            </label>
                        </div>
                    </div>

                    <div class="col-md-4">
                        <label class="form-label">Lender Name</label>
                        <input name="seller_lender_name" class="form-control"
                               value="{{ sp['seller_lender_name'] if sp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Lender Email</label>
                        <input name="seller_lender_email" class="form-control"
                               value="{{ sp['seller_lender_email'] if sp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Lender Phone</label>
                        <input name="seller_lender_phone" class="form-control"
                               value="{{ sp['seller_lender_phone'] if sp else '' }}">
                    </div>
                    <div class="col-12">
                        <div class="form-check">
                            <input class="form-check-input"
                                   type="checkbox"
                                   name="seller_lender_referred"
                                   id="seller_lender_referred"
                                   {% if sp and sp['seller_lender_referred'] %}checked{% endif %}>
                            <label class="form-check-label" for="seller_lender_referred">
                                Lender referred by me
                            </label>
                        </div>
                    </div>

                    <div class="col-md-4">
                        <label class="form-label">Home Inspector Name</label>
                        <input name="seller_inspector_name" class="form-control"
                               value="{{ sp['seller_inspector_name'] if sp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Home Inspector Email</label>
                        <input name="seller_inspector_email" class="form-control"
                               value="{{ sp['seller_inspector_email'] if sp else '' }}">
                    </div>
                    <div class="col-md-4">
                        <label class="form-label">Home Inspector Phone</label>
                        <input name="seller_inspector_phone" class="form-control"
                               value="{{ sp['seller_inspector_phone'] if sp else '' }}">
                    </div>
                    <div class="col-12">
                        <div class="form-check">
                            <input class="form-check-input"
                                   type="checkbox"
                                   name="seller_inspector_referred"
                                   id="seller_inspector_referred"
                                   {% if sp and sp['seller_inspector_referred'] %}checked{% endif %}>
                            <label class="form-check-label" for="seller_inspector_referred">
                                Home inspector referred by me
                            </label>
                        </div>
                    </div>

                    <div class="col-12">
                        <label class="form-label">Other Professionals</label>
                        <textarea name="other_professionals"
                                  class="form-control"
                                  rows="2"
                                  placeholder="Title company, contractor, etc.">{{ sp['other_professionals'] if sp else '' }}</textarea>
                    </div>

                </div>
                <button class="btn btn-primary mt-3" type="submit">Save Seller Profile</button>
                <a href="{{ url_for('edit_contact', contact_id=contact_id) }}" class="btn btn-secondary mt-3">
                    Back to Contact
                </a>
            </form>
        </div>
    </div>

</div>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""

FOLLOWUPS_TEMPLATE = """
<!doctype html>
<html>
<head>
    <title>Ulysses CRM - Follow Ups</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link
      href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css"
      rel="stylesheet"
    >
    <style>
      body {
        background-color: #6eb8f9;
      }
      .card-followups .card-header {
        font-weight: 600;
      }
      @media (max-width: 576px) {
        .nav-pipe {
          display: none;
        }
      }
    </style>
</head>
<body>

<nav class="navbar navbar-expand-md navbar-light bg-white shadow-sm border-bottom sticky-top">
  <div class="container-fluid py-2" style="font-size: 0.9rem;">
    
    <!-- Logo -->
    <a href="{{ url_for('dashboard') }}" class="navbar-brand d-flex align-items-center text-dark">
      <img
        src="{{ url_for('static', filename='ulysses-logo.svg') }}"
        alt="Ulysses CRM"
        style="height: 50px;"
        class="me-2"
      >
    </a>

    <!-- Hamburger button -->
    <button class="navbar-toggler" type="button"
            data-bs-toggle="collapse"
            data-bs-target="#mainNav"
            aria-controls="mainNav"
            aria-expanded="false"
            aria-label="Toggle navigation">
      <span class="navbar-toggler-icon"></span>
    </button>

    <!-- Collapsible nav links -->
    <div class="collapse navbar-collapse" id="mainNav">
      <ul class="navbar-nav ms-0 ms-md-2">

        <li class="nav-item">
          <a href="{{ url_for('dashboard') }}"
             class="nav-link {% if active_page == 'dashboard' %}fw-semibold{% endif %}">
            Dashboard
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('contacts') }}"
             class="nav-link {% if active_page == 'contacts' %}fw-semibold{% endif %}">
            Contacts
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('followups') }}"
             class="nav-link {% if active_page == 'followups' %}fw-semibold{% endif %}">
            Follow Up Dashboard
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('followups_ics') }}"
             class="nav-link"
             target="_blank">
            Calendar Feed
          </a>
        </li>

      </ul>
    </div>
  </div>
</nav>

<div class="container py-4">

    <h2 class="mb-1">Follow Up Dashboard</h2>
    <p class="text-muted">Today: {{ today }}</p>

    {% macro followup_table(rows) %}
        {% if rows and rows|length > 0 %}
            <div class="table-responsive">
                <table class="table table-sm table-striped mb-0">
                    <thead class="table-light">
                        <tr>
                            <th>Name</th>
                            <th>Date</th>
                            <th>Time</th>
                            <th>Stage</th>
                            <th>Priority</th>
                            <th>Area</th>
                            <th style="width: 140px;">Actions</th>
                        </tr>
                    </thead>
                    <tbody>
                    {% for c in rows %}
                      <tr>
                        <td>
                          <a href="{{ url_for('edit_contact', contact_id=c['contact_id']) }}">
                            {% if c["first_name"] or c["last_name"] %}
                              {{ (c["first_name"] or "") ~ (" " if c["first_name"] and c["last_name"] else "") ~ (c["last_name"] or "") }}
                            {% else %}
                              {{ c["name"] or "Unnamed Contact" }}
                            {% endif %}
                          </a>
                        </td>
                      
                        <td>
                          {{ c["follow_up_due_at"] }}
                        </td>
                      
                        <td style="min-width: 320px;">
                          {% set ctx = c["notes"] or c["outcome"] or c["summary_clean"] %}
                          {% if ctx %}
                            <div class="small">{{ ctx }}</div>
                          {% else %}
                            <span class="text-muted small">No context yet</span>
                          {% endif %}
                        </td>
                      
                        <td>
                          <a href="{{ url_for('edit_engagement', engagement_id=c['engagement_id'], next=request.path) }}"
                             class="btn btn-sm btn-outline-primary">
                            Open
                          </a>
                        </td>
                      </tr>
                    {% endfor %}
                    </tbody>
                </table>
            </div>
        {% else %}
            <p class="mb-0 text-muted">Nothing here.</p>
        {% endif %}
    {% endmacro %}

    <!-- Overdue -->
    <div class="card card-followups mb-4">
        <div class="card-header bg-danger text-white">
            Overdue Follow Ups
        </div>
        <div class="card-body bg-white">
            {{ followup_table(overdue) }}
        </div>
    </div>

    <!-- Today -->
    <div class="card card-followups mb-4">
        <div class="card-header bg-warning">
            Today
        </div>
        <div class="card-body bg-white">
            {{ followup_table(today_list) }}
        </div>
    </div>

    <!-- Upcoming -->
    <div class="card card-followups mb-4">
        <div class="card-header bg-success text-white">
            Upcoming
        </div>
        <div class="card-body bg-white">
            {{ followup_table(upcoming) }}
        </div>
    </div>
</div>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""

DASHBOARD_TEMPLATE = """
<!doctype html>
<html>
<head>
    <title>Ulysses CRM - Dashboard</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link
      href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css"
      rel="stylesheet"
    >
    <style>
      body {
        background-color: #6eb8f9;
      }
      .card-followups .card-header {
        font-weight: 600;
      }
    </style>
</head>
<body>

<nav class="navbar navbar-expand-md navbar-light bg-white shadow-sm border-bottom sticky-top">
  <div class="container-fluid py-2" style="font-size: 0.9rem;">
    
    <!-- Logo -->
    <a href="{{ url_for('dashboard') }}" class="navbar-brand d-flex align-items-center text-dark">
      <img
        src="{{ url_for('static', filename='ulysses-logo.svg') }}"
        alt="Ulysses CRM"
        style="height: 50px;"
        class="me-2"
      >
    </a>

    <!-- Hamburger button -->
    <button class="navbar-toggler" type="button"
            data-bs-toggle="collapse"
            data-bs-target="#mainNav"
            aria-controls="mainNav"
            aria-expanded="false"
            aria-label="Toggle navigation">
      <span class="navbar-toggler-icon"></span>
    </button>

    <!-- Collapsible nav links -->
    <div class="collapse navbar-collapse" id="mainNav">
      <ul class="navbar-nav ms-0 ms-md-2">

        <li class="nav-item">
          <a href="{{ url_for('dashboard') }}"
             class="nav-link {% if active_page == 'dashboard' %}fw-semibold{% endif %}">
            Dashboard
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('contacts') }}"
             class="nav-link {% if active_page == 'contacts' %}fw-semibold{% endif %}">
            Contacts
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('followups') }}"
             class="nav-link {% if active_page == 'followups' %}fw-semibold{% endif %}">
            Follow Up Dashboard
          </a>
        </li>

        <li class="nav-item">
          <a href="{{ url_for('followups_ics') }}"
             class="nav-link"
             target="_blank">
            Calendar Feed
          </a>
        </li>

      </ul>
    </div>
  </div>
</nav>

<div class="container py-4">

    <h2 class="mb-1">Dashboard</h2>
    <p class="text-muted">Today: {{ today }}</p>

    <!-- Summary cards -->
    <div class="row g-3 mb-4">
        <div class="col-md-3 col-6">
            <div class="card text-center">
                <div class="card-body">
                    <div class="text-muted small">Overdue Follow Ups</div>
                    <div class="fs-4 fw-bold">{{ overdue|length }}</div>
                </div>
            </div>
        </div>
        <div class="col-md-3 col-6">
            <div class="card text-center">
                <div class="card-body">
                    <div class="text-muted small">Today</div>
                    <div class="fs-4 fw-bold">{{ today_list|length }}</div>
                </div>
            </div>
        </div>
        <div class="col-md-3 col-6">
            <div class="card text-center">
                <div class="card-body">
                    <div class="text-muted small">Upcoming</div>
                    <div class="fs-4 fw-bold">{{ upcoming|length }}</div>
                </div>
            </div>
        </div>
        <div class="col-md-3 col-6">
            <div class="card text-center">
                <div class="card-body">
                    <div class="text-muted small">Total Contacts</div>
                    <div class="fs-4 fw-bold">{{ total_contacts }}</div>
                </div>
            </div>
        </div>
    </div>

    {% macro followup_table(rows) %}
        {% if rows and rows|length > 0 %}
            <div class="table-responsive">
                <table class="table table-sm table-striped mb-0">
                    <thead class="table-light">
                        <tr>
                            <th>Name</th>
                            <th>Date</th>
                            <th>Time</th>
                            <th>Stage</th>
                            <th>Priority</th>
                            <th>Area</th>
                            <th style="width: 140px;">Actions</th>
                        </tr>
                    </thead>
                    <tbody>
                    {% for c in rows %}
                        <tr>
                            <td>
                                <a href="{{ url_for('edit_contact', contact_id=c['id']) }}">
                                    {% if c["first_name"] or c["last_name"] %}
                                        {{ (c["first_name"] or "") ~ (" " if c["first_name"] and c["last_name"] else "") ~ (c["last_name"] or "") }}
                                    {% else %}
                                        {{ c["name"] }}
                                    {% endif %}
                                </a>
                            </td>
                            <td>{{ c["next_follow_up"] or "" }}</td>
                            <td>{{ c["next_follow_up_time"] or "" }}</td>
                            <td>{{ c["pipeline_stage"] or "" }}</td>
                            <td>{{ c["priority"] or "" }}</td>
                            <td>{{ c["target_area"] or "" }}</td>
                            <td>
                                <a href="{{ url_for('edit_contact', contact_id=c['id']) }}"
                                   class="btn btn-sm btn-outline-primary">
                                   Open
                                </a>
                            </td>
                        </tr>
                    {% endfor %}
                    </tbody>
                </table>
            </div>
        {% else %}
            <p class="mb-0 text-muted">Nothing here.</p>
        {% endif %}
    {% endmacro %}

    <!-- Overdue -->
    <div class="card card-followups mb-4">
        <div class="card-header bg-danger text-white">
            Overdue Follow Ups
        </div>
        <div class="card-body bg-white">
            {{ followup_table(overdue) }}
        </div>
    </div>

    <!-- Today -->
    <div class="card card-followups mb-4">
        <div class="card-header bg-warning">
            Today
        </div>
        <div class="card-body bg-white">
            {{ followup_table(today_list) }}
        </div>
    </div>

    <!-- Upcoming -->
    <div class="card card-followups mb-4">
        <div class="card-header bg-success text-white">
            Upcoming
        </div>
        <div class="card-body bg-white">
            {{ followup_table(upcoming) }}
        </div>
    </div>
</div>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""

LOGIN_TEMPLATE = """
<!doctype html>
<html lang="en">
<head>
  <title>Ulysses CRM - Login</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">

  <link
    href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css"
    rel="stylesheet">

  <link rel="stylesheet" href="/static/css/style.css">
  <link rel="privacy-policy" href="/privacy">
  <link rel="terms-of-service" href="/terms">

</head>

<body class="app-bg">
<div class="login-version">
  v{{ APP_VERSION }}
</div>
  <div class="login-wrap">
    <div class="card login-card">
      <div class="login-card-header">
        <img
          src="/static/ulysses-logo.svg"
          alt="Ulysses CRM"
          class="login-logo"
        >
        <p class="login-subtitle">Secure CRM for Real Estate Professionals</p>
      </div>

      <div class="login-card-body">
        {% if error %}
          <div class="alert alert-danger py-2 mb-3">{{ error }}</div>
        {% endif %}

        <form method="post">
          <div class="mb-3">
            <label class="form-label">Username</label>
            <input name="username" class="form-control" autofocus autocomplete="username">
          </div>

          <div class="mb-3">
            <label class="form-label">Password</label>
            <input name="password" type="password" class="form-control" autocomplete="current-password">
          </div>

          <button class="btn btn-primary w-100" type="submit">Sign In</button>

          <div class="legal-links">
            <a href="/privacy">Privacy Policy</a>
            &nbsp;|&nbsp;
            <a href="/terms">Terms of Service</a>
          </div>

          <div class="tiny-note">
            By signing in you agree to the Terms of Service.
          </div>
        </form>
      </div>
    </div>
  </div>
</body>
</html>
"""

LISTING_CHECKLIST_DEFAULTS = [
    ("mls_listing_agreement_signed", "MLS Listing Agreement Signed", 0),
    ("addendum_to_listing_agreement", "Addendum to Listing Agreement", 0),
    ("sellers_disclosure_signed", "Sellers Disclosure Signed", 0),
    ("lead_paint_disclosure", "Lead Paint Signed Disclosure (if applicable)", 0),
    ("input_form_completed", "Input Form Completed", 1),
    ("home_warranty_decision", "Home Warranty (yes or no)", 1),

    ("lockbox", "Lockbox", 1),
    ("suprakey_set_up", "Suprakey Set Up", 1),
    ("sign_on_property", "Sign on Property", 2),

    ("property_brochure_prepared", "Property Brochure Prepared", 2),
    ("feature_sheet", "Feature Sheet", 2),
    ("town_information", "Town Information", 2),

    ("post_on_vbd", "Post on VBD", 2),
    ("social_media", "Social Media", 2),
    ("list_trac", "List Trac", 2),
    ("reverse_prospecting", "Reverse Prospecting", 3),
    ("active_pipe_ecard", "Active Pipe E-Card", 3),
    ("just_listed_postcard", "Just Listed Postcard", 4),

    ("broker_open_house_scheduled", "Broker Open House Scheduled", 5),
    ("public_open_house_1", "Public Open House 1", 7),
    ("public_open_house_2", "Public Open House 2", 14),
    ("public_open_house_3", "Public Open House 3", None),

    ("dash_form", "Dash Form", 8),
]


def ensure_listing_checklist_initialized(user_id: int, contact_id: int) -> None:
    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            "SELECT archived_at FROM contacts WHERE id = %s AND user_id = %s",
            (contact_id, user_id),
        )
        row = cur.fetchone()
        if not row:
            return
        if row["archived_at"] is not None:
            return

        cur.execute(
            "SELECT 1 FROM listing_checklist_items WHERE contact_id = %s LIMIT 1",
            (contact_id,),
        )
        if cur.fetchone():
            return

        today = date.today()
        rows = []
        for item_key, label, offset in LISTING_CHECKLIST_DEFAULTS:
            due = today + timedelta(days=offset) if isinstance(offset, int) else None
            rows.append((contact_id, item_key, label, due))

        cur.executemany(
            """
            INSERT INTO listing_checklist_items (contact_id, item_key, label, due_date)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (contact_id, item_key) DO NOTHING
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()

def get_listing_checklist(user_id: int, contact_id: int):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                lci.id,
                lci.item_key,
                lci.label,
                lci.due_date,
                lci.is_complete
            FROM listing_checklist_items AS lci
            JOIN contacts AS c ON c.id = lci.contact_id
            WHERE lci.contact_id = %s
              AND c.user_id = %s
              AND lci.archived_at IS NULL
            ORDER BY
              CASE WHEN lci.due_date IS NULL THEN 1 ELSE 0 END,
              lci.due_date ASC,
              lci.label ASC
            """,
            (contact_id, user_id),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    total = len(rows)
    complete = sum(1 for row in rows if row["is_complete"])
    return rows, complete, total


BUYER_CHECKLIST_DEFAULTS = [
    ("cis_signed", "Consumer Information Statement Signed", None),
    ("buyer_agreement_signed", "Buyer Agency Agreement Signed", None),
    ("wire_fraud_notice_signed", "Wire Fraud Notice Signed", None),
    ("dual_agency_consent_signed", "Informed Consent to Dual Agency Signed", None),
    ("preapproval_letter_received", "Pre-approval Letter Received", None),
    ("proof_of_funds_received", "Proof of Funds Received (if applicable)", None),
    ("photo_id_received", "Photo ID Received", None),
]


def ensure_buyer_checklist_initialized(user_id: int, contact_id: int) -> None:
    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT c.archived_at
            FROM contacts AS c
            JOIN buyer_profiles AS bp ON bp.contact_id = c.id
            WHERE c.id = %s
              AND c.user_id = %s
            """,
            (contact_id, user_id),
        )
        row = cur.fetchone()

        if not row:
            return

        if row["archived_at"] is not None:
            return

        cur.execute(
            """
            SELECT 1
            FROM buyer_checklist_items
            WHERE contact_id = %s
            LIMIT 1
            """,
            (contact_id,),
        )

        if cur.fetchone():
            return

        rows = [
            (contact_id, item_key, label)
            for item_key, label, _offset in BUYER_CHECKLIST_DEFAULTS
        ]

        cur.executemany(
            """
            INSERT INTO buyer_checklist_items
                (contact_id, item_key, label)
            VALUES (%s, %s, %s)
            ON CONFLICT (contact_id, item_key) DO NOTHING
            """,
            rows,
        )

        conn.commit()
    finally:
        conn.close()


def get_buyer_checklist(user_id: int, contact_id: int):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                bci.id,
                bci.item_key,
                bci.label,
                bci.due_date,
                bci.is_complete
            FROM buyer_checklist_items AS bci
            JOIN contacts AS c ON c.id = bci.contact_id
            WHERE bci.contact_id = %s
              AND c.user_id = %s
              AND bci.archived_at IS NULL
            ORDER BY
              CASE WHEN bci.due_date IS NULL THEN 1 ELSE 0 END,
              bci.due_date ASC,
              bci.label ASC
            """,
            (contact_id, user_id),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    total = len(rows)
    complete = sum(1 for row in rows if row["is_complete"])
    return rows, complete, total


def _ics_escape(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace("\r\n", "\\n").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")

def build_ics_event(title, description, start_dt, tzid="America/New_York", duration_minutes=15, uid=None):
    dtstamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    dtstart = start_dt.strftime("%Y%m%dT%H%M%S")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Ulysses CRM//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{_ics_escape(uid)}",
        f"DTSTAMP:{dtstamp}",
        f"SUMMARY:{_ics_escape(title)}",
    ]

    if description:
        lines.append(f"DESCRIPTION:{_ics_escape(description)}")

    lines.append(f"DTSTART;TZID={tzid}:{dtstart}")
    lines.append(f"DURATION:PT{int(duration_minutes)}M")
    lines.append("STATUS:CONFIRMED")
    lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")

    return "\r\n".join(lines) + "\r\n"


def is_safe_url(target: str) -> bool:
    if not target:
        return False
    ref_url = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target))
    return test_url.scheme in ("http", "https") and ref_url.netloc == test_url.netloc

def _activepipe_payload_from_form(form) -> dict:
    mapping = {
        "ap_status": "status",
        "ap_sms_status": "sms_status",
        "ap_subscribed_at": "subscribed_at",
        "ap_unsubscribed_at": "unsubscribed_at",
        "ap_unsubscribed_reason": "unsubscribed_reason",
        "ap_source": "source",
        "ap_modified_at": "modified_at",
        "ap_latest_interaction": "latest_interaction",
        "ap_buyertype": "buyertype",
        "ap_locations": "locations",
        "ap_propertytype": "propertytype",
        "ap_category": "category",
        "ap_listingtype": "listingtype",
        "ap_minbeds": "minbeds",
        "ap_maxbeds": "maxbeds",
        "ap_minbaths": "minbaths",
        "ap_maxbaths": "maxbaths",
        "ap_minprice": "minprice",
        "ap_maxprice": "maxprice",
        "ap_minparking": "minparking",
        "ap_maxparking": "maxparking",
        "ap_minlandsize": "minlandsize",
        "ap_maxlandsize": "maxlandsize",
        "ap_minbuildingsize": "minbuildingsize",
        "ap_maxbuildingsize": "maxbuildingsize",
        "ap_tags": "tags",
    }
    payload = {}
    for form_key, ap_key in mapping.items():
        val = (form.get(form_key) or "").strip()
        if val:
            payload[ap_key] = val
    return payload


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))

    error = None

    if request.method == "POST":
        email = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""

        conn = None
        try:
            conn = get_db()
            cur = conn.cursor()

            cur.execute(
                """
                SELECT id, email, password_hash, first_name, last_name, role, is_active, email_sync_enabled
                FROM users
                WHERE email = %s AND is_active = TRUE
                LIMIT 1;
                """,
                (email,),
            )
            row = cur.fetchone()

            if row and check_password_hash(row["password_hash"], password):
                login_user(User(row))

                cur.execute(
                    "UPDATE users SET last_login_at = NOW() WHERE id = %s;",
                    (row["id"],),
                )
                conn.commit()

                next_url = request.args.get("next")
                if not next_url or not is_safe_url(next_url):
                    next_url = url_for("dashboard")
                return redirect(next_url)

            error = "Invalid username or password"
        finally:
            if conn:
                conn.close()

    return render_template_string(LOGIN_TEMPLATE, error=error)

@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))

@app.route("/")
@login_required
def dashboard():
    today = date.today()
    today_str = today.isoformat()

    ACTIVE_DAYS = 30
    UPCOMING_DAYS = 14

    # Dashboard paging (Phase 8A tweak)
    DASH_PAGE_SIZE = 20
    
    def _safe_int(v, default=1):
        try:
            n = int(v)
            return n if n >= 1 else default
        except Exception:
            return default
    
    dash_page = _safe_int(request.args.get("page"), 1)
    dash_offset = (dash_page - 1) * DASH_PAGE_SIZE

    def _nf_to_date(nf):
        if not nf:
            return None
        if isinstance(nf, date):
            return nf
        try:
            return date.fromisoformat(str(nf))
        except Exception:
            return None

    conn = get_db()
    cur = conn.cursor()

    # Initialize to avoid any accidental UnboundLocalError if code moves later
    followup_rows = []
    followups_overdue = []
    followups_upcoming = []

    def has_column(table_name, column_name):
        cur.execute(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = %s
              AND column_name = %s
            LIMIT 1
            """,
            (table_name, column_name),
        )
        return cur.fetchone() is not None

    # Tenant isolation requires explicit ownership columns on tenant-owned
    # root tables. Schema drift must fail closed rather than broaden queries.
    required_tenant_columns = (
        ("contacts", "user_id"),
        ("engagements", "user_id"),
    )
    missing_tenant_columns = [
        f"{table_name}.{column_name}"
        for table_name, column_name in required_tenant_columns
        if not has_column(table_name, column_name)
    ]
    if missing_tenant_columns:
        conn.close()
        raise RuntimeError(
            "Dashboard tenant-isolation schema is incomplete: missing "
            + ", ".join(missing_tenant_columns)
        )

    # contact_state is a compatibility/feature column, not a tenant boundary.
    contacts_has_state = has_column("contacts", "contact_state")

    # Total contacts count
    cur.execute(
        "SELECT COUNT(*) AS cnt FROM contacts WHERE user_id = %s",
        (current_user.id,),
    )
    total_contacts = cur.fetchone()["cnt"]

    # Tenant-owned root tables are always explicitly scoped.
    # Buyer/seller profiles inherit ownership through their scoped contact.
    contacts_scope_sql = "c.user_id = %s"
    engagements_scope_sql = "AND e.user_id = %s"
    contacts_state_sql = "AND c.contact_state = 'active'" if contacts_has_state else ""

    contacts_scope_params = (current_user.id,)
    engagements_scope_params = (current_user.id,)

    # Active contacts
    active_sql = f"""
        SELECT
            c.id AS contact_id,
            c.name,
            c.first_name,
            c.last_name,
            c.next_follow_up,
            c.next_follow_up_time,
            c.pipeline_stage,
            c.priority,
            c.target_area,

            le.occurred_at AS last_engagement_at,
            le.engagement_type AS last_engagement_type,
            le.outcome AS last_engagement_outcome,
            le.summary_clean AS last_engagement_summary,

            EXISTS (
                SELECT 1
                FROM buyer_profiles bp
                WHERE bp.contact_id = c.id
            ) AS has_buyer_profile,

            EXISTS (
                SELECT 1
                FROM seller_profiles sp
                WHERE sp.contact_id = c.id
            ) AS has_seller_profile

        FROM contacts c

        LEFT JOIN LATERAL (
            SELECT e.occurred_at, e.engagement_type, e.outcome, e.summary_clean
            FROM engagements e
            WHERE e.contact_id = c.id
            {engagements_scope_sql}
            ORDER BY e.occurred_at DESC NULLS LAST, e.id DESC
            LIMIT 1
        ) le ON TRUE

        WHERE {contacts_scope_sql}
          AND c.archived_at IS NULL
          {contacts_state_sql}
          AND (
              (le.occurred_at IS NOT NULL AND le.occurred_at >= (NOW() - INTERVAL %s))
              OR c.next_follow_up IS NOT NULL
              OR EXISTS (
                  SELECT 1 FROM buyer_profiles bp
                  WHERE bp.contact_id = c.id
              )
              OR EXISTS (
                  SELECT 1 FROM seller_profiles sp
                  WHERE sp.contact_id = c.id
              )
          )

        ORDER BY
          (CASE WHEN c.next_follow_up IS NULL THEN 1 ELSE 0 END),
          c.next_follow_up ASC NULLS LAST,
          le.occurred_at DESC NULLS LAST,
          c.name ASC

        LIMIT %s OFFSET %s
    """

    interval_param = f"{ACTIVE_DAYS} days"

    active_params = []
    active_params += list(contacts_scope_params)

    # lateral engagement scope
    active_params += list(engagements_scope_params)

    # interval and later EXISTS scopes
    active_params += [interval_param]

    active_params += [DASH_PAGE_SIZE + 1, dash_offset]

    cur.execute(active_sql, tuple(active_params))
    active_rows = cur.fetchall()

    # Simple paging flags
    has_prev_active = dash_page > 1
    has_more_active = len(active_rows) > DASH_PAGE_SIZE
    active_rows = active_rows[:DASH_PAGE_SIZE]

    # Trim to the real page size
    active_rows = active_rows[:DASH_PAGE_SIZE]

    # Active reasons badges
    now_dt = datetime.now(get_user_tz())
    active_contacts = []
    for r in active_rows:
        row = dict(r)
        badges = []

        last_at = row.get("last_engagement_at")
        if last_at:
            try:
                delta_days = (now_dt - last_at).days
                if delta_days <= ACTIVE_DAYS:
                    badges.append(f"Engaged {delta_days}d")
            except Exception:
                badges.append("Recent engagement")

        nf_date = _nf_to_date(row.get("next_follow_up"))
        nf_time = (row.get("next_follow_up_time") or "").strip()  # expected "HH:MM" 24h

        if nf_date:
            now_ny = datetime.now(get_user_tz())

            if nf_date < today:
                badges.append("Follow-up overdue")
            elif nf_date == today:
                if nf_time and ":" in nf_time:
                    try:
                        hh, mm = nf_time.split(":")
                        due_dt = datetime(
                            nf_date.year, nf_date.month, nf_date.day,
                            int(hh), int(mm), 0,
                            tzinfo=NY
                        )
                        if due_dt < now_ny:
                            badges.append("Follow-up overdue")
                        else:
                            badges.append("Follow-up today")
                    except Exception:
                        badges.append("Follow-up today")
                else:
                    badges.append("Follow-up today")
            else:
                badges.append("Follow-up scheduled")

        row["active_reasons"] = badges
        active_contacts.append(row)

    # Past Clients
    PAST_CLIENT_LIMIT = 25
    past_clients_sql = f"""
        SELECT
            c.id AS contact_id,
            c.name,
            c.first_name,
            c.last_name,
            c.next_follow_up,
            c.next_follow_up_time,
            c.priority,
            c.target_area,

            le.occurred_at AS last_engagement_at,
            le.engagement_type AS last_engagement_type,
            le.outcome AS last_engagement_outcome,
            le.summary_clean AS last_engagement_summary

        FROM contacts c

        LEFT JOIN LATERAL (
            SELECT e.occurred_at, e.engagement_type, e.outcome, e.summary_clean
            FROM engagements e
            WHERE e.contact_id = c.id
            {engagements_scope_sql}
            ORDER BY e.occurred_at DESC NULLS LAST, e.id DESC
            LIMIT 1
        ) le ON TRUE

        WHERE {contacts_scope_sql}
          AND c.archived_at IS NULL
          {contacts_state_sql}
          AND c.pipeline_stage = %s

        ORDER BY
          (CASE WHEN c.next_follow_up IS NULL THEN 1 ELSE 0 END),
          c.next_follow_up ASC NULLS LAST,
          le.occurred_at DESC NULLS LAST,
          c.name ASC

        LIMIT %s
    """

    past_clients_params = []
    past_clients_params += list(contacts_scope_params)
    past_clients_params += list(engagements_scope_params)
    past_clients_params += ["Past Client / Relationship", PAST_CLIENT_LIMIT]

    cur.execute(past_clients_sql, tuple(past_clients_params))
    past_clients = cur.fetchall() or []

    # Recent engagements feed
    recent_sql = f"""
        SELECT *
        FROM (
            SELECT DISTINCT ON (e.contact_id)
                e.id,
                e.contact_id,
                COALESCE(
                    NULLIF(TRIM(c.name), ''),
                    NULLIF(TRIM(CONCAT_WS(' ', c.first_name, c.last_name)), ''),
                    '(Unnamed)'
                ) AS contact_name,
                c.pipeline_stage,
                e.engagement_type,
                e.occurred_at,
                e.outcome,
                e.summary_clean
            FROM engagements e
            JOIN contacts c ON c.id = e.contact_id
            WHERE {contacts_scope_sql}
              AND c.archived_at IS NULL
              {contacts_state_sql}
            AND e.user_id = %s
            ORDER BY
                e.contact_id,
                e.occurred_at DESC NULLS LAST,
                e.id DESC
        ) t
        ORDER BY
            t.occurred_at DESC NULLS LAST,
            t.id DESC
        LIMIT 10
    """
    recent_params = []
    recent_params += list(contacts_scope_params)
    recent_params += [current_user.id]

    cur.execute(recent_sql, tuple(recent_params))
    recent_engagements = cur.fetchall() or []

    # Follow-ups from engagements (source of truth)
    followups_sql = f"""
        SELECT
            e.id AS engagement_id,
            e.contact_id,
            COALESCE(
              NULLIF(TRIM(c.name), ''),
              NULLIF(TRIM(CONCAT_WS(' ', c.first_name, c.last_name)), ''),
              '(Unnamed)'
            ) AS contact_name,
    
            e.follow_up_due_at,
    
            -- Followup (child) engagement itself
            e.engagement_type,
            e.outcome,
            e.notes,
            e.summary_clean,
    
            -- Parent engagement context (so shell followups still show meaningful snippet context)
            p.id AS parent_engagement_id,
            p.occurred_at AS parent_occurred_at,
            p.engagement_type AS parent_engagement_type,
            p.outcome AS parent_outcome,
            p.notes AS parent_notes,
            p.summary_clean AS parent_summary_clean,
    
            -- Most recent "real" engagement for the contact (exclude child followups)
            le.occurred_at AS last_engagement_at,
            le.engagement_type AS last_engagement_type,
            le.outcome AS last_engagement_outcome,
            le.summary_clean AS last_engagement_summary
    
        FROM engagements e
        JOIN contacts c ON c.id = e.contact_id
    
        LEFT JOIN engagements p
          ON p.id = e.parent_engagement_id
         AND p.user_id = e.user_id
    
        LEFT JOIN LATERAL (
            SELECT e2.occurred_at, e2.engagement_type, e2.outcome, e2.summary_clean
            FROM engagements e2
            WHERE e2.contact_id = c.id
              AND e2.user_id = %s
              AND e2.parent_engagement_id IS NULL
            ORDER BY e2.occurred_at DESC
            LIMIT 1
        ) le ON TRUE
    
        WHERE c.user_id = %s
          AND c.archived_at IS NULL
          {contacts_state_sql}
          AND e.user_id = %s
          AND e.parent_engagement_id IS NOT NULL
          AND e.requires_follow_up = TRUE
          AND e.follow_up_completed = FALSE
          AND e.follow_up_due_at IS NOT NULL
    
        ORDER BY e.follow_up_due_at ASC
    """
    cur.execute(followups_sql, (current_user.id, current_user.id, current_user.id))
    followup_rows = cur.fetchall() or []
    
    # Build follow-ups buckets
    now_local = datetime.now(get_user_tz())
    cutoff_local = now_local + timedelta(days=UPCOMING_DAYS)

    # Attention Engine owns the overdue Follow-up rule.
    attention_items = list_attention_items(
        conn,
        current_user.id,
        now=now_local,
    )

    overdue_followup_ids = {
        item["source_id"]
        for item in attention_items
        if item.get("attention_type") == "overdue_followup"
    }

    followups_overdue = []
    followups_upcoming = []

    for row in followup_rows:
        due = normalize_followup_due(row.get("follow_up_due_at"))
        if not due:
            continue

        engagement_id = row.get("engagement_id")

        if engagement_id in overdue_followup_ids:
            followups_overdue.append(row)
        elif due <= cutoff_local:
            followups_upcoming.append(row)
            
    # Today's Snapshot: unified Activity Engine
    #
    # The Activity Engine owns actionable source aggregation, due
    # classification, source identity, and de-duplication. The Dashboard
    # consumes only overdue and today Activities through its compatibility
    # adapter.
    snapshot_now = datetime.now(get_user_tz())

    snapshot_items_all = list_dashboard_snapshot_items(
        conn,
        current_user.id,
        now=snapshot_now,
    )

    # Page it
    slice_start = dash_offset
    slice_end = dash_offset + (DASH_PAGE_SIZE + 1)

    snapshot_page_rows = snapshot_items_all[slice_start:slice_end]

    has_prev_snapshot = dash_page > 1
    has_more_snapshot = len(snapshot_page_rows) > DASH_PAGE_SIZE
    snapshot_items = snapshot_page_rows[:DASH_PAGE_SIZE]

    # Active Transactions (Phase 8)
    # Define "active" as non-draft, non-terminal statuses.
    tx_status_label = dict(TRANSACTION_STATUSES)
    tx_badge_class = {
        "coming_soon": "bg-info text-dark",
        "active": "bg-primary",
        "attorney_review": "bg-warning text-dark",
        "pending_uc": "bg-success",
        "temp_off_market": "bg-secondary",
        "closed": "bg-dark",
        "withdrawn": "bg-secondary",
        "canceled": "bg-secondary",
        "expired": "bg-secondary",
        "draft": "bg-secondary",
    }

    tx_type_badge_class = {
        "buy": "bg-success",
        "sell": "bg-primary",
        "lease": "bg-info text-dark",
        "rent": "bg-warning text-dark",
        "unknown": "bg-secondary",
    }
    
    tx_open_statuses = [
        s for (s, _label) in TRANSACTION_STATUSES
        if s not in ("draft", "closed", "withdrawn", "canceled", "expired")
    ]

    # Total count (for card subtitle)
    cur.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM transactions t
        WHERE t.user_id = %s
          AND t.status = ANY(%s)
        """,
        (current_user.id, tx_open_statuses),
    )
    active_transactions_total = cur.fetchone()["cnt"]

    # Dashboard: contact picker for "Add Transaction" modal (Phase 8)
    cur.execute(
        """
        SELECT id,
               COALESCE(
                 NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                 NULLIF(name, ''),
                 'Unnamed Contact'
               ) AS display_name
        FROM contacts
        WHERE user_id = %s
          AND contact_state != 'archived'
        ORDER BY updated_at DESC NULLS LAST, id DESC
        LIMIT 50
        """,
        (current_user.id,),
    )
    dashboard_contact_picker = cur.fetchall()

    # Compact list (limit 8)
    cur.execute(
        """
        SELECT
            t.id,
            t.status,
            t.transaction_type,
            t.address,
            to_char(t.expected_close_date, 'YYYY-MM-DD') AS expected_close_date,
            t.updated_at,
            c.id AS contact_id,
            COALESCE(
                NULLIF(TRIM(CONCAT_WS(' ', c.first_name, c.last_name)), ''),
                NULLIF(c.name, ''),
                'Unnamed Contact'
            ) AS contact_name
        FROM transactions t
        JOIN contacts c ON c.id = t.contact_id
        WHERE t.user_id = %s
          AND t.status = ANY(%s)
        ORDER BY
            t.expected_close_date ASC NULLS LAST,
            t.updated_at DESC NULLS LAST,
            t.id DESC
        LIMIT %s OFFSET %s
        """,
        (current_user.id, tx_open_statuses, DASH_PAGE_SIZE + 1, dash_offset),
    )
    active_transactions = cur.fetchall() or []
    
    has_prev_tx = dash_page > 1
    has_more_tx = len(active_transactions) > DASH_PAGE_SIZE
    active_transactions = active_transactions[:DASH_PAGE_SIZE]
    
    for t in active_transactions:
        raw_type = (t.get("transaction_type") or "").strip().lower()
    
        if raw_type in ("buy", "sell", "lease", "rent"):
            t["transaction_type_key"] = raw_type
            t["transaction_type_label"] = raw_type.title()
        else:
            t["transaction_type_key"] = "unknown"
            t["transaction_type_label"] = "Unknown"

    conn.close()

    return render_template(
        "dashboard.html",
        active_contacts=active_contacts,
        past_clients=past_clients,
        recent_engagements=recent_engagements,
        followups_overdue=followups_overdue,
        followups_upcoming=followups_upcoming,
        today=today_str,
        total_contacts=total_contacts,
        upcoming_days=UPCOMING_DAYS,
        active_days=ACTIVE_DAYS,
        active_page="dashboard",
        has_more_active=has_more_active,
        has_prev_active=has_prev_active,
        active_transactions=active_transactions,
        active_transactions_total=active_transactions_total,
        tx_status_label=tx_status_label,
        tx_badge_class=tx_badge_class,
        dashboard_contact_picker=dashboard_contact_picker,
        tx_type_badge_class={
            "buy": "bg-success-subtle text-success-emphasis",
            "sell": "bg-primary-subtle text-primary-emphasis",
            "lease": "bg-info-subtle text-info-emphasis",
            "rent": "bg-warning-subtle text-warning-emphasis",
            "unknown": "bg-secondary-subtle text-secondary-emphasis",
        },
        dash_page=dash_page,
        
        has_prev_snapshot=has_prev_snapshot,
        has_more_snapshot=has_more_snapshot,
        snapshot_items=snapshot_items,
                
        has_prev_tx=has_prev_tx,
        has_more_tx=has_more_tx,
        
    )

@app.route("/admin/invites/new", methods=["GET", "POST"])
@login_required
@owner_required
def admin_new_invite():
    if request.method == "POST":
        invited_email = (request.form.get("invited_email") or "").strip().lower()
        role = (request.form.get("role") or "user").strip().lower()
        note = (request.form.get("note") or "").strip() or None

        if not invited_email:
            flash("Email is required.", "danger")
            return render_template("auth/admin_invite_new.html", active_page="admin")

        if role not in ("owner", "user"):
            flash("Role must be owner or user.", "danger")
            return render_template("auth/admin_invite_new.html", active_page="admin")

        # Fail loudly if misconfigured in production
        if not app.config.get("PUBLIC_BASE_URL"):
            raise RuntimeError(
                "PUBLIC_BASE_URL is not set. Set it to https://ulyssescrmpro.com in production."
            )

        conn = None
        try:
            conn = get_db()
            invite = create_user_invite(
                conn,
                invited_email=invited_email,
                role=role,
                invited_by_user_id=current_user.id,
                note=note,
            )

            invite_link = build_link(app.config["PUBLIC_BASE_URL"], "/accept-invite", invite["raw_token"])
            return render_template(
                "auth/admin_invite_created.html",
                invited_email=invite["invited_email"],
                role=invite["role"],
                expires_at=invite["expires_at"],
                invite_link=invite_link,
                active_page="admin",
            )

        except Exception as e:
            flash(f"Error creating invite: {e}", "danger")
            return render_template("auth/admin_invite_new.html", active_page="admin")

        finally:
            if conn:
                conn.close()

    return render_template("auth/admin_invite_new.html", active_page="admin")

@app.route("/dashboard")
@login_required
def dashboard_compat():
    qs = request.query_string.decode("utf-8")
    target = "/" + (("?" + qs) if qs else "")
    return redirect(target, code=302)
            
@app.route("/accept-invite", methods=["GET", "POST"])
def accept_invite():
    token = (request.args.get("token") or request.form.get("token") or "").strip()
    if not token:
        flash("Invite token is missing.", "danger")
        return render_template("auth/accept_invite.html", token="")

    conn = None
    try:
        conn = get_db()
        invite = get_valid_invite_by_raw_token(conn, token)
        if not invite:
            flash("This invite link is invalid, expired, revoked, or already used.", "danger")
            return render_template("auth/accept_invite.html", token=token, invite=None)

        if request.method == "POST":
    # Terms acceptance (required)
            if not request.form.get("agree_terms"):
                flash(
                    "You must agree to the Terms of Service and Privacy Policy to create an account.",
                    "danger",
                )
                return render_template("auth/accept_invite.html", token=token, invite=invite)
        
            pw1 = (request.form.get("password") or "").strip()
            pw2 = (request.form.get("password_confirm") or "").strip()
            first_name = (request.form.get("first_name") or "").strip()
            last_name = (request.form.get("last_name") or "").strip()

            # Agent branding
            agent_website = normalize_url(request.form.get("agent_website"))
            agent_phone = (request.form.get("agent_phone") or "").strip() or None
            title = (request.form.get("title") or "").strip() or None

            # Brokerage
            brokerage_name = (request.form.get("brokerage_name") or "").strip() or None

            # Accept either single address field OR split fields
            brokerage_address1 = (
                (request.form.get("brokerage_address1") or "").strip()
                or (request.form.get("brokerage_address") or "").strip()
                or None
            )
            brokerage_address2 = (request.form.get("brokerage_address2") or "").strip() or None

            brokerage_city = (request.form.get("brokerage_city") or "").strip() or None
            brokerage_state = (request.form.get("brokerage_state") or "").strip() or None
            brokerage_zip = (request.form.get("brokerage_zip") or "").strip() or None
            brokerage_phone = (request.form.get("brokerage_phone") or "").strip() or None
            brokerage_website = normalize_url(request.form.get("brokerage_website"))
            office_license_number = (request.form.get("office_license_number") or "").strip() or None

            if not pw1 or len(pw1) < 10:
                flash("Password must be at least 10 characters.", "danger")
                return render_template("auth/accept_invite.html", token=token, invite=invite)

            if pw1 != pw2:
                flash("Passwords do not match.", "danger")
                return render_template("auth/accept_invite.html", token=token, invite=invite)

            # If you want these required at account creation, enforce it here.
            # (Leaving as optional except brokerage_name because your form marks it required.)
            if not brokerage_name:
                flash("Brokerage Name is required.", "danger")
                return render_template("auth/accept_invite.html", token=token, invite=invite)

            email = invite["invited_email"]
            role = invite["role"]
            password_hash = generate_password_hash(pw1, method="pbkdf2:sha256")
            terms_accepted_at = datetime.utcnow()
            terms_version = TERMS_VERSION
            terms_acceptance_ip = request.remote_addr  # optional

            try:
                with conn.cursor() as cur:
                    # Ensure email is not already in use
                    cur.execute("SELECT id FROM users WHERE email = %s LIMIT 1;", (email,))
                    existing = cur.fetchone()
                    if existing:
                        flash("A user with this email already exists. Use password reset instead.", "danger")
                        return redirect(url_for("request_password_reset") + f"?email={email}")

                    # 1) Create user (includes new profile fields + terms acceptance)
                    cur.execute(
                        """
                        INSERT INTO users (
                            email, password_hash,
                            first_name, last_name,
                            role, is_active, created_at,
                            title, agent_phone, agent_website,
                            terms_accepted_at, terms_version
                        )
                        VALUES (%s, %s, %s, %s, %s, TRUE, NOW(), %s, %s, %s, %s, %s)
                        RETURNING id;
                        """,
                        (
                            email,
                            password_hash,
                            first_name or None,
                            last_name or None,
                            role,
                            title,
                            agent_phone,
                            agent_website,
                            terms_accepted_at,
                            terms_version,
                        ),
                    )
                    row = cur.fetchone()
                    if not row or "id" not in row:
                        raise RuntimeError("User insert failed: no id returned")
                    new_user_id = row["id"]

                    # 2) Upsert brokerage row (keyed by user_id)
                    has_any_brokerage = any(
                        [
                            brokerage_name,
                            brokerage_address1,
                            brokerage_address2,
                            brokerage_city,
                            brokerage_state,
                            brokerage_zip,
                            brokerage_phone,
                            brokerage_website,
                            office_license_number,
                        ]
                    )

                    if has_any_brokerage:
                        cur.execute(
                            """
                            INSERT INTO brokerages (
                                user_id,
                                brokerage_name,
                                address1,
                                address2,
                                city,
                                state,
                                zip,
                                brokerage_phone,
                                brokerage_website,
                                office_license_number,
                                created_at,
                                updated_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                            ON CONFLICT (user_id)
                            DO UPDATE SET
                                brokerage_name        = EXCLUDED.brokerage_name,
                                address1              = EXCLUDED.address1,
                                address2              = EXCLUDED.address2,
                                city                  = EXCLUDED.city,
                                state                 = EXCLUDED.state,
                                zip                   = EXCLUDED.zip,
                                brokerage_phone       = EXCLUDED.brokerage_phone,
                                brokerage_website     = EXCLUDED.brokerage_website,
                                office_license_number = EXCLUDED.office_license_number,
                                updated_at            = NOW();
                            """,
                            (
                                new_user_id,
                                brokerage_name,
                                brokerage_address1,
                                brokerage_address2,
                                brokerage_city,
                                brokerage_state,
                                brokerage_zip,
                                brokerage_phone,
                                brokerage_website,
                                office_license_number,
                            ),
                        )

                # 3) Consume invite (same transaction)
                consumed = consume_invite(conn, invite["id"], used_by_user_id=new_user_id)
                if not consumed:
                    raise RuntimeError("Invite could not be consumed")

                # Commit once after everything succeeded
                conn.commit()

            except Exception:
                # Ensure we don't leave a half-written user if something fails
                conn.rollback()
                raise

            flash("Account created. Please log in.", "success")
            return redirect(url_for("login"))

        # GET: show invite details and form
        return render_template("auth/accept_invite.html", token=token, invite=invite)

    finally:
        if conn:
            conn.close()

@app.route("/admin/invites")
@login_required
@owner_required
def admin_invites_list():
    conn = None
    try:
        conn = get_db()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    id,
                    invited_email,
                    role,
                    created_at,
                    expires_at
                FROM user_invites
                WHERE used_at IS NULL
                  AND revoked_at IS NULL
                  AND expires_at > NOW()
                ORDER BY created_at DESC;
                """
            )
            invites = cur.fetchall()

        return render_template(
            "auth/admin_invites_list.html",
            invites=invites,
            active_page="admin",
        )

    finally:
        if conn:
            conn.close()
            
@app.route("/admin/invites/<uuid:invite_id>/revoke", methods=["POST"])
@login_required
@owner_required
def admin_revoke_invite(invite_id):
    conn = None
    try:
        conn = get_db()
        revoked = revoke_invite(conn, invite_id)
        if revoked:
            flash("Invite revoked.", "success")
        else:
            flash("Invite could not be revoked.", "warning")
    finally:
        if conn:
            conn.close()

    return redirect(url_for("admin_invites_list"))
    
@app.route("/admin/users")
@login_required
@owner_required
def admin_users_list():
    conn = None
    try:
        conn = get_db()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    id,
                    email,
                    first_name,
                    last_name,
                    role,
                    is_active,
                    created_at,
                    last_login_at
                FROM users
                ORDER BY created_at DESC;
                """
            )
            users = cur.fetchall()

        return render_template(
            "auth/admin_users_list.html",
            users=users,
            active_page="admin",
        )
    finally:
        if conn:
            conn.close()

@app.route("/admin")
@login_required
@owner_required
def admin_home():
    conn = None
    try:
        conn = get_db()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM user_invites
                WHERE used_at IS NULL
                  AND revoked_at IS NULL
                  AND expires_at > NOW();
                """
            )
            invites_row = cur.fetchone()

            cur.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM users
                WHERE is_active = TRUE;
                """
            )
            users_row = cur.fetchone()

        active_invites_count = int(invites_row["cnt"]) if invites_row else 0
        active_users_count = int(users_row["cnt"]) if users_row else 0

        return render_template(
            "auth/admin_home.html",
            active_invites_count=active_invites_count,
            active_users_count=active_users_count,
            active_page="admin",
        )
    finally:
        if conn:
            conn.close()
            
@app.route("/admin/users/<int:user_id>/toggle-active", methods=["POST"])
@login_required
@owner_required
def admin_toggle_user_active(user_id):
    conn = None
    try:
        conn = get_db()
        with conn.cursor() as cur:
            cur.execute("SELECT id, is_active FROM users WHERE id = %s LIMIT 1;", (user_id,))
            row = cur.fetchone()

        if not row:
            flash("User not found.", "warning")
            return redirect(url_for("admin_users_list"))

        # Prevent owner from deactivating themselves (safety)
        if user_id == current_user.id:
            flash("You cannot deactivate your own account.", "warning")
            return redirect(url_for("admin_users_list"))

        new_state = not bool(row["is_active"])

        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET is_active = %s WHERE id = %s;",
                (new_state, user_id),
            )

        conn.commit()

        flash("User status updated.", "success")
        return redirect(url_for("admin_users_list"))

    finally:
        if conn:
            conn.close()

@app.route("/password-reset/request", methods=["GET", "POST"])
def request_password_reset():
    preset_email = (request.args.get("email") or "").strip().lower()

    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        if not email:
            flash("Email is required.", "danger")
            return render_template("auth/password_reset_request.html", preset_email=preset_email)

        conn = None
        try:
            conn = get_db()
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM users WHERE email = %s AND is_active = TRUE LIMIT 1;", (email,))
                row = cur.fetchone()

            # Do not reveal whether email exists (basic security hygiene)
            if not row:
                flash("If an account exists for that email, a reset link has been generated.", "success")
                return render_template("auth/password_reset_sent.html", reset_link=None)

            user_id = row["id"]
            request_ip = request.headers.get("X-Forwarded-For", request.remote_addr)
            request_user_agent = request.headers.get("User-Agent")

            # Optional but recommended: revoke prior outstanding resets
            revoke_all_password_resets_for_user(conn, user_id)

            reset = create_password_reset(
                conn,
                user_id=user_id,
                request_ip=request_ip,
                request_user_agent=request_user_agent,
            )
            reset_link  = build_link(app.config["PUBLIC_BASE_URL"], "/password-reset", reset["raw_token"], param_name="token")

            flash("If an account exists for that email, a reset link has been generated.", "success")
            return render_template("auth/password_reset_sent.html", reset_link=reset_link)

        finally:
            if conn:
                conn.close()

    return render_template("auth/password_reset_request.html", preset_email=preset_email)

@app.route("/password-reset", methods=["GET", "POST"])
def password_reset():
    token = (request.args.get("token") or request.form.get("token") or "").strip()
    if not token:
        flash("Reset token is missing.", "danger")
        return render_template("auth/password_reset.html", token="", valid=False, active_page=None)

    conn = None
    try:
        conn = get_db()

        reset = get_valid_password_reset_by_raw_token(conn, token)
        if not reset:
            flash("This reset link is invalid, expired, revoked, or already used.", "danger")
            return render_template("auth/password_reset.html", token=token, valid=False, active_page=None)

        if request.method == "POST":
            pw1 = (request.form.get("password") or "").strip()
            pw2 = (request.form.get("password_confirm") or "").strip()

            if not pw1 or len(pw1) < 10:
                flash("Password must be at least 10 characters.", "danger")
                return render_template("auth/password_reset.html", token=token, valid=True, active_page=None)

            if pw1 != pw2:
                flash("Passwords do not match.", "danger")
                return render_template("auth/password_reset.html", token=token, valid=True, active_page=None)

            password_hash = generate_password_hash(pw1, method="pbkdf2:sha256")

            try:
                with conn.cursor() as cur:
                    # 1) Update the user's password
                    cur.execute(
                        "UPDATE users SET password_hash = %s WHERE id = %s;",
                        (password_hash, reset["user_id"]),
                    )

                # 2) Consume this token (must succeed)
                consumed = consume_password_reset(conn, reset["id"])
                if not consumed:
                    conn.rollback()
                    flash("Reset token could not be consumed. Please request a new reset link.", "danger")
                    return redirect(url_for("request_password_reset"))

                # 3) Revoke any other outstanding reset tokens for this user
                revoke_all_password_resets_for_user(conn, reset["user_id"])

                conn.commit()

            except Exception:
                conn.rollback()
                app.logger.exception("Password reset failed")
                flash("Could not reset password. Please request a new reset link.", "danger")
                return redirect(url_for("request_password_reset"))

            flash("Password updated. Please log in.", "success")
            return redirect(url_for("login"))

        return render_template("auth/password_reset.html", token=token, valid=True, active_page=None)

    finally:
        if conn:
            conn.close()

@app.route("/contacts")
@login_required
def contacts():
    conn = get_db()
    cur = conn.cursor()

    # Lookup lists for Add Contact form
    lead_types = LEAD_TYPES
    pipeline_stages = PIPELINE_STAGES
    priorities = PRIORITIES
    sources = SOURCES
    today = date.today().isoformat()

    # Query params
    tab = (request.args.get("tab") or "all").lower()
    search = (request.args.get("q") or "").strip()
    try:
        page = int(request.args.get("page", 1))
        if page < 1:
            page = 1
    except ValueError:
        page = 1

    PAGE_SIZE = 10
    offset = (page - 1) * PAGE_SIZE

    show_archived = request.args.get("show_archived", "").strip() in ("1", "true", "yes", "on")

    # Query params
    tab = (request.args.get("tab") or "all").lower()
    search = (request.args.get("q") or "").strip()
    show_archived = request.args.get("show_archived", "").strip() in ("1", "true", "yes", "on")
    
    try:
        page = int(request.args.get("page", 1))
        if page < 1:
            page = 1
    except ValueError:
        page = 1
    
    PAGE_SIZE = 10
    offset = (page - 1) * PAGE_SIZE
    
    # Build WHERE clause parts
    where_clauses = []
    params = []
    
    # Always scope by user
    where_clauses.append("user_id = %s")
    params.append(current_user.id)
    
    # Phase 6a default: exclude archived contacts unless explicitly requested.
    # Clients are an operational population, so archived Contacts remain excluded
    # even when show_archived is explicitly requested.
    if tab == "clients" or not show_archived:
        where_clauses.append("archived_at IS NULL")
    
    # Tabs mapped to your existing schema
    if tab == "buyers":
        where_clauses.append("lead_type = %s")
        params.append("Buyer")
    elif tab == "sellers":
        where_clauses.append("lead_type = %s")
        params.append("Seller")
    elif tab == "leads":
        lead_stages = [
            "New lead",
            "Nurture",
            "Active",
            "Under contract",
            "Closed",
            "Lost",
        ]
        placeholders = ", ".join(["%s"] * len(lead_stages))
        where_clauses.append(f"pipeline_stage IN ({placeholders})")
        params.extend(lead_stages)
    elif tab == "clients":
        client_status = (
            request.args.get("client_status") or "current"
        ).strip().lower()

        if client_status not in {"current", "past", "all"}:
            client_status = "current"

        if client_status == "current":
            where_clauses.append(
                """
                EXISTS (
                    SELECT 1
                    FROM client_relationships cr
                    JOIN client_relationship_contacts crc
                      ON crc.user_id = cr.user_id
                     AND crc.relationship_id = cr.id
                    WHERE cr.user_id = %s
                      AND crc.contact_id = contacts.id
                      AND cr.status = 'current'
                )
                """
            )
            params.append(current_user.id)

        elif client_status == "past":
            # A Past Client has historical representation but no
            # relationship that is still current.
            where_clauses.append(
                """
                EXISTS (
                    SELECT 1
                    FROM client_relationships cr_ended
                    JOIN client_relationship_contacts crc_ended
                      ON crc_ended.user_id = cr_ended.user_id
                     AND crc_ended.relationship_id = cr_ended.id
                    WHERE cr_ended.user_id = %s
                      AND crc_ended.contact_id = contacts.id
                      AND cr_ended.status = 'ended'
                )
                AND NOT EXISTS (
                    SELECT 1
                    FROM client_relationships cr_current
                    JOIN client_relationship_contacts crc_current
                      ON crc_current.user_id = cr_current.user_id
                     AND crc_current.relationship_id = cr_current.id
                    WHERE cr_current.user_id = %s
                      AND crc_current.contact_id = contacts.id
                      AND cr_current.status = 'current'
                )
                """
            )
            params.extend([current_user.id, current_user.id])

        else:
            # All Clients includes every non-archived contact with
            # current or historical client representation.
            where_clauses.append(
                """
                EXISTS (
                    SELECT 1
                    FROM client_relationships cr
                    JOIN client_relationship_contacts crc
                      ON crc.user_id = cr.user_id
                     AND crc.relationship_id = cr.id
                    WHERE cr.user_id = %s
                      AND crc.contact_id = contacts.id
                      AND cr.status IN ('current', 'ended')
                )
                """
            )
            params.append(current_user.id)

    elif tab == "imported":
        where_clauses.append("contact_state = %s")
        params.append("imported")
    
    # Search filter
    if search:
        where_clauses.append("""
            (
                COALESCE(name, '') ILIKE %s
                OR COALESCE(first_name, '') ILIKE %s
                OR COALESCE(last_name, '') ILIKE %s
                OR COALESCE(email, '') ILIKE %s
                OR COALESCE(phone, '') ILIKE %s
                OR COALESCE(notes, '') ILIKE %s
            )
        """)
        like_value = f"%{search}%"
        params.extend([like_value] * 6)

    # Default: hide imported contacts unless explicitly viewing the Imported tab
    if tab != "imported":
        where_clauses.append("contact_state <> 'imported'")

    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)
    else:
        where_sql = ""

    # Count total for pagination
    count_sql = f"SELECT COUNT(*) AS total FROM contacts {where_sql}"
    cur.execute(count_sql, tuple(params))
    row = cur.fetchone()
    total_rows = row["total"] if row and row["total"] is not None else 0
    total_pages = max(1, ceil(total_rows / PAGE_SIZE))

    # Clamp page if requested page is too high
    if page > total_pages:
        page = total_pages
        offset = (page - 1) * PAGE_SIZE

    # Main query for current page
    client_type_select = "NULL::text AS client_types"

    if tab == "clients":
        if client_status == "current":
            relationship_status_sql = "AND cr_types.status = 'current'"
        elif client_status == "past":
            relationship_status_sql = "AND cr_types.status = 'ended'"
        else:
            relationship_status_sql = (
                "AND cr_types.status IN ('current', 'ended')"
            )

        client_type_select = f"""
            (
                SELECT string_agg(
                    DISTINCT cr_types.relationship_type,
                    ', ' ORDER BY cr_types.relationship_type
                )
                FROM client_relationships cr_types
                JOIN client_relationship_contacts crc_types
                  ON crc_types.user_id = cr_types.user_id
                 AND crc_types.relationship_id = cr_types.id
                WHERE cr_types.user_id = %s
                  AND crc_types.contact_id = contacts.id
                  {relationship_status_sql}
            ) AS client_types
        """

    data_sql = f"""
        SELECT
            id,
            name,
            first_name,
            last_name,
            email,
            phone,
            lead_type,
            pipeline_stage,
            notes,
            archived_at,
            contact_state,
            {client_type_select}
        FROM contacts
        {where_sql}
        ORDER BY last_name NULLS LAST, first_name NULLS LAST, id ASC
        LIMIT %s OFFSET %s
    """
    data_params = list(params)
    if tab == "clients":
        # client_type_select appears before where_sql in data_sql, so its
        # tenant parameter must precede the WHERE-clause parameters.
        data_params.insert(0, current_user.id)

    data_params.extend([PAGE_SIZE, offset])
    cur.execute(data_sql, tuple(data_params))
    contacts = cur.fetchall()
    conn.close()

    client_status = (
        (request.args.get("client_status") or "current").strip().lower()
        if tab == "clients"
        else None
    )
    if client_status not in {None, "current", "past", "all"}:
        client_status = "current"

    return render_template(
        "contacts.html",
        contacts=contacts,
        active_tab=tab,
        client_status=client_status,
        search_query=search,
        page=page,
        total_pages=total_pages,
        page_size=PAGE_SIZE,
        total_rows=total_rows,
        lead_types=lead_types,
        pipeline_stages=pipeline_stages,
        priorities=priorities,
        sources=sources,
        show_archived=show_archived,
        today=today,
    )

def parse_follow_up_time_from_form():
    hour24, minute = parse_12h_time_to_24h(
        request.form.get("next_follow_up_hour"),
        request.form.get("next_follow_up_minute"),
        request.form.get("next_follow_up_ampm"),
        default_hour=None,
        default_minute=None,
    )

    if hour24 is None or minute is None:
        return None

    return time(hour24, minute)

@app.route("/add", methods=["POST"])
@login_required
def add_contact():
    first_name = (request.form.get("first_name") or "").strip()
    last_name = (request.form.get("last_name") or "").strip()

    full_name = f"{first_name} {last_name}".strip()

    next_follow_up_date = request.form.get("next_follow_up") or None
    next_follow_up_time = parse_follow_up_time_from_form()

    data = {
        "name": full_name,
        "first_name": first_name,
        "last_name": last_name,
        "email": (request.form.get("email") or "").strip(),
        "phone": normalize_phone(request.form.get("phone")),
        "lead_type": (request.form.get("lead_type") or "").strip(),
        "pipeline_stage": (request.form.get("pipeline_stage") or "").strip(),
        "priority": (request.form.get("priority") or "").strip(),
        "source": (request.form.get("source") or "").strip(),
        "price_min": parse_int_or_none(request.form.get("price_min")),
        "price_max": parse_int_or_none(request.form.get("price_max")),
        "target_area": (request.form.get("target_area") or "").strip(),
        "current_address": (request.form.get("current_address") or "").strip(),
        "current_city": (request.form.get("current_city") or "").strip(),
        "current_state": (request.form.get("current_state") or "").strip(),
        "current_zip": (request.form.get("current_zip") or "").strip(),
        "subject_address": (request.form.get("subject_address") or "").strip(),
        "subject_city": (request.form.get("subject_city") or "").strip(),
        "subject_state": (request.form.get("subject_state") or "").strip(),
        "subject_zip": (request.form.get("subject_zip") or "").strip(),
        "last_contacted": request.form.get("last_contacted") or None,
        "next_follow_up": next_follow_up_date,
        "next_follow_up_time": next_follow_up_time,
        "notes": (request.form.get("notes") or "").strip(),
    }

    if not data["name"]:
        return redirect(url_for("contacts"))

    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        """
        INSERT INTO contacts (
            user_id,
            name, email, phone, lead_type, pipeline_stage, price_min, price_max,
            target_area, source, priority, last_contacted, next_follow_up, next_follow_up_time, notes,
            first_name, last_name,
            current_address, current_city, current_state, current_zip,
            subject_address, subject_city, subject_state, subject_zip
        )
        VALUES (%s,
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s)
        RETURNING id
        """,
        (
            current_user.id,
            data["name"],
            data["email"],
            data["phone"],
            data["lead_type"],
            data["pipeline_stage"],
            data["price_min"],
            data["price_max"],
            data["target_area"],
            data["source"],
            data["priority"],
            data["last_contacted"],
            data["next_follow_up"],
            data["next_follow_up_time"],
            data["notes"],
            data["first_name"],
            data["last_name"],
            data["current_address"],
            data["current_city"],
            data["current_state"],
            data["current_zip"],
            data["subject_address"],
            data["subject_city"],
            data["subject_state"],
            data["subject_zip"],
        ),
    )

    new_contact = cur.fetchone()
    new_id = new_contact["id"]

    conn.commit()

    # Best-effort: update AI search index (never block contact save)
    try:
        from services.search_indexer import build_contact_search_text, upsert_search_index
        contact_for_index = dict(data)
        contact_for_index["id"] = new_id
        label, search_text = build_contact_search_text(contact_for_index)

        ok = upsert_search_index(
            conn,
            user_id=current_user.id,
            object_type="contact",
            object_id=new_id,
            contact_id=new_id,
            label=label,
            search_text=search_text,
        )
        if ok:
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback()
        logging.exception("Contact index upsert failed (user_id=%s contact_id=%s)", current_user.id, new_id)
    
    conn.close()

    flash("Contact added.", "success")
    return redirect(url_for("edit_contact", contact_id=new_id))
  
# app.py
@app.route("/edit/<int:contact_id>", methods=["GET", "POST"])
@login_required
def edit_contact(contact_id):
    conn = get_db()
    cur = conn.cursor()

    # -------------------------
    # POST: update contact
    # -------------------------
    if request.method == "POST":
        first_name = (request.form.get("first_name") or "").strip()
        last_name = (request.form.get("last_name") or "").strip()
        email = (request.form.get("email") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        lead_type = (request.form.get("lead_type") or "").strip()
        pipeline_stage = (request.form.get("pipeline_stage") or "").strip()
        price_min = parse_int_or_none(request.form.get("price_min"))
        price_max = parse_int_or_none(request.form.get("price_max"))
        target_area = (request.form.get("target_area") or "").strip()
        source = (request.form.get("source") or "").strip()
        priority = (request.form.get("priority") or "").strip()
        last_contacted = (request.form.get("last_contacted") or "").strip()
        next_follow_up = (request.form.get("next_follow_up") or "").strip()
        next_follow_up_time = (request.form.get("next_follow_up_time") or "").strip()
        notes = (request.form.get("notes") or "").strip()

        # Subject property fields
        subject_address = (request.form.get("subject_address") or "").strip()
        subject_city = (request.form.get("subject_city") or "").strip()
        subject_state = (request.form.get("subject_state") or "").strip()
        subject_zip = (request.form.get("subject_zip") or "").strip()

        # Current address fields
        current_address = (request.form.get("current_address") or "").strip()
        current_city = (request.form.get("current_city") or "").strip()
        current_state = (request.form.get("current_state") or "").strip()
        current_zip = (request.form.get("current_zip") or "").strip()

        try:
            cur.execute(
                """
                UPDATE contacts
                   SET first_name = %s,
                       last_name = %s,
                       email = %s,
                       phone = %s,
                       lead_type = %s,
                       pipeline_stage = %s,
                       price_min = %s,
                       price_max = %s,
                       target_area = %s,
                       source = %s,
                       priority = %s,
                       last_contacted = %s,
                       next_follow_up = %s,
                       next_follow_up_time = %s,
                       notes = %s,
                       subject_address = %s,
                       subject_city = %s,
                       subject_state = %s,
                       subject_zip = %s,
                       current_address = %s,
                       current_city = %s,
                       current_state = %s,
                       current_zip = %s,
                       updated_at = NOW()
                 WHERE id = %s
                   AND user_id = %s
                """,
                (
                    first_name or None,
                    last_name or None,
                    email or None,
                    normalize_phone(phone),
                    lead_type or None,
                    pipeline_stage or None,
                    price_min,
                    price_max,
                    target_area or None,
                    source or None,
                    priority or None,
                    last_contacted or None,
                    next_follow_up or None,
                    next_follow_up_time or None,
                    notes or None,
                    subject_address or None,
                    subject_city or None,
                    subject_state or None,
                    subject_zip or None,
                    current_address or None,
                    current_city or None,
                    current_state or None,
                    current_zip or None,
                    contact_id,
                    current_user.id,
                ),
            )
            conn.commit()
            flash("Contact updated.", "success")
        except Exception as e:
            conn.rollback()
            flash(f"Update failed: {e}", "danger")

        return redirect(url_for("edit_contact", contact_id=contact_id) + "#profile")

    # -------------------------
    # GET: load contact
    # -------------------------
    cur.execute(
        """
        SELECT *
        FROM contacts
        WHERE id = %s AND user_id = %s
        """,
        (contact_id, current_user.id),
    )
    contact = cur.fetchone()
    if not contact:
        conn.close()
        abort(404)

    # Next follow-up time split (for UI dropdowns)
    next_time_hour, next_time_minute, next_time_ampm = "", "", ""
    if contact.get("next_follow_up_time"):
        try:
            parts = (contact.get("next_follow_up_time") or "").strip().split(":")
            if len(parts) >= 2:
                hh = int(parts[0])
                mm = int(parts[1])
                ampm = "AM"
                if hh == 0:
                    hh12 = 12
                    ampm = "AM"
                elif 1 <= hh <= 11:
                    hh12 = hh
                    ampm = "AM"
                elif hh == 12:
                    hh12 = 12
                    ampm = "PM"
                else:
                    hh12 = hh - 12
                    ampm = "PM"
                next_time_hour = str(hh12)
                next_time_minute = f"{mm:02d}"
                next_time_ampm = ampm
        except Exception:
            pass

    # Buyer/seller profile existence flags
    cur.execute("SELECT id FROM buyer_profiles WHERE contact_id = %s LIMIT 1", (contact_id,))
    has_buyer_profile = cur.fetchone() is not None

    cur.execute("SELECT id FROM seller_profiles WHERE contact_id = %s LIMIT 1", (contact_id,))
    has_seller_profile = cur.fetchone() is not None

    # -------------------------
    # Engagements pagination (PARENT-BASED)
    # -------------------------
    try:
        eng_page = int(request.args.get("eng_page", 1))
        if eng_page < 1:
            eng_page = 1
    except ValueError:
        eng_page = 1

    ENG_PAGE_SIZE = 10
    eng_offset = (eng_page - 1) * ENG_PAGE_SIZE

    # Count only parent engagements
    cur.execute(
        """
        SELECT COUNT(*) AS total
        FROM engagements
        WHERE contact_id = %s
          AND user_id = %s
          AND parent_engagement_id IS NULL
        """,
        (contact_id, current_user.id),
    )
    row = cur.fetchone()
    eng_total_rows = row["total"] if row and row.get("total") is not None else 0
    eng_total_pages = max(1, ceil(eng_total_rows / ENG_PAGE_SIZE))

    # Clamp page
    if eng_page > eng_total_pages:
        eng_page = eng_total_pages
        eng_offset = (eng_page - 1) * ENG_PAGE_SIZE

    # Fetch parent engagements page (rows shown in Engagement Log)
    cur.execute(
        """
        SELECT
          id,
          engagement_type,
          occurred_at,
          outcome,
          notes,
          summary_clean,
          transcript_raw,
          requires_follow_up,
          follow_up_due_at,
          follow_up_completed,
          follow_up_completed_at,
          parent_engagement_id
        FROM engagements
        WHERE user_id = %s
          AND contact_id = %s
          AND parent_engagement_id IS NULL
        ORDER BY occurred_at DESC NULLS LAST, id DESC
        LIMIT %s OFFSET %s
        """,
        (current_user.id, contact_id, ENG_PAGE_SIZE, eng_offset),
    )
    engagements = cur.fetchall() or []

    parent_ids = [e["id"] for e in engagements] if engagements else []

    # Child follow-ups (engagement children): parent_engagement_id IS NOT NULL AND requires_follow_up = true
    child_followups_by_parent = {}
    open_child_followups_count_by_parent = {}

    if parent_ids:
        cur.execute(
            """
            SELECT
              id,
              user_id,
              contact_id,
              parent_engagement_id,
              engagement_type,
              occurred_at,
              outcome,
              notes,
              summary_clean,
              transcript_raw,
              requires_follow_up,
              follow_up_due_at,
              follow_up_completed,
              follow_up_completed_at,
              updated_at
            FROM engagements
            WHERE user_id = %s
              AND contact_id = %s
              AND parent_engagement_id = ANY(%s)
              AND requires_follow_up = TRUE
            ORDER BY
              follow_up_completed ASC,
              follow_up_due_at ASC NULLS LAST,
              id ASC
            """,
            (current_user.id, contact_id, parent_ids),
        )
        child_rows = cur.fetchall() or []

        for original_child in child_rows:
            c = dict(original_child)

            if c.get("updated_at"):
                c["updated_at"] = normalize_utc_instant(
                    c["updated_at"]
                )

            pid = c.get("parent_engagement_id")

            if not pid:
                continue

            child_followups_by_parent.setdefault(pid, []).append(c)

        # Count open child followups (requires_follow_up=true AND follow_up_completed=false)
        for pid, kids in child_followups_by_parent.items():
            open_child_followups_count_by_parent[pid] = sum(
                1 for k in kids if not k.get("follow_up_completed")
            )

    # -------------------------
    # Transactions (existing)
    # -------------------------
    selected_tx = request.args.get("tx_id", type=int)

    cur.execute(
        """
        SELECT *
        FROM transactions
        WHERE user_id = %s
          AND contact_id = %s
        ORDER BY created_at DESC, id DESC
        """,
        (current_user.id, contact_id),
    )
    transactions = cur.fetchall() or []

    next_deadlines = []
    if transactions:
        tx_ids = [t["id"] for t in transactions]
        cur.execute(
            """
            SELECT d.*
            FROM transaction_deadlines d
            WHERE d.user_id = %s
              AND d.transaction_id = ANY(%s)
              AND d.is_done = FALSE
              AND d.due_date IS NOT NULL
            ORDER BY d.due_date ASC
            LIMIT 10
            """,
            (current_user.id, tx_ids),
        )
        next_deadlines = cur.fetchall() or []
        
    # -------------------------
    # ActivePipe profile (existing)
    # -------------------------
    activepipe_profile = None
    activepipe_payload = None
    try:
        cur.execute(
            """
            SELECT id, contact_id, is_enabled, payload_json, created_at, updated_at
            FROM activepipe_profiles
            WHERE user_id = %s AND contact_id = %s
            """,
            (current_user.id, contact_id),
        )
        activepipe_profile = cur.fetchone()
        if activepipe_profile and activepipe_profile.get("payload_json"):
            try:
                activepipe_payload = json.loads(activepipe_profile.get("payload_json"))
            except Exception:
                activepipe_payload = None
    except Exception:
        conn.rollback()
        activepipe_profile = None
        activepipe_payload = None

    # -------------------------
    # Emails tab (existing)
    # -------------------------
    email_messages = []
    email_limit = 50
    email_offset = 0

    email_dir = (request.args.get("email_dir") or "all").strip().lower()
    email_days = (request.args.get("email_days") or "90").strip().lower()
    email_q = (request.args.get("email_q") or "").strip()
    email_from = (request.args.get("email_from") or "").strip()

    email_connected = False
    email_primary_provider = None

    if getattr(current_user, "email_sync_enabled", False):
        # Determine connected provider for the UI
        try:
            cur.execute(
                """
                SELECT provider
                FROM email_accounts
                WHERE user_id = %s AND is_primary = TRUE
                LIMIT 1
                """,
                (current_user.id,),
            )
            acct = cur.fetchone()
            if acct:
                email_connected = True
                email_primary_provider = acct.get("provider")
        except Exception:
            conn.rollback()
            email_connected = False
            email_primary_provider = None
            
        # Load linked email messages for this contact
        try:
            email_messages = list_messages_for_contact(
                conn,
                user_id=current_user.id,
                contact_id=contact_id,
                limit=email_limit,
                offset=email_offset,
                direction=email_dir,
                days=email_days,
                q=email_q,
                from_email=email_from,
            )
        except Exception:
            conn.rollback()
            email_messages = []
            
    # -------------------------
    # Interactions tab (existing)
    # -------------------------
    cur.execute(
        """
        SELECT
          id, kind, happened_at, time_of_day, notes
        FROM interactions
        WHERE user_id = %s
          AND contact_id = %s
          AND is_completed = FALSE
        ORDER BY happened_at DESC NULLS LAST, id DESC
        """,
        (current_user.id, contact_id),
    )
    open_interactions = cur.fetchall()
    
    cur.execute(
        """
        SELECT
          id, kind, happened_at, time_of_day, notes
        FROM interactions
        WHERE user_id = %s
          AND contact_id = %s
          AND is_completed = TRUE
        ORDER BY happened_at DESC NULLS LAST, id DESC
        """,
        (current_user.id, contact_id),
    )
    completed_interactions = cur.fetchall()
    
    # Contact emails
    contact_emails = []
    if getattr(current_user, "email_sync_enabled", False):
        cur.execute(
            """
            SELECT id, email, label, is_primary
            FROM contact_emails
            WHERE user_id = %s AND contact_id = %s
            ORDER BY is_primary DESC, email ASC;
            """,
            (current_user.id, contact_id),
        )
        contact_emails = cur.fetchall()

    # Special dates (tenant-safe via contacts join)
    cur.execute(
        """
        SELECT csd.id, csd.label, csd.special_date, csd.is_recurring, csd.notes
        FROM contact_special_dates csd
        JOIN contacts c ON c.id = csd.contact_id
        WHERE csd.contact_id = %s
          AND c.user_id = %s
        ORDER BY csd.special_date ASC, csd.label ASC
        """,
        (contact_id, current_user.id),
    )
    special_dates = cur.fetchall()

    # Client relationships are independently tenant-scoped even though the
    # contact ownership boundary was already verified above.
    cur.execute(
        """
        SELECT
            cr.id,
            cr.relationship_type,
            cr.agreement_type,
            cr.signed_date,
            cr.end_date,
            cr.status,
            cr.notes,
            cr.created_at,
            cr.updated_at
        FROM client_relationships cr
        JOIN client_relationship_contacts crc
          ON crc.user_id = cr.user_id
         AND crc.relationship_id = cr.id
        WHERE cr.user_id = %s
          AND crc.contact_id = %s
        ORDER BY
            CASE WHEN cr.status = 'current' THEN 0 ELSE 1 END,
            cr.signed_date DESC,
            cr.id DESC
        """,
        (current_user.id, contact_id),
    )
    client_relationships = cur.fetchall() or []

    relationship_ids = [
        relationship["id"]
        for relationship in client_relationships
    ]
    relationship_members_by_id = {}

    if relationship_ids:
        cur.execute(
            """
            SELECT
                crc.relationship_id,
                crc.contact_id,
                COALESCE(
                    NULLIF(TRIM(c.name), ''),
                    NULLIF(
                        TRIM(CONCAT_WS(' ', c.first_name, c.last_name)),
                        ''
                    ),
                    '(Unnamed)'
                ) AS contact_name
            FROM client_relationship_contacts crc
            JOIN contacts c
              ON c.user_id = crc.user_id
             AND c.id = crc.contact_id
            WHERE crc.user_id = %s
              AND crc.relationship_id = ANY(%s)
            ORDER BY crc.relationship_id, contact_name
            """,
            (current_user.id, relationship_ids),
        )

        for member in (cur.fetchall() or []):
            relationship_members_by_id.setdefault(
                member["relationship_id"],
                [],
            ).append(member)

    for relationship in client_relationships:
        members = relationship_members_by_id.get(
            relationship["id"],
            [],
        )
        relationship["members"] = members
        relationship["member_contact_ids"] = [
            member["contact_id"]
            for member in members
        ]

    associations = get_contact_associations(conn, current_user.id, contact_id)

    conn.close()

    return render_template(
        "edit_contact.html",
        c=contact,
        associations=associations,
        engagements=engagements,
        child_followups_by_parent=child_followups_by_parent,
        open_child_followups_count_by_parent=open_child_followups_count_by_parent,
        eng_page=eng_page,
        eng_total_pages=eng_total_pages,
        eng_total_rows=eng_total_rows,
        eng_page_size=ENG_PAGE_SIZE,
        special_dates=special_dates,
        client_relationships=client_relationships,
        open_interactions=open_interactions,
        completed_interactions=completed_interactions,
        lead_types=LEAD_TYPES,
        pipeline_stages=PIPELINE_STAGES,
        priorities=PRIORITIES,
        sources=SOURCES,
        today=date.today().isoformat(),
        next_time_hour=next_time_hour,
        next_time_minute=next_time_minute,
        next_time_ampm=next_time_ampm,
        active_page="contacts",
        has_buyer_profile=has_buyer_profile,
        has_seller_profile=has_seller_profile,
        selected_tx=selected_tx,
        transactions=transactions,
        transaction_statuses=TRANSACTION_STATUSES,
        next_deadlines=next_deadlines,
        activepipe_profile=activepipe_profile,
        activepipe_payload=activepipe_payload,
        contact_emails=contact_emails,
        email_messages=email_messages,
        email_limit=email_limit,
        email_offset=email_offset,
        email_dir=email_dir,
        email_days=email_days,
        email_q=email_q,
        email_from=email_from,
        email_connected=email_connected,
        email_primary_provider=email_primary_provider,
    )
    
@app.route("/contacts/<int:contact_id>/associations/add", methods=["POST"])
@login_required
def add_contact_association(contact_id):
    related_contact_id = int(request.form.get("related_contact_id") or 0)
    relationship_type = (request.form.get("relationship_type") or "").strip() or None
    next_url = request.form.get("next") or url_for("edit_contact", contact_id=contact_id)

    conn = get_db()
    cur = conn.cursor()

    # Validate ownership for parent
    cur.execute("SELECT id FROM contacts WHERE id = %s AND user_id = %s", (contact_id, current_user.id))
    if not cur.fetchone():
        conn.close()
        return "Contact not found", 404

    # Validate ownership for related
    cur.execute("SELECT id FROM contacts WHERE id = %s AND user_id = %s", (related_contact_id, current_user.id))
    if not cur.fetchone():
        conn.close()
        return "Related contact not found", 404

    try:
        create_contact_association(conn, current_user.id, contact_id, related_contact_id, relationship_type)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        return str(e), 400

    conn.close()
    return redirect(next_url)

@app.route("/contacts/<int:contact_id>/associations/create", methods=["POST"])
@login_required
def create_and_associate_contact(contact_id):

    first_name = (request.form.get("first_name") or "").strip()
    last_name = (request.form.get("last_name") or "").strip()
    full_name = f"{first_name} {last_name}".strip()
    email = (request.form.get("email") or "").strip()
    phone = normalize_phone(request.form.get("phone") or request.form.get("related_phone"))
    relationship_type = (request.form.get("relationship_type") or "").strip() or None
    next_url = request.form.get("next") or url_for("edit_contact", contact_id=contact_id)

    if not full_name:
        return redirect(next_url)

    conn = get_db()
    cur = conn.cursor()

    # Validate parent ownership
    cur.execute("SELECT id FROM contacts WHERE id = %s AND user_id = %s", (contact_id, current_user.id))
    if not cur.fetchone():
        conn.close()
        return "Contact not found", 404

    try:

        cur.execute(
            """
            INSERT INTO contacts (user_id, name, first_name, last_name, email, phone)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (current_user.id, full_name, first_name, last_name, email, phone),
        )

        row = cur.fetchone()
        if not row or not row.get("id"):
            raise Exception("Failed to create contact")

        new_id = row["id"]

        create_contact_association(
            conn,
            current_user.id,
            contact_id,
            new_id,
            relationship_type,
        )

        conn.commit()

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()

    return redirect(next_url)

@app.route("/contacts/<int:contact_id>/associations/<int:assoc_id>/edit", methods=["POST"])
@login_required
def edit_contact_association(contact_id, assoc_id):
    next_post = (request.form.get("next") or "").strip() or url_for("edit_contact", contact_id=contact_id) + "#associations"

    relationship_type = (request.form.get("relationship_type") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    conn = get_db()
    try:
        ok = update_contact_association(
            conn,
            current_user.id,
            assoc_id,
            contact_id,
            relationship_type=relationship_type,
            notes=notes,
        )
        conn.commit()

        if ok:
            flash("Association updated.", "success")
        else:
            flash("Association not updated.", "warning")

    except Exception as e:
        conn.rollback()
        flash(f"Could not update association: {e}", "danger")
    finally:
        conn.close()

    return redirect(next_post)

@app.route("/contacts/<int:contact_id>/associations/<int:assoc_id>/update", methods=["POST"])
@login_required
def update_contact_association_route(contact_id, assoc_id):
    next_post = (request.form.get("next") or "").strip() or url_for("edit_contact", contact_id=contact_id) + "#associations"

    relationship_type = (request.form.get("relationship_type") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    conn = get_db()
    try:
        ok = update_contact_association(conn, current_user.id, assoc_id, relationship_type, notes)
        conn.commit()
        flash("Association updated.", "success" if ok else "warning")
    except Exception as e:
        conn.rollback()
        flash(f"Could not update association: {e}", "danger")
    finally:
        conn.close()

    return redirect(next_post)

@app.route("/contacts/<int:contact_id>/associations/<int:association_id>/edit")
@login_required
def contact_association_edit(contact_id, association_id):
    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)

        # Verify master contact ownership
        cur.execute("SELECT id FROM contacts WHERE id = %s AND user_id = %s", (contact_id, current_user.id))
        if not cur.fetchone():
            abort(404)

        # Load association (must belong to this master contact)
        cur.execute(
            """
            SELECT
              ca.id,
              ca.contact_id_primary,
              ca.contact_id_related,
              ca.relationship,
              ca.notes,
              COALESCE(
                NULLIF(TRIM(c.name), ''),
                NULLIF(TRIM(CONCAT_WS(' ', c.first_name, c.last_name)), ''),
                '(Unnamed)'
              ) AS related_name
            FROM contact_associations ca
            JOIN contacts c ON c.id = ca.contact_id_related
            WHERE ca.id = %s
              AND ca.contact_id_primary = %s
              AND c.user_id = %s
            """,
            (association_id, contact_id, current_user.id),
        )
        assoc = cur.fetchone()
        if not assoc:
            abort(404)

        return render_template(
            "contacts/association_edit_modal.html",
            c_id=contact_id,
            assoc=assoc,
        )
    finally:
        conn.close()


@app.route("/contacts/<int:contact_id>/associations/<int:association_id>/update", methods=["POST"])
@login_required
def contact_association_update(contact_id, association_id):
    # Accept either field name (so you do not get stuck if templates differ)
    relationship_type = (
        (request.form.get("relationship_type") or "").strip()
        or (request.form.get("relationship") or "").strip()
        or None
    )
    notes = (request.form.get("notes") or "").strip() or None

    next_url = (
        (request.form.get("next") or "").strip()
        or (url_for("edit_contact", contact_id=contact_id) + "#associations")
    )

    conn = get_db()
    try:
        cur = conn.cursor()

        # Verify master contact ownership
        cur.execute(
            "SELECT id FROM contacts WHERE id = %s AND user_id = %s",
            (contact_id, current_user.id),
        )
        if not cur.fetchone():
            abort(404)

        # Update the association row (works regardless of which side is primary)
        cur.execute(
            """
            UPDATE contact_associations
            SET relationship_type = %s,
                notes = %s,
                updated_at = NOW()
            WHERE id = %s
              AND user_id = %s
              AND (contact_id_primary = %s OR contact_id_related = %s)
            """,
            (relationship_type or None, notes or None, assoc_id, current_user.id, contact_id, contact_id),
        )

        if cur.rowcount != 1:
            conn.rollback()
            abort(404)

        conn.commit()
        flash("Association updated.", "success")
        return redirect(next_url)

    except Exception as e:
        conn.rollback()
        flash(f"Could not update association: {e}", "danger")
        return redirect(next_url)
    finally:
        conn.close()

@app.route("/contacts/<int:contact_id>/associations/<int:assoc_id>/delete", methods=["POST"])
@login_required
def delete_contact_association(contact_id, assoc_id):
    next_url = request.form.get("next") or url_for("edit_contact", contact_id=contact_id)

    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        """
        DELETE FROM contact_associations
        WHERE id = %s
          AND user_id = %s
          AND (contact_id_primary = %s OR contact_id_related = %s)
        """,
        (assoc_id, current_user.id, contact_id, contact_id),
    )

    conn.commit()
    conn.close()
    return redirect(next_url)

@app.route("/contacts/<int:contact_id>/set_state", methods=["POST"])
@login_required
def contact_set_state(contact_id):
    state = (request.form.get("contact_state") or "").strip()

    if state not in ("active", "inactive"):
        flash("Invalid contact state.", "warning")
        return redirect(url_for("contacts", tab="imported"))

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE contacts
            SET contact_state = %s,
                updated_at = NOW()
            WHERE id = %s
              AND user_id = %s
              AND archived_at IS NULL
            """,
            (state, contact_id, current_user.id),
        )
        conn.commit()
    finally:
        conn.close()

    flash("Contact updated.", "success")

    next_url = (request.form.get("next") or "").strip()
    if next_url:
        return redirect(next_url)

    return redirect(url_for("contacts", tab="imported"))


@app.route("/contacts/<int:contact_id>/client-relationships/add", methods=["POST"])
@login_required
def add_client_relationship(contact_id):
    relationship_type = (request.form.get("relationship_type") or "").strip()
    agreement_type = (request.form.get("agreement_type") or "").strip()
    signed_date = (request.form.get("signed_date") or "").strip()
    notes = (request.form.get("notes") or "").strip() or None

    raw_member_ids = request.form.getlist("member_contact_ids")
    try:
        requested_member_ids = {
            int(value)
            for value in raw_member_ids
            if str(value).strip()
        }
    except (TypeError, ValueError):
        flash("Please select valid contacts for this client relationship.", "warning")
        return redirect(url_for("edit_contact", contact_id=contact_id))

    # The contact whose record initiated the relationship is always included.
    requested_member_ids.add(contact_id)

    allowed_relationship_types = {
        "Buyer",
        "Seller",
        "Tenant",
        "Landlord",
        "Commercial",
        "Other",
    }

    if (
        relationship_type not in allowed_relationship_types
        or not agreement_type
        or not signed_date
    ):
        flash(
            "Please provide a valid client type, agreement type, and signed date.",
            "warning",
        )
        return redirect(url_for("edit_contact", contact_id=contact_id))

    try:
        signed_date_value = date.fromisoformat(signed_date)
    except ValueError:
        flash("Please provide a valid signed date.", "warning")
        return redirect(url_for("edit_contact", contact_id=contact_id))

    conn = get_db()
    cur = conn.cursor()

    # Tenant boundary: the originating contact must belong to the
    # authenticated user.
    cur.execute(
        "SELECT id FROM contacts WHERE id = %s AND user_id = %s",
        (contact_id, current_user.id),
    )
    if not cur.fetchone():
        conn.close()
        abort(404)

    additional_member_ids = requested_member_ids - {contact_id}

    if additional_member_ids:
        # Additional members must be directly associated with the originating
        # contact and must independently belong to the authenticated user.
        cur.execute(
            """
            SELECT
                CASE
                    WHEN ca.contact_id_primary = %s
                        THEN ca.contact_id_related
                    ELSE ca.contact_id_primary
                END AS other_contact_id
            FROM contact_associations ca
            JOIN contacts c
              ON c.id = CASE
                    WHEN ca.contact_id_primary = %s
                        THEN ca.contact_id_related
                    ELSE ca.contact_id_primary
                END
             AND c.user_id = ca.user_id
            WHERE ca.user_id = %s
              AND (
                    ca.contact_id_primary = %s
                    OR ca.contact_id_related = %s
              )
            """,
            (
                contact_id,
                contact_id,
                current_user.id,
                contact_id,
                contact_id,
            ),
        )
        allowed_associated_ids = {
            row["other_contact_id"]
            for row in (cur.fetchall() or [])
        }

        if not additional_member_ids.issubset(allowed_associated_ids):
            conn.rollback()
            conn.close()
            abort(404)

    # Keep contact_id populated during the transition so the currently
    # deployed application remains compatible with this relationship record.
    cur.execute(
        """
        INSERT INTO client_relationships (
            user_id,
            contact_id,
            relationship_type,
            agreement_type,
            signed_date,
            status,
            notes
        )
        VALUES (%s, %s, %s, %s, %s, 'current', %s)
        RETURNING id
        """,
        (
            current_user.id,
            contact_id,
            relationship_type,
            agreement_type,
            signed_date_value,
            notes,
        ),
    )
    relationship_row = cur.fetchone()
    relationship_id = relationship_row["id"]

    for member_contact_id in sorted(requested_member_ids):
        cur.execute(
            """
            INSERT INTO client_relationship_contacts (
                user_id,
                relationship_id,
                contact_id
            )
            VALUES (%s, %s, %s)
            """,
            (
                current_user.id,
                relationship_id,
                member_contact_id,
            ),
        )

    conn.commit()
    conn.close()

    flash("Client relationship added.", "success")
    return redirect(
        url_for("edit_contact", contact_id=contact_id)
        + "#client-relationships"
    )


@app.route(
    "/contacts/<int:contact_id>/client-relationships/<int:relationship_id>/edit",
    methods=["POST"],
)
@login_required
def edit_client_relationship(contact_id, relationship_id):
    relationship_type = (request.form.get("relationship_type") or "").strip()
    agreement_type = (request.form.get("agreement_type") or "").strip()
    signed_date_raw = (request.form.get("signed_date") or "").strip()
    end_date_raw = (request.form.get("end_date") or "").strip()
    notes = (request.form.get("notes") or "").strip() or None

    raw_member_ids = request.form.getlist("member_contact_ids")
    try:
        requested_member_ids = {
            int(value)
            for value in raw_member_ids
            if str(value).strip()
        }
    except (TypeError, ValueError):
        flash("Please select valid contacts for this client relationship.", "warning")
        return redirect(
            url_for("edit_contact", contact_id=contact_id)
            + "#client-relationships"
        )

    allowed_relationship_types = {
        "Buyer",
        "Seller",
        "Tenant",
        "Landlord",
        "Commercial",
        "Other",
    }

    if (
        relationship_type not in allowed_relationship_types
        or not agreement_type
        or not signed_date_raw
    ):
        flash(
            "Please provide a valid client type, agreement type, and signed date.",
            "warning",
        )
        return redirect(
            url_for("edit_contact", contact_id=contact_id)
            + "#client-relationships"
        )

    if not requested_member_ids:
        flash(
            "A client relationship must include at least one contact.",
            "warning",
        )
        return redirect(
            url_for("edit_contact", contact_id=contact_id)
            + "#client-relationships"
        )

    try:
        signed_date_value = date.fromisoformat(signed_date_raw)
    except ValueError:
        flash("Please provide a valid signed date.", "warning")
        return redirect(
            url_for("edit_contact", contact_id=contact_id)
            + "#client-relationships"
        )

    conn = get_db()
    cur = conn.cursor()

    # The page Contact must belong to the authenticated user.
    cur.execute(
        "SELECT id FROM contacts WHERE id = %s AND user_id = %s",
        (contact_id, current_user.id),
    )
    if not cur.fetchone():
        conn.close()
        abort(404)

    # The relationship must belong to this user, and the Contact whose page
    # initiated the edit must currently be a member of that relationship.
    cur.execute(
        """
        SELECT
            cr.id,
            cr.status,
            cr.signed_date,
            cr.end_date
        FROM client_relationships cr
        JOIN client_relationship_contacts crc
          ON crc.user_id = cr.user_id
         AND crc.relationship_id = cr.id
        WHERE cr.id = %s
          AND cr.user_id = %s
          AND crc.contact_id = %s
        """,
        (
            relationship_id,
            current_user.id,
            contact_id,
        ),
    )
    relationship = cur.fetchone()
    if not relationship:
        conn.close()
        abort(404)

    end_date_value = relationship["end_date"]

    if relationship["status"] == "ended":
        if not end_date_raw:
            conn.close()
            flash("Please provide an end date for an ended relationship.", "warning")
            return redirect(
                url_for("edit_contact", contact_id=contact_id)
                + "#client-relationships"
            )
        try:
            end_date_value = date.fromisoformat(end_date_raw)
        except ValueError:
            conn.close()
            flash("Please provide a valid end date.", "warning")
            return redirect(
                url_for("edit_contact", contact_id=contact_id)
                + "#client-relationships"
            )

        if end_date_value < signed_date_value:
            conn.close()
            flash("End date cannot be before the signed date.", "warning")
            return redirect(
                url_for("edit_contact", contact_id=contact_id)
                + "#client-relationships"
            )
    else:
        # Editing a current relationship cannot implicitly end it.
        end_date_value = None

    cur.execute(
        """
        SELECT contact_id
        FROM client_relationship_contacts
        WHERE user_id = %s
          AND relationship_id = %s
        """,
        (current_user.id, relationship_id),
    )
    existing_member_ids = {
        row["contact_id"]
        for row in (cur.fetchall() or [])
    }

    if not existing_member_ids:
        conn.rollback()
        conn.close()
        abort(404)

    new_member_ids = requested_member_ids - existing_member_ids

    if new_member_ids:
        # New members must be directly associated with the Contact from
        # which this edit was opened and independently tenant-owned.
        cur.execute(
            """
            SELECT
                CASE
                    WHEN ca.contact_id_primary = %s
                        THEN ca.contact_id_related
                    ELSE ca.contact_id_primary
                END AS other_contact_id
            FROM contact_associations ca
            JOIN contacts c
              ON c.id = CASE
                    WHEN ca.contact_id_primary = %s
                        THEN ca.contact_id_related
                    ELSE ca.contact_id_primary
                END
             AND c.user_id = ca.user_id
            WHERE ca.user_id = %s
              AND (
                    ca.contact_id_primary = %s
                    OR ca.contact_id_related = %s
              )
            """,
            (
                contact_id,
                contact_id,
                current_user.id,
                contact_id,
                contact_id,
            ),
        )
        allowed_associated_ids = {
            row["other_contact_id"]
            for row in (cur.fetchall() or [])
        }

        if not new_member_ids.issubset(allowed_associated_ids):
            conn.rollback()
            conn.close()
            abort(404)

    # The membership table's composite foreign keys provide a second
    # tenant-isolation boundary for every requested Contact.
    cur.execute(
        """
        UPDATE client_relationships
        SET relationship_type = %s,
            agreement_type = %s,
            signed_date = %s,
            end_date = %s,
            notes = %s,
            updated_at = NOW()
        WHERE id = %s
          AND user_id = %s
        """,
        (
            relationship_type,
            agreement_type,
            signed_date_value,
            end_date_value,
            notes,
            relationship_id,
            current_user.id,
        ),
    )

    if cur.rowcount != 1:
        conn.rollback()
        conn.close()
        abort(404)

    member_ids_to_remove = existing_member_ids - requested_member_ids
    member_ids_to_add = requested_member_ids - existing_member_ids

    for member_contact_id in sorted(member_ids_to_remove):
        cur.execute(
            """
            DELETE FROM client_relationship_contacts
            WHERE user_id = %s
              AND relationship_id = %s
              AND contact_id = %s
            """,
            (
                current_user.id,
                relationship_id,
                member_contact_id,
            ),
        )

    for member_contact_id in sorted(member_ids_to_add):
        cur.execute(
            """
            INSERT INTO client_relationship_contacts (
                user_id,
                relationship_id,
                contact_id
            )
            VALUES (%s, %s, %s)
            """,
            (
                current_user.id,
                relationship_id,
                member_contact_id,
            ),
        )

    conn.commit()
    conn.close()

    flash("Client relationship updated.", "success")
    return redirect(
        url_for("edit_contact", contact_id=contact_id)
        + "#client-relationships"
    )


@app.route(
    "/contacts/<int:contact_id>/client-relationships/<int:relationship_id>/end",
    methods=["POST"],
)
@login_required
def end_client_relationship(contact_id, relationship_id):
    end_date_raw = (request.form.get("end_date") or "").strip()

    try:
        end_date_value = date.fromisoformat(end_date_raw)
    except ValueError:
        flash("Please provide a valid end date.", "warning")
        return redirect(
            url_for("edit_contact", contact_id=contact_id)
            + "#client-relationships"
        )

    conn = get_db()
    cur = conn.cursor()

    # Tenant boundary and relationship membership are enforced directly
    # by the update. A shared relationship may be ended from any Contact
    # who is a member of that relationship.
    cur.execute(
        """
        UPDATE client_relationships AS cr
        SET status = 'ended',
            end_date = %s,
            updated_at = NOW()
        WHERE cr.id = %s
          AND cr.user_id = %s
          AND cr.status = 'current'
          AND cr.signed_date <= %s
          AND EXISTS (
                SELECT 1
                FROM client_relationship_contacts crc
                WHERE crc.user_id = cr.user_id
                  AND crc.relationship_id = cr.id
                  AND crc.contact_id = %s
          )
        """,
        (
            end_date_value,
            relationship_id,
            current_user.id,
            end_date_value,
            contact_id,
        ),
    )

    if cur.rowcount != 1:
        conn.rollback()
        conn.close()
        abort(404)

    conn.commit()
    conn.close()

    flash("Client relationship ended.", "success")
    return redirect(
        url_for("edit_contact", contact_id=contact_id)
        + "#client-relationships"
    )


@app.route("/contacts/<int:contact_id>/engagements/add", methods=["POST"])
@login_required
def add_engagement(contact_id):
    conn = get_db()

    engagement_type = (request.form.get("engagement_type") or "call").strip()
    outcome = (request.form.get("outcome") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None
    transcript_raw = (request.form.get("transcript_raw") or "").strip() or None
    summary_clean = (request.form.get("summary_clean") or "").strip() or None
    
    completed_at_raw = (request.form.get("completed_at") or "").strip()
    completed_at = None
    
    if completed_at_raw:
        try:
            completed_at = datetime.fromisoformat(completed_at_raw)
            if completed_at.tzinfo is None:
                completed_at = completed_at.replace(tzinfo=get_user_tz())
            else:
                completed_at = completed_at.astimezone(get_user_tz())
        except ValueError:
            completed_at = None        
    occurred_date = (request.form.get("occurred_date") or "").strip()
    time_hour = (request.form.get("time_hour") or "").strip()
    time_minute = (request.form.get("time_minute") or "").strip()
    time_ampm = (request.form.get("time_ampm") or "").strip()

    follow_up_notes = (request.form.get("follow_up_notes") or "").strip() or None

    if occurred_date:
        dt = datetime.strptime(occurred_date, "%Y-%m-%d")

        if time_hour and time_minute and time_ampm:
            h = int(time_hour)
            m = int(time_minute)

            if time_ampm.upper() == "PM" and h != 12:
                h += 12
            if time_ampm.upper() == "AM" and h == 12:
                h = 0

            occurred_at = dt.replace(hour=h, minute=m)
        else:
            occurred_at = dt
    else:
        occurred_at = datetime.now()

    # Follow-up parsing (from split fields)
    requires_follow_up = (request.form.get("requires_follow_up") == "on")

    follow_up_due_at = None
    if requires_follow_up:
        fu_date = (request.form.get("follow_up_due_date") or "").strip()
        fu_hour = (request.form.get("follow_up_due_hour") or "").strip()
        fu_min = (request.form.get("follow_up_due_minute") or "").strip()
        fu_ampm = (request.form.get("follow_up_due_ampm") or "").strip().upper()

        if fu_date:
            if fu_hour and fu_min and fu_ampm:
                h = int(fu_hour)
                m = int(fu_min)

                if fu_ampm == "PM" and h != 12:
                    h += 12
                if fu_ampm == "AM" and h == 12:
                    h = 0

                follow_up_due_at = datetime.fromisoformat(fu_date).replace(
                    hour=h, minute=m, second=0, microsecond=0
                )
            else:
                # date provided but no time: store as midnight
                follow_up_due_at = datetime.fromisoformat(fu_date).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
        else:
            # checkbox checked but no date: treat as not a follow-up
            requires_follow_up = False
            follow_up_due_at = None

    parent_id = insert_engagement(
        conn=conn,
        user_id=current_user.id,
        contact_id=contact_id,
        engagement_type=engagement_type,
        occurred_at=occurred_at,
        completed_at=completed_at,
        outcome=outcome,
        notes=notes,
        transcript_raw=transcript_raw,
        summary_clean=summary_clean,
        requires_follow_up=False,
        follow_up_due_at=None,
        commit=False,
    )
    
    followup_id = None
    if requires_follow_up and follow_up_due_at is not None:
        followup_id = insert_engagement(
            conn=conn,
            user_id=current_user.id,
            contact_id=contact_id,
            parent_engagement_id=parent_id,
            engagement_type=engagement_type,   # keep original type
            occurred_at=occurred_at,           # ok; can also use datetime.now()
            outcome=None,
            notes=follow_up_notes,
            transcript_raw=None,
            summary_clean=None,
            requires_follow_up=True,
            follow_up_due_at=follow_up_due_at,
            follow_up_completed=False,
            follow_up_completed_at=None,
            commit=False,
        )
    
    # Index it (best-effort, never break the save)
    try:
        from services.search_index_service import upsert_engagement_index
        upsert_engagement_index(conn, user_id=current_user.id, engagement_id=parent_id)
        # Optional. Shell followups are empty, so indexing is not required.
        # If you want, you can index the followup anyway:
        # if followup_id:
        #     upsert_engagement_index(conn, user_id=current_user.id, engagement_id=followup_id)
    except Exception:
        logging.exception(
            "Engagement index upsert failed (user_id=%s, parent_id=%s, followup_id=%s)",
            current_user.id,
            parent_id,
            followup_id,
        )
    
    conn.commit()

    conn.close()
    flash("Engagement added." + (" Follow-up created." if followup_id else ""), "success")
    return redirect(url_for("edit_contact", contact_id=contact_id, saved=1) + "#engagements")

def delete_engagement(conn, user_id: int, engagement_id: int) -> bool:
    """
    Tenant-safe engagement delete.

    Preference order:
      1) Soft delete using common columns if present
      2) Fall back to hard delete if no soft-delete columns exist

    Returns True if an engagement row was affected.
    """
    cur = conn.cursor()

    # Detect which columns exist (so we can soft-delete without guessing your schema)
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'engagements'
        """
    )
    cols = {r["column_name"] for r in cur.fetchall()}

    # Build a soft-delete UPDATE if possible
    set_clauses = []
    params = []

    if "deleted_at" in cols:
        set_clauses.append("deleted_at = NOW()")
    if "is_deleted" in cols:
        set_clauses.append("is_deleted = TRUE")
    if "is_archived" in cols:
        set_clauses.append("is_archived = TRUE")
    if "archived_at" in cols:
        set_clauses.append("archived_at = NOW()")
    if "engagement_state" in cols:
        # Use a conservative state name; adjust if your app uses a different canonical value
        set_clauses.append("engagement_state = 'archived'")

    if set_clauses:
        sql = f"""
            UPDATE engagements
            SET {", ".join(set_clauses)}
            WHERE id = %s AND user_id = %s
            RETURNING id
        """
        params = [engagement_id, user_id]
        cur.execute(sql, params)
        row = cur.fetchone()
        conn.commit()
        return row is not None

    # Fallback: hard delete (relies on FK constraints being OK, ideally ON DELETE CASCADE)
    cur.execute(
        """
        DELETE FROM engagements
        WHERE id = %s AND user_id = %s
        RETURNING id
        """,
        (engagement_id, user_id),
    )
    row = cur.fetchone()
    conn.commit()
    return row is not None

@app.route("/engagements/<int:engagement_id>/add_followup", methods=["POST"])
@login_required
def add_engagement_followup(engagement_id):
    conn = get_db()
    cur = conn.cursor()

    try:
        # Load the parent engagement and enforce tenant isolation
        cur.execute(
            """
            SELECT
              id,
              user_id,
              contact_id,
              parent_engagement_id,
              engagement_type,
              occurred_at
            FROM engagements
            WHERE id = %s
              AND user_id = %s
            """,
            (engagement_id, current_user.id),
        )
        parent = cur.fetchone()

        if not parent:
            flash("Parent engagement not found.", "danger")
            return redirect(url_for("contacts"))

        # Guardrail: only top-level engagements may create follow-ups
        if parent["parent_engagement_id"] is not None:
            flash("Follow-ups cannot create follow-ups.", "warning")
            return redirect(
                url_for("edit_engagement", engagement_id=engagement_id)
            )

        # Create child engagement
        cur.execute(
            """
            INSERT INTO engagements
            (
              user_id,
              contact_id,
              parent_engagement_id,
              engagement_type,
              occurred_at,
              requires_follow_up,
              follow_up_completed,
              created_at,
              updated_at
            )
            VALUES
            (%s, %s, %s, %s, now(), TRUE, FALSE, now(), now())
            RETURNING id
            """,
            (
                current_user.id,
                parent["contact_id"],
                parent["id"],
                parent["engagement_type"] or "call",
            ),
        )

        row = cur.fetchone()
        child_id = row["id"] if row else None

        if not child_id:
            conn.rollback()
            flash("Could not create follow-up.", "danger")
            return redirect(
                url_for("edit_engagement", engagement_id=engagement_id)
            )

        conn.commit()
        flash("Follow-up created.", "success")

        return redirect(
            url_for("edit_engagement", engagement_id=child_id)
        )

    finally:
        conn.close()
        
@app.route(
    "/engagements/<int:engagement_id>/delete",
    methods=["POST"],
    endpoint="remove_engagement",
)
@login_required
def remove_engagement(engagement_id):
    conn = get_db()
    try:
        deleted = delete_engagement(conn, current_user.id, engagement_id)
    finally:
        try:
            conn.close()
        except Exception:
            pass

    if deleted:
        flash("Engagement deleted.", "success")
    else:
        flash("Engagement not found.", "warning")

    next_url = (request.form.get("next") or "").strip() or url_for("contacts")
    return redirect(next_url)

@app.route(
    "/engagements/<int:engagement_id>/followup/done",
    methods=["POST"],
    endpoint="engagement_followup_done",
)
@login_required
def engagement_followup_done(engagement_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            UPDATE engagements
            SET
              follow_up_completed = true,
              follow_up_completed_at = now(),
              updated_at = now()
            WHERE id = %s
              AND user_id = %s
              AND parent_engagement_id IS NOT NULL
            """,
            (engagement_id, current_user.id),
        )
        if cur.rowcount == 0:
            conn.rollback()
            flash("Follow-up not found.", "warning")
        else:
            conn.commit()
            flash("Follow-up marked done.", "success")

    except Exception as e:
        conn.rollback()
        flash(f"Could not mark follow-up done: {e}", "danger")

    finally:
        try:
            conn.close()
        except Exception:
            pass

    next_url = (request.form.get("next") or "").strip() or url_for("contacts")
    return redirect(next_url)

@app.route("/engagements/<int:engagement_id>/edit", methods=["GET", "POST"])
@login_required
def edit_engagement(engagement_id):

    conn = get_db()
    cur = conn.cursor()

    # -------------------------
    # Load engagement
    # -------------------------
    cur.execute(
        """
        SELECT
          id,
          user_id,
          contact_id,
          parent_engagement_id,
          engagement_type,
          occurred_at,
          outcome,
          notes,
          transcript_raw,
          summary_clean,
          requires_follow_up,
          follow_up_due_at,
          follow_up_completed,
          follow_up_completed_at
        FROM engagements
        WHERE id = %s
          AND user_id = %s
        """,
        (engagement_id, current_user.id),
    )

    e = cur.fetchone()

    if not e:
        conn.close()
        flash("Engagement not found.", "danger")
        return redirect(url_for("contacts"))

    is_child = e["parent_engagement_id"] is not None


    # -------------------------
    # Load parent engagement if editing a follow-up
    # -------------------------
    parent_engagement = None

    if is_child:
        cur.execute(
            """
            SELECT
              id,
              engagement_type,
              occurred_at,
              outcome,
              notes,
              summary_clean,
              follow_up_due_at
            FROM engagements
            WHERE id = %s
              AND user_id = %s
            """,
            (e["parent_engagement_id"], current_user.id),
        )

        parent_engagement = cur.fetchone()


    # -------------------------
    # Load ALL child follow-ups if editing parent
    # -------------------------
    child_followups = []
    child_fu = None
    
    if not is_child:
        cur.execute(
            """
            SELECT
              id,
              engagement_type,
              occurred_at,
              outcome,
              notes,
              summary_clean,
              follow_up_due_at,
              follow_up_completed,
              follow_up_completed_at
            FROM engagements
            WHERE user_id = %s
              AND parent_engagement_id = %s
            ORDER BY
              follow_up_completed ASC,
              follow_up_due_at ASC NULLS LAST,
              occurred_at DESC
            """,
            (current_user.id, e["id"]),
        )
    
        child_followups = cur.fetchall() or []
        # Compatibility layer (keep existing fu_* variables working)

        child_fu = child_followups[0] if child_followups else None
        fu_requires = bool(child_fu)
        fu_child_id = child_fu["id"] if child_fu else None
        fu_due = child_fu["follow_up_due_at"] if child_fu else None

    # =========================================================
    # POST
    # =========================================================

    if request.method == "POST":

        engagement_type = (request.form.get("engagement_type") or "call").strip()

        outcome = (request.form.get("outcome") or "").strip() or None
        notes = (request.form.get("notes") or "").strip() or None
        transcript_raw = (request.form.get("transcript_raw") or "").strip() or None
        summary_clean = (request.form.get("summary_clean") or "").strip() or None
        follow_up_completed_at = request.form.get("follow_up_completed_at") or None


        # -------------------------
        # occurred_at
        # -------------------------
        occurred_raw = (request.form.get("occurred_at") or "").strip()

        if occurred_raw:
            try:
                occurred_at = datetime.fromisoformat(occurred_raw)
                if occurred_at.tzinfo:
                    occurred_at = occurred_at.replace(tzinfo=None)
            except ValueError:
                occurred_at = e["occurred_at"]
        else:
            occurred_at = e["occurred_at"]


        # -------------------------
        # follow-up fields
        # -------------------------
        requires_follow_up = (request.form.get("requires_follow_up") == "on")
        follow_up_completed = (request.form.get("follow_up_completed") == "on")
        
        complete_after_save = request.form.get("complete_after_save") == "1"
        complete_and_add_next = request.form.get("complete_and_add_next") == "1"
        
        follow_up_due_at = None
        follow_up_completed_at = None
        
        if is_child:
            fu_raw = (request.form.get("follow_up_due_at") or "").strip()
        
            if fu_raw:
                try:
                    fu_dt = datetime.fromisoformat(fu_raw)
        
                    # datetime-local is naive local time, so attach app/user timezone
                    if fu_dt.tzinfo is None:
                        fu_dt = fu_dt.replace(tzinfo=get_user_tz())
                    else:
                        fu_dt = fu_dt.astimezone(get_user_tz())
        
                    follow_up_due_at = fu_dt
                except ValueError:
                    follow_up_due_at = e.get("follow_up_due_at")
            else:
                follow_up_due_at = None
        
            # Normal save reopens a completed follow-up unless user explicitly chose save+complete
            if complete_after_save or complete_and_add_next:
                follow_up_completed = True
                follow_up_completed_at = datetime.now(get_user_tz())
            else:
                follow_up_completed = False
                follow_up_completed_at = None
        
        else:
            if requires_follow_up:
                fu_raw = (request.form.get("follow_up_due_at") or "").strip()
        
                if fu_raw:
                    try:
                        fu_dt = datetime.fromisoformat(fu_raw)
        
                        if fu_dt.tzinfo is None:
                            fu_dt = fu_dt.replace(tzinfo=get_user_tz())
                        else:
                            fu_dt = fu_dt.astimezone(get_user_tz())
        
                        follow_up_due_at = fu_dt
        
                    except ValueError:
                        requires_follow_up = False
        
                if follow_up_completed:
                    follow_up_completed_at = datetime.now(get_user_tz())
                    
        # =========================================================
        # UPDATE PARENT ENGAGEMENT
        # =========================================================

        if not is_child:

            cur.execute(
                """
                UPDATE engagements
                SET
                  engagement_type = %s,
                  occurred_at = %s,
                  outcome = %s,
                  notes = %s,
                  transcript_raw = %s,
                  summary_clean = %s,
                  updated_at = now()
                WHERE id = %s
                  AND user_id = %s
                """,
                (
                    engagement_type,
                    occurred_at,
                    outcome,
                    notes,
                    transcript_raw,
                    summary_clean,
                    engagement_id,
                    current_user.id,
                ),
            )


            # --------------------------------
            # Follow-up child logic
            # --------------------------------

            if requires_follow_up:

                if child_fu:

                    cur.execute(
                        """
                        UPDATE engagements
                        SET
                          follow_up_due_at = %s,
                          follow_up_completed = %s,
                          follow_up_completed_at = %s,
                          updated_at = now()
                        WHERE id = %s
                          AND user_id = %s
                        """,
                        (
                            follow_up_due_at,
                            follow_up_completed,
                            follow_up_completed_at,
                            child_fu["id"],
                            current_user.id,
                        ),
                    )

                else:

                    cur.execute(
                        """
                        INSERT INTO engagements
                        (
                          user_id,
                          contact_id,
                          parent_engagement_id,
                          engagement_type,
                          occurred_at,
                          requires_follow_up,
                          follow_up_due_at,
                          follow_up_completed,
                          follow_up_completed_at,
                          created_at,
                          updated_at
                        )
                        VALUES
                        (%s,%s,%s,%s,%s,TRUE,%s,%s,%s,now(),now())
                        """,
                        (
                            current_user.id,
                            e["contact_id"],
                            engagement_id,
                            engagement_type,
                            occurred_at,
                            follow_up_due_at,
                            follow_up_completed,
                            follow_up_completed_at,
                        ),
                    )

        # =========================================================
        # UPDATE CHILD FOLLOW-UP
        # =========================================================

        else:

            cur.execute(
                """
                UPDATE engagements
                SET
                  engagement_type = %s,
                  occurred_at = %s,
                  outcome = %s,
                  notes = %s,
                  transcript_raw = %s,
                  summary_clean = %s,
                  follow_up_due_at = %s,
                  follow_up_completed = %s,
                  follow_up_completed_at = %s,
                  updated_at = now()
                WHERE id = %s
                  AND user_id = %s
                """,
                (
                    engagement_type,
                    occurred_at,
                    outcome,
                    notes,
                    transcript_raw,
                    summary_clean,
                    follow_up_due_at,
                    follow_up_completed,
                    follow_up_completed_at,
                    engagement_id,
                    current_user.id,
                ),
            )

            # --------------------------------
            # Create next follow-up (chain)
            # --------------------------------
            create_next = request.form.get("create_next_followup") == "1"

            next_type = (request.form.get("next_engagement_type") or "call").strip()
            next_notes = (request.form.get("next_notes") or "").strip() or None
            next_due_raw = (request.form.get("next_follow_up_due_at") or "").strip()

            next_due = None

            if next_due_raw:
                try:
                    next_dt = datetime.fromisoformat(next_due_raw)

                    if next_dt.tzinfo is None:
                        next_dt = next_dt.replace(tzinfo=get_user_tz())
                    else:
                        next_dt = next_dt.astimezone(get_user_tz())

                    next_due = next_dt
                except ValueError:
                    next_due = None

            # Only create if checkbox is checked and due date exists
            if create_next and next_due:
                cur.execute(
                    """
                    INSERT INTO engagements
                    (
                      user_id,
                      contact_id,
                      parent_engagement_id,
                      engagement_type,
                      occurred_at,
                      notes,
                      requires_follow_up,
                      follow_up_due_at,
                      follow_up_completed,
                      created_at,
                      updated_at
                    )
                    VALUES
                    (%s,%s,%s,%s,now(),%s,TRUE,%s,FALSE,now(),now())
                    """,
                    (
                        current_user.id,
                        e["contact_id"],
                        e["parent_engagement_id"],
                        next_type,
                        next_notes,
                        next_due,
                    ),
                )
        conn.commit()
        conn.close()

        flash("Engagement updated.", "success")

        return redirect(
            url_for("edit_contact", contact_id=e["contact_id"]) + "#engagements"
        )
    # =========================================================
    # GET UI STATE
    # =========================================================

    fu_requires = bool(child_fu)
    fu_due = child_fu["follow_up_due_at"] if child_fu else None
    fu_done = bool(child_fu["follow_up_completed"]) if child_fu else False
    fu_done_at = child_fu["follow_up_completed_at"] if child_fu else None
    fu_child_id = child_fu["id"] if child_fu else None

    if e.get("follow_up_due_at"):
        e["follow_up_due_at"] = normalize_followup_due(
            e["follow_up_due_at"]
        )

    conn.close()


    return render_template(
        "edit_engagement.html",
        e=e,
        parent_engagement=parent_engagement,
        child_followups=child_followups,
        fu_requires=fu_requires,
        fu_due=fu_due,
        fu_done=fu_done,
        fu_done_at=fu_done_at,
        fu_child_id=fu_child_id,
        active_page="contacts",
    )
            
@app.route(
    "/integrations/activepipe/contact/<int:contact_id>/export.csv",
    endpoint="activepipe_export_contact_csv",
)
@login_required
def activepipe_export_contact_csv_single(contact_id: int):
    conn = get_db()
    cur = conn.cursor()

    # Tenant-safe fetch of contact
    cur.execute(
        """
        SELECT
          id,
          first_name,
          last_name,
          name,
          email,
          phone,
          current_address,
          current_city,
          current_state,
          current_zip
        FROM contacts
        WHERE id = %s AND user_id = %s
        """,
        (contact_id, current_user.id),
    )
    contact = cur.fetchone()

    if not contact:
        conn.close()
        abort(404)

    # Fetch existing ActivePipe integration payload (if any)
    cur.execute(
        """
        SELECT payload_json
        FROM contact_integrations
        WHERE user_id = %s
          AND contact_id = %s
          AND integration_key = 'activepipe'
        """,
        (current_user.id, contact_id),
    )
    row = cur.fetchone()
    payload = (row.get("payload_json") if row else None) or {}

    # Emit 1-row CSV (header + row)
    mode = (request.args.get("mode") or "").strip().lower()
    if mode not in ("basic", "extended"):
        mode = "basic"
    
    headers = ACTIVEPIPE_HEADERS_EXTENDED if mode == "extended" else ACTIVEPIPE_HEADERS_BASIC
    csv_bytes = emit_single_contact_csv(contact, payload, headers=headers)
    

    # Update last_exported_at, create integration row if missing
    cur.execute(
        """
        INSERT INTO contact_integrations
            (user_id, contact_id, integration_key, payload_json, last_exported_at, created_at, updated_at)
        VALUES
            (%s, %s, 'activepipe', %s::jsonb, NOW(), NOW(), NOW())
        ON CONFLICT (user_id, contact_id, integration_key)
        DO UPDATE SET
            last_exported_at = NOW(),
            updated_at = NOW()
        """,
        (current_user.id, contact_id, json.dumps(payload)),
    )

    conn.commit()
    conn.close()

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"activepipe_contact_{contact_id}_{mode}_{ts}.csv"
    return Response(
        csv_bytes,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@app.route("/integrations/activepipe/export.csv", methods=["GET"])
@login_required
def activepipe_bulk_export_csv():
    """
    Bulk ActivePipe export.

    Query params:
      - mode=basic|extended (default: basic)

    Guarantees:
      - Tenant scoped by current_user.id
      - Deterministic order
      - Always returns header row, even with 0 contacts
      - last_exported_at upserted for exported contacts
    """
    mode = (request.args.get("mode") or "").strip().lower()
    if mode not in ("basic", "extended"):
        mode = "basic"

    headers = ACTIVEPIPE_HEADERS_EXTENDED if mode == "extended" else ACTIVEPIPE_HEADERS_BASIC

    conn = get_db()
    cur = conn.cursor()

    # Pull all tenant contacts plus any existing ActivePipe payload
    cur.execute(
        """
        SELECT DISTINCT ON (LOWER(TRIM(c.email)))
            c.*,
            ci.payload_json AS ap_payload
        FROM contacts c
        LEFT JOIN contact_integrations ci
          ON ci.user_id = c.user_id
         AND ci.contact_id = c.id
         AND ci.integration_key = 'activepipe'
        WHERE c.user_id = %s
          AND c.email IS NOT NULL
          AND TRIM(c.email) <> ''
        ORDER BY
            LOWER(TRIM(c.email)) ASC,
            c.updated_at DESC NULLS LAST,
            c.id DESC
        """,
        (current_user.id,),
    )
    rows = cur.fetchall() or []

    # Build CSV
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()

    contact_ids = []
    for r in rows:
        # With RealDictCursor, r is dict-like.
        contact = dict(r)
        payload = contact.pop("ap_payload", None)

        ap_row = build_activepipe_row(contact, payload)
        writer.writerow(ap_row)

        if contact.get("id") is not None:
            contact_ids.append(contact["id"])

    csv_bytes = buf.getvalue().encode("utf-8")

    # Update last_exported_at for exported contacts
    if contact_ids:
        cur.execute(
            """
            INSERT INTO contact_integrations
                (user_id, contact_id, integration_key, last_exported_at, created_at, updated_at)
            SELECT
                %s AS user_id,
                x.contact_id,
                'activepipe' AS integration_key,
                NOW() AS last_exported_at,
                NOW() AS created_at,
                NOW() AS updated_at
            FROM UNNEST(%s::bigint[]) AS x(contact_id)
            ON CONFLICT (user_id, contact_id, integration_key)
            DO UPDATE SET
                last_exported_at = NOW(),
                updated_at = NOW()
            """,
            (current_user.id, contact_ids),
        )

    conn.commit()
    conn.close()

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"activepipe_export_{mode}_{ts}.csv"

    resp = make_response(csv_bytes)
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


# =========================================================
# Phase 5 (v0.11.0): Tasks
# Authoritative spec: Ulysses_CRM_Phase_5_Design_and_Scope_v2.md
# Local-first
# =========================================================


@app.route("/tasks")
@login_required
def tasks_list():
    raw_status = (request.args.get("status") or "").strip().lower()

    # Default behavior: /tasks shows OPEN tasks
    if raw_status == "":
        status = "open"
    # Explicit "all" means no status filter
    elif raw_status == "all":
        status = None
    else:
        status = raw_status

    if status and status not in TASK_STATUSES:
        flash("Invalid task status filter.", "warning")
        return redirect(url_for("tasks_list"))

    conn = get_db()
    try:
        cur = conn.cursor()
        tasks = list_tasks_for_user(cur, current_user.id, status=status)

        # ---- Overdue computation (local time) ----
        tz = get_user_tz()
        now_local = datetime.now(tz)

        def _as_local(dt):
            if not dt:
                return None
            # normalize naive timestamps as UTC (consistent with rest of app)
            if getattr(dt, "tzinfo", None) is None:
                dt = dt.replace(tzinfo=timezone.utc)
            try:
                return dt.astimezone(tz)
            except Exception:
                return None

        def _task_due_local(t):
            # Prefer due_at, else treat due_date as 9:00 AM local
            due_at = t.get("due_at")
            if due_at:
                return _as_local(due_at)

            due_date = t.get("due_date")
            if due_date:
                try:
                    return datetime(due_date.year, due_date.month, due_date.day, 9, 0, 0, tzinfo=tz)
                except Exception:
                    return None

            return None

        for t in tasks:
            due_local = _task_due_local(t)
            t["due_local"] = due_local
            t["is_overdue"] = bool(
                due_local
                and due_local < now_local
                and t.get("status") not in ("completed", "canceled")
            )
            
        # ---- /Overdue computation ----

        # Build contact_id -> display_name map for UI polish
        contact_ids = [t.get("contact_id") for t in tasks if t.get("contact_id")]
        contact_map = {}

        if contact_ids:
            contact_ids = sorted(set(contact_ids))
            cur.execute(
                """
                SELECT
                  id,
                  COALESCE(
                    NULLIF(TRIM(name), ''),
                    NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                    '(Unnamed)'
                  ) AS display_name
                FROM contacts
                WHERE user_id = %s
                  AND id = ANY(%s::int[])
                """,
                (current_user.id, contact_ids),
            )
            rows = cur.fetchall() or []
            contact_map = {r["id"]: r["display_name"] for r in rows}

        # Build professional_id -> name map for UI polish (multi-tenant safe)
        professional_map = {}
        professional_ids = [t.get("professional_id") for t in tasks if t.get("professional_id")]

        if professional_ids:
            professional_ids = sorted(set(professional_ids))
            cur.execute(
                """
                SELECT id, name
                FROM professionals
                WHERE user_id = %s
                  AND id = ANY(%s::int[])
                """,
                (current_user.id, professional_ids),
            )
            rows = cur.fetchall() or []
            professional_map = {r["id"]: r["name"] for r in rows}

        return render_template(
            "tasks/list.html",
            tasks=tasks,
            status=(status or "all"),
            statuses=TASK_STATUSES,
            contact_map=contact_map,
            professional_map=professional_map,
        )
    finally:
        conn.close()

@app.route("/tasks/new", methods=["GET", "POST"])
@login_required
def tasks_new():
    conn = get_db()
    cur = conn.cursor()

    # Prefill from querystring (coming from contact page button)
    prefill_contact_id = request.args.get("contact_id", type=int)
    next_url = (request.args.get("next") or "").strip() or None

    prefill_contact_name = ""
    if prefill_contact_id:
        cur.execute(
            """
            SELECT
              COALESCE(
                NULLIF(TRIM(name), ''),
                NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                '(Unnamed)'
              ) AS display_name
            FROM contacts
            WHERE user_id = %s AND id = %s
            """,
            (current_user.id, prefill_contact_id),
        )
        row = cur.fetchone()
        prefill_contact_name = (row["display_name"] if row else "") or ""

    if request.method == "POST":
        next_post = (request.form.get("next") or "").strip() or url_for("tasks_list")

        data = {
            "title": (request.form.get("title") or "").strip(),
            "description": (request.form.get("description") or "").strip() or None,
            "task_type": (request.form.get("task_type") or "").strip() or None,
            "priority": (request.form.get("priority") or "").strip() or None,
            "status": (request.form.get("status") or "open").strip(),
            "contact_id": request.form.get("contact_id", type=int),
            "transaction_id": request.form.get("transaction_id", type=int),
            "engagement_id": request.form.get("engagement_id", type=int),
            "professional_id": request.form.get("professional_id", type=int),
            "due_date": (request.form.get("due_date") or "").strip() or None,
            "due_at": parse_local_datetime_input(request.form.get("due_at")),
        }

        # Guardrails
        if not data["title"]:
            flash("Title is required.", "warning")
            return redirect(request.full_path)

        try:
            task_id = create_task(cur, current_user.id, data)
            conn.commit()
            flash("Task created.", "success")
            return redirect(next_post or url_for("tasks_view", task_id=task_id))
        except Exception as e:
            conn.rollback()
            flash(f"Could not create task: {e}", "danger")
        finally:
            conn.close()

    # GET
    modal = (request.args.get("modal") == "1") or (request.headers.get("X-Requested-With") == "XMLHttpRequest")

    transactions = []
    engagements = []

    if prefill_contact_id:
        # Recent transactions for this contact (limit 5)
        cur.execute(
            """
            SELECT
              id,
              COALESCE(
                NULLIF(TRIM(address), ''),
                NULLIF(TRIM(address_line), ''),
                ''
              ) AS address,
              transaction_type,
              status,
              expected_close_date
            FROM transactions
            WHERE user_id = %s AND contact_id = %s
            ORDER BY COALESCE(expected_close_date, updated_at) DESC, id DESC
            LIMIT 5
            """,
            (current_user.id, prefill_contact_id),
        )
        transactions = cur.fetchall()

        # Recent engagements for this contact (limit 15)
        cur.execute(
            """
            SELECT
              id,
              engagement_type,
              occurred_at,
              COALESCE(
                NULLIF(TRIM(summary_clean), ''),
                NULLIF(TRIM(notes), ''),
                ''
              ) AS summary_display
            FROM engagements
            WHERE user_id = %s AND contact_id = %s
            ORDER BY occurred_at DESC, id DESC
            LIMIT 15
            """,
            (current_user.id, prefill_contact_id),
        )
        engagements = cur.fetchall()

    conn.close()

    return render_template(
        "tasks/form_modal.html" if modal else "tasks/form.html",
        mode="new",
        task=None,
        statuses=TASK_STATUSES,
        next_url=next_url,
        prefill_contact_id=prefill_contact_id,
        prefill_contact_name=prefill_contact_name,
        transactions=transactions,
        engagements=engagements,
    )

@app.route("/tasks/modal/new")
@login_required
def tasks_modal_new():
    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)

        prefill_contact_id = request.args.get("contact_id", type=int)
        next_url = (request.args.get("next") or "").strip() or None

        prefill_contact_name = ""
        if prefill_contact_id:
            cur.execute(
                """
                SELECT
                  COALESCE(
                    NULLIF(TRIM(name), ''),
                    NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                    '(Unnamed)'
                  ) AS display_name
                FROM contacts
                WHERE user_id = %s AND id = %s
                """,
                (current_user.id, prefill_contact_id),
            )
            row = cur.fetchone()
            prefill_contact_name = (row["display_name"] if row else "") or ""

        transactions = []
        engagements = []

        if prefill_contact_id:
            cur.execute(
                """
                SELECT
                    id,
                    status,
                    transaction_type,
                    address,
                    expected_close_date,
                    updated_at
                FROM transactions
                WHERE user_id = %s AND contact_id = %s
                ORDER BY COALESCE(expected_close_date, updated_at) DESC, id DESC
                LIMIT 25
                """,
                (current_user.id, prefill_contact_id),
            )
            transactions = cur.fetchall() or []

            cur.execute(
                """
                SELECT
                    id,
                    engagement_type,
                    occurred_at,
                    summary_clean,
                    notes
                FROM engagements
                WHERE user_id = %s AND contact_id = %s
                ORDER BY occurred_at DESC, id DESC
                LIMIT 25
                """,
                (current_user.id, prefill_contact_id),
            )
            engagements = cur.fetchall() or []

            for e in engagements:
                s = (e.get("summary_clean") or "").strip()
                if not s:
                    s = (e.get("notes") or "").strip()
                e["summary_display"] = (s[:80] + "...") if len(s) > 80 else s

        return render_template(
            "tasks/form_modal.html",
            mode="new",
            task=None,
            statuses=TASK_STATUSES,
            next_url=next_url,
            prefill_contact_id=prefill_contact_id,
            prefill_contact_name=prefill_contact_name,
            form_action=url_for("tasks_new"),
            transactions=transactions,
            engagements=engagements,
        )
    finally:
        conn.close()

@app.route("/tasks/<int:task_id>")
@login_required
def tasks_view(task_id):
    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        task = get_task(cur, current_user.id, task_id)
        if not task:
            abort(404)

        # Contact display name (existing)
        contact_name = None
        if task.get("contact_id"):
            cur.execute(
                """
                SELECT
                  COALESCE(
                    NULLIF(TRIM(name), ''),
                    NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                    '(Unnamed)'
                  ) AS display_name
                FROM contacts
                WHERE user_id = %s AND id = %s
                """,
                (current_user.id, task["contact_id"]),
            )
            row = cur.fetchone()
            contact_name = row["display_name"] if row else None

        # Contextual wildcard display data
        transaction = None
        transactions = []

        engagement = None
        engagements = []

        professional = None
        professionals = []
        # Professionals: always resolve selected professional (scoped)
        if task.get("professional_id"):
            cur.execute(
                """
                SELECT id, name, category, company
                FROM professionals
                WHERE id = %s AND user_id = %s
                """,
                (task["professional_id"], current_user.id),
            )
            professional = cur.fetchone()
        
        # Do not load a professionals list on the view page
        professionals = []

        # Transactions: if selected show 1, else show recent for contact
        if task.get("transaction_id"):
            cur.execute(
                """
                SELECT
                    id,
                    status,
                    transaction_type,
                    address,
                    expected_close_date,
                    updated_at
                FROM transactions
                WHERE id = %s AND user_id = %s
                """,
                (task["transaction_id"], current_user.id),
            )
            transaction = cur.fetchone()

        elif task.get("contact_id"):
            cur.execute(
                """
                SELECT
                    id,
                    status,
                    transaction_type,
                    address,
                    expected_close_date,
                    updated_at
                FROM transactions
                WHERE contact_id = %s AND user_id = %s
                ORDER BY COALESCE(expected_close_date, updated_at) DESC, id DESC
                LIMIT 10
                """,
                (task["contact_id"], current_user.id),
            )
            transactions = cur.fetchall() or []

        # Engagements: if selected show 1, else show recent for contact
        if task.get("engagement_id"):
            cur.execute(
                """
                SELECT
                    id,
                    engagement_type,
                    occurred_at,
                    summary_clean,
                    notes
                FROM engagements
                WHERE id = %s AND user_id = %s
                """,
                (task["engagement_id"], current_user.id),
            )
            engagement = cur.fetchone()
            if engagement:
                summary = (engagement.get("summary_clean") or "").strip()
                if not summary:
                    summary = (engagement.get("notes") or "").strip()
                engagement["summary_display"] = summary

        elif task.get("contact_id"):
            engagements = []
            
        # Professionals: show selected only (no global list on task view)
        professional = None
        professionals = []
        
        if task.get("professional_id"):
            cur.execute(
                """
                SELECT id, name, category, company
                FROM professionals
                WHERE id = %s AND user_id = %s
                """,
                (task["professional_id"], current_user.id),
            )
            professional = cur.fetchone()
        
        # Never load a global professionals list on the task view page
        professionals = []

        return render_template(
            "tasks/view.html",
            task=task,
            contact_name=contact_name,
            transaction=transaction,
            transactions=transactions,
            engagement=engagement,
            engagements=engagements,
            professional=professional,
            professionals=professionals,
        )
    finally:
        conn.close()

@app.route("/tasks/<int:task_id>/edit", methods=["GET", "POST"])
@login_required
def tasks_edit(task_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        task = get_task(cur, current_user.id, task_id)
        if not task:
            abort(404)

        # Contact display name for UI (avoid "Contact #X")
        contact_name = None
        if task.get("contact_id"):
            cur.execute(
                """
                SELECT
                  COALESCE(
                    NULLIF(TRIM(name), ''),
                    NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                    '(Unnamed)'
                  ) AS display_name
                FROM contacts
                WHERE user_id = %s AND id = %s
                """,
                (current_user.id, task["contact_id"]),
            )
            row = cur.fetchone()
            contact_name = row["display_name"] if row else None

        if request.method == "POST":
            form = request.form
            data = {
                "title": form.get("title"),
                "description": form.get("description") or None,
                "task_type": form.get("task_type") or None,
                "priority": form.get("priority") or None,
                "status": form.get("status") or "open",
                "contact_id": form.get("contact_id") or None,
                "transaction_id": form.get("transaction_id") or None,
                "engagement_id": form.get("engagement_id") or None,
                "professional_id": form.get("professional_id") or None,
                "due_date": form.get("due_date") or None,
                "due_at": parse_local_datetime_input(form.get("due_at")),
            }

            try:
                update_task(cur, current_user.id, task_id, data)
                conn.commit()
                flash("Task updated.", "success")
                next_post = (request.form.get("next") or "").strip() or url_for("tasks_list")
                return redirect(next_post)

            except Exception as e:
                conn.rollback()
                flash(f"Could not update task: {e}", "danger")
        # Professional display name for UI (avoid "Professional #X")
        professional_name = None
        if task.get("professional_id"):
            cur.execute(
                """
                SELECT name
                FROM professionals
                WHERE user_id = %s AND id = %s
                """,
                (current_user.id, task["professional_id"]),
            )
            prow = cur.fetchone()
            professional_name = (prow["name"] if prow else None)

        return render_template(
            "tasks/form.html",
            mode="edit",
            task=task,
            statuses=TASK_STATUSES,
            contact_name=contact_name,
            professional_name=professional_name,
                        
        )
    finally:
        conn.close()

@app.route("/tasks/modal/<int:task_id>/edit")
@login_required
def tasks_modal_edit(task_id):
    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        task = get_task(cur, current_user.id, task_id)
        if not task:
            abort(404)

        transactions = []
        engagements = []

        contact_id = task.get("contact_id")
        contact_name = None
        if contact_id:
            cur.execute(
                """
                SELECT
                  COALESCE(
                    NULLIF(TRIM(name), ''),
                    NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                    '(Unnamed)'
                  ) AS display_name
                FROM contacts
                WHERE user_id = %s AND id = %s
                """,
                (current_user.id, contact_id),
            )
            row = cur.fetchone()
            contact_name = row["display_name"] if row else None

        if contact_id:
            cur.execute(
                """
                SELECT
                    id,
                    status,
                    transaction_type,
                    address,
                    expected_close_date,
                    updated_at
                FROM transactions
                WHERE user_id = %s AND contact_id = %s
                ORDER BY COALESCE(expected_close_date, updated_at) DESC, id DESC
                LIMIT 25
                """,
                (current_user.id, contact_id),
            )
            transactions = cur.fetchall() or []

            cur.execute(
                """
                SELECT
                    id,
                    engagement_type,
                    occurred_at,
                    summary_clean,
                    notes
                FROM engagements
                WHERE user_id = %s AND contact_id = %s
                ORDER BY occurred_at DESC, id DESC
                LIMIT 25
                """,
                (current_user.id, contact_id),
            )
            engagements = cur.fetchall() or []

            for e in engagements:
                s = (e.get("summary_clean") or "").strip()
                if not s:
                    s = (e.get("notes") or "").strip()
                e["summary_display"] = (s[:80] + "...") if len(s) > 80 else s
        # Professional display name for UI (avoid "Professional #X")
        professional_name = None
        if task.get("professional_id"):
            cur.execute(
                """
                SELECT name
                FROM professionals
                WHERE user_id = %s AND id = %s
                """,
                (current_user.id, task["professional_id"]),
            )
            prow = cur.fetchone()
            professional_name = (prow["name"] if prow else None)

        return render_template(
            "tasks/form_modal.html",
            mode="edit",
            task=task,
            statuses=TASK_STATUSES,
            next_url=(request.args.get("next") or "").strip() or None,
            prefill_contact_id=None,
            prefill_contact_name=contact_name or "",
            contact_name=contact_name,
            professional_name=professional_name,
            form_action=url_for("tasks_edit", task_id=task_id),
            transactions=transactions,
            engagements=engagements,
        )
    finally:
        conn.close()

# -------------------------
# Task actions (POST only)
# -------------------------

@app.route("/tasks/options")
@login_required
def tasks_options():
    contact_id = request.args.get("contact_id", type=int)
    if not contact_id:
        return jsonify({"transactions": [], "engagements": []})

    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)

        cur.execute(
            """
            SELECT id, status, transaction_type, address, expected_close_date, updated_at
            FROM transactions
            WHERE user_id = %s AND contact_id = %s
            ORDER BY COALESCE(expected_close_date, updated_at) DESC, id DESC
            LIMIT 25
            """,
            (current_user.id, contact_id),
        )
        transactions = cur.fetchall() or []

        cur.execute(
            """
            SELECT id, engagement_type, occurred_at, summary_clean, notes
            FROM engagements
            WHERE user_id = %s AND contact_id = %s
            ORDER BY occurred_at DESC, id DESC
            LIMIT 25
            """,
            (current_user.id, contact_id),
        )
        engagements = cur.fetchall() or []

        out_eng = []
        for e in engagements:
            s = (e.get("summary_clean") or "").strip() or (e.get("notes") or "").strip()
            if len(s) > 80:
                s = s[:80] + "..."
            out_eng.append(
                {
                    "id": e["id"],
                    "engagement_type": e.get("engagement_type") or "",
                    "occurred_at": (e["occurred_at"].date().isoformat() if e.get("occurred_at") else ""),
                    "summary": s,
                }
            )

        out_tx = []
        for tx in transactions:
            out_tx.append(
                {
                    "id": tx["id"],
                    "address": tx.get("address") or "",
                    "transaction_type": tx.get("transaction_type") or "",
                    "status": tx.get("status") or "",
                    "expected_close_date": (tx["expected_close_date"].isoformat() if tx.get("expected_close_date") else ""),
                }
            )

        return jsonify({"transactions": out_tx, "engagements": out_eng})
    finally:
        conn.close()

@app.route("/tasks/<int:task_id>/complete", methods=["POST"])
@login_required
def tasks_complete(task_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        # verify ownership first
        task = get_task(cur, current_user.id, task_id)
        if not task:
            abort(404)

        complete_task(cur, current_user.id, task_id)
        conn.commit()
        flash("Task marked completed.", "success")
    except Exception as e:
        conn.rollback()
        flash(f"Could not complete task: {e}", "danger")
    finally:
        conn.close()

    return redirect(request.referrer or url_for("tasks_view", task_id=task_id))


@app.route("/tasks/<int:task_id>/snooze", methods=["POST"])
@login_required
def tasks_snooze(task_id):
    snoozed_until_str = (request.form.get("snoozed_until") or "").strip()
    if not snoozed_until_str:
        flash("Please provide a snooze date/time.", "warning")
        return redirect(request.referrer or url_for("tasks_view", task_id=task_id))

    # Accept HTML datetime-local like: 2025-12-30T18:30
    # We'll parse as naive local time and store as timestamptz; Postgres will interpret with server TZ.
    try:
        snoozed_until = datetime.fromisoformat(snoozed_until_str)
    except ValueError:
        flash("Invalid snooze date/time format.", "warning")
        return redirect(request.referrer or url_for("tasks_view", task_id=task_id))

    conn = get_db()
    try:
        cur = conn.cursor()
        task = get_task(cur, current_user.id, task_id)
        if not task:
            abort(404)

        snooze_task(cur, current_user.id, task_id, snoozed_until)
        conn.commit()
        flash("Task snoozed.", "success")
    except Exception as e:
        conn.rollback()
        flash(f"Could not snooze task: {e}", "danger")
    finally:
        conn.close()

    return redirect(request.referrer or url_for("tasks_view", task_id=task_id))


@app.route("/tasks/<int:task_id>/reopen", methods=["POST"])
@login_required
def tasks_reopen(task_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        reopen_task(cur, current_user.id, task_id)
        conn.commit()

        flash("Task reopened. Update details as needed.", "info")
        return redirect(url_for("tasks_edit", task_id=task_id))

    except Exception:
        conn.rollback()
        app.logger.exception("Task reopen failed")
        flash("Could not reopen task.", "danger")
        return redirect(url_for("tasks_view", task_id=task_id))

    finally:
        conn.close()

@app.route("/tasks/<int:task_id>/cancel", methods=["POST"])
@login_required
def tasks_cancel(task_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        task = get_task(cur, current_user.id, task_id)
        if not task:
            abort(404)

        cancel_task(cur, current_user.id, task_id)
        conn.commit()
        flash("Task canceled.", "success")
    except Exception as e:
        conn.rollback()
        flash(f"Could not cancel task: {e}", "danger")
    finally:
        conn.close()

    return redirect(request.referrer or url_for("tasks_view", task_id=task_id))

@app.route("/tasks/<int:task_id>/delete", methods=["POST"])
@login_required
def tasks_delete(task_id):
    next_post = (request.form.get("next") or "").strip() or url_for("tasks_list")

    conn = get_db()
    try:
        cur = conn.cursor()

        # verify ownership first
        task = get_task(cur, current_user.id, task_id)
        if not task:
            abort(404)

        ok = delete_task(cur, current_user.id, task_id)
        conn.commit()

        if ok:
            flash("Task deleted.", "success")
        else:
            flash("Task not deleted.", "warning")

    except Exception as e:
        conn.rollback()
        flash(f"Could not delete task: {e}", "danger")
    finally:
        conn.close()

    return redirect(next_post)

@app.route("/add_interaction/<int:contact_id>", methods=["POST"])
@login_required
def add_interaction(contact_id):
    kind = (request.form.get("kind") or "").strip()
    happened_at = request.form.get("happened_at") or None
    notes = (request.form.get("notes") or "").strip()

    time_hour = (request.form.get("time_hour") or "").strip()
    time_minute = (request.form.get("time_minute") or "").strip()
    time_ampm = (request.form.get("time_ampm") or "").strip()

    time_of_day = None
    if time_hour and time_minute and time_ampm:
        time_of_day = f"{time_hour}:{time_minute} {time_ampm}"

    if not kind:
        return redirect(url_for("edit_contact", contact_id=contact_id))

    conn = get_db()
    cur = conn.cursor()

    # Tenant boundary: the parent contact must belong to the current user.
    cur.execute(
        "SELECT id FROM contacts WHERE id = %s AND user_id = %s",
        (contact_id, current_user.id),
    )
    if not cur.fetchone():
        conn.close()
        return "Contact not found", 404

    cur.execute(
        """
        INSERT INTO interactions (user_id, contact_id, kind, happened_at, time_of_day, notes)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (current_user.id, contact_id, kind, happened_at, time_of_day, notes),
    )
    conn.commit()
    conn.close()
    return redirect(url_for("edit_contact", contact_id=contact_id))


@app.route("/delete_interaction/<int:interaction_id>")
@login_required
def delete_interaction(interaction_id):
    conn = get_db()
    cur = conn.cursor()
    # Find which contact this interaction belongs to
    cur.execute(
        "SELECT contact_id FROM interactions WHERE id = %s AND user_id = %s",
        (interaction_id, current_user.id),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        return "Interaction not found", 404

    contact_id = row["contact_id"]

    # Delete only within the current user's tenant boundary.
    cur.execute(
        "DELETE FROM interactions WHERE id = %s AND user_id = %s",
        (interaction_id, current_user.id),
    )
    conn.commit()
    conn.close()

    # Go back to that contact's edit page
    return redirect(url_for("edit_contact", contact_id=contact_id))

@app.route("/buyer/<int:contact_id>", methods=["GET", "POST"])
@login_required
def buyer_profile(contact_id):
    conn = get_db()
    cur = conn.cursor()

    # Load contact
    cur.execute("SELECT * FROM contacts WHERE id = %s AND user_id = %s", (contact_id, current_user.id))
    contact = cur.fetchone()
    if not contact:
        conn.close()
        return "Contact not found", 404

    # Load existing buyer profile (if any)
    cur.execute(
        """
        SELECT *
        FROM buyer_profiles
        WHERE contact_id = %s
        """,
        (contact_id,),
    )
    buyer_profile = cur.fetchone()

    # Buyer checklist
    if buyer_profile:
        ensure_buyer_checklist_initialized(current_user.id, contact_id)
        buyer_checklist, buyer_checklist_complete, buyer_checklist_total = get_buyer_checklist(current_user.id, contact_id)
    else:
        buyer_checklist = []
        buyer_checklist_complete = 0
        buyer_checklist_total = 0

    # Phase 3.3: Transactions (buyer sheet)
    cur.execute(
        """
        SELECT
            id,
            status,
            transaction_type,
            address,
            list_price,
            offer_price,
            expected_close_date,
            updated_at
        FROM transactions
        WHERE contact_id = %s
          AND user_id = %s
          AND transaction_type = 'buy'
        ORDER BY COALESCE(expected_close_date, updated_at) DESC, id DESC
        LIMIT 10
        """,
        (contact_id, current_user.id),
    )
    buyer_transactions = cur.fetchall()

    # Recent buyer showings involving this contact.
    # Both the Showing and membership are explicitly tenant-scoped.
    cur.execute(
        """
        SELECT
            s.id,
            s.transaction_id,
            s.showing_agent_professional_id,
            s.address_line,
            s.city,
            s.state,
            s.postal_code,
            s.scheduled_at,
            s.status,
            s.showing_agent_name,
            s.showing_agent_brokerage,
            s.showing_agent_email,
            s.showing_agent_phone,
            s.interest_level,
            s.feedback,
            s.notes,
            STRING_AGG(
                COALESCE(
                    NULLIF(TRIM(CONCAT_WS(' ', attendee.first_name, attendee.last_name)), ''),
                    NULLIF(TRIM(attendee.name), ''),
                    'Unnamed Contact'
                ),
                ', '
                ORDER BY attendee.id
            ) AS attendee_names,
            ARRAY_AGG(
                attendee.id
                ORDER BY attendee.id
            ) AS attendee_ids
        FROM showings AS s
        JOIN showing_contacts AS selected_membership
          ON selected_membership.showing_id = s.id
         AND selected_membership.user_id = %s
         AND selected_membership.contact_id = %s
        JOIN showing_contacts AS all_memberships
          ON all_memberships.showing_id = s.id
         AND all_memberships.user_id = %s
        JOIN contacts AS attendee
          ON attendee.id = all_memberships.contact_id
         AND attendee.user_id = %s
        WHERE s.user_id = %s
          AND s.showing_type = 'buyer'
        GROUP BY
            s.id,
            s.transaction_id,
            s.showing_agent_professional_id,
            s.address_line,
            s.city,
            s.state,
            s.postal_code,
            s.scheduled_at,
            s.status,
            s.showing_agent_name,
            s.showing_agent_brokerage,
            s.showing_agent_email,
            s.showing_agent_phone,
            s.interest_level,
            s.feedback,
            s.notes
        ORDER BY s.scheduled_at DESC, s.id DESC
        LIMIT 5
        """,
        (
            current_user.id,
            contact_id,
            current_user.id,
            current_user.id,
            current_user.id,
        ),
    )
    buyer_showings = cur.fetchall()

    # Prepare only the already tenant-scoped Buyer Showing records for the
    # reusable edit modal. Keep datetime-local formatting on the server so
    # browser JavaScript does not reinterpret timezone-aware timestamps.
    buyer_showings_edit_data = []
    for showing in buyer_showings:
        buyer_showings_edit_data.append(
            {
                "id": showing["id"],
                "transaction_id": showing["transaction_id"],
                "showing_agent_professional_id": (
                    showing["showing_agent_professional_id"]
                ),
                "address_line": showing["address_line"] or "",
                "city": showing["city"] or "",
                "state": showing["state"] or "",
                "postal_code": showing["postal_code"] or "",
                "scheduled_at": format_local_datetime_input(
                    showing["scheduled_at"]
                ),
                "status": showing["status"] or "scheduled",
                "showing_agent_name": showing["showing_agent_name"] or "",
                "showing_agent_brokerage": (
                    showing["showing_agent_brokerage"] or ""
                ),
                "showing_agent_email": showing["showing_agent_email"] or "",
                "showing_agent_phone": showing["showing_agent_phone"] or "",
                "interest_level": showing["interest_level"] or "",
                "feedback": showing["feedback"] or "",
                "notes": showing["notes"] or "",
                "attendee_ids": list(showing["attendee_ids"] or []),
            }
        )

    # Associated contacts are candidates for Showing attendance.
    # Association makes a contact available for selection only. It does not
    # imply that the associated contact attended a Showing.
    buyer_showing_associations = get_contact_associations(
        conn,
        current_user.id,
        contact_id,
    )

    # Handle form submissions
    if request.method == "POST":
        form_action = (request.form.get("form_action") or "").strip()

        # Branch 1: adding a subject property with Offer? status
        if form_action == "add_property":
            # Ensure a buyer_profile exists for this contact
            if not buyer_profile:
                cur.execute(
                    """
                    INSERT INTO buyer_profiles (contact_id)
                    VALUES (%s)
                    RETURNING *
                    """,
                    (contact_id,),
                )
                buyer_profile = cur.fetchone()

            address_line = (request.form.get("address_line") or "").strip()
            city = (request.form.get("city") or "").strip()
            state = (request.form.get("state") or "").strip()
            postal_code = (request.form.get("postal_code") or "").strip()
            offer_status = (request.form.get("offer_status") or "").strip()

            if address_line:
                cur.execute(
                    """
                    INSERT INTO buyer_properties (
                        buyer_profile_id,
                        address_line,
                        city,
                        state,
                        postal_code,
                        offer_status
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        buyer_profile["id"],
                        address_line,
                        city,
                        state,
                        postal_code,
                        offer_status,
                    ),
                )

            conn.commit()
            return redirect(url_for("buyer_profile", contact_id=contact_id))

        # Branch 2: saving the main buyer profile
        else:
            # Existing fields
            property_type = (request.form.get("property_type") or "").strip() or None
            timeframe = (request.form.get("timeframe") or "").strip() or None
            preapproval_status = (request.form.get("preapproval_status") or "").strip() or None
            lender_name = (request.form.get("lender_name") or "").strip() or None
            areas = (request.form.get("areas") or "").strip() or None
            property_types = (request.form.get("property_types") or "").strip() or None
            referral_source = (request.form.get("referral_source") or "").strip() or None
            notes = (request.form.get("notes") or "").strip() or None

            min_price = parse_int_or_none(request.form.get("min_price"))
            max_price = parse_int_or_none(request.form.get("max_price"))

            # Professionals fields (template fields)
            buyer_attorney_name = (request.form.get("buyer_attorney_name") or "").strip() or None
            buyer_attorney_email = (request.form.get("buyer_attorney_email") or "").strip() or None
            buyer_attorney_phone = (request.form.get("buyer_attorney_phone") or "").strip() or None
            buyer_attorney_referred = truthy_checkbox(request.form.get("buyer_attorney_referred"))

            buyer_lender_email = (request.form.get("buyer_lender_email") or "").strip() or None
            buyer_lender_phone = (request.form.get("buyer_lender_phone") or "").strip() or None
            buyer_lender_referred = truthy_checkbox(request.form.get("buyer_lender_referred"))

            buyer_inspector_name = (request.form.get("buyer_inspector_name") or "").strip() or None
            buyer_inspector_email = (request.form.get("buyer_inspector_email") or "").strip() or None
            buyer_inspector_phone = (request.form.get("buyer_inspector_phone") or "").strip() or None
            buyer_inspector_referred = truthy_checkbox(request.form.get("buyer_inspector_referred"))

            other_professionals = (request.form.get("other_professionals") or "").strip() or None

            if buyer_profile:
                # Update existing buyer profile
                cur.execute(
                    """
                    UPDATE buyer_profiles
                    SET
                      timeframe = %s,
                      min_price = %s,
                      max_price = %s,
                      areas = %s,
                      property_types = %s,
                      property_type = %s,
                      preapproval_status = %s,
                      lender_name = %s,
                      referral_source = %s,
                      notes = %s,

                      buyer_attorney_name = %s,
                      buyer_attorney_email = %s,
                      buyer_attorney_phone = %s,
                      buyer_attorney_referred = %s,

                      buyer_lender_email = %s,
                      buyer_lender_phone = %s,
                      buyer_lender_referred = %s,

                      buyer_inspector_name = %s,
                      buyer_inspector_email = %s,
                      buyer_inspector_phone = %s,
                      buyer_inspector_referred = %s,

                      other_professionals = %s
                    WHERE id = %s
                    """,
                    (
                        timeframe,
                        min_price,
                        max_price,
                        areas,
                        property_types,
                        property_type,
                        preapproval_status,
                        lender_name,
                        referral_source,
                        notes,

                        buyer_attorney_name,
                        buyer_attorney_email,
                        buyer_attorney_phone,
                        buyer_attorney_referred,

                        buyer_lender_email,
                        buyer_lender_phone,
                        buyer_lender_referred,

                        buyer_inspector_name,
                        buyer_inspector_email,
                        buyer_inspector_phone,
                        buyer_inspector_referred,

                        other_professionals,
                        buyer_profile["id"],
                    ),
                )
            else:
                # Create new buyer profile
                cur.execute(
                    """
                    INSERT INTO buyer_profiles (
                      contact_id,
                      timeframe,
                      min_price,
                      max_price,
                      areas,
                      property_types,
                      property_type,
                      preapproval_status,
                      lender_name,
                      referral_source,
                      notes,

                      buyer_attorney_name,
                      buyer_attorney_email,
                      buyer_attorney_phone,
                      buyer_attorney_referred,

                      buyer_lender_email,
                      buyer_lender_phone,
                      buyer_lender_referred,

                      buyer_inspector_name,
                      buyer_inspector_email,
                      buyer_inspector_phone,
                      buyer_inspector_referred,

                      other_professionals
                    )
                    VALUES (
                      %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      %s, %s, %s, %s,
                      %s, %s, %s,
                      %s, %s, %s, %s,
                      %s
                    )
                    RETURNING *
                    """,
                    (
                        contact_id,
                        timeframe,
                        min_price,
                        max_price,
                        areas,
                        property_types,
                        property_type,
                        preapproval_status,
                        lender_name,
                        referral_source,
                        notes,

                        buyer_attorney_name,
                        buyer_attorney_email,
                        buyer_attorney_phone,
                        buyer_attorney_referred,

                        buyer_lender_email,
                        buyer_lender_phone,
                        buyer_lender_referred,

                        buyer_inspector_name,
                        buyer_inspector_email,
                        buyer_inspector_phone,
                        buyer_inspector_referred,

                        other_professionals,
                    ),
                )
                buyer_profile = cur.fetchone()

            conn.commit()
            return redirect(url_for("buyer_profile", contact_id=contact_id))
  
    # After any POST handling: load subject properties for display
    if buyer_profile:
        cur.execute(
            """
            SELECT id, address_line, city, state, postal_code, offer_status
            FROM buyer_properties
            WHERE buyer_profile_id = %s
            ORDER BY created_at DESC
            """,
            (buyer_profile["id"],),
        )
        subject_properties = cur.fetchall()
    else:
        subject_properties = []

    # Build contact display fields for the template
    contact_name = f"{contact['first_name']} {contact['last_name']}".strip()
    contact_email = contact.get("email")
    contact_phone = contact.get("phone")

    # For now, keep professional lists empty unless you already have queries elsewhere
    pros_attorneys = []
    pros_lenders = []
    pros_inspectors = []

    return render_template(
        "buyer_profile.html",
        # contact object + convenience display fields
        contact=contact,
        c=contact,
        contact_name=contact_name,
        contact_email=contact_email,
        contact_phone=contact_phone,

        # buyer profile object under the name the template uses
        bp=buyer_profile,
        buyer_profile=buyer_profile,
        buyer=buyer_profile,

        # buyer checklist
        buyer_checklist=buyer_checklist,
        buyer_checklist_complete=buyer_checklist_complete,
        buyer_checklist_total=buyer_checklist_total,

        # subject properties, showings and other context
        subject_properties=subject_properties,
        buyer_showings=buyer_showings,
        buyer_showings_edit_data=buyer_showings_edit_data,
        buyer_showing_associations=buyer_showing_associations,
        contact_id=contact_id,
        pros_attorneys = get_professionals_for_dropdown(current_user.id, category="Attorney"),
        pros_lenders = get_professionals_for_dropdown(current_user.id, category="Lender"),
        pros_inspectors = get_professionals_for_dropdown(current_user.id, category="Inspector"),
        
        #transactions
        transactions=buyer_transactions,
        transaction_statuses=TRANSACTION_STATUSES,
    )

@app.route("/buyer/property/<int:property_id>/edit", methods=["GET", "POST"])
@login_required
def edit_buyer_property(property_id):
    conn = get_db()
    cur = conn.cursor()

    # Load the property along with its contact info
    cur.execute(
        """
        SELECT
            bp.id,
            bp.buyer_profile_id,
            bp.address_line,
            bp.city,
            bp.state,
            bp.postal_code,
            bp.offer_status,
            c.id AS contact_id,
            c.first_name,
            c.last_name
        FROM buyer_properties bp
        JOIN buyer_profiles b ON bp.buyer_profile_id = b.id
        JOIN contacts c ON b.contact_id = c.id
        WHERE bp.id = %s
          AND c.user_id = %s
        """,
        (property_id, current_user.id),
    )
    prop = cur.fetchone()

    if not prop:
        conn.close()
        return "Subject property not found", 404

    contact_name = f"{prop['first_name']} {prop['last_name']}".strip()
    contact_id = prop["contact_id"]

    if request.method == "POST":
        address_line = (request.form.get("address_line") or "").strip()
        city = (request.form.get("city") or "").strip()
        state = (request.form.get("state") or "").strip()
        postal_code = (request.form.get("postal_code") or "").strip()
        offer_status = (request.form.get("offer_status") or "").strip()

        cur.execute(
            """
            UPDATE buyer_properties
            SET address_line = %s,
                city = %s,
                state = %s,
                postal_code = %s,
                offer_status = %s
            WHERE id = %s
              AND EXISTS (
                  SELECT 1
                  FROM buyer_profiles b
                  JOIN contacts c ON c.id = b.contact_id
                  WHERE b.id = buyer_properties.buyer_profile_id
                    AND c.user_id = %s
              )
            """,
            (
                address_line,
                city,
                state,
                postal_code,
                offer_status,
                property_id,
                current_user.id,
            ),
        )

        conn.commit()
        conn.close()
        return redirect(url_for("buyer_profile", contact_id=contact_id))

    conn.close()
    return render_template(
        "edit_buyer_property.html",
        prop=prop,
        contact_name=contact_name,
        contact_id=contact_id,
    )

@app.route("/professionals", methods=["GET", "POST"])
@login_required
def professionals():
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    if request.method == "POST":
        name = request.form.get("name")
        company = request.form.get("company")
        phone = normalize_phone(request.form.get("phone") or request.form.get("related_phone"))
        email = request.form.get("email")
        category = request.form.get("category")
        grade = request.form.get("grade")
        notes = request.form.get("notes")

        if not name or not grade:
            flash("Name and grade are required.", "danger")
        else:
            cur.execute(
                """
                INSERT INTO professionals
                    (user_id, name, company, phone, email, category, grade, notes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (current_user.id, name, company, phone, email, category, grade, notes),
            )
            conn.commit()
            flash("Professional saved.", "success")

        return redirect(url_for("professionals"))

    professionals_list = get_professionals_for_dropdown(current_user.id)
    return render_template(
        "professionals.html",
        professionals=professionals_list,
        active_page="professionals"
    )
    
@app.route("/professionals/<int:prof_id>/edit", methods=["GET", "POST"])
@login_required
def edit_professional(prof_id):
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    if request.method == "POST":
        name = request.form.get("name")
        company = request.form.get("company")
        phone = normalize_phone(request.form.get("phone") or request.form.get("related_phone"))
        email = request.form.get("email")
        category = request.form.get("category")
        grade = request.form.get("grade")
        notes = request.form.get("notes")

        cur.execute(
            """
            UPDATE professionals
            SET name = %s,
                company = %s,
                phone = %s,
                email = %s,
                category = %s,
                grade = %s,
                notes = %s
            WHERE id = %s AND user_id = %s
            """,
            (name, company, phone, email, category, grade, notes, prof_id, current_user.id),
        )
        conn.commit()
        flash("Professional updated.", "success")
        return redirect(url_for("professionals"))

    cur.execute(
        "SELECT * FROM professionals WHERE id = %s AND user_id = %s",
        (prof_id, current_user.id),
    )
    professional = cur.fetchone()
    if not professional:
        abort(404)
    
    cur.execute(
        """
        SELECT
            id,
            conversation_type,
            occurred_at,
            notes,
            transcript_raw,
            summary_clean,
            created_at,
            updated_at
        FROM professional_engagements
        WHERE professional_id = %s
          AND user_id = %s
        ORDER BY occurred_at DESC NULLS LAST, id DESC
        """,
        (prof_id, current_user.id),
    )
    professional_conversations = cur.fetchall()
    return render_template(
        "edit_professional.html",
        professional=professional,
        active_page="professionals",
        professional_conversations=professional_conversations,
    )

@app.route("/professionals/<int:prof_id>/delete", methods=["POST"])
@login_required
def delete_professional(prof_id):
    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        "DELETE FROM professionals WHERE id = %s AND user_id = %s",
        (prof_id, current_user.id),
    )

    if cur.rowcount == 0:
        abort(404)

    conn.commit()
    flash("Professional deleted.", "info")
    return redirect(url_for("professionals"))

@app.route("/professionals/<int:prof_id>/conversations/add", methods=["POST"])
@login_required
def add_professional_conversation(prof_id):
    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT id
            FROM professionals
            WHERE id = %s AND user_id = %s
            """,
            (prof_id, current_user.id),
        )
        if not cur.fetchone():
            abort(404)

        conversation_type = (request.form.get("conversation_type") or "call").strip()
        occurred_at_raw = (request.form.get("occurred_at") or "").strip()
        notes = (request.form.get("notes") or "").strip()
        transcript_raw = (request.form.get("transcript_raw") or "").strip()
        summary_clean = (request.form.get("summary_clean") or "").strip()

        occurred_at = None
        if occurred_at_raw:
            occurred_at = datetime.fromisoformat(occurred_at_raw)
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=get_user_tz())

        cur.execute(
            """
            INSERT INTO professional_engagements (
                user_id,
                professional_id,
                conversation_type,
                occurred_at,
                notes,
                transcript_raw,
                summary_clean,
                created_at,
                updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
            RETURNING id
            """,
            (
                current_user.id,
                prof_id,
                conversation_type,
                occurred_at,
                notes,
                transcript_raw,
                summary_clean,
            ),
        )
        
        new_conversation = cur.fetchone()
        conn.commit()
        
        return redirect(
            url_for(
                "edit_professional_conversation",
                conversation_id=new_conversation["id"]
            )
        )

        conn.commit()
        flash("Professional conversation saved.", "success")
        return redirect(url_for("edit_professional", prof_id=prof_id) + "#conversations")

    except Exception as e:
        conn.rollback()
        app.logger.exception("Add professional conversation failed")
        flash(f"Could not save professional conversation: {e}", "danger")
        return redirect(url_for("edit_professional", prof_id=prof_id) + "#conversations")

    finally:
        conn.close()

@app.route("/professional-conversations/<int:conversation_id>/edit", methods=["GET", "POST"])
@login_required
def edit_professional_conversation(conversation_id):
    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                pe.*,
                p.name AS professional_name,
                p.company AS professional_company
            FROM professional_engagements pe
            JOIN professionals p
              ON p.id = pe.professional_id
             AND p.user_id = pe.user_id
            WHERE pe.id = %s
              AND pe.user_id = %s
            """,
            (conversation_id, current_user.id),
        )
        conversation = cur.fetchone()

        if not conversation:
            abort(404)

        if request.method == "POST":
            conversation_type = (request.form.get("conversation_type") or "call").strip()
            occurred_at_raw = (request.form.get("occurred_at") or "").strip()
            notes = (request.form.get("notes") or "").strip()
            transcript_raw = (request.form.get("transcript_raw") or "").strip()
            summary_clean = (request.form.get("summary_clean") or "").strip()

            occurred_at = None
            if occurred_at_raw:
                occurred_at = datetime.fromisoformat(occurred_at_raw)
                if occurred_at.tzinfo is None:
                    occurred_at = occurred_at.replace(tzinfo=get_user_tz())

            cur.execute(
                """
                UPDATE professional_engagements
                SET conversation_type = %s,
                    occurred_at = %s,
                    notes = %s,
                    transcript_raw = %s,
                    summary_clean = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND user_id = %s
                """,
                (
                    conversation_type,
                    occurred_at,
                    notes,
                    transcript_raw,
                    summary_clean,
                    conversation_id,
                    current_user.id,
                ),
            )

            conn.commit()
            flash("Professional conversation updated.", "success")
            return redirect(
                url_for("edit_professional", prof_id=conversation["professional_id"]) + "#conversations"
            )

        return render_template(
            "edit_professional_conversation.html",
            conversation=conversation,
            active_page="professionals",
        )

    except Exception as e:
        conn.rollback()
        app.logger.exception("Edit professional conversation failed")
        flash(f"Could not update professional conversation: {e}", "danger")
        return redirect(url_for("professionals"))

    finally:
        conn.close()
                
@app.route("/seller/<int:contact_id>", methods=["GET", "POST"])
@login_required
def seller_profile(contact_id):
    conn = get_db()
    cur = conn.cursor()
    
    seller_transactions = []
    
    # Phase 3.3: Transactions (seller sheet)
    cur.execute(
        """
        SELECT
            id,
            status,
            transaction_type,
            address,
            list_price,
            offer_price,
            expected_close_date,
            updated_at
        FROM transactions
        WHERE contact_id = %s
          AND user_id = %s
          AND transaction_type = 'sell'
        ORDER BY COALESCE(expected_close_date, updated_at) DESC, id DESC
        LIMIT 10
        """,
        (contact_id, current_user.id),
    )
    seller_transactions = cur.fetchall()

    # Load contact (scoped to current user)
    cur.execute(
        "SELECT * FROM contacts WHERE id = %s AND user_id = %s",
        (contact_id, current_user.id),
    )
    contact = cur.fetchone()
    if not contact:
        conn.close()
        return "Contact not found", 404

    if request.method == "POST":
        # Basic seller info
        property_type = (request.form.get("property_type") or "").strip()
        timeframe = (request.form.get("timeframe") or "").strip()
        motivation = (request.form.get("motivation") or "").strip()
        condition_notes = (request.form.get("condition_notes") or "").strip()
        property_address = (request.form.get("property_address") or "").strip()

        # Estimated price: allow blank and commas
        estimated_price_raw = (request.form.get("estimated_price") or "").replace(",", "").strip()
        estimated_price = None
        if estimated_price_raw:
            try:
                estimated_price = int(estimated_price_raw)
            except ValueError:
                estimated_price = None

        referral_source = (request.form.get("referral_source") or "").strip()
        notes = (request.form.get("notes") or "").strip()

        # Professionals - Attorney
        seller_attorney_name = (request.form.get("seller_attorney_name") or "").strip()
        seller_attorney_email = (request.form.get("seller_attorney_email") or "").strip()
        seller_attorney_phone = normalize_phone(request.form.get("phone") or request.form.get("related_phone"))
        seller_attorney_referred = bool(request.form.get("seller_attorney_referred"))

        # Professionals - Lender
        seller_lender_name = (request.form.get("seller_lender_name") or "").strip()
        seller_lender_email = (request.form.get("seller_lender_email") or "").strip()
        seller_lender_phone = normalize_phone(request.form.get("phone") or request.form.get("related_phone"))
        seller_lender_referred = bool(request.form.get("seller_lender_referred"))

        # Professionals - Home Inspector
        seller_inspector_name = (request.form.get("seller_inspector_name") or "").strip()
        seller_inspector_email = (request.form.get("seller_inspector_email") or "").strip()
        seller_inspector_phone = normalize_phone(request.form.get("phone") or request.form.get("related_phone"))
        seller_inspector_referred = bool(request.form.get("seller_inspector_referred"))

        # Other professionals
        other_professionals = (request.form.get("other_professionals") or "").strip()

        # Does a row already exist? (scoped to current user via contacts)
        cur.execute(
            """
            SELECT sp.id
            FROM seller_profiles sp
            JOIN contacts c ON c.id = sp.contact_id
            WHERE sp.contact_id = %s
              AND c.user_id = %s
            """,
            (contact_id, current_user.id),
        )
        existing = cur.fetchone()

        if existing:
            # UPDATE existing row
            cur.execute(
                """
                UPDATE seller_profiles AS sp
                SET property_type = %s,
                    timeframe = %s,
                    motivation = %s,
                    estimated_price = %s,
                    property_address = %s,
                    condition_notes = %s,
                    referral_source = %s,
                    notes = %s,
                    seller_attorney_name = %s,
                    seller_attorney_email = %s,
                    seller_attorney_phone = %s,
                    seller_attorney_referred = %s,
                    seller_lender_name = %s,
                    seller_lender_email = %s,
                    seller_lender_phone = %s,
                    seller_lender_referred = %s,
                    seller_inspector_name = %s,
                    seller_inspector_email = %s,
                    seller_inspector_phone = %s,
                    seller_inspector_referred = %s,
                    other_professionals = %s
                FROM contacts AS c
                WHERE sp.contact_id = %s
                  AND c.id = sp.contact_id
                  AND c.user_id = %s
                """,
                (
                    property_type,
                    timeframe,
                    motivation,
                    estimated_price,
                    property_address,
                    condition_notes,
                    referral_source,
                    notes,
                    seller_attorney_name,
                    seller_attorney_email,
                    seller_attorney_phone,
                    seller_attorney_referred,
                    seller_lender_name,
                    seller_lender_email,
                    seller_lender_phone,
                    seller_lender_referred,
                    seller_inspector_name,
                    seller_inspector_email,
                    seller_inspector_phone,
                    seller_inspector_referred,
                    other_professionals,
                    contact_id,
                    current_user.id,
                ),
            )
        else:
            # INSERT new row
            cur.execute(
                """
                INSERT INTO seller_profiles (
                    contact_id,
                    property_type,
                    timeframe,
                    motivation,
                    estimated_price,
                    property_address,
                    condition_notes,
                    referral_source,
                    notes,
                    seller_attorney_name,
                    seller_attorney_email,
                    seller_attorney_phone,
                    seller_attorney_referred,
                    seller_lender_name,
                    seller_lender_email,
                    seller_lender_phone,
                    seller_lender_referred,
                    seller_inspector_name,
                    seller_inspector_email,
                    seller_inspector_phone,
                    seller_inspector_referred,
                    other_professionals
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s
                )
                """,
                (
                    contact_id,
                    property_type,
                    timeframe,
                    motivation,
                    estimated_price,
                    property_address,
                    condition_notes,
                    referral_source,
                    notes,
                    seller_attorney_name,
                    seller_attorney_email,
                    seller_attorney_phone,
                    seller_attorney_referred,
                    seller_lender_name,
                    seller_lender_email,
                    seller_lender_phone,
                    seller_lender_referred,
                    seller_inspector_name,
                    seller_inspector_email,
                    seller_inspector_phone,
                    seller_inspector_referred,
                    other_professionals,
                ),
            )

        conn.commit()
        conn.close()
        return redirect(url_for("seller_profile", contact_id=contact_id))

    # GET – load existing seller profile (if any)
    cur.execute(
        """
        SELECT sp.*
        FROM seller_profiles AS sp
        JOIN contacts AS c ON c.id = sp.contact_id
        WHERE sp.contact_id = %s
          AND c.user_id = %s
        """,
        (contact_id, current_user.id),
    )
    sp = cur.fetchone()
    conn.close()

    contact_name = (contact.get("first_name") or "") + (
        " " if contact.get("first_name") and contact.get("last_name") else ""
    ) + (contact.get("last_name") or "")
    contact_name = contact_name.strip() or contact["name"]
    pros_attorneys = get_professionals_for_dropdown(current_user.id, category="Attorney")
    pros_lenders = get_professionals_for_dropdown(current_user.id, category="Lender")
    pros_inspectors = get_professionals_for_dropdown(current_user.id, category="Inspector")

    ensure_listing_checklist_initialized(current_user.id, contact_id)
    checklist_items, checklist_complete, checklist_total = get_listing_checklist(current_user.id, contact_id)
    
    return render_template(
        "seller_profile.html",
        c=contact,
        contact_name=contact_name,
        contact_email=contact.get("email"),
        contact_phone=contact.get("phone"),
        sp=sp,
        profile=sp,
        contact_id=contact_id,
        today=date.today(),
        active_page="contacts",
        pros_attorneys=pros_attorneys,
        pros_lenders=pros_lenders,
        pros_inspectors=pros_inspectors,
    
        checklist_items=checklist_items,
        checklist_complete=checklist_complete,
        checklist_total=checklist_total,
        
        #Transactions
        transactions=seller_transactions,
        transaction_statuses=TRANSACTION_STATUSES,
    )

@app.route("/followups")
@login_required
def followups():

    app_tz = ZoneInfo("America/New_York")

    # Current time as an absolute UTC instant.
    now_utc = datetime.now(timezone.utc)

    # Determine today's calendar boundaries in New York.
    now_local = now_utc.astimezone(app_tz)
    today_local = now_local.date()

    today_start_local = datetime.combine(
        today_local,
        datetime.min.time(),
        tzinfo=app_tz,
    )
    today_end_local = today_start_local + timedelta(days=1)

    # Convert local calendar boundaries to UTC for comparison
    # against PostgreSQL timestamptz values.
    today_start_utc = today_start_local.astimezone(timezone.utc)
    today_end_utc = today_end_local.astimezone(timezone.utc)

    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT
            e.id AS engagement_id,
            e.contact_id,
            e.engagement_type,
            e.follow_up_due_at,
            e.outcome,
            e.notes,
            e.summary_clean,

            c.id AS contact_id,
            c.name,
            c.first_name,
            c.last_name,
            c.pipeline_stage,
            c.priority,
            c.target_area

        FROM engagements e
        JOIN contacts c ON c.id = e.contact_id
        WHERE e.user_id = %s
          AND c.user_id = %s
          AND c.archived_at IS NULL
          AND e.parent_engagement_id IS NOT NULL
          AND e.requires_follow_up = TRUE
          AND e.follow_up_completed = FALSE
          AND e.follow_up_due_at IS NOT NULL
        ORDER BY e.follow_up_due_at ASC, c.name ASC, e.id ASC
        """,
        (current_user.id, current_user.id),
    )

    rows = cur.fetchall()
    conn.close()

    overdue = []
    today_list = []
    upcoming = []

    for original_row in rows:
        row = dict(original_row)
        due = row.get("follow_up_due_at")

        if not due:
            continue

        if not isinstance(due, datetime):
            app.logger.warning(
                "Unexpected follow_up_due_at type for engagement %s: %r",
                row.get("engagement_id"),
                due,
            )
            continue

        # psycopg should return timestamptz values as aware datetimes.
        # This fallback treats legacy naive values as New York wall time,
        # rather than incorrectly pretending they were UTC.
        if due.tzinfo is None:
            due = due.replace(tzinfo=app_tz)

        due_utc = due.astimezone(timezone.utc)
        due_local = due_utc.astimezone(app_tz)

        # Make the correctly converted value available to the template.
        row["follow_up_due_at"] = due_local

        if due_utc < now_utc:
            overdue.append(row)
        elif today_start_utc <= due_utc < today_end_utc:
            today_list.append(row)
        else:
            upcoming.append(row)

    return render_template(
        "followups.html",
        overdue=overdue,
        today_list=today_list,
        upcoming=upcoming,
        today=today_local.isoformat(),
        active_page="followups",
    )

@app.route("/followups/<int:engagement_id>/clear", methods=["POST"])
@login_required
def followup_clear(engagement_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE engagements
            SET follow_up_completed = TRUE,
                follow_up_due_at = NULL
            WHERE user_id = %s
              AND id = %s
            """,
            (current_user.id, engagement_id),
        )
        conn.commit()
        flash("Follow-up cleared.", "success")
        return redirect(url_for("dashboard") + "#followups")
    except Exception:
        conn.rollback()
        app.logger.exception("Failed to clear follow-up")
        flash("Could not clear follow-up.", "danger")
        return redirect(url_for("dashboard") + "#followups")
    finally:
        conn.close()

@app.route("/engagements/<int:engagement_id>/followup.ics")
@login_required
def followup_calendar_ics(engagement_id):
    conn = get_db()
    try:
        cur = conn.cursor()

        # Pull from the same join you already use for followups_for_contact:
        # Must return: contact name, follow_up_due_at (or NULL), notes/summary
        cur.execute("""
            SELECT
              e.id,
              e.follow_up_due_at,
              COALESCE(NULLIF(TRIM(e.notes), ''), '') AS notes,
              COALESCE(NULLIF(TRIM(e.summary_clean), ''), '') AS summary_clean,
              c.id AS contact_id,
              COALESCE(
                NULLIF(TRIM(c.name), ''),
                NULLIF(TRIM(CONCAT_WS(' ', c.first_name, c.last_name)), ''),
                '(Unnamed)'
              ) AS contact_name
            FROM engagements e
            JOIN contacts c ON c.id = e.contact_id
            WHERE e.id = %s
              AND e.user_id = %s
              AND c.user_id = %s
              AND e.parent_engagement_id IS NOT NULL
              AND e.requires_follow_up = TRUE
            LIMIT 1
        """, (engagement_id, current_user.id, current_user.id))

        row = cur.fetchone()
        if not row:
            abort(404)

        eid = row["id"]
        follow_up_due_at = row["follow_up_due_at"]
        notes = row.get("notes") or ""
        summary_clean = row.get("summary_clean") or ""
        contact_id = row["contact_id"]
        contact_name = row.get("contact_name") or "(Unnamed)"
        
        # Normalize follow_up_due_at to a datetime
        start_dt = None
        
        if follow_up_due_at is None or str(follow_up_due_at).strip() == "":
            now_local = datetime.now()
            start_dt = datetime(now_local.year, now_local.month, now_local.day, 9, 0, 0)
        
        elif isinstance(follow_up_due_at, datetime):
            start_dt = follow_up_due_at
        
        elif isinstance(follow_up_due_at, date):
            start_dt = datetime(follow_up_due_at.year, follow_up_due_at.month, follow_up_due_at.day, 9, 0, 0)
        
        else:
            # It's a string. Try common formats.
            s = str(follow_up_due_at).strip()
        
            parsed = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    parsed = datetime.strptime(s, fmt)
                    break
                except ValueError:
                    pass
        
            if parsed is None:
                # Last resort: if it's ISO-ish, try fromisoformat
                try:
                    parsed = datetime.fromisoformat(s)
                except Exception:
                    parsed = None
        
            if parsed is None:
                abort(400, description="Could not parse follow-up due date/time for calendar export.")
        
            start_dt = parsed
        
        # If time was effectively empty in UI and stored as midnight, bump to 9:00 AM
        if start_dt.hour == 0 and start_dt.minute == 0:
            start_dt = start_dt.replace(hour=9, minute=0, second=0)

        description_parts = []
        if notes:
            description_parts.append(notes)
        if summary_clean:
            description_parts.append(f"Summary: {summary_clean}")
        description = "\n\n".join(description_parts).strip()

        ics = build_ics_event(
            title=f"{contact_name} Followup",
            description=description,
            start_dt=start_dt,
            tzid="America/New_York",
            duration_minutes=15,
            uid=f"ulysses-followup-{eid}-{contact_id}@ulyssescrm"
        )

        filename = f"{contact_name}-followup.ics".replace(" ", "_").replace("/", "-")
        return Response(
            ics,
            mimetype="text/calendar; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )
    finally:
        conn.close()

@app.route("/contacts/<int:contact_id>/followup/clear", methods=["POST"])
@login_required
def contact_followup_clear(contact_id):
    next_url = request.form.get("next")
    if not is_safe_url(next_url):
        next_url = url_for("edit_contact", contact_id=contact_id) + "#pane-followups"

    conn = get_db()
    cur = conn.cursor()

    # Tenant safety: scope by user_id
    cur.execute(
        """
        UPDATE contacts
        SET next_follow_up = NULL,
            next_follow_up_time = NULL
        WHERE id = %s AND user_id = %s
        """,
        (contact_id, current_user.id),
    )
    conn.commit()
    conn.close()

    flash("Contact follow-up cleared.", "success")
    return redirect(next_url)

@app.route("/interaction/<int:interaction_id>/complete", methods=["POST"])
@login_required
def complete_interaction(interaction_id):
    conn = get_db()
    cur = conn.cursor()

    # Get the contact_id so we know where to send you back
    cur.execute(
        "SELECT contact_id FROM interactions WHERE id = %s AND user_id = %s",
        (interaction_id, current_user.id),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        return "Interaction not found", 404

    contact_id = row["contact_id"]

    cur.execute(
        """
        UPDATE interactions
        SET is_completed = TRUE,
            completed_at = NOW()
        WHERE user_id = %s
          AND id = %s
        """,
        (current_user.id, interaction_id),
    )
    if cur.rowcount == 0:
        conn.close()
        return "Interaction not found", 404

    conn.commit()
    conn.close()

    # Back to the edit page for that contact
    return redirect(url_for("edit_contact", contact_id=contact_id))

@app.route("/interaction/<int:interaction_id>/edit", methods=["GET", "POST"])
@login_required
def edit_interaction(interaction_id):
    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        "SELECT * FROM interactions WHERE id = %s AND user_id = %s",
        (interaction_id, current_user.id),
    )
    interaction = cur.fetchone()

    if not interaction:
        conn.close()
        return "Interaction not found", 404

    contact_id = interaction["contact_id"]

    if request.method == "POST":
        happened_at = request.form.get("happened_at") or None
        kind = (request.form.get("kind") or "").strip()
        notes = (request.form.get("notes") or "").strip()
        time_of_day = (request.form.get("time_of_day") or "").strip()
        is_completed = bool(request.form.get("is_completed"))

        cur.execute(
            """
            UPDATE interactions
            SET happened_at = %s,
                kind = %s,
                notes = %s,
                time_of_day = %s,
                is_completed = %s
            WHERE user_id = %s
              AND id = %s
            """,
            (happened_at, kind, notes, time_of_day, is_completed, current_user.id, interaction_id),
        )
        if cur.rowcount == 0:
            conn.close()
            return "Interaction not found", 404

        conn.commit()
        conn.close()
        return redirect(url_for("edit_contact", contact_id=contact_id))

    conn.close()
    return render_template("edit_interaction.html", interaction=interaction)

@app.route("/contacts/<int:contact_id>/transactions/new", methods=["GET", "POST"])
@login_required
def new_transaction(contact_id):
    conn = get_db()
    cur = conn.cursor()

    # 1) Resolve next_url safely for BOTH GET and POST
    next_url = request.args.get("next")
    if not is_safe_url(next_url):
        next_url = None
    next_url = next_url or url_for("edit_contact", contact_id=contact_id)

    default_tx_type = (request.args.get("transaction_type") or "").strip().lower()
    if default_tx_type not in ("buy", "sell"):
        default_tx_type = ""

    cur.execute(
        "SELECT id FROM contacts WHERE id = %s AND user_id = %s",
        (contact_id, current_user.id),
    )
    if not cur.fetchone():
        conn.close()
        return "Contact not found", 404

    if request.method == "POST":
        status = (request.form.get("status") or "draft").strip()
        transaction_type = (request.form.get("transaction_type") or default_tx_type or "sell").strip().lower()

        address = (request.form.get("address") or "").strip() or None
        list_price = (request.form.get("list_price") or "").strip() or None
        offer_price = (request.form.get("offer_price") or "").strip() or None
        expected_close_date = (request.form.get("expected_close_date") or "").strip() or None
        actual_close_date = (request.form.get("actual_close_date") or "").strip() or None

        attorney_review_end_date = (request.form.get("attorney_review_end_date") or "").strip() or None
        inspection_deadline = (request.form.get("inspection_deadline") or "").strip() or None
        financing_contingency_date = (request.form.get("financing_contingency_date") or "").strip() or None
        appraisal_deadline = (request.form.get("appraisal_deadline") or "").strip() or None
        mortgage_commitment_date = (request.form.get("mortgage_commitment_date") or "").strip() or None

        sql = """
            INSERT INTO transactions (
                user_id,
                contact_id,
                status,
                transaction_type,
                address,
                listing_status,
                offer_status,
                list_price,
                offer_price,
                expected_close_date,
                actual_close_date,
                attorney_review_end_date,
                inspection_deadline,
                financing_contingency_date,
                appraisal_deadline,
                mortgage_commitment_date
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s
            )
            RETURNING id
        """

        params = (
            current_user.id,
            contact_id,
            status,
            transaction_type,
            address,
            "draft",
            "draft",
            list_price,
            offer_price,
            expected_close_date,
            actual_close_date,
            attorney_review_end_date,
            inspection_deadline,
            financing_contingency_date,
            appraisal_deadline,
            mortgage_commitment_date,
        )

        cur.execute(sql, params)
        row = cur.fetchone()
        if not row or "id" not in row:
            conn.rollback()
            conn.close()
            return "Insert failed", 500

        conn.commit()
        conn.close()
        return redirect(next_url)

    conn.close()
    return render_template(
        "transactions/transaction_form.html",
        mode="new",
        tx=None,
        transaction_statuses=TRANSACTION_STATUSES,
        listing_statuses=LISTING_STATUSES,
        offer_statuses=OFFER_STATUSES,
        next_url=next_url,
        deadlines=[],
        default_tx_type=default_tx_type,
        
    )

@app.route("/showings/<int:showing_id>/update", methods=["POST"])
@login_required
def update_showing(showing_id):
    showing_type = (request.form.get("showing_type") or "").strip().lower()
    status = (request.form.get("status") or "scheduled").strip().lower()
    scheduled_at_raw = (request.form.get("scheduled_at") or "").strip()

    address_line = (request.form.get("address_line") or "").strip() or None
    city = (request.form.get("city") or "").strip() or None
    state = (request.form.get("state") or "").strip() or None
    postal_code = (request.form.get("postal_code") or "").strip() or None

    showing_agent_name = (
        request.form.get("showing_agent_name") or ""
    ).strip() or None
    showing_agent_brokerage = (
        request.form.get("showing_agent_brokerage") or ""
    ).strip() or None
    showing_agent_email = (
        request.form.get("showing_agent_email") or ""
    ).strip() or None
    showing_agent_phone = (
        request.form.get("showing_agent_phone") or ""
    ).strip() or None

    interest_level = (
        request.form.get("interest_level") or ""
    ).strip().lower() or None
    feedback = (request.form.get("feedback") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    if showing_type not in SHOWING_TYPES:
        return "Invalid showing type", 400

    if status not in SHOWING_STATUSES:
        return "Invalid showing status", 400

    if (
        interest_level is not None
        and interest_level not in SHOWING_INTEREST_LEVELS
    ):
        return "Invalid interest level", 400

    try:
        scheduled_at = parse_local_datetime_input(scheduled_at_raw)
    except (TypeError, ValueError):
        return "Invalid showing date/time", 400

    if scheduled_at is None:
        return "Showing date/time is required", 400

    transaction_id_raw = (request.form.get("transaction_id") or "").strip()
    transaction_id = None
    if transaction_id_raw:
        try:
            transaction_id = int(transaction_id_raw)
        except (TypeError, ValueError):
            return "Invalid transaction", 400

    professional_id_raw = (
        request.form.get("showing_agent_professional_id") or ""
    ).strip()
    showing_agent_professional_id = None
    if professional_id_raw:
        try:
            showing_agent_professional_id = int(professional_id_raw)
        except (TypeError, ValueError):
            return "Invalid showing agent", 400

    raw_contact_ids = request.form.getlist("contact_ids")
    try:
        contact_ids = {
            int(value)
            for value in raw_contact_ids
            if str(value).strip()
        }
    except (TypeError, ValueError):
        return "Invalid showing contact", 400

    if showing_type == "buyer" and not contact_ids:
        return "Buyer showing requires at least one contact", 400

    buyer_contact_id_raw = (
        request.form.get("buyer_contact_id") or ""
    ).strip()
    buyer_contact_id = None
    if buyer_contact_id_raw:
        try:
            buyer_contact_id = int(buyer_contact_id_raw)
        except (TypeError, ValueError):
            return "Invalid buyer contact", 400

    conn = get_db()
    cur = conn.cursor()

    try:
        # The Showing itself is the first tenant boundary.
        cur.execute(
            """
            SELECT id, showing_type
            FROM showings
            WHERE id = %s
              AND user_id = %s
            """,
            (showing_id, current_user.id),
        )
        existing_showing = cur.fetchone()

        if not existing_showing:
            conn.rollback()
            return "Showing not found", 404

        # Showing context is immutable after creation. The stored record,
        # not a submitted hidden field, is authoritative.
        if showing_type != existing_showing["showing_type"]:
            conn.rollback()
            return "Showing type cannot be changed", 400

        showing_type = existing_showing["showing_type"]

        # Buyer Profile return context must also belong to this tenant and
        # remain an explicit attendee of a buyer Showing.
        if buyer_contact_id is not None:
            cur.execute(
                """
                SELECT id
                FROM contacts
                WHERE id = %s
                  AND user_id = %s
                """,
                (buyer_contact_id, current_user.id),
            )
            if not cur.fetchone():
                conn.rollback()
                return "Buyer contact not found", 404

            if (
                showing_type == "buyer"
                and buyer_contact_id not in contact_ids
            ):
                conn.rollback()
                return "Buyer contact must attend buyer showing", 400

        if transaction_id is not None:
            cur.execute(
                """
                SELECT id
                FROM transactions
                WHERE id = %s
                  AND user_id = %s
                """,
                (transaction_id, current_user.id),
            )
            if not cur.fetchone():
                conn.rollback()
                return "Transaction not found", 404

        if showing_agent_professional_id is not None:
            cur.execute(
                """
                SELECT id, name, company, email, phone
                FROM professionals
                WHERE id = %s
                  AND user_id = %s
                """,
                (
                    showing_agent_professional_id,
                    current_user.id,
                ),
            )
            showing_agent_professional = cur.fetchone()

            if not showing_agent_professional:
                conn.rollback()
                return "Showing agent not found", 404

            # Preserve a snapshot of the selected Professional's details.
            # Explicit Showing values continue to take precedence.
            showing_agent_name = (
                showing_agent_name
                or showing_agent_professional.get("name")
            )
            showing_agent_brokerage = (
                showing_agent_brokerage
                or showing_agent_professional.get("company")
            )
            showing_agent_email = (
                showing_agent_email
                or showing_agent_professional.get("email")
            )
            showing_agent_phone = (
                showing_agent_phone
                or showing_agent_professional.get("phone")
            )

        if contact_ids:
            cur.execute(
                """
                SELECT id
                FROM contacts
                WHERE user_id = %s
                  AND id = ANY(%s)
                """,
                (current_user.id, sorted(contact_ids)),
            )
            owned_contact_ids = {
                row["id"]
                for row in (cur.fetchall() or [])
            }

            if owned_contact_ids != contact_ids:
                conn.rollback()
                return "Contact not found", 404

        cur.execute(
            """
            UPDATE showings
            SET
                showing_type = %s,
                transaction_id = %s,
                showing_agent_professional_id = %s,
                address_line = %s,
                city = %s,
                state = %s,
                postal_code = %s,
                scheduled_at = %s,
                status = %s,
                showing_agent_name = %s,
                showing_agent_brokerage = %s,
                showing_agent_email = %s,
                showing_agent_phone = %s,
                interest_level = %s,
                feedback = %s,
                notes = %s,
                updated_at = NOW()
            WHERE id = %s
              AND user_id = %s
            RETURNING id
            """,
            (
                showing_type,
                transaction_id,
                showing_agent_professional_id,
                address_line,
                city,
                state,
                postal_code,
                scheduled_at,
                status,
                showing_agent_name,
                showing_agent_brokerage,
                showing_agent_email,
                showing_agent_phone,
                interest_level,
                feedback,
                notes,
                showing_id,
                current_user.id,
            ),
        )

        if not cur.fetchone():
            conn.rollback()
            return "Showing not found", 404

        # Membership replacement is part of the same transaction.
        # Contacts themselves are never deleted.
        cur.execute(
            """
            DELETE FROM showing_contacts
            WHERE showing_id = %s
              AND user_id = %s
            """,
            (showing_id, current_user.id),
        )

        for contact_id in sorted(contact_ids):
            cur.execute(
                """
                INSERT INTO showing_contacts (
                    user_id,
                    showing_id,
                    contact_id
                )
                VALUES (%s, %s, %s)
                """,
                (
                    current_user.id,
                    showing_id,
                    contact_id,
                ),
            )

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if buyer_contact_id is not None:
        return redirect(
            url_for("buyer_profile", contact_id=buyer_contact_id)
            + "#bp-showings"
        )

    return redirect(url_for("transactions"))


@app.route("/showings/<int:showing_id>/delete", methods=["POST"])
@login_required
def delete_showing(showing_id):
    buyer_contact_id = request.form.get("buyer_contact_id")

    if buyer_contact_id:
        try:
            buyer_contact_id = int(buyer_contact_id)
        except (TypeError, ValueError):
            return "Invalid Buyer contact", 400
    else:
        buyer_contact_id = None

    conn = get_db()
    cur = conn.cursor()

    try:
        # The Showing itself must belong to the current tenant.
        cur.execute(
            """
            SELECT id
            FROM showings
            WHERE id = %s
              AND user_id = %s
            """,
            (showing_id, current_user.id),
        )

        if not cur.fetchone():
            conn.rollback()
            return "Showing not found", 404

        if buyer_contact_id is not None:
            # Return context is accepted only when the Contact belongs to
            # this tenant and actually participates in this Showing.
            cur.execute(
                """
                SELECT c.id
                FROM contacts AS c
                JOIN showing_contacts AS sc
                  ON sc.contact_id = c.id
                 AND sc.user_id = %s
                 AND sc.showing_id = %s
                WHERE c.id = %s
                  AND c.user_id = %s
                """,
                (
                    current_user.id,
                    showing_id,
                    buyer_contact_id,
                    current_user.id,
                ),
            )

            if not cur.fetchone():
                conn.rollback()
                return "Buyer Showing context not found", 404

        cur.execute(
            """
            DELETE FROM showings
            WHERE id = %s
              AND user_id = %s
            RETURNING id
            """,
            (showing_id, current_user.id),
        )

        if not cur.fetchone():
            conn.rollback()
            return "Showing not found", 404

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    flash("Showing deleted.", "info")

    if buyer_contact_id is not None:
        return redirect(
            url_for("buyer_profile", contact_id=buyer_contact_id)
            + "#bp-showings"
        )

    return redirect(url_for("transactions"))


@app.route("/showings", methods=["POST"])
@login_required
def create_showing():
    showing_type = (request.form.get("showing_type") or "").strip().lower()
    status = (request.form.get("status") or "scheduled").strip().lower()
    scheduled_at_raw = (request.form.get("scheduled_at") or "").strip()

    address_line = (request.form.get("address_line") or "").strip() or None
    city = (request.form.get("city") or "").strip() or None
    state = (request.form.get("state") or "").strip() or None
    postal_code = (request.form.get("postal_code") or "").strip() or None

    showing_agent_name = (
        request.form.get("showing_agent_name") or ""
    ).strip() or None
    showing_agent_brokerage = (
        request.form.get("showing_agent_brokerage") or ""
    ).strip() or None
    showing_agent_email = (
        request.form.get("showing_agent_email") or ""
    ).strip() or None
    showing_agent_phone = (
        request.form.get("showing_agent_phone") or ""
    ).strip() or None

    interest_level = (
        request.form.get("interest_level") or ""
    ).strip().lower() or None
    feedback = (request.form.get("feedback") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    if showing_type not in SHOWING_TYPES:
        return "Invalid showing type", 400

    if status not in SHOWING_STATUSES:
        return "Invalid showing status", 400

    if (
        interest_level is not None
        and interest_level not in SHOWING_INTEREST_LEVELS
    ):
        return "Invalid interest level", 400

    try:
        scheduled_at = parse_local_datetime_input(scheduled_at_raw)
    except (TypeError, ValueError):
        return "Invalid showing date/time", 400

    if scheduled_at is None:
        return "Showing date/time is required", 400

    transaction_id_raw = (request.form.get("transaction_id") or "").strip()
    transaction_id = None
    if transaction_id_raw:
        try:
            transaction_id = int(transaction_id_raw)
        except (TypeError, ValueError):
            return "Invalid transaction", 400

    professional_id_raw = (
        request.form.get("showing_agent_professional_id") or ""
    ).strip()
    showing_agent_professional_id = None
    if professional_id_raw:
        try:
            showing_agent_professional_id = int(professional_id_raw)
        except (TypeError, ValueError):
            return "Invalid showing agent", 400

    raw_contact_ids = request.form.getlist("contact_ids")
    try:
        contact_ids = {
            int(value)
            for value in raw_contact_ids
            if str(value).strip()
        }
    except (TypeError, ValueError):
        return "Invalid showing contact", 400

    if showing_type == "buyer" and not contact_ids:
        return "Buyer showing requires at least one contact", 400

    buyer_contact_id_raw = (
        request.form.get("buyer_contact_id") or ""
    ).strip()
    buyer_contact_id = None
    if buyer_contact_id_raw:
        try:
            buyer_contact_id = int(buyer_contact_id_raw)
        except (TypeError, ValueError):
            return "Invalid buyer contact", 400

    conn = get_db()
    cur = conn.cursor()

    try:
        if buyer_contact_id is not None:
            cur.execute(
                """
                SELECT id
                FROM contacts
                WHERE id = %s
                  AND user_id = %s
                """,
                (buyer_contact_id, current_user.id),
            )
            if not cur.fetchone():
                conn.rollback()
                return "Buyer contact not found", 404

            if (
                showing_type == "buyer"
                and buyer_contact_id not in contact_ids
            ):
                conn.rollback()
                return "Buyer contact must attend buyer showing", 400

        if transaction_id is not None:
            cur.execute(
                """
                SELECT id
                FROM transactions
                WHERE id = %s
                  AND user_id = %s
                """,
                (transaction_id, current_user.id),
            )
            if not cur.fetchone():
                conn.rollback()
                return "Transaction not found", 404

        if showing_agent_professional_id is not None:
            cur.execute(
                """
                SELECT id, name, company, email, phone
                FROM professionals
                WHERE id = %s
                  AND user_id = %s
                """,
                (
                    showing_agent_professional_id,
                    current_user.id,
                ),
            )
            showing_agent_professional = cur.fetchone()
            if not showing_agent_professional:
                conn.rollback()
                return "Showing agent not found", 404

            # Preserve the Professional's current details as a historical
            # snapshot for this Showing. Explicit Showing values win.
            showing_agent_name = (
                showing_agent_name
                or showing_agent_professional.get("name")
            )
            showing_agent_brokerage = (
                showing_agent_brokerage
                or showing_agent_professional.get("company")
            )
            showing_agent_email = (
                showing_agent_email
                or showing_agent_professional.get("email")
            )
            showing_agent_phone = (
                showing_agent_phone
                or showing_agent_professional.get("phone")
            )

        if contact_ids:
            cur.execute(
                """
                SELECT id
                FROM contacts
                WHERE user_id = %s
                  AND id = ANY(%s)
                """,
                (current_user.id, sorted(contact_ids)),
            )
            owned_contact_ids = {
                row["id"]
                for row in (cur.fetchall() or [])
            }

            if owned_contact_ids != contact_ids:
                conn.rollback()
                return "Contact not found", 404

        cur.execute(
            """
            INSERT INTO showings (
                user_id,
                showing_type,
                transaction_id,
                showing_agent_professional_id,
                address_line,
                city,
                state,
                postal_code,
                scheduled_at,
                status,
                showing_agent_name,
                showing_agent_brokerage,
                showing_agent_email,
                showing_agent_phone,
                interest_level,
                feedback,
                notes
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s
            )
            RETURNING id
            """,
            (
                current_user.id,
                showing_type,
                transaction_id,
                showing_agent_professional_id,
                address_line,
                city,
                state,
                postal_code,
                scheduled_at,
                status,
                showing_agent_name,
                showing_agent_brokerage,
                showing_agent_email,
                showing_agent_phone,
                interest_level,
                feedback,
                notes,
            ),
        )

        showing_row = cur.fetchone()
        if not showing_row or "id" not in showing_row:
            conn.rollback()
            return "Insert failed", 500

        showing_id = showing_row["id"]

        for contact_id in sorted(contact_ids):
            cur.execute(
                """
                INSERT INTO showing_contacts (
                    user_id,
                    showing_id,
                    contact_id
                )
                VALUES (%s, %s, %s)
                """,
                (
                    current_user.id,
                    showing_id,
                    contact_id,
                ),
            )

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if buyer_contact_id is not None:
        return redirect(
            url_for("buyer_profile", contact_id=buyer_contact_id)
            + "#bp-showings"
        )

    return redirect(url_for("transactions"))


@app.route("/transactions/new", methods=["GET"])
@login_required
def new_transaction_no_contact():
    # Preserve your existing next pattern
    next_url = request.args.get("next")
    if not is_safe_url(next_url):
        next_url = None
    next_url = next_url or url_for("dashboard")

    flash("Select a contact first, then use + New Transaction on that contact.", "info")
    return redirect(url_for("contacts", next=next_url))

@app.route("/transactions/<int:transaction_id>/edit", methods=["GET", "POST"])
@login_required
def edit_transaction(transaction_id):
    conn = get_db()
    cur = conn.cursor()

    # Fetch transaction
    cur.execute(
        """
        SELECT *
        FROM transactions
        WHERE id = %s AND user_id = %s
        """,
        (transaction_id, current_user.id),
    )
    tx = cur.fetchone()

    if not tx:
        conn.close()
        return "Transaction not found", 404

    # Fetch contact
    cur.execute(
        """
        SELECT first_name, last_name, email, phone
        FROM contacts
        WHERE id = %s AND user_id = %s
        """,
        (tx["contact_id"], current_user.id),
    )
    contact = cur.fetchone()

    if not contact:
        conn.close()
        return "Contact not found", 404

    # Deadlines (read-only list here)
    cur.execute(
        """
        SELECT
            id,
            name,
            due_date,
            is_done,
            notes
        FROM transaction_deadlines
        WHERE transaction_id = %s
          AND user_id = %s
        ORDER BY due_date ASC NULLS LAST, id ASC
        """,
        (transaction_id, current_user.id),
    )
    deadlines = cur.fetchall()

    if request.method == "POST":
        status = request.form.get("status", tx["status"])
        transaction_type = request.form.get("transaction_type", tx["transaction_type"])

        listing_status = (request.form.get("listing_status") or tx.get("listing_status") or "draft").strip()
        offer_status = (request.form.get("offer_status") or tx.get("offer_status") or "draft").strip()

        # Guardrails
        if listing_status not in LISTING_STATUS_VALUES:
            listing_status = tx.get("listing_status") or "draft"
        if offer_status not in OFFER_STATUS_VALUES:
            offer_status = tx.get("offer_status") or "draft"

        address = (request.form.get("address") or "").strip() or None
        list_price = (request.form.get("list_price") or "").strip() or None
        offer_price = (request.form.get("offer_price") or "").strip() or None
        expected_close_date = (request.form.get("expected_close_date") or "").strip() or None
        actual_close_date = (request.form.get("actual_close_date") or "").strip() or None

        attorney_review_end_date = (request.form.get("attorney_review_end_date") or "").strip() or None
        inspection_deadline = (request.form.get("inspection_deadline") or "").strip() or None
        financing_contingency_date = (request.form.get("financing_contingency_date") or "").strip() or None
        appraisal_deadline = (request.form.get("appraisal_deadline") or "").strip() or None
        mortgage_commitment_date = (request.form.get("mortgage_commitment_date") or "").strip() or None

        cur.execute(
            """
            UPDATE transactions
            SET status = %s,
                transaction_type = %s,
                address = %s,
                listing_status = %s,
                offer_status = %s,
                list_price = %s,
                offer_price = %s,
                expected_close_date = %s,
                actual_close_date = %s,
                attorney_review_end_date = %s,
                inspection_deadline = %s,
                financing_contingency_date = %s,
                appraisal_deadline = %s,
                mortgage_commitment_date = %s,
                updated_at = NOW()
            WHERE id = %s AND user_id = %s
            """,
            (
                status,
                transaction_type,
                address,
                listing_status,
                offer_status,
                list_price,
                offer_price,
                expected_close_date,
                actual_close_date,
                attorney_review_end_date,
                inspection_deadline,
                financing_contingency_date,
                appraisal_deadline,
                mortgage_commitment_date,
                transaction_id,
                current_user.id,
            ),
        )

        conn.commit()
        next_url = request.form.get("next") or url_for("edit_contact", contact_id=tx["contact_id"])
        conn.close()
        return redirect(next_url)

    next_url = request.args.get("next") or url_for("edit_contact", contact_id=tx["contact_id"])
    conn.close()
    return render_template(
        "transactions/transaction_form.html",
        mode="edit",
        tx=tx,
        contact=contact,
        transaction_statuses=TRANSACTION_STATUSES,
        listing_statuses=LISTING_STATUSES,
        offer_statuses=OFFER_STATUSES,
        next_url=next_url,
        deadlines=deadlines,
    )
    
@app.route("/transactions/<int:transaction_id>/deadlines/add", methods=["POST"])
@login_required
def add_transaction_deadline(transaction_id):
    conn = get_db()
    cur = conn.cursor()

    # Confirm transaction belongs to user
    cur.execute(
        "SELECT id FROM transactions WHERE id = %s AND user_id = %s",
        (transaction_id, current_user.id),
    )
    tx = cur.fetchone()
    if not tx:
        conn.close()
        return "Transaction not found", 404

    name = (request.form.get("name") or "").strip()
    due_date = (request.form.get("due_date") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    if not name:
        conn.close()
        return "Deadline name is required", 400

    cur.execute(
        """
        INSERT INTO transaction_deadlines (user_id, transaction_id, name, due_date, is_done, notes)
        VALUES (%s, %s, %s, %s, false, %s)
        """,
        (current_user.id, transaction_id, name, due_date, notes),
    )

    conn.commit()
    next_url = request.form.get("next") or url_for("edit_transaction", transaction_id=transaction_id)
    conn.close()
    return redirect(next_url)


@app.route("/deadlines/<int:deadline_id>/toggle", methods=["POST"])
@login_required
def toggle_transaction_deadline(deadline_id):
    conn = get_db()
    cur = conn.cursor()

    # Fetch deadline and confirm ownership
    cur.execute(
        """
        SELECT id, transaction_id, is_done
        FROM transaction_deadlines
        WHERE id = %s AND user_id = %s
        """,
        (deadline_id, current_user.id),
    )
    d = cur.fetchone()
    if not d:
        conn.close()
        return "Deadline not found", 404

    cur.execute(
        """
        UPDATE transaction_deadlines
        SET is_done = %s,
            updated_at = NOW()
        WHERE id = %s AND user_id = %s
        """,
        (not d["is_done"], deadline_id, current_user.id),
    )

    conn.commit()
    next_url = request.form.get("next") or url_for("edit_transaction", transaction_id=d["transaction_id"])
    conn.close()
    return redirect(next_url)


@app.route("/deadlines/<int:deadline_id>/edit", methods=["POST"])
@login_required
def edit_transaction_deadline(deadline_id):
    conn = get_db()
    cur = conn.cursor()

    # Fetch deadline and confirm ownership
    cur.execute(
        """
        SELECT id, transaction_id
        FROM transaction_deadlines
        WHERE id = %s AND user_id = %s
        """,
        (deadline_id, current_user.id),
    )
    d = cur.fetchone()
    if not d:
        conn.close()
        return "Deadline not found", 404

    name = (request.form.get("name") or "").strip()
    due_date = (request.form.get("due_date") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    if not name:
        conn.close()
        return "Deadline name is required", 400

    cur.execute(
        """
        UPDATE transaction_deadlines
        SET name = %s,
            due_date = %s,
            notes = %s,
            updated_at = NOW()
        WHERE id = %s AND user_id = %s
        """,
        (name, due_date, notes, deadline_id, current_user.id),
    )

    conn.commit()
    next_url = request.form.get("next") or url_for("edit_transaction", transaction_id=d["transaction_id"])
    conn.close()
    return redirect(next_url)


@app.route("/deadlines/<int:deadline_id>/delete", methods=["POST"])
@login_required
def delete_transaction_deadline(deadline_id):
    conn = get_db()
    cur = conn.cursor()

    # Get transaction_id for redirect and confirm ownership
    cur.execute(
        """
        SELECT id, transaction_id
        FROM transaction_deadlines
        WHERE id = %s AND user_id = %s
        """,
        (deadline_id, current_user.id),
    )
    d = cur.fetchone()
    if not d:
        conn.close()
        return "Deadline not found", 404

    cur.execute(
        "DELETE FROM transaction_deadlines WHERE id = %s AND user_id = %s",
        (deadline_id, current_user.id),
    )

    conn.commit()
    next_url = request.form.get("next") or url_for("edit_transaction", transaction_id=d["transaction_id"])
    conn.close()
    return redirect(next_url)


@app.route("/openhouses")
@login_required
def openhouse_list():
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    view = (request.args.get("view") or "active").strip().lower()
    if view not in ("active", "archived"):
        view = "active"

    archive_clause = (
        "archived_at IS NOT NULL"
        if view == "archived"
        else "archived_at IS NULL"
    )

    cur.execute(
        f"""
        SELECT
            id,
            address_line1,
            city,
            state,
            zip,
            start_datetime,
            end_datetime,
            public_token,
            archived_at
        FROM open_houses
        WHERE created_by_user_id = %s
          AND {archive_clause}
        ORDER BY start_datetime DESC
        """,
        (current_user.id,),
    )
    rows = cur.fetchall()
    conn.close()
    
    return render_template(
        "openhouses/list.html",
        openhouses=rows,
        openhouse_view=view,
    )


@app.route("/openhouses/<int:open_house_id>/archive", methods=["POST"])
@login_required
def openhouse_archive(open_house_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE open_houses
            SET archived_at = NOW()
            WHERE id = %s
              AND created_by_user_id = %s
              AND archived_at IS NULL
            """,
            (open_house_id, current_user.id),
        )
        if cur.rowcount == 0:
            conn.rollback()
            abort(404)
        conn.commit()
    finally:
        conn.close()

    flash("Open house archived. Sign-in is now closed.", "success")
    return redirect(url_for("openhouse_list", view="archived"))


@app.route("/openhouses/<int:open_house_id>/unarchive", methods=["POST"])
@login_required
def openhouse_unarchive(open_house_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE open_houses
            SET archived_at = NULL
            WHERE id = %s
              AND created_by_user_id = %s
              AND archived_at IS NOT NULL
            """,
            (open_house_id, current_user.id),
        )
        if cur.rowcount == 0:
            conn.rollback()
            abort(404)
        conn.commit()
    finally:
        conn.close()

    flash("Open house unarchived. Sign-in is active again.", "success")
    return redirect(url_for("openhouse_detail", open_house_id=open_house_id))


@app.route("/openhouses/new", methods=["GET", "POST"])
@login_required
def openhouse_new():
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    if request.method == "POST":
        address_line1 = (request.form.get("address_line1") or "").strip()
        city = (request.form.get("city") or "").strip()
        state = (request.form.get("state") or "NJ").strip()
        zip_code = (request.form.get("zip") or "").strip()

        start_dt = request.form.get("start_datetime")
        end_dt = request.form.get("end_datetime")

        house_photo_url = (request.form.get("house_photo_url") or "").strip() or None
        notes = (request.form.get("notes") or "").strip() or None

        if not (address_line1 and city and state and zip_code and start_dt and end_dt):
            flash("Please fill out address, date/time, and required fields.", "danger")
            conn.close()
            return render_template("openhouses/new.html")

        token = generate_public_token()

        cur.execute(
            """
            INSERT INTO open_houses
              (created_by_user_id, address_line1, city, state, zip, start_datetime, end_datetime, public_token, house_photo_url, notes)
            VALUES
              (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                current_user.id,
                address_line1,
                city,
                state,
                zip_code,
                start_dt,
                end_dt,
                token,
                house_photo_url,
                notes,
            ),
        )

        row = cur.fetchone()
        if not row or "id" not in row:
            conn.close()
            abort(500)

        open_house_id = row["id"]

        conn.commit()

        flash("Open house created.", "success")
        conn.close()
        return redirect(url_for("openhouse_detail", open_house_id=open_house_id))

    conn.close()
    return render_template("openhouses/new.html")

@app.route("/openhouses/<int:open_house_id>")
@login_required
def openhouse_detail(open_house_id):
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    try:
        cur.execute(
            """
            SELECT id, address_line1, city, state, zip, start_datetime, end_datetime,
                   public_token, house_photo_url, notes, archived_at
            FROM open_houses
            WHERE id = %s AND created_by_user_id = %s
            """,
            (open_house_id, current_user.id),
        )
        oh = cur.fetchone()
        if not oh:
            abort(404)

        cur.execute(
            """
            SELECT id, first_name, last_name, email, phone, working_with_agent, agent_name, submitted_at
            FROM open_house_signins
            WHERE open_house_id = %s AND user_id = %s
            ORDER BY submitted_at DESC
            """,
            (open_house_id, current_user.id),
        )
        signins = cur.fetchall()

        return render_template("openhouses/detail.html", openhouse=oh, signins=signins)

    finally:
        conn.close()

@app.route("/openhouse/<token>", methods=["GET", "POST"])
def openhouse_public_signin(token):
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    try:
        cur.execute("""
            SELECT id, created_by_user_id, address_line1, city, state, zip, start_datetime, end_datetime, house_photo_url, archived_at
            FROM open_houses
            WHERE public_token = %s
        """, (token,))
        oh = cur.fetchone()
        if not oh:
            abort(404)
        
        archived_at = oh["archived_at"] if isinstance(oh, dict) else oh[9]
        if archived_at is not None:
            return render_template(
                "public/openhouse_closed.html",
                openhouse=oh,
                hide_nav=True,
            )

        open_house_id = oh["id"] if isinstance(oh, dict) else oh[0]
        owner_user_id = oh["created_by_user_id"] if isinstance(oh, dict) else oh[1]

        if request.method == "POST":
            first_name = (request.form.get("first_name") or "").strip()
            last_name = (request.form.get("last_name") or "").strip()
            email = normalize_email(request.form.get("email"))
            phone = normalize_phone(request.form.get("phone") or request.form.get("related_phone"))

            working_with_agent = request.form.get("working_with_agent")
            if working_with_agent == "yes":
                working_with_agent_bool = True
            elif working_with_agent == "no":
                working_with_agent_bool = False
            else:
                working_with_agent_bool = None

            agent_name = (request.form.get("agent_name") or "").strip() or None
            agent_phone = normalize_phone(request.form.get("agent_phone") or "")
            agent_brokerage = (request.form.get("agent_brokerage") or "").strip() or None

            # Optional bullets (must remain below agent question in template)
            looking_to_buy = truthy_checkbox(request.form.get("looking_to_buy"))
            looking_to_sell = truthy_checkbox(request.form.get("looking_to_sell"))
            timeline = (request.form.get("timeline") or "").strip() or None
            notes = (request.form.get("notes") or "").strip() or None
            consent_to_contact = truthy_checkbox(request.form.get("consent_to_contact"))

            if working_with_agent_bool is True and not agent_name:
                flash("If you are working with an agent, please enter the agent name.", "danger")
                return render_template(
                    "public/openhouse_signin.html",
                    openhouse=oh,
                    hide_nav=True
                )

            # Match or create contact (scoped to this open house owner)
            contact_id = None

            if email:
                cur.execute("""
                    SELECT id
                    FROM contacts
                    WHERE user_id = %s AND LOWER(email) = %s
                    LIMIT 1
                """, (owner_user_id, email))
                r = cur.fetchone()
                if r:
                    contact_id = r["id"] if isinstance(r, dict) else r[0]
            
            if not contact_id and phone:
                cur.execute("""
                    SELECT id
                    FROM contacts
                    WHERE user_id = %s AND phone = %s
                    LIMIT 1
                """, (owner_user_id, phone))
                r = cur.fetchone()
                if r:
                    contact_id = r["id"] if isinstance(r, dict) else r[0]

            if contact_id:
                cur.execute("""
                    UPDATE contacts
                    SET working_with_agent = %s,
                        agent_name = %s,
                        agent_phone = %s,
                        agent_brokerage = %s,
                        lead_source = COALESCE(lead_source, 'Open House'),
                        last_open_house_id = %s
                    WHERE id = %s AND user_id = %s
                """, (working_with_agent_bool, agent_name, agent_phone, agent_brokerage, open_house_id, contact_id, owner_user_id))

            else:
                full_name = f"{first_name} {last_name}".strip()
                cur.execute("""
                    INSERT INTO contacts
                      (user_id, name, first_name, last_name, email, phone, working_with_agent, agent_name, agent_phone, agent_brokerage, lead_source, last_open_house_id)
                    VALUES
                      (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                """, (owner_user_id, full_name, first_name, last_name, email, phone, working_with_agent_bool, agent_name, agent_phone, agent_brokerage, "Open House", open_house_id))
                r = cur.fetchone()
                contact_id = r["id"] if isinstance(r, dict) else r[0]

            cur.execute("""
                INSERT INTO open_house_signins
                  (open_house_id, user_id, contact_id,
                   first_name, last_name, email, phone,
                   working_with_agent, agent_name, agent_phone, agent_brokerage,
                   looking_to_buy, looking_to_sell, timeline, notes, consent_to_contact)
                VALUES
                  (%s, %s, %s,
                   %s, %s, %s, %s,
                   %s, %s, %s, %s,
                   %s, %s, %s, %s, %s)
            """, (
                open_house_id,
                owner_user_id,   # ← THIS is the important addition
                contact_id,
                first_name,
                last_name,
                email,
                phone,
                working_with_agent_bool,
                agent_name,
                agent_phone,
                agent_brokerage,
                looking_to_buy,
                looking_to_sell,
                timeline,
                notes,
                consent_to_contact
            ))

            conn.commit()
            flash("Thanks. You are signed in.", "success")
            return redirect(url_for("openhouse_public_signin", token=token))

        return render_template(
            "public/openhouse_signin.html",
            openhouse=oh,
            hide_nav=True
        )

    finally:
        conn.close()

@app.route("/openhouse-privacy")
def openhouse_privacy():
    return_url = request.args.get("return")
    return render_template(
        "public/openhouse_privacy.html",
        hide_nav=True,
        return_url=return_url
    )

@app.route("/openhouses/<int:open_house_id>/export.csv")
@login_required
def openhouse_export_csv(open_house_id):
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    try:
        cur.execute(
            "SELECT id FROM open_houses WHERE id = %s AND created_by_user_id = %s",
            (open_house_id, current_user.id),
        )
        if not cur.fetchone():
            abort(404)

        cur.execute(
            """
            SELECT
              submitted_at,
              first_name, last_name, email, phone,
              working_with_agent, agent_name, agent_phone, agent_brokerage,
              looking_to_buy, looking_to_sell, timeline, notes, consent_to_contact
            FROM open_house_signins
            WHERE open_house_id = %s AND user_id = %s
            ORDER BY submitted_at ASC
            """,
            (open_house_id, current_user.id),
        )
        rows = cur.fetchall()

        output = io.StringIO()
        writer = csv.writer(output)

        writer.writerow([
            "submitted_at",
            "first_name", "last_name", "email", "phone",
            "working_with_agent", "agent_name", "agent_phone", "agent_brokerage",
            "looking_to_buy", "looking_to_sell", "timeline", "notes", "consent_to_contact"
        ])

        for r in rows:
            writer.writerow([
                r["submitted_at"],
                r["first_name"], r["last_name"], r["email"], r["phone"],
                r["working_with_agent"], r["agent_name"], r["agent_phone"], r["agent_brokerage"],
                r["looking_to_buy"], r["looking_to_sell"], r["timeline"], r["notes"], r["consent_to_contact"]
            ])

        csv_data = output.getvalue()
        output.close()

        return Response(
            csv_data,
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename=open_house_{open_house_id}_signins.csv"}
        )

    finally:
        conn.close()

@app.route("/newsletter/signup/<public_token>", methods=["GET", "POST"])
def newsletter_signup(public_token):
    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT id, created_by_user_id, title, redirect_url, is_active
        FROM newsletter_signup_links
        WHERE public_token = %s
        """,
        (public_token,)
    )
    link = cur.fetchone()

    if not link or not link["is_active"]:
        conn.close()
        abort(404)

    if request.method == "GET":
        conn.close()
        return render_template(
            "newsletter/signup.html",
            page_title=link["title"],
            public_token=public_token
        )

    # POST
    first_name = (request.form.get("first_name") or "").strip()
    last_name = (request.form.get("last_name") or "").strip()
    email = normalize_email(request.form.get("email"))
    resident_flag = (request.form.get("is_resident") or "").strip()  # "yes" or "no" or ""

    if not email or "@" not in email:
        conn.close()
        return render_template(
            "newsletter/signup.html",
            page_title=link["title"],
            public_token=public_token,
            error="Please enter a valid email address."
        )

    # Find existing contact by email for the owner of this link
    user_id = link["created_by_user_id"]

    cur.execute(
        """
        SELECT id
        FROM contacts
        WHERE user_id = %s AND lower(email) = %s
        """,
        (user_id, email)
    )
    existing = cur.fetchone()

    now_ts = datetime.now()

    if existing:
        contact_id = existing["id"]
        cur.execute(
            """
            UPDATE contacts
            SET first_name = COALESCE(NULLIF(%s, ''), first_name),
                last_name = COALESCE(NULLIF(%s, ''), last_name),
                newsletter_opt_in = true,
                newsletter_opt_in_date = COALESCE(newsletter_opt_in_date, %s),
                newsletter_source = COALESCE(newsletter_source, 'Keyport Newsletter Signup')
            WHERE id = %s AND user_id = %s
            """,
            (first_name, last_name, now_ts, contact_id, user_id)
        )
    else:
        # Put resident info into notes for MVP (no schema change needed)
        notes = None
        if resident_flag in ("yes", "no"):
            notes = f"Newsletter signup. Keyport resident: {resident_flag}."

        cur.execute(
            """
            INSERT INTO contacts (user_id, first_name, last_name, email, notes, newsletter_opt_in, newsletter_opt_in_date, newsletter_source)
            VALUES (%s, NULLIF(%s,''), NULLIF(%s,''), %s, %s, true, %s, 'Keyport Newsletter Signup')
            RETURNING id
            """,
            (user_id, first_name, last_name, email, notes, now_ts)
        )
        row = cur.fetchone()
        contact_id = row["id"] if row else None

    # Defensive guard
    if not contact_id:
        conn.rollback()
        conn.close()
        return render_template(
            "newsletter/signup.html",
            page_title=link["title"],
            public_token=public_token,
            error="Sorry, something went wrong. Please try again."
        )

    # Optional: log engagement (only if your engagements table supports it)
    # Adjust columns to match your schema if needed.
    try:
        cur.execute(
            """
            INSERT INTO engagements (user_id, contact_id, engagement_type, summary, occurred_at, created_at)
            VALUES (%s, %s, 'newsletter_signup', 'Signed up for Keyport newsletter', %s, now())
            """,
            (user_id, contact_id, now_ts)
        )
    except Exception:
        # Do not fail the signup if engagement logging is not compatible
        conn.rollback()
        # Re-apply the contact change if rollback happened
        conn.close()
        return redirect(url_for("newsletter_thanks", public_token=public_token))

    conn.commit()
    conn.close()

    # Redirect to Substack subscribe page if configured
    if link["redirect_url"]:
        return redirect(link["redirect_url"])

    return redirect(url_for("newsletter_thanks", public_token=public_token))

@app.route("/transcriptions")
@login_required
def transcriptions():
    return render_template(
        "transcriptions.html",
        active_page="transcriptions",
    )

@app.route("/newsletter/thanks/<public_token>")
def newsletter_thanks(public_token):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT title, redirect_url, is_active
        FROM newsletter_signup_links
        WHERE public_token = %s
        """,
        (public_token,)
    )
    link = cur.fetchone()
    conn.close()

    if not link or not link["is_active"]:
        abort(404)

    return render_template(
        "newsletter/thanks.html",
        page_title=link["title"],
        redirect_url=link["redirect_url"]
    )

@app.route("/api/reminders/due")
@login_required
def api_reminders_due():
    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT i.id,
               i.notes,
               i.due_at,
               c.first_name,
               c.last_name
        FROM interactions i
        JOIN contacts c
          ON i.contact_id = c.id
         AND c.user_id = %s
        WHERE i.user_id = %s
          AND i.due_at IS NOT NULL
          AND i.due_at <= NOW()
          AND i.due_at >= NOW() - INTERVAL '10 minutes'
          AND i.is_completed = FALSE
          AND (i.notified IS FALSE OR i.notified IS NULL)
        """,
        (current_user.id, current_user.id),
    )
    rows = cur.fetchall()

    # rows is a list of dicts, so use keys not indexes
    interaction_ids = [row["id"] for row in rows]
    if interaction_ids:
        cur.execute(
            """
            UPDATE interactions
            SET notified = TRUE
            WHERE user_id = %s
              AND id = ANY(%s::int[])
            """,
            (current_user.id, interaction_ids),
        )
        conn.commit()

    reminders = []
    for row in rows:
        interaction_id = row["id"]
        notes = row["notes"] or ""
        due_at = row["due_at"]
        first_name = row["first_name"] or ""
        last_name = row["last_name"] or ""
        contact_name = (first_name + " " + last_name).strip()

        reminders.append(
            {
                "id": interaction_id,
                "title": notes,
                "due_at": due_at.isoformat() if due_at else None,
                "contact_name": contact_name,
            }
        )

    conn.close()
    return jsonify(reminders)

@app.route("/api/search/answer", methods=["POST"])
@login_required
def api_search_answer():
    payload = request.get_json(silent=True) or {}
    q = (payload.get("q") or "").strip()

    if len(q) < 2:
        return jsonify({
            "ok": True,
            "no_answer": True,
            "answer": "",
            "citations": [],
            "confidence": 0.0,
            "warning": "Query too short.",
        })

    premium_active = (
        getattr(current_user, "id", None) == 1
        or bool(getattr(current_user, "ai_premium_enabled", False))
    )

    if not premium_active:
        return jsonify({
            "ok": True,
            "no_answer": True,
            "answer": "",
            "citations": [],
            "confidence": 0.0,
            "warning": "AI Answer Mode is not enabled for this account.",
        }), 403

    def _build_search_url(obj_type: str, obj_id: int, contact_id: Optional[int]) -> str:
        t = (obj_type or "").strip().lower()
        if t == "contact":
            return url_for("edit_contact", contact_id=obj_id)
        if t == "engagement":
            return (url_for("edit_contact", contact_id=contact_id) + "#engagements") if contact_id else ""
        if t == "transaction":
            return url_for("edit_transaction", transaction_id=obj_id)
        if t == "professional":
            return url_for("edit_professional", prof_id=obj_id)
        return ""

    conn = get_db()
    try:
        from services.ai_search import generate_answer
        result = generate_answer(
            conn,
            current_user.id,
            q,
            per_type_limit=10,
            url_builder=_build_search_url,
        )
        return jsonify(result)
    finally:
        conn.close()

from flask import flash

@app.post("/contacts/<int:contact_id>/emails/add")
@login_required
def add_contact_email(contact_id):
    if not getattr(current_user, "email_sync_enabled", False):
        abort(403)

    email = (request.form.get("email") or "").strip().lower()
    label = (request.form.get("label") or "").strip() or None

    if not email or "@" not in email:
        flash("Please enter a valid email address.", "warning")
        return redirect(url_for("edit_contact", contact_id=contact_id) + "#emails")

    conn = get_db()
    try:
        cur = conn.cursor()

        # Confirm contact is owned by current user
        cur.execute(
            "SELECT id FROM contacts WHERE id = %s AND user_id = %s;",
            (contact_id, current_user.id),
        )
        if not cur.fetchone():
            abort(404)

        # Insert with tenant-safe uniqueness (indexes enforce lower(email) uniqueness)
        cur.execute(
            """
            INSERT INTO contact_emails (user_id, contact_id, email, label, is_primary, created_at, updated_at)
            VALUES (%s, %s, %s, %s, FALSE, NOW(), NOW())
            ON CONFLICT (user_id, lower(email)) DO NOTHING;
            """,
            (current_user.id, contact_id, email, label),
        )
        conn.commit()

        if cur.rowcount == 0:
            flash("That email is already used by another contact (or already exists).", "warning")
        else:
            flash("Email added.", "success")

    finally:
        conn.close()

    return redirect(url_for("edit_contact", contact_id=contact_id) + "#emails")


@app.post("/contacts/<int:contact_id>/emails/<int:contact_email_id>/delete")
@login_required
def delete_contact_email(contact_id, contact_email_id):
    if not getattr(current_user, "email_sync_enabled", False):
        abort(403)

    conn = get_db()
    try:
        cur = conn.cursor()

        # Confirm contact is owned by current user
        cur.execute(
            "SELECT id FROM contacts WHERE id = %s AND user_id = %s;",
            (contact_id, current_user.id),
        )
        if not cur.fetchone():
            abort(404)

        cur.execute(
            """
            DELETE FROM contact_emails
            WHERE id = %s AND contact_id = %s AND user_id = %s;
            """,
            (contact_email_id, contact_id, current_user.id),
        )
        conn.commit()

        flash("Email removed." if cur.rowcount else "Email not found.", "success")

    finally:
        conn.close()

    return redirect(url_for("edit_contact", contact_id=contact_id) + "#emails")
    
def calendar_feed_unauthorized_response():
    """
    Return the same human-readable response for any unusable calendar
    credential without revealing whether a token ever existed.
    """
    message = (
        "Ulysses Calendar Feed Unavailable\n\n"
        "This calendar subscription link is invalid or no longer active. "
        "If you regenerated your Calendar Feed, the previous link was "
        "automatically disabled.\n\n"
        "Go to More > Calendar Feed in Ulysses to generate a new "
        "subscription link."
    )
    return Response(message, status=401, mimetype="text/plain")


@app.route("/followups.ics")
def followups_ics():
    """
    Tenant-isolated Activity calendar feed.

    The feed credential establishes exactly one Ulysses user. Calendar data
    is retrieved through the Activity Engine calendar adapter and serialized
    by the shared ICS layer.
    """
    raw_token = request.args.get("key", "").strip()
    if not raw_token:
        return calendar_feed_unauthorized_response()

    conn = get_db()
    try:
        credential = resolve_calendar_feed_token(conn, raw_token)
        if credential is None:
            return calendar_feed_unauthorized_response()

        try:
            calendar_tz = ZoneInfo(credential["timezone_name"])
        except Exception:
            calendar_tz = NY

        now = datetime.now(timezone.utc)
        calendar_now = now.astimezone(calendar_tz)

        items = list_calendar_items(
            conn,
            credential["user_id"],
            now=calendar_now,
        )

        ics_text = serialize_calendar(
            items,
            dtstamp=now,
        )

        return Response(ics_text, mimetype="text/calendar")
    finally:
        conn.close()


@app.route("/delete/<int:contact_id>", methods=["POST"])
@login_required
def delete_contact(contact_id):
    """
    Backward compatible safety shim.
    This route used to hard-delete contacts. It now archives them.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE contacts
            SET archived_at = %s
            WHERE id = %s AND user_id = %s AND archived_at IS NULL
            """,
            (datetime.utcnow(), contact_id, current_user.id),
        )
        if cur.rowcount == 0:
            conn.rollback()
            abort(404)
        conn.commit()
    finally:
        conn.close()

    flash("Contact archived. This did not delete any data.", "success")
    return redirect(url_for("contacts"))

@app.route("/contacts/<int:contact_id>/archive", methods=["POST"])
@login_required
def archive_contact(contact_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE contacts
            SET archived_at = %s
            WHERE id = %s AND user_id = %s AND archived_at IS NULL
            """,
            (datetime.utcnow(), contact_id, current_user.id),
        )
        if cur.rowcount == 0:
            conn.rollback()
            abort(404)
        conn.commit()
    finally:
        conn.close()

    flash("Contact archived. You can unarchive at any time.", "success")
    return redirect(url_for("edit_contact", contact_id=contact_id))


@app.route("/contacts/<int:contact_id>/unarchive", methods=["POST"])
@login_required
def unarchive_contact(contact_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE contacts
            SET archived_at = NULL
            WHERE id = %s AND user_id = %s AND archived_at IS NOT NULL
            """,
            (contact_id, current_user.id),
        )
        if cur.rowcount == 0:
            conn.rollback()
            abort(404)
        conn.commit()
    finally:
        conn.close()

    flash("Contact unarchived. Restored to active workflows.", "success")
    return redirect(url_for("edit_contact", contact_id=contact_id))


@app.route("/contact/<int:contact_id>/buyer-checklist/add", methods=["POST"])
@login_required
def add_buyer_checklist_item(contact_id):
    label = (request.form.get("label") or "").strip()
    due_date = request.form.get("due_date") or None

    if not label:
        abort(400)

    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT bp.id
            FROM buyer_profiles AS bp
            JOIN contacts AS c ON c.id = bp.contact_id
            WHERE bp.contact_id = %s
              AND c.user_id = %s
            """,
            (contact_id, current_user.id),
        )

        if not cur.fetchone():
            abort(404)

        item_key = f"custom_{secrets.token_hex(8)}"

        cur.execute(
            """
            INSERT INTO buyer_checklist_items
                (contact_id, item_key, label, due_date)
            VALUES (%s, %s, %s, %s)
            RETURNING id, label, due_date, is_complete
            """,
            (contact_id, item_key, label, due_date),
        )

        item = cur.fetchone()
        conn.commit()
    finally:
        conn.close()

    return jsonify(
        success=True,
        item={
            "id": item["id"],
            "label": item["label"],
            "due_date": item["due_date"].isoformat() if item["due_date"] else "",
            "is_complete": item["is_complete"],
        },
    )


@app.route("/api/buyer-checklist/<int:item_id>/archive", methods=["POST"])
@login_required
def archive_buyer_checklist_item(item_id):
    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            """
            UPDATE buyer_checklist_items AS bci
            SET archived_at = NOW(),
                updated_at = NOW()
            FROM contacts AS c
            WHERE bci.id = %s
              AND bci.contact_id = c.id
              AND c.user_id = %s
              AND bci.archived_at IS NULL
            """,
            (item_id, current_user.id),
        )

        if cur.rowcount == 0:
            conn.rollback()
            abort(404)

        conn.commit()
    finally:
        conn.close()

    return jsonify(success=True)


@app.route("/api/buyer-checklist/<int:item_id>/update", methods=["POST"])
@login_required
def update_buyer_checklist_item(item_id):
    is_complete = request.form.get("is_complete") == "true"
    due_date = request.form.get("due_date") or None
    completed_at = datetime.utcnow() if is_complete else None

    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            """
            UPDATE buyer_checklist_items AS bci
            SET is_complete = %s,
                due_date = %s,
                completed_at = %s,
                updated_at = NOW()
            FROM contacts AS c
            WHERE bci.id = %s
              AND bci.contact_id = c.id
              AND c.user_id = %s
              AND bci.archived_at IS NULL
            """,
            (
                is_complete,
                due_date,
                completed_at,
                item_id,
                current_user.id,
            ),
        )

        if cur.rowcount == 0:
            conn.rollback()
            abort(404)

        conn.commit()
    finally:
        conn.close()

    return jsonify(success=True)


@app.route("/contact/<int:contact_id>/listing-checklist/add", methods=["POST"])
@login_required
def add_listing_checklist_item(contact_id):
    label = (request.form.get("label") or "").strip()
    due_date = request.form.get("due_date") or None

    if not label:
        flash("Please provide a checklist item.", "warning")
        return redirect(url_for("seller_profile", contact_id=contact_id) + "#pane-checklist")

    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            "SELECT id FROM contacts WHERE id = %s AND user_id = %s",
            (contact_id, current_user.id),
        )
        if not cur.fetchone():
            abort(404)

        item_key = f"custom_{secrets.token_hex(8)}"

        cur.execute(
            """
            INSERT INTO listing_checklist_items
                (contact_id, item_key, label, due_date)
            VALUES (%s, %s, %s, %s)
            RETURNING id, label, due_date, is_complete
            """,
            (contact_id, item_key, label, due_date),
        )
        item = cur.fetchone()
        conn.commit()
    finally:
        conn.close()

    return jsonify(
        success=True,
        item={
            "id": item["id"],
            "label": item["label"],
            "due_date": item["due_date"].isoformat() if item["due_date"] else "",
            "is_complete": item["is_complete"],
        },
    )


@app.route("/api/listing-checklist/<int:item_id>/archive", methods=["POST"])
@login_required
def archive_listing_checklist_item(item_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE listing_checklist_items AS lci
            SET archived_at = NOW(),
                updated_at = NOW()
            FROM contacts AS c
            WHERE lci.id = %s
              AND lci.contact_id = c.id
              AND c.user_id = %s
              AND lci.archived_at IS NULL
            """,
            (item_id, current_user.id),
        )

        if cur.rowcount == 0:
            conn.rollback()
            abort(404)

        conn.commit()
    finally:
        conn.close()

    return jsonify(success=True)


@app.route("/api/listing-checklist/<int:item_id>/update", methods=["POST"])
@login_required
def update_listing_checklist_item(item_id):
    is_complete = request.form.get("is_complete") == "true"
    due_date = request.form.get("due_date") or None

    completed_at = datetime.utcnow() if is_complete else None

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE listing_checklist_items AS lci
        SET is_complete = %s,
            due_date = %s,
            completed_at = %s,
            updated_at = NOW()
        FROM contacts AS c
        WHERE lci.id = %s
          AND lci.contact_id = c.id
          AND c.user_id = %s
          AND lci.archived_at IS NULL
        """,
        (is_complete, due_date, completed_at, item_id, current_user.id)
    )

    if cur.rowcount == 0:
        conn.rollback()
        conn.close()
        abort(404)

    conn.commit()
    conn.close()

    return jsonify(success=True)


@app.route("/contact/<int:contact_id>/special-dates/add", methods=["POST"])
@login_required
def add_special_date(contact_id):
    label = (request.form.get("label") or "").strip()
    special_date = (request.form.get("special_date") or "").strip()
    notes = (request.form.get("notes") or "").strip()
    is_recurring = True if request.form.get("is_recurring") == "on" else False

    if not label or not special_date:
        flash("Please provide a label and a date.", "warning")
        return redirect(url_for("edit_contact", contact_id=contact_id))

    conn = get_db()
    cur = conn.cursor()

    # Tenant boundary: special dates inherit ownership through their contact.
    cur.execute(
        "SELECT id FROM contacts WHERE id = %s AND user_id = %s",
        (contact_id, current_user.id),
    )
    if not cur.fetchone():
        conn.close()
        abort(404)

    cur.execute("""
        INSERT INTO contact_special_dates (contact_id, label, special_date, is_recurring, notes)
        VALUES (%s, %s, %s, %s, %s)
    """, (contact_id, label, special_date, is_recurring, notes))
    conn.commit()
    conn.close()

    flash("Special date saved.", "success")
    return redirect(url_for("edit_contact", contact_id=contact_id))


@app.route("/special-dates/<int:special_date_id>/delete", methods=["POST"])
@login_required
def delete_special_date(special_date_id):
    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT csd.contact_id
        FROM contact_special_dates csd
        JOIN contacts c ON c.id = csd.contact_id
        WHERE csd.id = %s
          AND c.user_id = %s
        """,
        (special_date_id, current_user.id),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        abort(404)

    contact_id = row["contact_id"] if isinstance(row, dict) else row[0]

    cur.execute(
        """
        DELETE FROM contact_special_dates csd
        USING contacts c
        WHERE csd.id = %s
          AND c.id = csd.contact_id
          AND c.user_id = %s
        """,
        (special_date_id, current_user.id),
    )
    conn.commit()
    conn.close()

    flash("Special date deleted.", "success")
    return redirect(url_for("edit_contact", contact_id=contact_id))

@app.route("/api/add_interaction", methods=["POST"])
@login_required
def api_add_interaction():
    """
    Lightweight API endpoint so macOS/iOS Shortcuts can log interactions.

    Expected JSON body fields (all optional except kind and one of contact_id/email/phone):

    {
      "contact_id": 123,          # or
      "email": "client@example.com",
      "phone": "+1 (732) 555-1212",
      "kind": "Text",             # Call, Text, Email, Meeting, Other
      "happened_at": "2025-12-06",
      "time_of_day": "3:15 PM",
      "notes": "Followed up about listing appointment"
    }
    """
    if SHORTCUT_API_KEY:
        api_key = request.headers.get("X-API-Key", "")
        if api_key != SHORTCUT_API_KEY:
            return jsonify({"error": "Forbidden"}), 403

    data = request.get_json(silent=True) or {}

    kind = (data.get("kind") or "Other").strip()
    if not kind:
        kind = "Other"

    contact_id = data.get("contact_id")
    email = (data.get("email") or "").strip().lower()
    phone_raw = (data.get("phone") or "").strip()
    phone_digits = normalize_phone_digits(phone_raw)

    if not contact_id and not email and not phone_digits:
        return jsonify(
            {"error": "Must provide contact_id or email or phone to match a contact"}
        ), 400

    conn = get_db()
    cur = conn.cursor()
    
    try:
        contact_row = None
    
        if contact_id:
            cur.execute(
                "SELECT id FROM contacts WHERE id = %s AND user_id = %s",
                (contact_id, current_user.id),
            )
            contact_row = cur.fetchone()
    
        if not contact_row and email:
            cur.execute(
                "SELECT id FROM contacts WHERE user_id = %s AND lower(email) = %s LIMIT 1",
                (current_user.id, email),
            )
            contact_row = cur.fetchone()
    
        if not contact_row and phone_digits:
            cur.execute(
                """
                SELECT id
                FROM contacts
                WHERE user_id = %s
                  AND regexp_replace(coalesce(phone, ''), '\\D', '', 'g') = %s
                LIMIT 1
                """,
                (current_user.id, phone_digits),
            )
            contact_row = cur.fetchone()
    
        if not contact_row:
            return jsonify({"error": "Contact not found"}), 404
    
        cid = contact_row["id"]
    
        happened_at = data.get("happened_at") or date.today().isoformat()
        time_of_day = (data.get("time_of_day") or "").strip() or None
        notes = (data.get("notes") or "").strip()
    
        cur.execute(
            """
            INSERT INTO interactions (user_id, contact_id, kind, happened_at, time_of_day, notes)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (current_user.id, cid, kind, happened_at, time_of_day, notes),
        )
        conn.commit()
    
        return jsonify({"status": "ok", "contact_id": cid})
    
    except Exception:
        return jsonify({"error": "Database error"}), 500
    
    finally:
        conn.close()
    
ALLOWED_DELIVERY_TYPES = {"email", "text", "either"}

def _render_template_body(raw: str, client_name: str, agent_name: str, brokerage_footer: str) -> str:
    # Simple, safe substitution only for the three allowed tokens
    out = (raw or "")
    out = out.replace("{{client_name}}", client_name or "")
    out = out.replace("{{agent_name}}", agent_name or "")
    out = out.replace("{{brokerage_footer}}", brokerage_footer or "")
    return out

def _get_brokerage_footer() -> str:
    """
    Returns a multi-line footer block for templates.
    Pulls from users + brokerages (by user_id). Falls back to safe defaults.
    """
    # Agent identity
    agent_name = " ".join([p for p in [current_user.first_name, current_user.last_name] if p]).strip()
    agent_name = agent_name or (current_user.email or "Agent")

    title = (getattr(current_user, "title", None) or "").strip() or None
    agent_phone = (getattr(current_user, "agent_phone", None) or "").strip() or None
    agent_website = (getattr(current_user, "agent_website", None) or "").strip() or None
    license_number = (getattr(current_user, "license_number", None) or "").strip() or None

    b = None
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                  brokerage_name,
                  address1,
                  address2,
                  city,
                  state,
                  zip,
                  brokerage_phone,
                  brokerage_website,
                  office_license_number
                FROM brokerages
                WHERE user_id = %s
                LIMIT 1;
                """,
                (current_user.id,),
            )
            b = cur.fetchone()
    finally:
        conn.close()

    lines = []

    # Line 1: Agent name
    lines.append(agent_name)

    # Line 2: title (optional)
    if title:
        lines.append(title)

    # Brokerage name
    if b and (b.get("brokerage_name") or "").strip():
        lines.append(b["brokerage_name"].strip())

    # Brokerage address line(s)
    if b:
        addr1 = (b.get("address1") or "").strip()
        addr2 = (b.get("address2") or "").strip()
        city = (b.get("city") or "").strip()
        state = (b.get("state") or "").strip()
        zip_code = (b.get("zip") or "").strip()

        if addr1:
            lines.append(addr1)
        if addr2:
            lines.append(addr2)

        city_state_zip_parts = []
        
        if city:
            city_state_zip_parts.append(city)
        
        state_zip = " ".join(p for p in [state, zip_code] if p)
        if state_zip:
            city_state_zip_parts.append(state_zip)
        
        if city_state_zip_parts:
            lines.append(", ".join(city_state_zip_parts))

    # Contact / web (agent first, per your decision)
    if agent_phone:
        lines.append(agent_phone)
    if agent_website:
        lines.append(agent_website)

    # License info (optional)
    # (We can format this differently later, but this is safe + simple.)
    if license_number:
        lines.append(f"License: {license_number}")

    # Brokerage extras (optional)
    if b:
        brokerage_phone = (b.get("brokerage_phone") or "").strip()
        brokerage_website = (b.get("brokerage_website") or "").strip()
        office_license_number = (b.get("office_license_number") or "").strip()

        if brokerage_phone:
            lines.append(f"Office: {brokerage_phone}")
        if brokerage_website:
            lines.append(brokerage_website)
        if office_license_number:
            lines.append(f"Office License: {office_license_number}")

    # Final fallback if the user has basically nothing filled out
    if not lines:
        return "Brokerage information not set"

    return "\n".join(lines)

@app.route("/templates")
@login_required
def templates_index():
    q = (request.args.get("q") or "").strip()
    category = (request.args.get("category") or "").strip()
    delivery_type = (request.args.get("delivery_type") or "").strip()
    status = (request.args.get("status") or "").strip()  # locked | draft | ""

    tab = (request.args.get("tab") or "all").strip().lower()
    if tab == "draft":
        status = "draft"
    elif tab == "locked":
        status = "locked"

    where = []
    params = []

    # Tenant boundary (always)
    where.append("user_id = %s")
    params.append(current_user.id)

    # Always hide archived templates by default
    where.append("archived_at IS NULL")

    if q:
        where.append("(title ILIKE %s OR body ILIKE %s OR notes ILIKE %s)")
        like = f"%{q}%"
        params += [like, like, like]

    if category:
        where.append("category = %s")
        params.append(category)

    if delivery_type:
        where.append("delivery_type = %s")
        params.append(delivery_type)

    if status == "locked":
        where.append("is_locked = TRUE")
    elif status == "draft":
        where.append("is_locked = FALSE")

    where_sql = "WHERE " + " AND ".join(where) if where else ""

    conn = get_db()
    try:
        cur = conn.cursor()

        # Category dropdown options must also be tenant-scoped
        cur.execute(
            """
            SELECT DISTINCT category
            FROM templates
            WHERE user_id = %s
              AND archived_at IS NULL
            ORDER BY category ASC;
            """,
            (current_user.id,),
        )
        categories = [r["category"] for r in (cur.fetchall() or [])]

        # Main list query must be tenant-scoped via where_sql
        cur.execute(
            f"""
            SELECT
                id,
                title,
                category,
                delivery_type,
                is_locked,
                created_at,
                updated_at
            FROM templates
            {where_sql}
            ORDER BY updated_at DESC, id DESC;
            """,
            params,
        )
        rows = cur.fetchall() or []

        templates = []
        for r in rows:
            templates.append(
                {
                    "id": r["id"],
                    "title": r["title"],
                    "category": r["category"],
                    "delivery_type": r["delivery_type"],
                    "is_locked": r["is_locked"],
                    "updated_at": r["updated_at"],
                }
            )

        return render_template(
            "templates/index.html",
            templates=templates,
            categories=categories,
            q=q,
            selected_category=category,
            selected_delivery_type=delivery_type,
            selected_status=status,
        )
    finally:
        conn.close()


@app.route("/templates/new", methods=["GET", "POST"])
@login_required
def templates_new():
    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        category = (request.form.get("category") or "General").strip() or "General"
        delivery_type = (request.form.get("delivery_type") or "either").strip() or "either"
        body = (request.form.get("body") or "").strip()
        notes = (request.form.get("notes") or "").strip()

        if not title:
            flash("Title is required.", "danger")
            return redirect(url_for("templates_new"))

        if delivery_type not in ALLOWED_DELIVERY_TYPES:
            delivery_type = "either"

        conn = conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO templates (
                user_id,
                title, category, delivery_type, body, notes,
                is_locked, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, FALSE, NOW(), NOW())
            RETURNING id;
            """,
            (current_user.id, title, category, delivery_type, body, notes)
        )
        new_id = cur.fetchone()["id"]
        conn.commit()
        conn.close()

        flash("Template created.", "success")
        return redirect(url_for("templates_view", template_id=new_id))

    return render_template("templates/edit.html", mode="new", t=None)

@app.route("/templates/<int:template_id>")
@login_required
def templates_view(template_id):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, title, category, delivery_type, body, notes, is_locked, created_at, updated_at
        FROM templates
        WHERE id = %s AND user_id = %s;
        """,
        (template_id, current_user.id)
    )
    row = cur.fetchone()
    conn.close()

    if not row:
        abort(404)

    t = {
        "id": row["id"],
        "title": row["title"],
        "category": row["category"],
        "delivery_type": row["delivery_type"],
        "body": row["body"],
        "notes": row["notes"],
        "is_locked": row["is_locked"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }

    # Optional: populate preview with a selected contact
    contact_id = request.args.get("contact_id", type=int)
    selected_contact = None
    
    client_name = "Client Name"
    c = None  # important
    
    if contact_id:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
              id,
              COALESCE(
                NULLIF(TRIM(name), ''),
                NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                email,
                'Client'
              ) AS display_name
            FROM contacts
            WHERE user_id = %s
              AND id = %s
            LIMIT 1;
            """,
            (current_user.id, contact_id),
        )
        c = cur.fetchone()
        conn.close()
    
    if c:
        selected_contact = {"id": c["id"], "name": c["display_name"]}
        client_name = c["display_name"]

    # Agent name (match your User model: first_name/last_name/email)
    agent_name = " ".join([p for p in [current_user.first_name, current_user.last_name] if p]) or current_user.email or "Agent Name"
    brokerage_footer = _get_brokerage_footer()

    preview = _render_template_body(
        t["body"],
        client_name=client_name,
        agent_name=agent_name,
        brokerage_footer=brokerage_footer
    )

    return render_template(
        "templates/view.html",
        t=t,
        preview=preview,
        selected_contact=selected_contact
    )

@app.route("/templates/<int:template_id>/edit", methods=["GET", "POST"])
@login_required
def templates_edit(template_id):
    conn = conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, title, category, delivery_type, body, notes, is_locked
        FROM templates
        WHERE id = %s AND user_id = %s;
        """,
        (template_id, current_user.id)
    )
    row = cur.fetchone()

    if not row:
        conn.close()
        abort(404)

    t = {
        "id": row["id"],
        "title": row["title"],
        "category": row["category"],
        "delivery_type": row["delivery_type"],
        "body": row["body"],
        "notes": row["notes"],
        "is_locked": row["is_locked"],
    }

    if t["is_locked"]:
        conn.close()
        flash("This template is locked. Duplicate it to create an editable version.", "warning")
        return redirect(url_for("templates_view", template_id=template_id))

    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        category = (request.form.get("category") or "General").strip() or "General"
        delivery_type = (request.form.get("delivery_type") or "either").strip() or "either"
        body = (request.form.get("body") or "").strip()
        notes = (request.form.get("notes") or "").strip()

        if not title:
            conn.close()
            flash("Title is required.", "danger")
            return redirect(url_for("templates_edit", template_id=template_id))

        if delivery_type not in ALLOWED_DELIVERY_TYPES:
            delivery_type = "either"

        cur.execute(
            """
            UPDATE templates
            SET title = %s,
                category = %s,
                delivery_type = %s,
                body = %s,
                notes = %s,
                updated_at = NOW()
            WHERE id = %s AND user_id = %s;
            """,
            (title, category, delivery_type, body, notes, template_id, current_user.id)
        )
        conn.commit()
        conn.close()

        flash("Template updated.", "success")
        return redirect(url_for("templates_view", template_id=template_id))

    conn.close()
    return render_template("templates/edit.html", mode="edit", t=t)

@app.route("/templates/<int:template_id>/lock", methods=["POST"])
@login_required
def templates_lock(template_id):
    conn = conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT is_locked FROM templates WHERE id = %s AND user_id = %s;",
        (template_id, current_user.id),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        abort(404)

    if row["is_locked"]:
        conn.close()
        flash("Template is already locked.", "info")
        return redirect(url_for("templates_view", template_id=template_id))

    cur.execute(
        "UPDATE templates SET is_locked = TRUE, updated_at = NOW() WHERE id = %s AND user_id = %s;",
        (template_id, current_user.id),
    )
    conn.commit()
    conn.close()

    flash("Template locked.", "success")
    return redirect(url_for("templates_view", template_id=template_id))

@app.route("/templates/<int:template_id>/duplicate", methods=["POST"])
@login_required
def templates_duplicate(template_id):
    conn = conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT title, category, delivery_type, body, notes
        FROM templates
        WHERE id = %s AND user_id = %s;
        """,
        (template_id, current_user.id)
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        abort(404)

    title = row["title"]
    category = row["category"]
    delivery_type = row["delivery_type"]
    body = row["body"]
    notes = row["notes"]
    new_title = f"{title} (Copy)"

    cur.execute(
        """
        INSERT INTO templates (
            user_id,
            title, category, delivery_type, body, notes,
            is_locked, created_at, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, FALSE, NOW(), NOW())
        RETURNING id;
        """,
        (current_user.id, new_title, category, delivery_type, body, notes)
    )
    new_id = cur.fetchone()["id"]
    conn.commit()
    conn.close()

    flash("Template duplicated. You can now edit the copy.", "success")
    return redirect(url_for("templates_edit", template_id=new_id))

@app.route("/api/contacts/search")
@login_required
def api_contacts_search():
    q = (request.args.get("q") or "").strip()
    limit = 10

    if not q or len(q) < 2:
        return jsonify([])

    like = f"%{q}%"

    conn = get_db()
    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                id,
                COALESCE(
                    NULLIF(TRIM(name), ''),
                    NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                    email,
                    'Unnamed'
                ) AS display_name,
                COALESCE(email, '') AS email
            FROM contacts
            WHERE user_id = %s
              AND (
                  name ILIKE %s
                  OR first_name ILIKE %s
                  OR last_name ILIKE %s
                  OR email ILIKE %s
              )
            ORDER BY last_name NULLS LAST, first_name NULLS LAST, id DESC
            LIMIT %s;
            """,
            (current_user.id, like, like, like, like, limit),
        )

        rows = cur.fetchall() or []

        results = []
        for r in rows:
            results.append(
                {
                    "id": r["id"],
                    "name": r["display_name"],
                    "email": r.get("email") or "",
                }
            )

        return jsonify(results)

    finally:
        conn.close()

@app.get("/api/push/public-key")
@login_required
def api_push_public_key():
    public_key = (os.getenv("VAPID_PUBLIC_KEY") or "").strip()

    if not public_key:
        return jsonify({
            "ok": False,
            "error": {
                "code": "push_not_configured",
                "message": "Push notifications are not configured."
            }
        }), 503

    return jsonify({
        "ok": True,
        "public_key": public_key,
    })


@app.post("/api/push/subscribe")
@login_required
def api_push_subscribe():
    payload = request.get_json(silent=True) or {}

    endpoint = (payload.get("endpoint") or "").strip()
    keys = payload.get("keys") or {}
    p256dh = (keys.get("p256dh") or "").strip()
    auth = (keys.get("auth") or "").strip()

    if not endpoint or not p256dh or not auth:
        return jsonify({
            "ok": False,
            "error": {
                "code": "invalid_subscription",
                "message": "A complete push subscription is required."
            }
        }), 400

    conn = get_db()

    try:
        subscription_id = save_push_subscription(
            conn,
            user_id=current_user.id,
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth,
        )

        conn.commit()

        return jsonify({
            "ok": True,
            "subscription_id": subscription_id,
        }), 200

    except ValueError as e:
        conn.rollback()

        return jsonify({
            "ok": False,
            "error": {
                "code": "invalid_subscription",
                "message": str(e),
            }
        }), 400

    except Exception:
        conn.rollback()

        app.logger.exception(
            "Push subscription save failed (user_id=%s)",
            current_user.id,
        )

        return jsonify({
            "ok": False,
            "error": {
                "code": "push_subscription_failed",
                "message": "Push subscription could not be saved."
            }
        }), 500

    finally:
        conn.close()

@app.post("/api/push/unsubscribe")
@login_required
def api_push_unsubscribe():
    payload = request.get_json(silent=True) or {}
    endpoint = (payload.get("endpoint") or "").strip()

    if not endpoint:
        return jsonify({
            "ok": False,
            "error": {
                "code": "invalid_subscription",
                "message": "A push subscription endpoint is required."
            }
        }), 400

    conn = get_db()

    try:
        subscription_id = deactivate_push_subscription(
            conn,
            user_id=current_user.id,
            endpoint=endpoint,
        )

        conn.commit()

        return jsonify({
            "ok": True,
            "subscription_id": subscription_id,
        }), 200

    except ValueError as e:
        conn.rollback()

        return jsonify({
            "ok": False,
            "error": {
                "code": "invalid_subscription",
                "message": str(e),
            }
        }), 400

    except Exception:
        conn.rollback()

        app.logger.exception(
            "Push subscription deactivation failed (user_id=%s)",
            current_user.id,
        )

        return jsonify({
            "ok": False,
            "error": {
                "code": "push_unsubscribe_failed",
                "message": "Push notifications could not be disabled."
            }
        }), 500

    finally:
        conn.close()
        
        
@app.get("/service-worker.js")
def service_worker():
    response = make_response(
        app.send_static_file("service-worker.js")
    )
    response.headers["Content-Type"] = "application/javascript"
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Service-Worker-Allowed"] = "/"
    return response
                
@app.route("/admin/search-index/rebuild", methods=["POST"])
@login_required
def admin_rebuild_search_index():
    # Local-first guard (tight, safe)
    if getattr(current_user, "id", None) != 1:
        abort(403)

    # Optional: preserve query + ai state for redirect
    q = (request.form.get("q") or "").strip()
    ai = (request.form.get("ai") or "").strip()

    conn = get_db()
    try:
        from scripts.rebuild_search_index_local import rebuild_for_user
        rebuild_for_user(conn, user_id=current_user.id)
        conn.commit()
    except Exception:
        conn.rollback()
        logging.exception("Search index rebuild failed (user_id=%s)", getattr(current_user, "id", None))
        flash("Search index rebuild failed.", "danger")
        return redirect(url_for("global_search", q=q, ai=ai))
    finally:
        try:
            conn.close()
        except Exception:
            pass

    flash("Search index rebuilt.", "success")
    return redirect(url_for("global_search", q=q, ai=ai))
@app.route("/contacts/search")
@login_required
def contacts_search():
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify([])

    conn = get_db()
    try:
        cur = conn.cursor()
        like = f"%{q}%"
        cur.execute(
            """
            SELECT
              id,
              COALESCE(
                NULLIF(TRIM(name), ''),
                NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                '(Unnamed)'
              ) AS name,
              email,
              phone
            FROM contacts
            WHERE user_id = %s
              AND (
                name ILIKE %s OR
                CONCAT_WS(' ', first_name, last_name) ILIKE %s OR
                email ILIKE %s OR
                phone ILIKE %s
              )
            ORDER BY name ASC
            LIMIT 10
            """,
            (current_user.id, like, like, like, like),
        )
        return jsonify(cur.fetchall() or [])
    finally:
        conn.close()

@app.route("/engagements/search")
@login_required
def engagements_search():
    q = (request.args.get("q") or "").strip()
    contact_id_raw = (request.args.get("contact_id") or "").strip()

    # Contact required for this UX
    if not contact_id_raw:
        return jsonify([])

    try:
        contact_id = int(contact_id_raw)
    except ValueError:
        return jsonify([])

    # Match the contact/transaction search behavior
    if len(q) < 2:
        return jsonify([])

    like = f"%{q}%"

    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)

        # NOTE:
        # This assumes common columns: engagements.id, engagements.user_id, engagements.contact_id,
        # plus occurred_at, engagement_type, summary/notes.
        #
        # If your column names differ, tell me what they are and I’ll adjust in one pass.
        cur.execute(
            """
            SELECT
                id,
                occurred_at,
                engagement_type,
                summary_clean,
                notes
            FROM engagements
            WHERE user_id = %s
              AND contact_id = %s
              AND (
                engagement_type ILIKE %s
                OR COALESCE(summary_clean, '') ILIKE %s
                OR COALESCE(notes, '') ILIKE %s
              )
            ORDER BY occurred_at DESC, id DESC
            LIMIT 10
            """,
            (current_user.id, contact_id, like, like, like),
        )

        rows = cur.fetchall() or []
        out = []
        for r in rows:
            occurred = r.get("occurred_at")
        
            summary = (r.get("summary_clean") or "").strip()
            if not summary:
                summary = (r.get("notes") or "").strip()
        
            out.append(
                {
                    "id": r["id"],
                    "occurred_at": occurred.date().isoformat() if occurred else "",
                    "type_label": (r.get("engagement_type") or "").replace("_", " ").title(),
                    "summary": summary,
                }
            )

        return jsonify(out)

    finally:
        conn.close()

@app.route("/transactions/search")
@login_required
def transactions_search():
    q = (request.args.get("q") or "").strip()
    contact_id_raw = (request.args.get("contact_id") or "").strip()

    # For this UX, contact is required
    if not contact_id_raw:
        return jsonify([])

    try:
        contact_id = int(contact_id_raw)
    except ValueError:
        return jsonify([])

    # Match the Contact search behavior
    if len(q) < 2:
        return jsonify([])

    status_labels = dict(TRANSACTION_STATUSES)
    like = f"%{q}%"

    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)

        cur.execute(
            """
            SELECT
                id,
                status,
                transaction_type,
                address,
                expected_close_date,
                updated_at
            FROM transactions
            WHERE contact_id = %s
              AND user_id = %s
              AND (
                address ILIKE %s
                OR status ILIKE %s
                OR transaction_type ILIKE %s
              )
            ORDER BY COALESCE(expected_close_date, updated_at) DESC, id DESC
            LIMIT 10
            """,
            (contact_id, current_user.id, like, like, like),
        )

        rows = cur.fetchall() or []
        out = []
        for r in rows:
            out.append(
                {
                    "id": r["id"],
                    "address": r.get("address") or "",
                    "status_label": status_labels.get(r.get("status") or "", r.get("status") or ""),
                    "transaction_type": r.get("transaction_type") or "",
                    "expected_close_date": (
                        r["expected_close_date"].isoformat()
                        if r.get("expected_close_date")
                        else ""
                    ),
                }
            )

        return jsonify(out)

    finally:
        conn.close()

@app.route("/transactions")
@login_required
def transactions():
    # Temporary placeholder until list UI is built
    return render_template(
        "transactions/index.html",
        active_page="transactions",
    )

@app.route("/professionals/search")
@login_required
def professionals_search():
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify([])

    like = f"%{q}%"
    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT id, name, company, category
            FROM professionals
            WHERE user_id = %s
              AND (
                    name ILIKE %s
                 OR COALESCE(company, '') ILIKE %s
                 OR COALESCE(category, '') ILIKE %s
              )
            ORDER BY name ASC, id DESC
            LIMIT 10
            """,
            (current_user.id, like, like, like),
        )
        rows = cur.fetchall() or []
        return jsonify([
            {
                "id": r["id"],
                "name": r.get("name") or "",
                "category": r.get("category") or "",
                "company": r.get("company") or "",
            }
            for r in rows
        ])
    finally:
        conn.close()

@app.route("/search")
@login_required
def global_search():
    q = (request.args.get("q") or "").strip()

    ai = (request.args.get("ai") or "").strip().lower() in ("1", "true", "yes", "on")
    answer = (request.args.get("answer") or "").strip().lower() in ("1", "true", "yes", "on")

    def _build_search_url(obj_type: str, obj_id: int, contact_id: Optional[int]) -> str:
        t = (obj_type or "").strip().lower()
        if t == "contact":
            return url_for("edit_contact", contact_id=obj_id)
        if t == "engagement":
            return url_for("edit_engagement", engagement_id=obj_id)
        if t == "transaction":
            return url_for("edit_transaction", transaction_id=obj_id)
        if t == "professional":
            return url_for("edit_professional", prof_id=obj_id)
        return ""

    def _is_empty_results(r: dict) -> bool:
        if not r:
            return True
        return (
            len(r.get("contacts", [])) == 0
            and len(r.get("engagements", [])) == 0
            and len(r.get("transactions", [])) == 0
            and len(r.get("professionals", [])) == 0
        )

    conn = get_db()
    try:
        from services.search_service import search_all

        results = search_all(conn, current_user.id, q)
        ai_results = None

        if ai:
            from services.search_service import semantic_broaden
            ai_results = semantic_broaden(conn, current_user.id, q, per_type_limit=10)

        # Decorate normal results with urls
        for c in results.get("contacts", []):
            c["url"] = url_for("edit_contact", contact_id=c["id"])
        for e in results.get("engagements", []):
            e["url"] = url_for("edit_engagement", engagement_id=e["id"])
        for tx in results.get("transactions", []):
            tx["url"] = url_for("edit_transaction", transaction_id=tx["id"])
        for p in results.get("professionals", []):
            p["url"] = url_for("edit_professional", prof_id=p["id"])

        if ai_results:
            for r in ai_results.get("contacts", []):
                r["url"] = url_for("edit_contact", contact_id=r["id"])
            for r in ai_results.get("engagements", []):
                r["url"] = url_for("edit_engagement", engagement_id=r["id"])
            for r in ai_results.get("transactions", []):
                r["url"] = url_for("edit_transaction", transaction_id=r["id"])
            for r in ai_results.get("professionals", []):
                r["url"] = url_for("edit_professional", prof_id=r["id"])

        premium_active = (
            getattr(current_user, "id", None) == 1
            or bool(getattr(current_user, "ai_premium_enabled", False))
        )

        # Guard: never run Answer with AI if there are no grounded results
        if answer and premium_active and q and len(q) >= 2 and _is_empty_results(results):
            answer_result = {
                "answer": f"No matching records found for: {q}",
                "confidence": 0,
                "sources": [],
            }
            return render_template(
                "search.html",
                q=q,
                results=results,
                ai=ai,
                ai_results=ai_results,
                answer=answer,
                answer_result=answer_result,
                premium_active=premium_active,
            )

        answer_result = None
        if answer and q and len(q) >= 2 and premium_active:
            from services.ai_search import generate_answer
            answer_result = generate_answer(
                conn,
                current_user.id,
                q,
                per_type_limit=10,
                url_builder=_build_search_url,
            )

        return render_template(
            "search.html",
            q=q,
            results=results,
            ai=ai,
            ai_results=ai_results,
            answer=answer,
            answer_result=answer_result,
            premium_active=premium_active,
        )

    finally:
        conn.close()
        
@app.route("/calendar-feed", methods=["GET", "POST"])
@login_required
def calendar_feed_settings():
    """
    Manage the authenticated user's external calendar-feed credential.

    Raw credentials are shown only when generated. Ulysses stores only the
    token hash, so an existing subscription URL cannot be recovered later.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, created_at
            FROM calendar_feed_tokens
            WHERE user_id = %s
              AND revoked_at IS NULL
            LIMIT 1;
            """,
            (current_user.id,),
        )
        active_credential = cur.fetchone()
        calendar_feed_subscription_url = None

        if request.method == "POST":
            if not app.config.get("PUBLIC_BASE_URL"):
                flash(
                    "PUBLIC_BASE_URL is not configured. "
                    "Calendar Feed cannot generate a subscription URL.",
                    "danger",
                )
            else:
                credential = create_calendar_feed_token(
                    conn,
                    current_user.id,
                )
                calendar_feed_subscription_url = build_link(
                    app.config["PUBLIC_BASE_URL"],
                    "/followups.ics",
                    credential["raw_token"],
                    param_name="key",
                )
                active_credential = {
                    "id": credential["id"],
                    "created_at": credential["created_at"],
                }

        return render_template(
            "account/calendar_feed.html",
            active_credential=active_credential,
            calendar_feed_subscription_url=calendar_feed_subscription_url,
            active_page=None,
        )
    finally:
        conn.close()


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    conn = get_db()
    try:
        cur = conn.cursor()

        if request.method == "POST":
            # Users (agent) fields (match template field names)
            first_name = (request.form.get("first_name") or "").strip()
            last_name = (request.form.get("last_name") or "").strip()
            title = (request.form.get("title") or "").strip()
            agent_phone = (request.form.get("agent_phone") or "").strip()
            agent_website = (request.form.get("agent_website") or "").strip()
            license_number = (request.form.get("license_number") or "").strip()
            license_state = (request.form.get("license_state") or "").strip()

            # Account preference only. Runtime timezone behavior is intentionally
            # unchanged in this checkpoint.
            timezone_name = (request.form.get("timezone_name") or "").strip()

            try:
                ZoneInfo(timezone_name)
            except Exception:
                flash("Please select a valid time zone.", "danger")
                return redirect(url_for("account"))

            # Brokerage fields (match template field names)
            brokerage_name = (request.form.get("brokerage_name") or "").strip()
            address1 = (request.form.get("address1") or "").strip()
            address2 = (request.form.get("address2") or "").strip()
            city = (request.form.get("city") or "").strip()
            state = (request.form.get("state") or "").strip()
            zip_code = (request.form.get("zip") or "").strip()
            brokerage_phone = (request.form.get("brokerage_phone") or "").strip()
            brokerage_website = (request.form.get("brokerage_website") or "").strip()
            office_license_number = (request.form.get("office_license_number") or "").strip()

            try:
                # Update users without overwriting with blanks
                cur.execute(
                    """
                    UPDATE users
                    SET
                        first_name = COALESCE(NULLIF(%s, ''), first_name),
                        last_name = COALESCE(NULLIF(%s, ''), last_name),
                        title = COALESCE(NULLIF(%s, ''), title),
                        agent_phone = COALESCE(NULLIF(%s, ''), agent_phone),
                        agent_website = COALESCE(NULLIF(%s, ''), agent_website),
                        license_number = COALESCE(NULLIF(%s, ''), license_number),
                        license_state = COALESCE(NULLIF(%s, ''), license_state),
                        timezone_name = %s
                    WHERE id = %s
                    """,
                    (
                        first_name,
                        last_name,
                        title,
                        agent_phone,
                        agent_website,
                        license_number,
                        license_state,
                        timezone_name,
                        current_user.id,
                    ),
                )

                # Upsert brokerages without overwriting with blanks
                cur.execute(
                    """
                    INSERT INTO brokerages (
                        user_id,
                        brokerage_name, address1, address2, city, state, zip,
                        brokerage_phone, brokerage_website, office_license_number,
                        created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                    ON CONFLICT (user_id) DO UPDATE
                    SET
                        brokerage_name = COALESCE(NULLIF(EXCLUDED.brokerage_name, ''), brokerages.brokerage_name),
                        address1 = COALESCE(NULLIF(EXCLUDED.address1, ''), brokerages.address1),
                        address2 = COALESCE(NULLIF(EXCLUDED.address2, ''), brokerages.address2),
                        city = COALESCE(NULLIF(EXCLUDED.city, ''), brokerages.city),
                        state = COALESCE(NULLIF(EXCLUDED.state, ''), brokerages.state),
                        zip = COALESCE(NULLIF(EXCLUDED.zip, ''), brokerages.zip),
                        brokerage_phone = COALESCE(NULLIF(EXCLUDED.brokerage_phone, ''), brokerages.brokerage_phone),
                        brokerage_website = COALESCE(NULLIF(EXCLUDED.brokerage_website, ''), brokerages.brokerage_website),
                        office_license_number = COALESCE(NULLIF(EXCLUDED.office_license_number, ''), brokerages.office_license_number),
                        updated_at = NOW()
                    """,
                    (
                        current_user.id,
                        brokerage_name, address1, address2, city, state, zip_code,
                        brokerage_phone, brokerage_website, office_license_number,
                    ),
                )

                conn.commit()
                flash("Profile updated.", "success")
                return redirect(url_for("account"))

            except Exception as e:
                conn.rollback()
                flash(f"Error saving profile: {e}", "danger")

        # GET: fetch user + brokerage
        cur.execute(
            """
            SELECT id, email, first_name, last_name, title,
                   agent_phone, agent_website, license_number, license_state,
                   timezone_name
            FROM users
            WHERE id = %s;
            """,
            (current_user.id,),
        )
        u = cur.fetchone()

        cur.execute(
            """
            SELECT brokerage_name, address1, address2, city, state, zip,
                   brokerage_phone, brokerage_website, office_license_number
            FROM brokerages
            WHERE user_id = %s;
            """,
            (current_user.id,),
        )
        b = cur.fetchone()

        return render_template(
            "account/profile.html",
            user=u,
            brokerage=b or {},
            timezone_choices=[
                ("America/New_York", "Eastern Time"),
                ("America/Chicago", "Central Time"),
                ("America/Denver", "Mountain Time"),
                ("America/Phoenix", "Arizona Time"),
                ("America/Los_Angeles", "Pacific Time"),
                ("America/Anchorage", "Alaska Time"),
                ("Pacific/Honolulu", "Hawaii Time"),
            ],
            active_page=None
        )

    finally:
        conn.close()

    

if __name__ == "__main__":
    init_db()
    app.run(debug=False)
