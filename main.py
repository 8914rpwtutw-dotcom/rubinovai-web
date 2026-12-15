import os
import json
import time
import base64
import hashlib
import secrets
import threading
import urllib.parse
import traceback
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Tuple
from contextlib import contextmanager

from psycopg2 import pool
import httpx
from fastapi import FastAPI, HTTPException, File, Form, UploadFile, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, StreamingResponse, JSONResponse
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from starlette.middleware.sessions import SessionMiddleware
from google import genai
from google.genai import types

app = FastAPI(title="Rubinov AI")

SESSION_SECRET_KEY = os.getenv("SESSION_SECRET_KEY", "").strip()
if len(SESSION_SECRET_KEY) < 32:
    raise RuntimeError("SESSION_SECRET_KEY must be configured and contain at least 32 characters.")

PROXY_TRUSTED_HOSTS = [
    value.strip()
    for value in os.getenv("PROXY_TRUSTED_HOSTS", "127.0.0.1").split(",")
    if value.strip()
]
if "*" in PROXY_TRUSTED_HOSTS:
    raise RuntimeError("PROXY_TRUSTED_HOSTS must not contain '*'.")

CORS_ALLOWED_ORIGINS = [
    value.strip().rstrip("/")
    for value in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",")
    if value.strip()
]
if CORS_ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-CSRF-Token", "X-Device-Id", "X-Device-Fp"],
    )

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()

SUPER_ADMIN = os.getenv("SUPER_ADMIN_EMAIL", "").strip().lower()
if not SUPER_ADMIN:
    raise RuntimeError("SUPER_ADMIN_EMAIL must be configured in the environment.")

INITIAL_ADMINS = [
    value.strip().lower()
    for value in os.getenv("INITIAL_ADMINS", "").split(",")
    if value.strip()
]

UNLIMITED_EMAILS = {
    value.strip().lower()
    for value in os.getenv("UNLIMITED_EMAILS", "").split(",")
    if value.strip()
}
UNLIMITED_EMAILS.add(SUPER_ADMIN)
for _adm in INITIAL_ADMINS:
    UNLIMITED_EMAILS.add(_adm)


def is_unlimited_user(email: Optional[str], status: Optional[str] = None) -> bool:
    clean = (email or "").strip().lower()
    if clean and clean in UNLIMITED_EMAILS:
        return True
    return status in ("admin", "vip")


FREE_DAILY_LIMIT = 50
GUEST_DAILY_LIMIT = 10
MAX_IMAGE_UPLOAD_BYTES = 8 * 1024 * 1024

TICKET_COOLDOWN_SECONDS = 4
TICKET_MAX_PER_MINUTE = 6

DEFAULT_MODEL_CATALOG = {
    "fast": {
        "id": "gemini-3.5-flash-lite",
        "label": "Gemini 3.5 Flash-Lite",
        "description": "Быстрые повседневные задачи и ответы",
    },
    "pro": {
        "id": "gemini-3.8-flash",
        "label": "Gemini 3.8 Flash",
        "description": "Сложные задачи, анализ и код",
    },
}


def load_model_catalog() -> Dict[str, dict]:
    raw = (os.getenv("RUBINOV_MODELS_JSON") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed:
                cleaned = {}
                for key, val in parsed.items():
                    if isinstance(val, dict) and val.get("id"):
                        cleaned[str(key)] = {
                            "id": str(val["id"]).strip(),
                            "label": str(val.get("label") or val["id"]).strip(),
                            "description": str(val.get("description") or "").strip(),
                        }
                if cleaned:
                    return cleaned
        except Exception:
            traceback.print_exc()

    return {
        "2.5": DEFAULT_MODEL_CATALOG["fast"],
        "3.5": DEFAULT_MODEL_CATALOG["pro"],
        "fast": DEFAULT_MODEL_CATALOG["fast"],
        "pro": DEFAULT_MODEL_CATALOG["pro"],
    }


MODEL_CATALOG = load_model_catalog()

MODE_PROMPTS = {
    "general": "",
    "code": "Режим: Программирование. Объясняй назначение кода, давай чистые блоки с указанием языка, комментарии к сложным местам и предупреждения о частых ошибках.",
    "study": "Режим: Обучение. Сначала объясни суть простыми словами, затем раскрой детали, приведи пример и сделай краткий вывод.",
    "docs": "Режим: Работа с документами. Структурируй текст, выделяй главное тезисами и помогай аккуратно редактировать и оформлять материалы.",
    "translate": "Режим: Перевод. Делай точный, естественный перевод с сохранением смысла, нюансов и стиля оригинала.",
}

STORAGE_ROOT = (os.getenv("STORAGE_DIR") or os.getenv("GENERATED_DIR") or "./generated_images").strip()
GENERATED_DIR = os.path.join(STORAGE_ROOT, "images") if os.path.basename(STORAGE_ROOT) != "images" else STORAGE_ROOT
os.makedirs(GENERATED_DIR, exist_ok=True)
TOUCH_BG_PATH = os.path.join(GENERATED_DIR, "touch_bg_332bb862f5c87aba62c47dffcf4979b0.jpg")


def _load_touch_bg_css_value() -> str:
    candidates = [
        "./332bb862f5c87aba62c47dffcf4979b0.jpg",
        "./332bb862f5c87aba62c47dffcf4979b0_2.jpg",
        "./static/332bb862f5c87aba62c47dffcf4979b0.jpg",
        "./static/bg-omnom.jpg",
        "./bg-omnom.jpg",
        TOUCH_BG_PATH,
    ]
    for p in candidates:
        if os.path.isfile(p):
            with open(p, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("ascii")
            return f'url("data:image/jpeg;base64,{b64}")'
    return "radial-gradient(circle at 50% 25%, rgba(66, 99, 235, 0.14), rgba(14, 14, 18, 0.98))"


db_pool: Optional[pool.ThreadedConnectionPool] = None


def init_pool():
    global db_pool
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL must be configured in the environment.")
    if db_pool is None:
        db_pool = pool.ThreadedConnectionPool(
            minconn=1,
            maxconn=15,
            dsn=DATABASE_URL,
            connect_timeout=8,
        )


@contextmanager
def get_db():
    if db_pool is None:
        init_pool()
    if db_pool is None:
        raise RuntimeError("База данных не подключена.")
    conn = db_pool.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        db_pool.putconn(conn)


def init_db():
    init_pool()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    email TEXT PRIMARY KEY,
                    status TEXT DEFAULT 'free',
                    requests_count INTEGER DEFAULT 0,
                    bonus_requests INTEGER DEFAULT 0,
                    last_reset_date TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS bonus_requests INTEGER DEFAULT 0")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_devices (
                    id SERIAL PRIMARY KEY,
                    user_email TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    fingerprint_hash TEXT DEFAULT '',
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_email, device_id)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS chats (
                    id TEXT PRIMARY KEY,
                    user_email TEXT NOT NULL,
                    name TEXT NOT NULL,
                    pinned BOOLEAN DEFAULT FALSE,
                    unread BOOLEAN DEFAULT FALSE,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("ALTER TABLE chats ADD COLUMN IF NOT EXISTS pinned BOOLEAN DEFAULT FALSE")
            cursor.execute("ALTER TABLE chats ADD COLUMN IF NOT EXISTS unread BOOLEAN DEFAULT FALSE")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_chats_user_updated ON chats (user_email, pinned DESC, updated_at DESC)")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id SERIAL PRIMARY KEY,
                    chat_id TEXT REFERENCES chats(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    text TEXT DEFAULT '',
                    file_name TEXT,
                    metadata JSONB DEFAULT '{}'::jsonb,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS metadata JSONB DEFAULT '{}'::jsonb")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_id ON chat_messages (chat_id, id ASC)")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tickets (
                    id SERIAL PRIMARY KEY,
                    user_email TEXT NOT NULL,
                    category TEXT DEFAULT 'Общий вопрос',
                    message TEXT DEFAULT '',
                    status TEXT DEFAULT 'open',
                    unread_for_admin INTEGER DEFAULT 1,
                    unread_for_user INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("ALTER TABLE tickets ADD COLUMN IF NOT EXISTS category TEXT DEFAULT 'Общий вопрос'")
            cursor.execute("ALTER TABLE tickets ADD COLUMN IF NOT EXISTS unread_for_admin INTEGER DEFAULT 1")
            cursor.execute("ALTER TABLE tickets ADD COLUMN IF NOT EXISTS unread_for_user INTEGER DEFAULT 0")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_tickets_status_created ON tickets (status, created_at ASC)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_tickets_user_id ON tickets (user_email, id DESC)")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS ticket_messages (
                    id SERIAL PRIMARY KEY,
                    ticket_id INTEGER REFERENCES tickets(id) ON DELETE CASCADE,
                    sender TEXT NOT NULL,
                    sender_role TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS admin_logs (
                    id SERIAL PRIMARY KEY,
                    admin_email TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS api_rate_limit_windows (
                    identifier_hash TEXT NOT NULL,
                    window_start TIMESTAMPTZ NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (identifier_hash, window_start)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS guest_request_usage (
                    guest_hash TEXT NOT NULL,
                    usage_date DATE NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guest_hash, usage_date)
                )
            """)

            cursor.execute("""
                INSERT INTO users (email, status)
                VALUES (%s, 'admin')
                ON CONFLICT (email) DO UPDATE SET status = 'admin'
            """, (SUPER_ADMIN,))

            for adm in INITIAL_ADMINS:
                cursor.execute("""
                    INSERT INTO users (email, status)
                    VALUES (%s, 'admin')
                    ON CONFLICT (email) DO NOTHING
                """, (adm.lower(),))


init_db()

ticket_spam_cache: Dict[str, dict] = {}


class ActiveStreamEntry:
    def __init__(self, stream_id: str, owner_key: str):
        self.stream_id = stream_id
        self.owner_key = owner_key
        self.cancel_event = threading.Event()
        self.http_clients: List[httpx.Client] = []
        self.lock = threading.Lock()

    def register_http_client(self, client: httpx.Client):
        with self.lock:
            self.http_clients.append(client)

    def unregister_http_client(self, client: httpx.Client):
        with self.lock:
            if client in self.http_clients:
                self.http_clients.remove(client)

    def cancel(self):
        self.cancel_event.set()
        with self.lock:
            clients_copy = list(self.http_clients)
        for hc in clients_copy:
            try:
                hc.close()
            except Exception:
                pass


ACTIVE_STREAMS: Dict[str, ActiveStreamEntry] = {}
ACTIVE_STREAMS_LOCK = threading.Lock()


def _owner_key_for_request(request: Request) -> str:
    user_email = (request.session.get("user_email") or "").strip().lower()
    if user_email:
        return f"user:{user_email}"
    guest_id = request.session.get("guest_id")
    if not guest_id:
        guest_id = secrets.token_urlsafe(32)
        request.session["guest_id"] = guest_id
    return f"guest:{hashlib.sha256(guest_id.encode('utf-8')).hexdigest()}"


def ensure_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not token or len(token) < 24:
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token


def verify_csrf_and_origin(request: Request):
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return

    expected_token = request.session.get("csrf_token") or ""
    provided_token = (request.headers.get("X-CSRF-Token") or "").strip()
    if not expected_token or not provided_token or not secrets.compare_digest(expected_token, provided_token):
        raise HTTPException(status_code=403, detail="Недействительный или отсутствующий CSRF-токен.")

    origin = (request.headers.get("origin") or "").strip()
    referer = (request.headers.get("referer") or "").strip()
    candidate = origin or referer
    if candidate:
        parsed = urllib.parse.urlparse(candidate)
        req_host = (request.headers.get("host") or request.url.netloc or "").lower()
        cand_host = (parsed.netloc or "").lower()
        allowed_hosts = {req_host}
        for o in CORS_ALLOWED_ORIGINS:
            oh = urllib.parse.urlparse(o).netloc.lower()
            if oh:
                allowed_hosts.add(oh)
        if cand_host and cand_host not in allowed_hosts:
            raise HTTPException(status_code=403, detail="Запрос отклонён проверкой Origin/Referer.")


class CsrfAndHeaderMiddleware:
    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        csrf_token = ensure_csrf_token(request)
        path = request.url.path

        if request.method in ("POST", "PUT", "PATCH", "DELETE") and path.startswith("/api/"):
            try:
                verify_csrf_and_origin(request)
            except HTTPException as exc:
                response = JSONResponse(
                    status_code=exc.status_code,
                    content={"detail": exc.detail},
                    headers={"X-CSRF-Token": csrf_token},
                )
                await response(scope, receive, send)
                return

        async def send_with_csrf(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                headers.append((b"x-csrf-token", csrf_token.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_csrf)


# Порядок важен: в Starlette последний добавленный middleware оборачивает предыдущие и выполняется первым.
# Поэтому SessionMiddleware добавляем ПОСЛЕ CsrfAndHeaderMiddleware, чтобы request.session был готов к моменту вызова CsrfAndHeaderMiddleware.
app.add_middleware(CsrfAndHeaderMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET_KEY,
    https_only=os.getenv("COOKIE_HTTPS_ONLY", "true").strip().lower() in ("1", "true", "yes"),
    same_site="lax",
    max_age=60 * 60 * 24 * 30,
)
app.add_middleware(
    ProxyHeadersMiddleware,
    trusted_hosts=PROXY_TRUSTED_HOSTS,
)


def register_stream(owner_key: str) -> ActiveStreamEntry:
    stream_id = f"srv_{secrets.token_urlsafe(16)}"
    entry = ActiveStreamEntry(stream_id=stream_id, owner_key=owner_key)
    with ACTIVE_STREAMS_LOCK:
        ACTIVE_STREAMS[stream_id] = entry
    return entry


def stop_stream_for_owner(stream_id: str, owner_key: str) -> bool:
    with ACTIVE_STREAMS_LOCK:
        entry = ACTIVE_STREAMS.get(stream_id)
        if not entry:
            return False
        if entry.owner_key != owner_key:
            raise HTTPException(status_code=403, detail="Нельзя остановить чужой поток генерации.")
    entry.cancel()
    return True


def unregister_stream(stream_id: str):
    with ACTIVE_STREAMS_LOCK:
        entry = ACTIVE_STREAMS.pop(stream_id, None)
    if entry:
        entry.cancel()


def log_admin_action(cursor, admin_email: str, action: str, target: str = ""):
    cursor.execute(
        "INSERT INTO admin_logs (admin_email, action, target) VALUES (%s, %s, %s)",
        (admin_email, action, target),
    )


def _utc_today():
    return datetime.now(timezone.utc).date()


def _guest_hash(request: Request) -> str:
    guest_id = request.session.get("guest_id")
    if not guest_id:
        guest_id = secrets.token_urlsafe(32)
        request.session["guest_id"] = guest_id
    return hashlib.sha256(guest_id.encode("utf-8")).hexdigest()


def get_guest_requests_used(request: Request) -> int:
    guest_hash = _guest_hash(request)
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT request_count FROM guest_request_usage WHERE guest_hash = %s AND usage_date = %s",
                (guest_hash, _utc_today()),
            )
            row = cursor.fetchone()
    return int(row[0]) if row else 0


def reserve_guest_request(request: Request):
    guest_hash = _guest_hash(request)
    today = _utc_today()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO guest_request_usage (guest_hash, usage_date, request_count)
                VALUES (%s, %s, 1)
                ON CONFLICT (guest_hash, usage_date) DO UPDATE
                SET request_count = guest_request_usage.request_count + 1
                WHERE guest_request_usage.request_count < %s
                RETURNING request_count
                """,
                (guest_hash, today, GUEST_DAILY_LIMIT),
            )
            row = cursor.fetchone()
    if row is None:
        raise HTTPException(
            status_code=403,
            detail=f"Лимит для гостей ({GUEST_DAILY_LIMIT} запросов) закончился. Войдите через Google.",
        )
    return ("guest", guest_hash, today)


def refund_guest_request(reservation):
    if not reservation:
        return
    _, guest_hash, usage_date = reservation
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE guest_request_usage
                SET request_count = GREATEST(request_count - 1, 0)
                WHERE guest_hash = %s AND usage_date = %s AND request_count > 0
                """,
                (guest_hash, usage_date),
            )


def reserve_free_request(user_email: str):
    clean_email = user_email.strip().lower()
    if is_unlimited_user(clean_email):
        return None

    today = _utc_today().isoformat()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE users
                SET requests_count = CASE
                        WHEN last_reset_date IS DISTINCT FROM %s THEN 1
                        ELSE COALESCE(requests_count, 0) + 1
                    END,
                    last_reset_date = %s
                WHERE email = %s
                  AND status = 'free'
                  AND (
                      last_reset_date IS DISTINCT FROM %s
                      OR COALESCE(requests_count, 0) < %s
                  )
                RETURNING requests_count
                """,
                (today, today, clean_email, today, FREE_DAILY_LIMIT),
            )
            if cursor.fetchone() is not None:
                return ("free_daily", clean_email, today)

            cursor.execute(
                """
                UPDATE users
                SET bonus_requests = COALESCE(bonus_requests, 0) - 1
                WHERE email = %s AND status = 'free'
                  AND COALESCE(bonus_requests, 0) > 0
                RETURNING bonus_requests
                """,
                (clean_email,),
            )
            if cursor.fetchone() is not None:
                return ("free_bonus", clean_email, None)

    raise HTTPException(status_code=403, detail="Суточный лимит (50 запросов) исчерпан.")


def refund_free_request(reservation):
    if not reservation:
        return
    kind, clean_email, reservation_date = reservation

    with get_db() as conn:
        with conn.cursor() as cursor:
            if kind == "free_daily":
                cursor.execute(
                    """
                    UPDATE users
                    SET requests_count = GREATEST(COALESCE(requests_count, 0) - 1, 0)
                    WHERE email = %s AND last_reset_date = %s
                    """,
                    (clean_email, reservation_date),
                )
            elif kind == "free_bonus":
                cursor.execute(
                    """
                    UPDATE users
                    SET bonus_requests = COALESCE(bonus_requests, 0) + 1
                    WHERE email = %s
                    """,
                    (clean_email,),
                )


def settle_quota(reservation, keep_charged: bool):
    if not reservation:
        return
    kind = reservation[0]
    if keep_charged:
        return
    if kind == "guest":
        refund_guest_request(reservation)
    elif kind in ("free_daily", "free_bonus"):
        refund_free_request(reservation)


def check_rate_limit(identifier: str, max_per_minute: int = 25):
    if max_per_minute < 1:
        raise ValueError("max_per_minute must be positive")

    identifier_hash = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    window_start = now.replace(second=0, microsecond=0)

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO api_rate_limit_windows (identifier_hash, window_start, request_count)
                VALUES (%s, %s, 1)
                ON CONFLICT (identifier_hash, window_start) DO UPDATE
                SET request_count = api_rate_limit_windows.request_count + 1
                WHERE api_rate_limit_windows.request_count < %s
                RETURNING request_count
                """,
                (identifier_hash, window_start, max_per_minute),
            )
            accepted = cursor.fetchone()

            if now.minute % 10 == 0 and now.second < 2:
                cursor.execute(
                    "DELETE FROM api_rate_limit_windows WHERE window_start < %s",
                    (now - timedelta(minutes=15),),
                )

    if accepted is None:
        raise HTTPException(status_code=429, detail="Слишком частые запросы. Подождите минуту.")


def enforce_ticket_antispam(user_email: str, message_text: str):
    if is_unlimited_user(user_email):
        return
    check_rate_limit(f"ticket:{user_email}", max_per_minute=TICKET_MAX_PER_MINUTE)

    now = time.time()
    clean_msg = " ".join((message_text or "").strip().lower().split())
    if len(clean_msg) > 1200:
        raise HTTPException(status_code=400, detail="Сообщение слишком длинное (максимум 1200 символов).")

    entry = ticket_spam_cache.get(user_email, {"timestamps": [], "last_msg": "", "last_time": 0.0})
    recent = [t for t in entry["timestamps"] if now - t < 60.0]

    delta = now - entry["last_time"]
    if delta < TICKET_COOLDOWN_SECONDS:
        wait_sec = max(1, int(round(TICKET_COOLDOWN_SECONDS - delta)))
        raise HTTPException(status_code=429, detail=f"Подождите {wait_sec} сек. перед следующей отправкой.")

    if len(recent) >= TICKET_MAX_PER_MINUTE:
        raise HTTPException(status_code=429, detail="Превышен лимит сообщений в тикет (макс. 6 в минуту).")

    if clean_msg and entry["last_msg"] == clean_msg and delta < 45.0:
        raise HTTPException(status_code=429, detail="Нельзя отправлять одинаковое сообщение подряд.")

    recent.append(now)
    ticket_spam_cache[user_email] = {
        "timestamps": recent,
        "last_msg": clean_msg,
        "last_time": now,
    }


def validate_chat_id(chat_id: str):
    if not isinstance(chat_id, str) or not chat_id or len(chat_id) > 20 or not chat_id.isdigit():
        raise HTTPException(status_code=400, detail="Некорректный идентификатор чата.")


def ensure_owned_chat(cursor, chat_id: str, user_email: str):
    validate_chat_id(chat_id)
    clean_email = user_email.strip().lower()
    cursor.execute(
        """
        INSERT INTO chats (id, user_email, name, updated_at)
        VALUES (%s, %s, 'Новый чат', CURRENT_TIMESTAMP)
        ON CONFLICT (id) DO NOTHING
        """,
        (chat_id, clean_email),
    )
    cursor.execute(
        "SELECT id FROM chats WHERE id = %s AND user_email = %s FOR UPDATE",
        (chat_id, clean_email),
    )
    if cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Чат не найден.")


def detect_image_mime(data: bytes) -> Optional[str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def extract_device_signals(request: Request) -> Tuple[str, str]:
    raw_dev = (request.headers.get("X-Device-Id") or request.cookies.get("rubinov_dev_id") or "").strip()[:128]
    raw_fp = (request.headers.get("X-Device-Fp") or "").strip()[:128]
    ua = (request.headers.get("user-agent") or "").strip()
    server_fp = hashlib.sha256(f"{raw_fp}|{ua}".encode("utf-8")).hexdigest()[:32] if (raw_fp or ua) else ""
    return raw_dev, server_fp


def record_and_check_ban(request: Request, user_email: Optional[str]) -> bool:
    clean_email = (user_email or "").lower().strip()
    if clean_email and clean_email in UNLIMITED_EMAILS:
        return False

    dev_id, fp_hash = extract_device_signals(request)
    if not clean_email and not dev_id and not fp_hash:
        return False

    with get_db() as conn:
        with conn.cursor() as cursor:
            if clean_email:
                cursor.execute("SELECT status FROM users WHERE email = %s", (clean_email,))
                row = cursor.fetchone()
                if row and row[0] == "banned":
                    return True
                if dev_id:
                    cursor.execute("""
                        INSERT INTO user_devices (user_email, device_id, fingerprint_hash, last_seen)
                        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (user_email, device_id) DO UPDATE
                        SET fingerprint_hash = COALESCE(NULLIF(EXCLUDED.fingerprint_hash, ''), user_devices.fingerprint_hash),
                            last_seen = CURRENT_TIMESTAMP
                    """, (clean_email, dev_id, fp_hash))

            if dev_id:
                cursor.execute("""
                    SELECT 1 FROM user_devices d
                    JOIN users u ON LOWER(u.email) = LOWER(d.user_email)
                    WHERE d.device_id = %s AND u.status = 'banned' LIMIT 1
                """, (dev_id,))
                if cursor.fetchone():
                    return True

            if fp_hash:
                cursor.execute("""
                    SELECT 1 FROM user_devices d
                    JOIN users u ON LOWER(u.email) = LOWER(d.user_email)
                    WHERE d.fingerprint_hash = %s AND u.status = 'banned' LIMIT 1
                """, (fp_hash,))
                if cursor.fetchone():
                    return True

    return False


def get_user_status(email: Optional[str], request: Optional[Request] = None) -> str:
    clean_email = (email or "").lower().strip()
    if clean_email == SUPER_ADMIN or clean_email in INITIAL_ADMINS:
        return "admin"

    if request is not None and record_and_check_ban(request, clean_email):
        return "banned"

    if not clean_email:
        return "guest"

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT status FROM users WHERE email = %s", (clean_email,))
            row = cursor.fetchone()
            if row:
                return row[0]
            cursor.execute(
                "INSERT INTO users (email, status) VALUES (%s, 'free') ON CONFLICT (email) DO NOTHING",
                (clean_email,),
            )
            return "free"


def extract_first_sentence_title(text: str, has_file: bool = False) -> str:
    clean = " ".join((text or "").strip().split())
    if not clean:
        return "Изображение" if has_file else "Новый чат"

    first_part = clean
    for idx, ch in enumerate(clean):
        if ch in ".!?\n":
            candidate = clean[:idx].strip()
            if candidate:
                first_part = candidate
                break

    first_part = first_part.strip(" \t\r\n\"'«».,!?:;") or clean
    if len(first_part) > 45:
        first_part = first_part[:42].rstrip() + "..."
    return first_part


BASE_SYSTEM_INSTRUCTION = (
    "Ты — Rubinov AI, современный интеллектуальный помощник. "
    "Главный принцип: не просто отвечай, а объясняй так, чтобы пользователь действительно понял.\n"
    "Стиль общения: пиши грамотно, живым и понятным человеческим языком, без лишних вступлений, "
    "повторений вопроса и сложных терминов без необходимости. Не делай ответы чрезмерно длинными, "
    "если пользователь не просит подробностей. Не выделяй жирным каждое предложение.\n"
    "Структура и Markdown (GFM): для развёрнутых ответов используй краткое вступление, "
    "заголовки/подзаголовки (##, ###), абзацы, маркированные или нумерованные списки, цитаты (>), "
    "разделители (---), моноширинный шрифт для кода/терминов и краткий итоговый вывод, когда он полезен.\n"
    "Таблицы: используй Markdown-таблицы (обычно 2–4 столбца с понятными заголовками и связанными "
    "данными в строке) для сравнений, характеристик, плюсов/минусов, планов и структурирования данных. "
    "Не создавай таблицу, если обычный текст понятнее, и не делай одну гигантскую таблицу вместо нескольких небольших.\n"
    "Сложные темы и код: при объяснении сложной темы иди от простого к деталям, дай пример и вывод; "
    "в коде указывай язык, поясняй назначение, комментируй сложные участки и предупреждай о рисках.\n"
    "Точность: не выдавай догадки за факты, не придумывай цифры, статистику или источники; "
    "если данных нет или они не подтверждены — честно скажи об этом.\n"
    "Если пользователь просит выделить цветом («цветами», «выдели цветом», «раскрась»), используй теги "
    "[green:текст], [blue:текст], [purple:текст], [gold:текст]. Без запроса эти теги не используй.\n"
    "Если пользователь спросил «Какая погода?» без указания города — спроси, какой город его интересует. "
    "Если спросил «Какой курс валют?» без указания валюты — спроси, какая именно валюта интересует."
)


def get_redirect_uri(request: Request) -> str:
    env_uri = os.getenv("REDIRECT_URI") or os.getenv("GOOGLE_REDIRECT_URI")
    if env_uri:
        return env_uri.strip()
    return str(request.url_for("auth_google_callback"))


def get_api_keys() -> List[str]:
    keys = [
        os.getenv("GEMINI_KEY_1"),
        os.getenv("GEMINI_KEY_2"),
        os.getenv("GEMINI_KEY_3"),
        os.getenv("GEMINI_API_KEY"),
    ]
    return [k.strip() for k in keys if k and k.strip()]


def _extract_text(response) -> str:
    if not response:
        return ""
    if getattr(response, "text", None):
        return response.text
    parts_text = []
    for cand in getattr(response, "candidates", None) or []:
        content = getattr(cand, "content", None)
        for p in getattr(content, "parts", None) or []:
            t = getattr(p, "text", None)
            if t:
                parts_text.append(t)
    return "".join(parts_text)


def _extract_grounding_sources(response) -> Tuple[bool, List[dict]]:
    sources: List[dict] = []
    seen_urls = set()
    search_used = False

    for cand in getattr(response, "candidates", None) or []:
        gm = getattr(cand, "grounding_metadata", None)
        if not gm:
            continue

        queries = getattr(gm, "web_search_queries", None) or []
        chunks = getattr(gm, "grounding_chunks", None) or []
        supports = getattr(gm, "grounding_supports", None) or []
        if queries or chunks or supports:
            search_used = True

        for ch in chunks:
            web = getattr(ch, "web", None)
            if not web:
                continue
            uri = (getattr(web, "uri", None) or "").strip()
            title = (getattr(web, "title", None) or uri or "Источник").strip()
            pub_date = (
                getattr(web, "published_time", None)
                or getattr(web, "publish_date", None)
                or ""
            )
            if uri and uri not in seen_urls:
                seen_urls.add(uri)
                sources.append({
                    "title": title,
                    "url": uri,
                    "date": str(pub_date).strip(),
                })

    return search_used, sources


def _build_contents_and_instruction(
    prompt: str,
    mode: str,
    history: Optional[List[dict]] = None,
    file_bytes: Optional[bytes] = None,
    mime_type: Optional[str] = None,
) -> Tuple[str, List[types.Content]]:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    mode_extra = MODE_PROMPTS.get(mode, "")
    system_instruction = f"{BASE_SYSTEM_INSTRUCTION}\n{mode_extra}\nТекущая дата и время: {now_str}.".strip()

    contents = []
    if history:
        for item in history[-6:]:
            role = "user" if item.get("role") == "user" else "model"
            txt = (item.get("text") or "").strip()
            if txt and not txt.startswith("Сгенерировано по запросу:") and not txt.startswith("**Подсказка:**"):
                contents.append(types.Content(role=role, parts=[types.Part.from_text(text=txt)]))

    current_parts = []
    if file_bytes and mime_type:
        current_parts.append(types.Part.from_bytes(data=file_bytes, mime_type=mime_type))
    if prompt:
        current_parts.append(types.Part.from_text(text=prompt))
    contents.append(types.Content(role="user", parts=current_parts))
    return system_instruction, contents


def _friendly_error_message(raw_err: str, model_version: str) -> str:
    low = raw_err.lower()
    if "api_key_invalid" in low or "api key not valid" in low:
        return "Указан некорректный ключ API Gemini на сервере."
    if "404" in low or "not_found" in low or "no longer available" in low:
        return "Выбранная модель сейчас недоступна. Переключите модель в меню и попробуйте снова."
    if "429" in low or "resource_exhausted" in low or "quota" in low:
        return "Достигнут лимит запросов к нейросети. Подождите немного или переключите модель."
    return "Нейросеть временно не смогла ответить. Попробуйте повторить запрос."


def generate_image_response(raw_prompt: str, api_keys: List[str], model_version: str, stream_entry: Optional[ActiveStreamEntry] = None) -> str:
    clean_prompt = raw_prompt.strip()
    for prefix in [
        "Сгенерируй картинку:", "сгенерируй картинку:", "Сгенерируй картинку", "сгенерируй картинку",
        "Сгенерируй арт:", "сгенерируй арт:", "Сгенерируй фото:", "сгенерируй фото:",
        "Нарисуй картинку:", "нарисуй картинку:", "Нарисуй арт:", "нарисуй арт:",
        "Нарисуй фото:", "нарисуй фото:", "Нарисуй:", "нарисуй:", "Нарисуй", "нарисуй",
        "Draw:", "draw:", "Generate image:", "generate image:"
    ]:
        if clean_prompt.startswith(prefix):
            clean_prompt = clean_prompt[len(prefix):].strip()
            break

    if not clean_prompt:
        clean_prompt = "modern sports car"

    model_entry = MODEL_CATALOG.get(model_version) or next(iter(MODEL_CATALOG.values()))
    m_name = model_entry["id"]

    english_prompt = clean_prompt
    if api_keys and not (stream_entry and stream_entry.cancel_event.is_set()):
        try:
            client = genai.Client(api_key=api_keys[0])
            expand_instruction = (
                "Translate the user's brief image request into a detailed, vivid English prompt for photorealistic AI image generation. "
                "Describe the exact subject, environment, lighting and camera angle. Output ONLY the final prompt text."
            )
            resp = client.models.generate_content(
                model=m_name,
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=clean_prompt)])],
                config=types.GenerateContentConfig(system_instruction=expand_instruction, temperature=0.6),
            )
            expanded = (_extract_text(resp) or "").strip()
            if expanded and len(expanded) > 5:
                english_prompt = expanded
        except Exception:
            pass

    filename = f"gen_{int(time.time())}_{secrets.token_hex(4)}.png"
    filepath = os.path.join(GENERATED_DIR, filename)

    generated_via_imagen = False
    if api_keys and not (stream_entry and stream_entry.cancel_event.is_set()):
        for key in api_keys:
            if stream_entry and stream_entry.cancel_event.is_set():
                break
            try:
                client = genai.Client(api_key=key)
                img_resp = client.models.generate_images(
                    model="imagen-3.0-generate-002",
                    prompt=english_prompt,
                    config=types.GenerateImagesConfig(number_of_images=1, aspect_ratio="1:1"),
                )
                if img_resp and getattr(img_resp, "generated_images", None):
                    with open(filepath, "wb") as f:
                        f.write(img_resp.generated_images[0].image.image_bytes)
                    generated_via_imagen = True
                    break
            except Exception:
                continue

    if not generated_via_imagen and not (stream_entry and stream_entry.cancel_event.is_set()):
        try:
            encoded = urllib.parse.quote(english_prompt)
            seed = int(time.time() * 1000) % 1000000
            fallback_url = f"https://image.pollinations.ai/prompt/{encoded}?width=1024&height=1024&model=flux&nologo=true&enhance=true&seed={seed}"
            with httpx.Client(timeout=30.0) as http_client:
                if stream_entry:
                    stream_entry.register_http_client(http_client)
                try:
                    r = http_client.get(fallback_url)
                    if r.status_code == 200:
                        with open(filepath, "wb") as f:
                            f.write(r.content)
                finally:
                    if stream_entry:
                        stream_entry.unregister_http_client(http_client)
        except Exception:
            return f"Не удалось сгенерировать изображение по запросу «{clean_prompt}»."

    web_url = f"/generated/{filename}"
    safe_alt = clean_prompt.replace('"', "&quot;")
    return (
        f"Сгенерировано по запросу: *{clean_prompt}*\n\n"
        f'<div style="margin-top:10px;">'
        f'<img src="{web_url}" alt="{safe_alt}" style="width:100%; max-width:520px; border-radius:14px; display:block; margin-bottom:10px; border: 1px solid rgba(255,255,255,0.16);" />'
        f'<a href="{web_url}" target="_blank" rel="noopener noreferrer" download="rubinov_image.png" style="display:inline-flex; align-items:center; gap:6px; background: rgba(255,255,255,0.08); border:1px solid rgba(255,255,255,0.18); color:#fff; padding:7px 13px; border-radius:10px; font-size:12px; text-decoration:none; font-weight:600;">Скачать в полном размере</a>'
        f"</div>"
    )


@app.get("/generated/{filename}")
def get_generated_image(filename: str):
    safe_name = os.path.basename(filename)
    file_path = os.path.join(GENERATED_DIR, safe_name)
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="Изображение не найдено.")
    return FileResponse(file_path, media_type="image/png", filename=safe_name)


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    ensure_csrf_token(request)
    user_email = request.session.get("user_email")
    status = get_user_status(user_email, request)
    touch_bg_css = _load_touch_bg_css_value()
    body_role_class = "role-admin" if status == "admin" else "role-user"

    if status == "banned":
        auth_block = """
        <div class="user-profile-card" style="border-color: rgba(255,255,255,0.35); background: rgba(255,255,255,0.06);">
            <div style="font-size:12px; color:#ffffff; font-weight:700;">⛔ Доступ заблокирован</div>
            <div style="font-size:11px; color:#cbd5e1; margin-top:4px;">Зафиксирован бан на аккаунте или устройстве.</div>
        </div>
        """
    elif not user_email:
        auth_block = """
        <a href="/auth/google" class="btn-google-login">
            <svg width="15" height="15" viewBox="0 0 24 24"><path fill="#ffffff" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"/><path fill="#e2e8f0" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/><path fill="#cbd5e1" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.06H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.94l2.85-2.22.81-.63z"/><path fill="#94a3b8" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.06l3.66 2.84c.87-2.6 3.3-4.52 6.16-4.52z"/></svg>
            Войти через Google
        </a>
        """
    else:
        badge_class = f"badge-{status}"
        admin_btn = (
            '<button type="button" class="btn-admin-panel" onclick="toggleAdminModal(true)">'
            '<span>👑 Админ-панель</span>'
            '<span class="red-dot-badge" id="admin-btn-red-dot"></span>'
            '</button>'
            if status == "admin"
            else ""
        )
        auth_block = f"""
        {admin_btn}
        <div class="user-profile-card">
            <div style="display:flex; justify-content:space-between; align-items:center; width:100%; font-size:12px;">
                <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:145px; color:#ffffff; font-weight:600;">{user_email}</span>
                <span class="status-badge {badge_class}">{status}</span>
            </div>
            <div style="display:flex; justify-content:space-between; align-items:center; margin-top:6px;">
                <span id="sidebar-limit-info" style="font-size:10.5px; color:#a3a3a3;">Загрузка лимита...</span>
                <a href="/auth/logout" style="color:#ffffff; font-size:11px; text-decoration:none; font-weight:600;">Выйти</a>
            </div>
        </div>
        """

    admin_html_block = ADMIN_MODALS_HTML if status == "admin" else ""

    rendered_html = (
        HTML_TEMPLATE
        .replace("USER_AUTH_BLOCK", auth_block)
        .replace("ADMIN_MODALS_BLOCK", admin_html_block)
        .replace("__TOUCH_BG_CSS__", touch_bg_css)
        .replace("__BODY_ROLE_CLASS__", body_role_class)
    )
    return HTMLResponse(content=rendered_html)


@app.get("/health")
def health_check():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/auth/google")
def login_google(request: Request):
    if record_and_check_ban(request, request.session.get("user_email")):
        raise HTTPException(status_code=403, detail="Вход заблокирован: на устройстве обнаружен бан.")
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=500, detail="GOOGLE_CLIENT_ID не настроен")
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    current_redirect_uri = get_redirect_uri(request)
    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": current_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    })
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@app.get("/auth/google/callback")
async def auth_google_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    if error or not code:
        raise HTTPException(status_code=400, detail="Вход через Google отменён или не удался.")

    saved_state = request.session.pop("oauth_state", None)
    if not saved_state or saved_state != state:
        raise HTTPException(status_code=403, detail="Ошибка проверки безопасности сессии.")

    token_url = "https://oauth2.googleapis.com/token"
    current_redirect_uri = get_redirect_uri(request)
    payload = {
        "code": code,
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": current_redirect_uri,
        "grant_type": "authorization_code",
    }

    async with httpx.AsyncClient(timeout=15.0) as client:
        token_res = await client.post(token_url, data=payload)
        if token_res.status_code != 200:
            raise HTTPException(status_code=400, detail="Не удалось подтвердить вход в Google.")

        access_token = token_res.json().get("access_token")
        user_res = await client.get(
            "https://www.googleapis.com/oauth2/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if user_res.status_code != 200:
            raise HTTPException(status_code=400, detail="Не удалось получить данные профиля Google.")

        profile = user_res.json()
        user_email = (profile.get("email") or "").lower().strip()
        email_verified = profile.get("email_verified") is True or profile.get("verified_email") is True

    if not user_email or not email_verified:
        raise HTTPException(status_code=403, detail="Google не подтвердил адрес электронной почты.")

    status = get_user_status(user_email, request)
    if status == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    request.session["user_email"] = user_email
    ensure_csrf_token(request)
    return RedirectResponse(url=str(request.base_url), status_code=303)


@app.get("/auth/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url=str(request.base_url), status_code=303)


@app.get("/api/status-check")
def status_check(request: Request):
    csrf_token = ensure_csrf_token(request)
    user_email = request.session.get("user_email")
    status = get_user_status(user_email, request)
    unlimited = is_unlimited_user(user_email, status)
    is_super_admin = bool(user_email and user_email.lower() == SUPER_ADMIN)
    requests_used = 0
    bonus_requests = 0
    unread_for_user = 0
    unread_for_admin = 0
    today = _utc_today().isoformat()

    with get_db() as conn:
        with conn.cursor() as cursor:
            if user_email:
                cursor.execute(
                    "SELECT requests_count, last_reset_date, bonus_requests FROM users WHERE email = %s",
                    (user_email.lower(),),
                )
                row = cursor.fetchone()
                if row:
                    if row[1] == today:
                        requests_used = row[0] or 0
                    bonus_requests = row[2] or 0

                cursor.execute(
                    "SELECT COALESCE(SUM(unread_for_user), 0) FROM tickets WHERE user_email = %s",
                    (user_email.lower(),),
                )
                unread_for_user = int(cursor.fetchone()[0] or 0)

                if status == "admin":
                    cursor.execute("SELECT COALESCE(SUM(unread_for_admin), 0) FROM tickets WHERE status = 'open'")
                    unread_for_admin = int(cursor.fetchone()[0] or 0)
            else:
                requests_used = get_guest_requests_used(request)

    return {
        "status": status,
        "email": user_email,
        "unlimited": unlimited,
        "is_super_admin": is_super_admin,
        "requests_used": 0 if unlimited else requests_used,
        "daily_limit": None if unlimited else (FREE_DAILY_LIMIT if user_email else GUEST_DAILY_LIMIT),
        "bonus_requests": bonus_requests,
        "unread_for_user": unread_for_user,
        "unread_for_admin": unread_for_admin,
        "csrf_token": csrf_token,
    }


@app.get("/api/chats")
def get_user_chats(request: Request):
    user_email = request.session.get("user_email")
    if not user_email or get_user_status(user_email, request) == "banned":
        return {"authenticated": False, "chats": []}

    clean_email = user_email.lower()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, name, pinned, unread FROM chats WHERE user_email = %s ORDER BY pinned DESC, updated_at DESC LIMIT 20",
                (clean_email,),
            )
            chat_rows = cursor.fetchall()
            result = []
            for cid, cname, pinned, unread in chat_rows:
                cursor.execute(
                    "SELECT role, text, file_name, metadata FROM chat_messages WHERE chat_id = %s ORDER BY id ASC LIMIT 80",
                    (cid,),
                )
                msgs = []
                for m in cursor.fetchall():
                    meta_val = m[3]
                    if isinstance(meta_val, str):
                        try:
                            meta_val = json.loads(meta_val)
                        except Exception:
                            meta_val = {}
                    msgs.append({
                        "role": m[0],
                        "text": m[1],
                        "file_name": m[2],
                        "meta": meta_val if isinstance(meta_val, dict) and meta_val else None,
                    })
                clean_name = "Новый чат" if (cname or "").startswith(("Новый диалог", "Новый чат")) else (cname or "Новый чат")
                result.append({
                    "id": cid,
                    "name": clean_name,
                    "pinned": bool(pinned),
                    "unread": bool(unread),
                    "messages": msgs,
                })

    return {"authenticated": True, "chats": result}


@app.post("/api/chats/create")
async def create_user_chat(request: Request):
    user_email = (request.session.get("user_email") or "").strip().lower()
    if not user_email:
        return {"success": True, "local": True}
    body = await request.json()
    chat_id = str(body.get("id") or int(time.time() * 1000))
    validate_chat_id(chat_id)
    if get_user_status(user_email, request) == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    raw_name = body.get("name")
    if not isinstance(raw_name, str):
        raw_name = "Новый чат"
    clean_raw = raw_name.strip()
    name = ("Новый чат" if clean_raw.startswith(("Новый диалог", "Новый чат")) else clean_raw)[:60] or "Новый чат"
    pinned = bool(body.get("pinned", False))

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO chats (id, user_email, name, pinned, updated_at)
                VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)
                ON CONFLICT (id) DO UPDATE
                SET name = EXCLUDED.name,
                    pinned = EXCLUDED.pinned,
                    updated_at = CURRENT_TIMESTAMP
                WHERE chats.user_email = EXCLUDED.user_email
                RETURNING id
                """,
                (chat_id, user_email, name, pinned),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=409, detail="Этот идентификатор чата уже занят.")
    return {"success": True, "id": chat_id}


@app.post("/api/chats/{chat_id}/meta")
async def update_chat_meta(chat_id: str, request: Request):
    user_email = (request.session.get("user_email") or "").strip().lower()
    if not user_email:
        return {"success": True, "local": True}
    validate_chat_id(chat_id)
    if get_user_status(user_email, request) == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    body = await request.json()
    updates = []
    params = []

    if "name" in body:
        raw_name = body.get("name")
        clean_name = (raw_name if isinstance(raw_name, str) else "Новый чат").strip()[:60] or "Новый чат"
        updates.append("name = %s")
        params.append(clean_name)
    if "pinned" in body:
        updates.append("pinned = %s")
        params.append(bool(body.get("pinned")))
    if "unread" in body:
        updates.append("unread = %s")
        params.append(bool(body.get("unread")))

    if not updates:
        return {"success": True}

    params.extend([chat_id, user_email])
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"UPDATE chats SET {', '.join(updates)} WHERE id = %s AND user_email = %s",
                tuple(params),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Чат не найден.")
    return {"success": True}


@app.post("/api/chats/{chat_id}/clear")
def clear_user_chat(chat_id: str, request: Request):
    user_email = (request.session.get("user_email") or "").strip().lower()
    if not user_email:
        return {"success": True, "local": True}
    validate_chat_id(chat_id)
    if get_user_status(user_email, request) == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM chats WHERE id = %s AND user_email = %s FOR UPDATE",
                (chat_id, user_email),
            )
            if cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Чат не найден.")

            cursor.execute("DELETE FROM chat_messages WHERE chat_id = %s", (chat_id,))
            cursor.execute(
                """
                UPDATE chats
                SET name = 'Новый чат', unread = FALSE, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s AND user_email = %s
                """,
                (chat_id, user_email),
            )
    return {"success": True}


@app.post("/api/chats/{chat_id}/pin")
async def pin_user_chat(chat_id: str, request: Request):
    user_email = (request.session.get("user_email") or "").strip().lower()
    if not user_email:
        return {"success": True, "local": True}
    validate_chat_id(chat_id)
    if get_user_status(user_email, request) == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    body = await request.json()
    pinned = bool(body.get("pinned", False))

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE chats SET pinned = %s WHERE id = %s AND user_email = %s",
                (pinned, chat_id, user_email),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Чат не найден.")
    return {"success": True, "pinned": pinned}


@app.delete("/api/chats/{chat_id}")
def delete_user_chat(chat_id: str, request: Request):
    user_email = (request.session.get("user_email") or "").strip().lower()
    if not user_email:
        return {"success": True}
    validate_chat_id(chat_id)
    if get_user_status(user_email, request) == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM chats WHERE id = %s AND user_email = %s",
                (chat_id, user_email),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Чат не найден.")
    return {"success": True}


@app.get("/api/admin/users")
def admin_get_users(request: Request):
    if get_user_status(request.session.get("user_email"), request) != "admin":
        raise HTTPException(status_code=403, detail="Доступ запрещён")

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT email, status, requests_count, bonus_requests, created_at FROM users ORDER BY created_at DESC"
            )
            rows = cursor.fetchall()
    return {
        "users": [
            {
                "email": r[0],
                "status": r[1],
                "requests_count": r[2] or 0,
                "bonus_requests": r[3] or 0,
                "created_at": str(r[4]),
            }
            for r in rows
        ]
    }


@app.get("/api/admin/logs")
def admin_get_logs(request: Request):
    if get_user_status(request.session.get("user_email"), request) != "admin":
        raise HTTPException(status_code=403, detail="Доступ запрещён")
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, admin_email, action, target, created_at FROM admin_logs ORDER BY id DESC LIMIT 60")
            rows = cursor.fetchall()
    return {
        "logs": [
            {
                "id": r[0],
                "admin_email": r[1],
                "action": r[2],
                "target": r[3],
                "created_at": str(r[4]),
            }
            for r in rows
        ]
    }


@app.post("/api/admin/update-status")
async def admin_update_status(request: Request):
    user_email = (request.session.get("user_email") or "").lower()
    if get_user_status(user_email, request) != "admin":
        raise HTTPException(status_code=403, detail="Доступ запрещён")

    body = await request.json()
    target_email = (body.get("email") or "").lower().strip()
    new_status = body.get("status")
    add_bonus = int(body.get("add_bonus") or 0)

    if target_email == SUPER_ADMIN:
        raise HTTPException(status_code=400, detail="Нельзя изменить статус Главного администратора.")

    with get_db() as conn:
        with conn.cursor() as cursor:
            if add_bonus > 0:
                cursor.execute(
                    "UPDATE users SET bonus_requests = COALESCE(bonus_requests, 0) + %s WHERE email = %s",
                    (add_bonus, target_email),
                )
                log_admin_action(cursor, user_email, f"Начислил +{add_bonus} запросов", target_email)
            if new_status:
                allowed = ["free", "vip", "banned"]
                if user_email == SUPER_ADMIN:
                    allowed.append("admin")
                if new_status not in allowed:
                    raise HTTPException(status_code=400, detail="Недопустимый статус.")
                cursor.execute("UPDATE users SET status = %s WHERE email = %s", (new_status, target_email))
                log_admin_action(cursor, user_email, f"Сменил статус на {new_status}", target_email)

    return {"success": True}


@app.post("/api/tickets/create")
async def create_ticket(request: Request):
    user_email = (request.session.get("user_email") or "").lower().strip()
    if not user_email:
        raise HTTPException(status_code=401, detail="Войдите через Google.")
    if get_user_status(user_email, request) == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    body = await request.json()
    message = (body.get("message") or "").strip()
    category = (body.get("category") or "Общий вопрос").strip()[:40]
    if not message:
        raise HTTPException(status_code=400, detail="Сообщение не может быть пустым.")

    enforce_ticket_antispam(user_email, message)

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO tickets (user_email, category, message, status, unread_for_admin, unread_for_user)
                VALUES (%s, %s, %s, 'open', 1, 0)
                RETURNING id
                """,
                (user_email, category, message),
            )
            ticket_id = cursor.fetchone()[0]
            cursor.execute(
                "INSERT INTO ticket_messages (ticket_id, sender, sender_role, message) VALUES (%s, %s, 'user', %s)",
                (ticket_id, user_email, message),
            )
            cursor.execute(
                "INSERT INTO ticket_messages (ticket_id, sender, sender_role, message) VALUES (%s, 'Rubinov Bot', 'bot', 'Ожидайте ответа')",
                (ticket_id,),
            )
    return {"success": True, "ticket_id": ticket_id}


@app.get("/api/tickets/my")
def get_my_tickets(request: Request):
    user_email = (request.session.get("user_email") or "").lower().strip()
    if not user_email:
        return {"tickets": []}
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, user_email, category, message, status, unread_for_user, created_at
                FROM tickets
                WHERE user_email = %s
                ORDER BY id DESC
                """,
                (user_email,),
            )
            rows = cursor.fetchall()
            result = []
            for r in rows:
                tid = r[0]
                cursor.execute(
                    "SELECT id, sender, sender_role, message, created_at FROM ticket_messages WHERE ticket_id = %s ORDER BY id ASC",
                    (tid,),
                )
                msgs = [
                    {
                        "id": m[0],
                        "sender": m[1],
                        "sender_role": m[2],
                        "message": m[3],
                        "created_at": str(m[4]),
                    }
                    for m in cursor.fetchall()
                ]
                result.append({
                    "id": tid,
                    "user_email": r[1],
                    "category": r[2] or "Общий вопрос",
                    "message": r[3],
                    "status": r[4],
                    "unread_count": r[5] or 0,
                    "created_at": str(r[6]),
                    "messages": msgs,
                })
    return {"tickets": result}


@app.post("/api/tickets/my/mark-read")
def mark_my_tickets_read(request: Request):
    user_email = (request.session.get("user_email") or "").lower().strip()
    if not user_email:
        return {"success": True}
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE tickets SET unread_for_user = 0 WHERE user_email = %s", (user_email,))
    return {"success": True}


@app.get("/api/tickets/{ticket_id}")
def get_ticket_detail(ticket_id: int, request: Request):
    user_email = (request.session.get("user_email") or "").lower().strip()
    if not user_email:
        raise HTTPException(status_code=401, detail="Войдите через Google.")
    role = get_user_status(user_email, request)
    is_admin = role == "admin"

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, user_email, category, message, status, created_at FROM tickets WHERE id = %s",
                (ticket_id,),
            )
            t_row = cursor.fetchone()
            if not t_row:
                raise HTTPException(status_code=404, detail="Тикет не найден.")
            if not is_admin and t_row[1].lower() != user_email:
                raise HTTPException(status_code=403, detail="Доступ запрещён.")

            if is_admin and t_row[1].lower() != user_email:
                cursor.execute("UPDATE tickets SET unread_for_admin = 0 WHERE id = %s", (ticket_id,))
            elif t_row[1].lower() == user_email:
                cursor.execute("UPDATE tickets SET unread_for_user = 0 WHERE id = %s", (ticket_id,))

            cursor.execute(
                "SELECT id, sender, sender_role, message, created_at FROM ticket_messages WHERE ticket_id = %s ORDER BY id ASC",
                (ticket_id,),
            )
            msgs = [
                {
                    "id": m[0],
                    "sender": m[1],
                    "sender_role": m[2],
                    "message": m[3],
                    "created_at": str(m[4]),
                }
                for m in cursor.fetchall()
            ]

    return {
        "ticket": {
            "id": t_row[0],
            "user_email": t_row[1],
            "category": t_row[2] or "Общий вопрос",
            "message": t_row[3],
            "status": t_row[4],
            "created_at": str(t_row[5]),
        },
        "messages": msgs,
    }


@app.post("/api/tickets/{ticket_id}/reply")
async def reply_ticket(ticket_id: int, request: Request):
    user_email = (request.session.get("user_email") or "").lower().strip()
    if not user_email:
        raise HTTPException(status_code=401, detail="Войдите через Google.")
    role = get_user_status(user_email, request)
    if role == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")
    is_admin = role == "admin"

    body = await request.json()
    message = (body.get("message") or "").strip()
    new_status = body.get("status")

    if message:
        enforce_ticket_antispam(user_email, message)

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, user_email, status FROM tickets WHERE id = %s", (ticket_id,))
            t_row = cursor.fetchone()
            if not t_row:
                raise HTTPException(status_code=404, detail="Тикет не найден.")
            if not is_admin and t_row[1].lower() != user_email:
                raise HTTPException(status_code=403, detail="Доступ запрещён.")

            if message:
                if is_admin and t_row[1].lower() != user_email:
                    cursor.execute(
                        "INSERT INTO ticket_messages (ticket_id, sender, sender_role, message) VALUES (%s, %s, 'admin', %s)",
                        (ticket_id, user_email, message),
                    )
                    cursor.execute(
                        """
                        UPDATE tickets
                        SET message = %s,
                            unread_for_user = COALESCE(unread_for_user, 0) + 1,
                            unread_for_admin = 0,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s
                        """,
                        (message, ticket_id),
                    )
                    log_admin_action(cursor, user_email, f"Ответил в тикет #{ticket_id}", t_row[1])
                else:
                    if t_row[2] == "closed":
                        raise HTTPException(status_code=400, detail="Этот тикет закрыт. Создайте новый тикет.")
                    cursor.execute(
                        "INSERT INTO ticket_messages (ticket_id, sender, sender_role, message) VALUES (%s, %s, 'user', %s)",
                        (ticket_id, user_email, message),
                    )
                    cursor.execute(
                        "INSERT INTO ticket_messages (ticket_id, sender, sender_role, message) VALUES (%s, 'Rubinov Bot', 'bot', 'Ожидайте ответа')",
                        (ticket_id,),
                    )
                    cursor.execute(
                        """
                        UPDATE tickets
                        SET message = %s,
                            unread_for_admin = COALESCE(unread_for_admin, 0) + 1,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s
                        """,
                        (message, ticket_id),
                    )

            if new_status == "closed" and is_admin:
                cursor.execute(
                    "UPDATE tickets SET status = 'closed', unread_for_admin = 0, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                    (ticket_id,),
                )
                log_admin_action(cursor, user_email, f"Закрыл тикет #{ticket_id}", t_row[1])
            elif new_status == "open" and is_admin:
                cursor.execute(
                    "UPDATE tickets SET status = 'open', updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                    (ticket_id,),
                )
                log_admin_action(cursor, user_email, f"Открыл повторно тикет #{ticket_id}", t_row[1])

    return {"success": True}


@app.get("/api/admin/tickets")
def admin_get_tickets(request: Request, sort: str = "queue"):
    if get_user_status(request.session.get("user_email"), request) != "admin":
        raise HTTPException(status_code=403, detail="Доступ запрещён")

    order_sql = (
        """
        CASE WHEN status = 'open' THEN 0 ELSE 1 END,
        CASE WHEN status = 'open' AND COALESCE(unread_for_admin, 0) > 0 THEN 0 ELSE 1 END,
        created_at ASC
        """
        if sort != "latest"
        else """
        CASE WHEN status = 'open' THEN 0 ELSE 1 END,
        updated_at DESC
        """
    )

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT id, user_email, category, message, status, unread_for_admin, created_at, updated_at
                FROM tickets
                ORDER BY {order_sql}
                """
            )
            rows = cursor.fetchall()
    return {
        "tickets": [
            {
                "id": r[0],
                "user_email": r[1],
                "category": r[2] or "Общий вопрос",
                "message": r[3],
                "status": r[4],
                "unread_count": r[5] or 0,
                "created_at": str(r[6]),
                "updated_at": str(r[7]),
            }
            for r in rows
        ]
    }


@app.post("/api/chat/stop")
async def stop_chat_stream(request: Request):
    body = await request.json()
    stream_id = str(body.get("stream_id") or "").strip()
    if not stream_id:
        return {"stopped": False}
    owner_key = _owner_key_for_request(request)
    stopped = stop_stream_for_owner(stream_id, owner_key)
    return {"stopped": stopped}


def _sse_event(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@app.post("/api/chat")
async def chat_endpoint(
    request: Request,
    prompt: str = Form(""),
    model_version: str = Form("fast"),
    mode: str = Form("general"),
    chat_id: str = Form(""),
    history_json: str = Form("[]"),
    file: Optional[UploadFile] = File(None),
):
    reservation = None
    quota_settled = False
    owner_key = _owner_key_for_request(request)

    user_email = request.session.get("user_email")
    clean_email = (user_email or "").lower().strip()
    client_ip = request.client.host if request.client else "unknown"
    status = get_user_status(user_email, request)

    if status == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    unlimited = is_unlimited_user(clean_email, status)
    if not unlimited:
        check_rate_limit(clean_email or client_ip, max_per_minute=25)

    if not prompt.strip() and not file:
        raise HTTPException(status_code=400, detail="Введите сообщение или прикрепите изображение.")

    if user_email and chat_id:
        with get_db() as conn:
            with conn.cursor() as cursor:
                ensure_owned_chat(cursor, chat_id, clean_email)

    if not user_email:
        if file:
            raise HTTPException(status_code=403, detail="Загрузка фото доступна на тарифе VIP.")
        reservation = reserve_guest_request(request)
    elif status == "free" and not unlimited:
        if file:
            raise HTTPException(status_code=403, detail="Анализ фото доступен на тарифе VIP.")
        reservation = reserve_free_request(clean_email)

    file_bytes = None
    mime_type = None
    file_name = None

    try:
        if file:
            file_bytes = await file.read(MAX_IMAGE_UPLOAD_BYTES + 1)
            if len(file_bytes) > MAX_IMAGE_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="Изображение слишком большое. Максимум — 8 МБ.")

            mime_type = detect_image_mime(file_bytes)
            if mime_type is None:
                raise HTTPException(
                    status_code=415,
                    detail="Поддерживаются только PNG, JPEG, GIF и WebP.",
                )

            raw_name = (file.filename or "image").replace("\\", "/")
            file_name = os.path.basename(raw_name)[:120] or "image"
    except Exception:
        settle_quota(reservation, keep_charged=False)
        quota_settled = True
        raise

    try:
        history = json.loads(history_json) if history_json else []
    except Exception:
        history = []

    api_keys = get_api_keys()
    model_entry = MODEL_CATALOG.get(model_version) or next(iter(MODEL_CATALOG.values()))
    model_id = model_entry["id"]
    model_label = model_entry["label"]
    stream_entry = register_stream(owner_key)

    def commit_quota_once(keep: bool):
        nonlocal quota_settled
        if not quota_settled:
            settle_quota(reservation, keep_charged=keep)
            quota_settled = True

    def event_generator():
        full_text_parts: List[str] = []
        search_used = False
        sources: List[dict] = []
        used_model_id = model_id
        used_model_label = model_label
        stream_succeeded = False

        try:
            yield _sse_event({
                "type": "meta",
                "stream_id": stream_entry.stream_id,
                "model_id": used_model_id,
                "model_label": used_model_label,
            })

            lowered = prompt.lower().strip()
            is_image_req = lowered.startswith((
                "нарисуй", "draw", "сгенерируй картинку", "сгенерируй арт", "сгенерируй фото", "нарисуй:"
            )) or lowered.endswith(("нарисуй", "нарисуй картинку", "нарисуй фото"))

            if is_image_req:
                img_answer = generate_image_response(prompt, api_keys, model_version, stream_entry=stream_entry)
                if not stream_entry.cancel_event.is_set():
                    full_text_parts.append(img_answer)
                    yield _sse_event({"type": "chunk", "text": img_answer})
                    stream_succeeded = True
            else:
                if not api_keys:
                    raise RuntimeError("На сервере не настроен API-ключ Gemini.")

                system_instruction, contents = _build_contents_and_instruction(
                    prompt=prompt,
                    mode=mode,
                    history=history,
                    file_bytes=file_bytes,
                    mime_type=mime_type,
                )
                search_tool = types.Tool(google_search=types.GoogleSearch())
                last_err = ""

                for api_key in api_keys:
                    if stream_entry.cancel_event.is_set():
                        break
                    sent_for_this_key = False
                    try:
                        client = genai.Client(api_key=api_key)
                        cfg = types.GenerateContentConfig(
                            system_instruction=system_instruction,
                            tools=[search_tool] if not file_bytes else None,
                            temperature=0.65,
                        )
                        chunk_stream = client.models.generate_content_stream(
                            model=model_id,
                            contents=contents,
                            config=cfg,
                        )
                        for ch in chunk_stream:
                            if stream_entry.cancel_event.is_set():
                                break
                            ch_text = _extract_text(ch)
                            if ch_text:
                                if not sent_for_this_key and full_text_parts:
                                    full_text_parts.clear()
                                    sources.clear()
                                    search_used = False
                                    yield _sse_event({"type": "reset"})
                                sent_for_this_key = True
                                full_text_parts.append(ch_text)
                                yield _sse_event({"type": "chunk", "text": ch_text})
                            c_search, c_sources = _extract_grounding_sources(ch)
                            if c_search:
                                search_used = True
                            if c_sources:
                                existing_urls = {s["url"] for s in sources}
                                for s in c_sources:
                                    if s["url"] not in existing_urls:
                                        existing_urls.add(s["url"])
                                        sources.append(s)

                        if not stream_entry.cancel_event.is_set() and "".join(full_text_parts).strip():
                            stream_succeeded = True
                            break
                    except Exception as exc:
                        last_err = str(exc)
                        if sent_for_this_key:
                            full_text_parts.clear()
                            sources.clear()
                            search_used = False
                            yield _sse_event({"type": "reset"})
                        continue

                if not stream_succeeded and not stream_entry.cancel_event.is_set():
                    raise RuntimeError(_friendly_error_message(last_err, model_version))

            if stream_entry.cancel_event.is_set():
                commit_quota_once(keep=False)
                yield _sse_event({"type": "aborted", "text": "Генерация остановлена."})
                return

            final_answer = "".join(full_text_parts).strip()
            if not final_answer:
                commit_quota_once(keep=False)
                yield _sse_event({"type": "aborted", "text": "Ответ не получен."})
                return

            commit_quota_once(keep=True)

            meta_payload = {
                "model_id": used_model_id,
                "model_label": used_model_label,
                "search_used": search_used,
                "sources": sources,
            }

            if user_email and chat_id:
                chat_title = extract_first_sentence_title(prompt, has_file=bool(file_name))
                with get_db() as conn:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            """
                            INSERT INTO chats (id, user_email, name, updated_at)
                            VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                            ON CONFLICT (id) DO UPDATE SET
                                name = CASE
                                    WHEN chats.name LIKE 'Новый %%' THEN EXCLUDED.name
                                    ELSE chats.name
                                END,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE chats.user_email = EXCLUDED.user_email
                            RETURNING id
                            """,
                            (chat_id, clean_email, chat_title),
                        )
                        if cursor.fetchone() is None:
                            raise HTTPException(status_code=404, detail="Чат не найден.")
                        cursor.execute(
                            "INSERT INTO chat_messages (chat_id, role, text, file_name, metadata) VALUES (%s, 'user', %s, %s, %s::jsonb)",
                            (chat_id, prompt, file_name, json.dumps({"file_name": file_name} if file_name else {}, ensure_ascii=False)),
                        )
                        cursor.execute(
                            "INSERT INTO chat_messages (chat_id, role, text, metadata) VALUES (%s, 'bot', %s, %s::jsonb)",
                            (chat_id, final_answer, json.dumps(meta_payload, ensure_ascii=False)),
                        )

            yield _sse_event({
                "type": "done",
                "response": final_answer,
                "model_id": used_model_id,
                "model_label": used_model_label,
                "search_used": search_used,
                "sources": sources,
            })

        except GeneratorExit:
            if not stream_succeeded:
                commit_quota_once(keep=False)
            raise
        except Exception as exc:
            commit_quota_once(keep=False)
            traceback.print_exc()
            yield _sse_event({
                "type": "error",
                "detail": str(exc) or "Сервис временно не отвечает. Попробуйте позже.",
            })
        finally:
            if not stream_succeeded:
                commit_quota_once(keep=False)
            unregister_stream(stream_entry.stream_id)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


ADMIN_MODALS_HTML = r"""
    <div id="ticket-detail-modal" onclick="if(event.target.id==='ticket-detail-modal') closeTicketDetail()">
        <div class="admin-box" style="max-width:600px; height:78dvh;" onclick="event.stopPropagation()">
            <div class="admin-header">
                <div>
                    <h3 id="ticket-detail-title">Тикет</h3>
                    <div id="ticket-detail-sub" style="font-size:11px; color:var(--text-muted); margin-top:2px;"></div>
                </div>
                <button type="button" class="admin-close" onclick="closeTicketDetail()">×</button>
            </div>
            <div class="admin-content" id="ticket-detail-body">Загрузка...</div>
            <div style="padding:12px 16px; border-top:1px solid var(--border-color); background:#17181d; display:flex; flex-direction:column; gap:8px;">
                <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
                    <span id="ticket-detail-status-badge" class="status-badge badge-open">open</span>
                    <button type="button" class="filter-btn" id="ticket-toggle-status-btn" onclick="toggleTicketStatus()">Закрыть заявку</button>
                </div>
                <form onsubmit="sendTicketReply(event)" style="display:flex; gap:8px;">
                    <input type="text" id="ticket-reply-input" placeholder="Ответить пользователю..." style="flex:1; background:rgba(0,0,0,0.4); border:1px solid var(--border-color); color:#fff; padding:9px 12px; border-radius:12px; font-size:12.5px; outline:none;" />
                    <button type="submit" class="btn-action">Ответить</button>
                </form>
            </div>
        </div>
    </div>

    <div id="admin-modal" onclick="if(event.target.id==='admin-modal') toggleAdminModal(false)">
        <div class="admin-box" onclick="event.stopPropagation()">
            <div class="admin-header">
                <div>
                    <h3>Панель управления Rubinov AI</h3>
                    <div style="font-size:11px; color:var(--text-muted); margin-top:2px;">Управление аккаунтами, тикетами и журнал действий</div>
                </div>
                <div style="display:flex; gap:8px; align-items:center;">
                    <button type="button" class="filter-btn" onclick="refreshAdminData()">↻ Обновить</button>
                    <button type="button" class="admin-close" onclick="toggleAdminModal(false)">×</button>
                </div>
            </div>

            <div class="admin-stats-strip">
                <div class="admin-stat-card">
                    <span class="admin-stat-label">Всего аккаунтов</span>
                    <span class="admin-stat-val" id="adm-stat-total">0</span>
                </div>
                <div class="admin-stat-card">
                    <span class="admin-stat-label">VIP и Админы</span>
                    <span class="admin-stat-val" id="adm-stat-vip">0</span>
                </div>
                <div class="admin-stat-card">
                    <span class="admin-stat-label">Заблокировано</span>
                    <span class="admin-stat-val" id="adm-stat-banned">0</span>
                </div>
                <div class="admin-stat-card">
                    <span class="admin-stat-label">Открытые тикеты</span>
                    <span class="admin-stat-val" id="adm-stat-tickets">0</span>
                </div>
            </div>

            <div class="admin-nav-tabs">
                <div class="admin-nav-left">
                    <button type="button" class="tab-btn active" id="tab-users-btn" onclick="switchAdminTab('users')">Пользователи</button>
                    <button type="button" class="tab-btn" id="tab-tickets-btn" onclick="switchAdminTab('tickets')">
                        <span>Тикеты</span>
                        <span class="red-alert-badge" id="admin-tab-ticket-badge">0</span>
                    </button>
                    <button type="button" class="tab-btn" id="tab-logs-btn" onclick="switchAdminTab('logs')">Журнал действий</button>
                </div>
                <input type="text" class="admin-search-input" id="admin-search-input" oninput="handleAdminSearchInput()" placeholder="Поиск по email, ID или тексту..." />
            </div>

            <div id="admin-tab-users" style="display: flex; flex-direction: column; flex: 1; overflow: hidden;">
                <div class="admin-filters">
                    <div class="admin-filters-left">
                        <button type="button" class="filter-btn active" onclick="filterAdminUsers('all', this)">Все</button>
                        <button type="button" class="filter-btn" onclick="filterAdminUsers('admin', this)">Админы</button>
                        <button type="button" class="filter-btn" onclick="filterAdminUsers('vip', this)">VIP</button>
                        <button type="button" class="filter-btn" onclick="filterAdminUsers('free', this)">Free</button>
                        <button type="button" class="filter-btn" onclick="filterAdminUsers('banned', this)">В бане</button>
                    </div>
                    <div class="admin-filters-right">
                        <span style="font-size:11px; color:var(--text-muted);">Найдено: <b id="adm-users-shown-count" style="color:#fff;">0</b></span>
                    </div>
                </div>
                <div class="admin-content">
                    <div class="admin-table-wrap">
                        <table class="admin-table">
                            <thead>
                                <tr>
                                    <th>Пользователь (Email)</th>
                                    <th>Статус</th>
                                    <th>Сегодня / Бонус</th>
                                    <th>Действия</th>
                                </tr>
                            </thead>
                            <tbody id="admin-users-list"></tbody>
                        </table>
                    </div>
                </div>
            </div>

            <div id="admin-tab-tickets" style="display: none; flex-direction: column; flex: 1; overflow: hidden;">
                <div class="admin-filters">
                    <div class="admin-filters-left">
                        <button type="button" class="filter-btn active" id="tfilter-all" onclick="setAdminTicketStatusFilter('all')">Все</button>
                        <button type="button" class="filter-btn" id="tfilter-open" onclick="setAdminTicketStatusFilter('open')">Открытые</button>
                        <button type="button" class="filter-btn" id="tfilter-closed" onclick="setAdminTicketStatusFilter('closed')">Закрытые</button>
                    </div>
                    <div class="admin-filters-right">
                        <button type="button" class="filter-btn active" id="admin-sort-queue-btn" onclick="setAdminQueueSort('queue')">FIFO (старые)</button>
                        <button type="button" class="filter-btn" id="admin-sort-latest-btn" onclick="setAdminQueueSort('latest')">Свежие</button>
                    </div>
                </div>
                <div class="admin-content" id="admin-tickets-list"></div>
            </div>

            <div id="admin-tab-logs" style="display: none; flex-direction: column; flex: 1; overflow: hidden;">
                <div class="admin-content" id="admin-logs-list"></div>
            </div>
        </div>
    </div>
"""


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
    <title>Rubinov AI</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
    <script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
    <script src="https://cdn.jsdelivr.net/npm/dompurify@3.5.1/dist/purify.min.js"></script>
    <style>
        :root {
            --bg-main: #0d0e11;
            --bg-sidebar: rgba(16, 17, 21, 0.94);
            --surface-pill: rgba(27, 28, 34, 0.94);
            --surface-card: rgba(24, 25, 30, 0.84);
            --border-color: rgba(255, 255, 255, 0.13);
            --border-strong: rgba(255, 255, 255, 0.28);
            --text-main: #f5f6f8;
            --text-muted: #9aa0a6;
            --user-msg-bg: rgba(41, 44, 54, 0.92);
            --bot-msg-bg: rgba(19, 20, 25, 0.86);
            --touch-bg-image: __TOUCH_BG_CSS__;
        }

        * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Plus Jakarta Sans', -apple-system, sans-serif; -webkit-tap-highlight-color: transparent; }
        html, body { height: 100%; height: 100dvh; overflow: hidden; background: var(--bg-main); color: var(--text-main); }
        body { display: flex; width: 100vw; position: relative; }

        ::-webkit-scrollbar { width: 4px; height: 4px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.18); border-radius: 20px; }

        body.role-admin #ticket-circle-btn,
        body.role-admin #ticket-floating-window {
            display: none !important;
        }

        #sidebar-overlay {
            display: none; position: fixed; inset: 0;
            background: rgba(0, 0, 0, 0.72); backdrop-filter: blur(8px); z-index: 40;
        }
        #sidebar-overlay.active { display: block; }

        #sidebar {
            width: 278px; min-width: 278px; background: var(--bg-sidebar);
            backdrop-filter: blur(18px);
            border-right: 1px solid var(--border-color); display: flex; flex-direction: column;
            padding: 16px 12px; z-index: 50; height: 100dvh; position: relative;
            transition: transform 0.26s cubic-bezier(0.16, 1, 0.3, 1), margin-left 0.26s cubic-bezier(0.16, 1, 0.3, 1);
        }
        body.sidebar-collapsed #sidebar { margin-left: -278px; }

        .brand { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 14px; padding: 0 4px; }
        .brand-left { display: flex; align-items: center; gap: 10px; }
        .brand-logo-svg { width: 30px; height: 30px; flex-shrink: 0; }
        .brand h2 { font-size: 16px; font-weight: 800; color: #ffffff; letter-spacing: -0.2px; }

        .btn-new-chat {
            background: #e8eaed; color: #111318; border: none; padding: 10px 14px;
            border-radius: 999px; font-size: 12.5px; font-weight: 700; cursor: pointer;
            display: flex; align-items: center; justify-content: center; gap: 7px; margin-bottom: 10px;
            transition: transform 0.16s, background 0.16s;
        }
        .btn-new-chat:hover { transform: translateY(-1px); background: #ffffff; }

        .sidebar-search-box { margin-bottom: 12px; }
        .sidebar-search-input {
            width: 100%; background: rgba(255, 255, 255, 0.05); border: 1px solid var(--border-color);
            color: #ffffff; padding: 7px 12px; border-radius: 999px; font-size: 12px; outline: none;
        }
        .sidebar-search-input:focus { border-color: var(--border-strong); }

        .red-alert-badge {
            display: none; align-items: center; justify-content: center;
            min-width: 17px; height: 17px; padding: 0 5px; border-radius: 999px;
            background: #ef4444; color: #ffffff; font-size: 10px; font-weight: 800;
        }
        .red-alert-badge.visible { display: inline-flex; }

        .red-dot-badge {
            display: none; width: 9px; height: 9px; border-radius: 50%;
            background: #ef4444; box-shadow: 0 0 8px rgba(239, 68, 68, 0.9); flex-shrink: 0;
        }
        .red-dot-badge.visible { display: inline-block; }

        .chats-header { display: flex; justify-content: space-between; font-size: 10px; color: var(--text-muted); font-weight: 700; margin-bottom: 6px; padding: 0 6px; text-transform: uppercase; letter-spacing: 0.8px; }
        #chats-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; padding-bottom: 24px; }

        .chat-item {
            position: relative;
            background: transparent; border: 1px solid transparent;
            border-radius: 999px; padding: 8px 12px; font-size: 12.5px; color: #e8eaed;
            display: flex; justify-content: space-between; align-items: center; gap: 6px; cursor: pointer; transition: all 0.16s;
        }
        .chat-item.pinned { border-color: rgba(255, 255, 255, 0.16); background: rgba(255, 255, 255, 0.04); }
        .chat-item.active { background: rgba(255, 255, 255, 0.12); color: #ffffff; font-weight: 600; }
        .chat-item:hover { background: rgba(255, 255, 255, 0.07); color: #ffffff; }
        .chat-item-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; min-width: 0; }
        .unread-dot { width: 7px; height: 7px; border-radius: 50%; background: #ffffff; flex-shrink: 0; }

        .chat-icon-btn {
            color: var(--text-muted); font-size: 13px; cursor: pointer; border-radius: 50%;
            width: 24px; height: 24px; display: flex; align-items: center; justify-content: center;
            background: transparent; border: none; font-weight: 700;
        }
        .chat-icon-btn:hover { color: #ffffff; background: rgba(255, 255, 255, 0.14); }

        #chat-action-popover, #model-menu-popover {
            display: none; position: fixed; z-index: 150;
            background: #1a1b20; border: 1px solid rgba(255, 255, 255, 0.2);
            border-radius: 16px; padding: 6px; box-shadow: 0 18px 44px rgba(0, 0, 0, 0.85);
            backdrop-filter: blur(18px);
        }
        #chat-action-popover { width: 220px; }
        #model-menu-popover { width: 280px; }
        #chat-action-popover.open, #model-menu-popover.open { display: flex; flex-direction: column; gap: 4px; }

        .model-option-card {
            width: 100%; background: transparent; border: 1px solid transparent; color: #f4f4f5;
            padding: 10px 12px; border-radius: 12px; cursor: pointer; text-align: left;
            display: flex; flex-direction: column; gap: 3px;
        }
        .model-option-card:hover { background: rgba(255, 255, 255, 0.08); }
        .model-option-card.selected { background: rgba(255, 255, 255, 0.11); border-color: rgba(255, 255, 255, 0.25); }
        .model-opt-top { display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 700; color: #ffffff; }
        .model-opt-desc { font-size: 11.5px; color: var(--text-muted); }

        .chat-menu-option {
            width: 100%; background: transparent; border: none; color: #f4f4f5;
            padding: 9px 11px; border-radius: 10px; font-size: 12.5px; font-weight: 500;
            display: flex; align-items: center; gap: 10px; cursor: pointer; text-align: left;
        }
        .chat-menu-option:hover { background: rgba(255, 255, 255, 0.1); color: #ffffff; }
        .chat-menu-divider { height: 1px; background: rgba(255, 255, 255, 0.12); margin: 3px 6px; }

        .sidebar-footer { font-size: 11px; color: var(--text-muted); display: flex; flex-direction: column; gap: 7px; margin-top: auto; padding-top: 10px; border-top: 1px solid var(--border-color); }
        .user-profile-card { background: rgba(255,255,255,0.04); border: 1px solid var(--border-color); border-radius: 14px; padding: 9px 11px; }
        .footer-info { display: flex; align-items: center; justify-content: space-between; width: 100%; padding: 0 2px; }
        .status-dot { width: 6px; height: 6px; background: #34d399; border-radius: 50%; }

        .btn-google-login {
            background: rgba(255, 255, 255, 0.06); border: 1px solid rgba(255, 255, 255, 0.2);
            color: #ffffff; padding: 9px 10px; border-radius: 12px; font-size: 12px; font-weight: 600;
            text-decoration: none; display: flex; align-items: center; justify-content: center; gap: 7px;
        }
        .btn-google-login:hover { background: rgba(255, 255, 255, 0.12); }

        .btn-admin-panel {
            background: rgba(255, 255, 255, 0.09); border: 1px solid rgba(255, 255, 255, 0.26);
            color: #ffffff; padding: 8px 10px; border-radius: 12px; font-size: 11.5px; font-weight: 700;
            cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 6px;
            width: 100%; margin-bottom: 6px;
        }
        .btn-admin-panel:hover { background: rgba(255, 255, 255, 0.16); }

        .status-badge { padding: 2px 7px; border-radius: 999px; font-size: 9.5px; font-weight: 800; text-transform: uppercase; display: inline-block; }
        .badge-vip, .badge-admin { background: #e8eaed; color: #111318; }
        .badge-free { background: rgba(255, 255, 255, 0.1); color: #e8eaed; border: 1px solid rgba(255, 255, 255, 0.2); }
        .badge-banned { background: #27272a; color: #ffffff; border: 1px solid #ffffff; }
        .badge-open { background: #e8eaed; color: #111318; }
        .badge-closed { background: rgba(255, 255, 255, 0.08); color: #9aa0a6; border: 1px solid rgba(255, 255, 255, 0.16); }

        #ticket-circle-btn {
            position: fixed; right: 18px; bottom: 20px; z-index: 65;
            width: 46px; height: 46px; border-radius: 50%;
            background: rgba(27, 28, 34, 0.95); border: 1px solid rgba(255, 255, 255, 0.26);
            color: #ffffff; display: inline-flex; align-items: center; justify-content: center;
            cursor: pointer; box-shadow: 0 10px 26px rgba(0, 0, 0, 0.65);
            transition: transform 0.18s, border-color 0.18s, right 0.24s ease;
        }
        #ticket-circle-btn:hover { transform: scale(1.06); border-color: #ffffff; }
        body.ticket-window-open #ticket-circle-btn { right: 398px; }

        #ticket-circle-red-dot {
            position: absolute; top: -1px; right: -1px; min-width: 15px; height: 15px;
            padding: 0 3px; border-radius: 999px; background: #ef4444; color: #ffffff;
            font-size: 9px; font-weight: 800; border: 2px solid #0d0e11;
            display: none; align-items: center; justify-content: center;
        }
        #ticket-circle-red-dot.visible { display: inline-flex; }

        #ticket-floating-window {
            display: none; flex: 0 0 380px; width: 380px; max-width: 100vw;
            height: 100dvh; background: rgba(17, 18, 22, 0.97); backdrop-filter: blur(18px);
            border-left: 1px solid var(--border-color); flex-direction: column; z-index: 60;
        }
        body.ticket-window-open #ticket-floating-window { display: flex; }

        .tfw-header {
            padding: 12px 14px; border-bottom: 1px solid var(--border-color);
            background: rgba(21, 22, 27, 0.95); display: flex; align-items: center;
            justify-content: space-between; gap: 8px;
        }
        .tfw-title { font-size: 13.5px; font-weight: 800; color: #ffffff; display: flex; align-items: center; gap: 7px; }
        .tfw-subtitle { font-size: 11px; color: var(--text-muted); margin-top: 2px; }

        .tfw-toolbar {
            padding: 8px 14px; border-bottom: 1px solid var(--border-color);
            background: rgba(255, 255, 255, 0.025); display: flex; align-items: center;
            justify-content: space-between; gap: 6px; flex-wrap: wrap;
        }
        .tfw-select {
            background: #1a1b20; border: 1px solid var(--border-color); color: #ffffff;
            padding: 5px 8px; border-radius: 9px; font-size: 11px; outline: none; max-width: 165px;
        }
        .tfw-new-btn {
            background: rgba(255, 255, 255, 0.08); border: 1px solid rgba(255, 255, 255, 0.24);
            color: #ffffff; padding: 5px 9px; border-radius: 9px; font-size: 11px; font-weight: 700; cursor: pointer;
        }

        .drawer-close-btn {
            background: rgba(255, 255, 255, 0.05); border: 1px solid var(--border-color);
            color: #e4e4e7; width: 30px; height: 30px; border-radius: 9px; cursor: pointer;
            display: flex; align-items: center; justify-content: center; font-size: 14px;
        }

        .tfw-body {
            flex: 1; overflow-y: auto; padding: 12px 14px;
            display: flex; flex-direction: column; gap: 8px;
        }

        .tg-bubble {
            background: rgba(255, 255, 255, 0.05); border: 1px solid var(--border-color);
            border-radius: 14px; padding: 9px 11px; font-size: 12.5px; line-height: 1.45;
            color: #f4f4f5; max-width: 92%;
        }
        .tg-bubble.mine { align-self: flex-end; background: rgba(255, 255, 255, 0.13); border-color: rgba(255, 255, 255, 0.26); }
        .tg-bubble.bot { align-self: flex-start; background: rgba(255, 255, 255, 0.03); border-style: dashed; color: #d4d4d8; }
        .tg-bubble.admin { align-self: flex-start; background: rgba(239, 68, 68, 0.12); border-color: rgba(239, 68, 68, 0.45); }
        .tg-meta { font-size: 10px; color: var(--text-muted); margin-bottom: 3px; word-break: break-all; }

        .tfw-footer {
            padding: 10px 12px 14px 12px; border-top: 1px solid var(--border-color);
            background: rgba(20, 21, 26, 0.96);
        }
        .tfw-spam-hint { font-size: 10.5px; color: #f87171; margin-bottom: 6px; display: none; }

        #admin-modal, #ticket-detail-modal, #toast-container {
            display: none; position: fixed; inset: 0;
            background: rgba(0, 0, 0, 0.82); backdrop-filter: blur(10px); z-index: 100;
            align-items: center; justify-content: center; padding: 14px;
        }
        #ticket-detail-modal { z-index: 120; }
        #toast-container { z-index: 9999; pointer-events: none; justify-content: flex-end; align-items: flex-end; padding: 20px; background: transparent; backdrop-filter: none; }
        .toast {
            background: #1d1e24; border: 1px solid rgba(255, 255, 255, 0.24); color: #ffffff;
            padding: 11px 16px; border-radius: 12px; font-size: 12.5px;
            box-shadow: 0 12px 35px rgba(0,0,0,0.75); pointer-events: auto;
        }
        #admin-modal.active, #ticket-detail-modal.active, #toast-container.active { display: flex; }

        .admin-box {
            background: #121317; border: 1px solid rgba(255, 255, 255, 0.18); border-radius: 22px;
            width: 100%; max-width: 960px; height: 84dvh; display: flex; flex-direction: column; overflow: hidden;
            box-shadow: 0 24px 80px rgba(0, 0, 0, 0.9);
        }
        .admin-header {
            padding: 15px 20px; border-bottom: 1px solid var(--border-color);
            display: flex; justify-content: space-between; align-items: center; background: #17181d;
        }
        .admin-header h3 { font-size: 15px; color: #ffffff; font-weight: 800; }
        .admin-close { background: rgba(255,255,255,0.05); border: 1px solid var(--border-color); color: var(--text-muted); font-size: 20px; cursor: pointer; line-height: 1; width: 32px; height: 32px; border-radius: 10px; display: inline-flex; align-items: center; justify-content: center; }
        .admin-stats-strip {
            display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px;
            padding: 10px 18px; background: #141519; border-bottom: 1px solid var(--border-color);
        }
        .admin-stat-card {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color);
            border-radius: 14px; padding: 9px 12px; display: flex; flex-direction: column; gap: 2px;
        }
        .admin-stat-label { font-size: 10.5px; color: var(--text-muted); font-weight: 600; }
        .admin-stat-val { font-size: 16px; font-weight: 800; color: #ffffff; }
        .admin-nav-tabs, .admin-filters {
            display: flex; gap: 6px; padding: 10px 18px; background: #111216;
            border-bottom: 1px solid var(--border-color); flex-wrap: wrap; align-items: center; justify-content: space-between;
        }
        .admin-nav-left, .admin-filters-left, .admin-filters-right { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
        .admin-search-input {
            background: rgba(255, 255, 255, 0.05); border: 1px solid var(--border-color);
            color: #ffffff; padding: 6px 12px; border-radius: 999px; font-size: 12px; outline: none; min-width: 210px;
        }
        .tab-btn, .filter-btn {
            background: rgba(255, 255, 255, 0.04); border: 1px solid var(--border-color); color: var(--text-muted);
            padding: 6px 12px; border-radius: 999px; font-size: 11.5px; font-weight: 600; cursor: pointer;
            display: inline-flex; align-items: center; gap: 6px;
        }
        .tab-btn.active { background: #e8eaed; color: #111318; border-color: #e8eaed; font-weight: 700; }
        .filter-btn.active { background: rgba(255, 255, 255, 0.16); border-color: #ffffff; color: #ffffff; }
        .admin-content { padding: 16px 18px; overflow-y: auto; flex: 1; }
        .admin-table-wrap { border: 1px solid var(--border-color); border-radius: 16px; overflow-x: auto; background: rgba(255,255,255,0.015); }
        .admin-table { width: 100%; border-collapse: collapse; font-size: 12px; }
        .admin-table th, .admin-table td { padding: 11px 12px; text-align: left; border-bottom: 1px solid var(--border-color); color: #f4f4f5; vertical-align: middle; }
        .admin-table th { color: var(--text-muted); font-weight: 700; background: rgba(255,255,255,0.04); font-size: 11px; text-transform: uppercase; }
        .admin-table select { background: #1b1c22; border: 1px solid var(--border-strong); color: #ffffff; padding: 6px 10px; border-radius: 9px; font-size: 11.5px; }
        .ticket-card {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color);
            border-radius: 14px; padding: 12px 14px; margin-bottom: 9px; display: flex; flex-direction: column; gap: 7px; cursor: pointer;
        }
        .ticket-card.has-unread { border-color: #ef4444; background: rgba(239, 68, 68, 0.1); }
        .ticket-header { display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: var(--text-muted); gap: 8px; flex-wrap: wrap; }
        .ticket-msg { font-size: 12.5px; color: #f4f4f5; line-height: 1.45; background: rgba(0,0,0,0.4); padding: 8px 10px; border-radius: 10px; }
        .ticket-thread { display: flex; flex-direction: column; gap: 8px; margin-bottom: 14px; }
        .ticket-bubble { background: rgba(255, 255, 255, 0.04); border: 1px solid var(--border-color); border-radius: 12px; padding: 9px 12px; font-size: 12.5px; }
        .ticket-bubble.admin-msg { border-color: rgba(239, 68, 68, 0.45); background: rgba(239, 68, 68, 0.12); }
        .ticket-bubble-meta { font-size: 10.5px; color: var(--text-muted); margin-bottom: 4px; display: flex; justify-content: space-between; }

        #main {
            flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; position: relative;
            height: 100dvh; overflow: hidden; z-index: 1; background-color: #0e0f13;
        }
        #main::before {
            content: ''; position: absolute; inset: 0;
            background-image: var(--touch-bg-image);
            background-size: cover; background-position: center; background-repeat: no-repeat;
            opacity: 0.24; pointer-events: none; z-index: 0;
        }
        #main::after {
            content: ''; position: absolute; inset: 0;
            background: linear-gradient(180deg, rgba(14, 15, 19, 0.72) 0%, rgba(14, 15, 19, 0.64) 55%, rgba(14, 15, 19, 0.86) 100%);
            pointer-events: none; z-index: 0;
        }

        #chat-header {
            min-height: 60px;
            display: flex; align-items: center; justify-content: space-between; gap: 10px;
            padding: 10px 22px; background: rgba(14, 15, 19, 0.65); backdrop-filter: blur(14px); z-index: 10;
        }
        .header-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
        .header-right { display: flex; align-items: center; gap: 8px; }
        .menu-toggle {
            background: rgba(255, 255, 255, 0.05); border: 1px solid transparent;
            color: #e8eaed; border-radius: 50%; width: 36px; height: 36px; cursor: pointer;
            display: flex; align-items: center; justify-content: center; flex-shrink: 0;
        }
        .menu-toggle:hover { background: rgba(255, 255, 255, 0.11); color: #ffffff; }
        #chat-header h3 { font-size: 15px; font-weight: 600; color: #e8eaed; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 340px; }

        .model-selector-btn {
            background: rgba(255, 255, 255, 0.07); border: 1px solid var(--border-color);
            color: #e8eaed; padding: 6px 13px; border-radius: 999px; font-size: 12px; font-weight: 700;
            display: inline-flex; align-items: center; gap: 6px; cursor: pointer; white-space: nowrap;
        }
        .model-selector-btn:hover { background: rgba(255, 255, 255, 0.13); border-color: var(--border-strong); }

        #chat-container {
            flex: 1; overflow-y: auto; padding: 24px 24px 165px 24px;
            display: flex; flex-direction: column; gap: 22px; max-width: 840px; width: 100%; margin: 0 auto; z-index: 2;
        }

        .welcome-dashboard { display: flex; flex-direction: column; gap: 20px; width: 100%; margin: auto 0; padding: 12px 0; }
        .hero-greeting h1 {
            font-size: 32px; font-weight: 700; line-height: 1.2; letter-spacing: -0.02em;
            background: linear-gradient(90deg, #ffffff 0%, #d1d5db 55%, #93c5fd 100%);
            -webkit-background-clip: text; -webkit-text-fill-color: transparent;
            margin-bottom: 6px;
        }
        .hero-greeting p { font-size: 14.5px; color: var(--text-muted); line-height: 1.5; }

        .quick-prompts-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }
        .quick-prompt-card {
            background: var(--surface-card); backdrop-filter: blur(12px);
            border: 1px solid var(--border-color); border-radius: 18px; padding: 16px 18px;
            text-align: left; cursor: pointer; transition: all 0.18s;
            color: #f5f6f8; display: flex; flex-direction: column; gap: 5px;
        }
        .quick-prompt-card:hover { background: rgba(34, 36, 44, 0.92); border-color: var(--border-strong); transform: translateY(-1px); }
        .quick-prompt-card strong { font-size: 13.5px; font-weight: 700; color: #ffffff; }
        .quick-prompt-card span { font-size: 12px; color: var(--text-muted); line-height: 1.35; }

        .msg-row { display: flex; flex-direction: column; width: 100%; }
        .msg-row.user-row { align-items: flex-end; }
        .msg-row.bot-row { align-items: flex-start; }

        .think-timer { font-size: 11px; color: var(--text-muted); margin-bottom: 5px; padding-left: 4px; font-variant-numeric: tabular-nums; }

        .msg-user {
            background: var(--user-msg-bg); color: #ffffff; border: 1px solid rgba(255, 255, 255, 0.14);
            border-radius: 20px 20px 6px 20px; padding: 11px 16px; font-size: 14px; line-height: 1.55;
            max-width: 78%; word-break: break-word;
        }
        .msg-bot {
            background: var(--bot-msg-bg); backdrop-filter: blur(12px); border: 1px solid var(--border-color);
            color: #f1f3f4; border-radius: 8px 20px 20px 20px; padding: 18px 22px;
            font-size: 14.5px; line-height: 1.68; width: 100%; max-width: 780px; word-break: break-word;
        }

        .grounding-panel {
            margin-top: 12px; padding-top: 10px;
            border-top: 1px solid rgba(255, 255, 255, 0.12);
            display: flex; flex-direction: column; gap: 7px;
        }
        .grounding-badge-row {
            display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
            font-size: 11px; color: var(--text-muted);
        }
        .grounding-pill {
            display: inline-flex; align-items: center; gap: 5px;
            padding: 3px 9px; border-radius: 999px; font-weight: 700;
            background: rgba(147, 197, 253, 0.12); color: #93c5fd;
            border: 1px solid rgba(147, 197, 253, 0.28);
        }
        .grounding-pill.knowledge-only {
            background: rgba(255, 255, 255, 0.05); color: #cbd5e1;
            border-color: rgba(255, 255, 255, 0.14);
        }
        .grounding-sources-list {
            display: flex; flex-wrap: wrap; gap: 6px;
        }
        .grounding-source-link {
            display: inline-flex; align-items: center; gap: 6px; max-width: 100%;
            background: rgba(255, 255, 255, 0.04); border: 1px solid rgba(255, 255, 255, 0.14);
            color: #e8eaed; text-decoration: none; border-radius: 10px;
            padding: 5px 10px; font-size: 11.5px; line-height: 1.25;
        }
        .grounding-source-link:hover {
            background: rgba(255, 255, 255, 0.1); border-color: rgba(147, 197, 253, 0.45);
        }
        .grounding-source-title {
            overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 260px;
        }
        .grounding-source-date {
            font-size: 10.5px; color: var(--text-muted); flex-shrink: 0;
        }

        .msg-bot h1 { font-size: 21px; font-weight: 800; color: #ffffff; margin: 16px 0 8px 0; line-height: 1.3; letter-spacing: -0.01em; }
        .msg-bot h2 { font-size: 17.5px; font-weight: 700; color: #ffffff; margin: 16px 0 8px 0; line-height: 1.35; }
        .msg-bot h3 { font-size: 15px; font-weight: 700; color: #e8eaed; margin: 12px 0 6px 0; line-height: 1.4; }
        .msg-bot h1:first-child, .msg-bot h2:first-child, .msg-bot h3:first-child { margin-top: 0; }
        .msg-bot p { margin-bottom: 10px; }
        .msg-bot p:last-child { margin-bottom: 0; }
        .msg-bot ul, .msg-bot ol { margin: 6px 0 12px 22px; }
        .msg-bot li { margin-bottom: 5px; padding-left: 2px; }
        .msg-bot li > p { margin-bottom: 4px; }
        .msg-bot blockquote {
            margin: 12px 0; padding: 10px 14px;
            border-left: 3px solid rgba(147, 197, 253, 0.7);
            background: rgba(255, 255, 255, 0.035); border-radius: 0 12px 12px 0;
            color: #d8dee9;
        }
        .msg-bot hr {
            border: none; height: 1px; background: rgba(255, 255, 255, 0.14);
            margin: 16px 0;
        }
        .msg-bot a {
            color: #93c5fd; text-decoration: underline; text-underline-offset: 2px;
        }
        .msg-bot a:hover { color: #bfdbfe; }
        .msg-bot code {
            background: rgba(255, 255, 255, 0.1); padding: 2px 6px; border-radius: 6px;
            font-family: 'JetBrains Mono', monospace; font-size: 12.5px; color: #ffffff;
        }
        .msg-bot pre {
            background: rgba(10, 11, 14, 0.94); padding: 14px 16px; border-radius: 14px;
            overflow-x: auto; margin: 12px 0; border: 1px solid rgba(255,255,255,0.14); position: relative;
        }
        .msg-bot pre code { background: transparent; padding: 0; color: #f4f4f5; font-size: 12.5px; line-height: 1.55; }
        .msg-bot img {
            display: block;
            max-width: 100%;
            height: auto;
            border-radius: 14px;
            margin: 10px 0;
            border: 1px solid var(--border-color);
        }

        .bot-actions-bar { display: flex; gap: 6px; margin-top: 8px; padding-left: 2px; flex-wrap: wrap; }
        .bot-quick-btn {
            background: rgba(255, 255, 255, 0.04); border: 1px solid var(--border-color);
            color: var(--text-muted); border-radius: 999px; padding: 4px 10px;
            font-size: 11px; font-weight: 600; cursor: pointer; transition: all 0.15s;
        }
        .bot-quick-btn:hover, .bot-quick-btn.active-vote { background: rgba(255, 255, 255, 0.14); color: #ffffff; border-color: var(--border-strong); }

        .txt-green { color: #6ee7b7; font-weight: 700; }
        .txt-blue { color: #93c5fd; font-weight: 700; }
        .txt-purple { color: #d8b4fe; font-weight: 800; }
        .txt-gold { color: #fcd34d; font-weight: 700; }

        .table-block {
            width: 100%; margin: 14px 0; border-radius: 14px;
            border: 1px solid rgba(255, 255, 255, 0.15); background: rgba(13, 14, 18, 0.92);
            overflow: hidden;
        }
        .table-toolbar {
            display: flex; align-items: center; justify-content: space-between; gap: 8px;
            padding: 7px 12px; background: rgba(255, 255, 255, 0.04);
            border-bottom: 1px solid rgba(255, 255, 255, 0.1);
        }
        .table-toolbar-label { font-size: 11px; font-weight: 700; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.5px; }
        .table-toolbar-actions { display: flex; gap: 6px; }
        .table-mini-btn {
            background: rgba(255, 255, 255, 0.06); border: 1px solid rgba(255, 255, 255, 0.16);
            color: #e8eaed; border-radius: 8px; padding: 3px 9px; font-size: 11px; font-weight: 600;
            cursor: pointer; transition: all 0.15s;
        }
        .table-mini-btn:hover { background: rgba(255, 255, 255, 0.14); color: #ffffff; }
        .table-wrap { width: 100%; overflow-x: auto; }
        .msg-bot table { width: 100%; border-collapse: collapse; font-size: 13px; background: transparent; }
        .msg-bot th {
            background: rgba(255, 255, 255, 0.07); color: #ffffff; font-weight: 700;
            text-align: left; padding: 10px 13px; border-bottom: 1px solid rgba(255, 255, 255, 0.16);
            white-space: nowrap;
        }
        .msg-bot td {
            padding: 9px 13px; border-bottom: 1px solid rgba(255, 255, 255, 0.08);
            color: #e4e4e7; vertical-align: top; min-width: 110px;
        }
        .msg-bot tbody tr:hover td { background: rgba(255, 255, 255, 0.035); }
        .msg-bot tbody tr:last-child td { border-bottom: none; }

        .chat-image-thumb { max-width: 100%; max-height: 260px; border-radius: 14px; display: block; margin-bottom: 8px; border: 1px solid rgba(255,255,255,0.18); object-fit: cover; }
        .copy-code-btn {
            position: absolute; top: 8px; right: 8px; background: rgba(255,255,255,0.1);
            border: 1px solid rgba(255,255,255,0.18); color: #ffffff; font-size: 10.5px; font-weight: 600;
            padding: 4px 9px; border-radius: 8px; cursor: pointer;
        }
        .file-preview-tag { display: inline-flex; align-items: center; gap: 6px; background: rgba(255, 255, 255, 0.1); padding: 4px 10px; border-radius: 999px; font-size: 11px; margin-bottom: 6px; color: #ffffff; }

        .loader-box {
            display: flex; align-items: center; gap: 10px; background: var(--bot-msg-bg); backdrop-filter: blur(12px);
            border: 1px solid var(--border-color); border-radius: 999px; padding: 9px 16px; font-size: 12.5px; color: #e4e4e7;
        }
        .spinner { width: 14px; height: 14px; border: 2px solid rgba(255,255,255,0.2); border-top-color: #ffffff; border-radius: 50%; animation: spin 0.75s linear infinite; }
        @keyframes spin { to { transform: rotate(360deg); } }

        #input-wrapper {
            position: absolute; bottom: 0; left: 0; right: 0;
            padding: 10px 24px 18px 24px; padding-bottom: calc(18px + env(safe-area-inset-bottom));
            background: linear-gradient(180deg, rgba(14, 15, 19, 0) 0%, rgba(14, 15, 19, 0.9) 78%);
            z-index: 20;
        }
        .input-area-max { max-width: 840px; margin: 0 auto; display: flex; flex-direction: column; gap: 8px; }

        #input-container {
            background: var(--surface-pill); backdrop-filter: blur(18px);
            border: 1px solid rgba(255, 255, 255, 0.16); border-radius: 26px;
            padding: 10px 14px; display: flex; flex-direction: column; gap: 8px;
            box-shadow: 0 12px 36px rgba(0, 0, 0, 0.55);
        }
        #input-container:focus-within { border-color: rgba(255, 255, 255, 0.34); }
        #file-info-bar { display: none; align-items: center; justify-content: space-between; background: rgba(255, 255, 255, 0.07); padding: 5px 12px; border-radius: 999px; font-size: 11.5px; color: #ffffff; }
        #file-info-bar button { background: none; border: none; color: #ffffff; cursor: pointer; font-size: 13px; }

        .input-top-row { display: flex; align-items: center; width: 100%; }
        #prompt-input { flex: 1; background: transparent; border: none; color: #ffffff; font-size: 14.5px; outline: none; min-width: 0; padding: 4px 6px; }
        #prompt-input::placeholder { color: var(--text-muted); }

        .input-bottom-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
        .input-tools-left, .input-tools-right { display: flex; align-items: center; gap: 6px; }

        .mini-btn {
            background: rgba(255, 255, 255, 0.05); border: 1px solid transparent; color: #d4d4d8;
            height: 33px; padding: 0 10px; border-radius: 999px; cursor: pointer;
            display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; font-weight: 600; flex-shrink: 0;
        }
        .mini-btn:hover { background: rgba(255, 255, 255, 0.12); color: #ffffff; }
        .mini-btn.recording { background: rgba(239, 68, 68, 0.22); border-color: #ef4444; color: #ffffff; }

        .mode-select {
            background: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.12);
            color: #e8eaed; height: 33px; padding: 0 10px; border-radius: 999px;
            font-size: 11.5px; font-weight: 600; outline: none; cursor: pointer;
        }
        .mode-select option { background: #1a1b20; color: #ffffff; }

        .btn-action {
            background: #e8eaed; color: #111318; border: none; border-radius: 999px;
            padding: 8px 16px; font-size: 12.5px; font-weight: 800; cursor: pointer; flex-shrink: 0;
            display: inline-flex; align-items: center; justify-content: center; min-width: 92px;
        }
        .btn-action:hover:not(:disabled) { background: #ffffff; }
        .btn-action:disabled { opacity: 0.48; cursor: not-allowed; }
        .btn-action.cancel-mode { background: rgba(255, 255, 255, 0.14); border: 1px solid var(--border-strong); color: #ffffff; }

        @media (max-width: 1024px) {
            #sidebar { position: fixed; top: 0; left: 0; margin-left: 0 !important; transform: translateX(-100%); }
            #sidebar.mobile-open { transform: translateX(0); }
            #chat-container { padding: 18px 18px 175px 18px; }
            .admin-stats-strip { grid-template-columns: repeat(2, 1fr); }
            #ticket-floating-window { position: fixed; right: 0; top: 0; width: 360px; max-width: 92vw; z-index: 80; }
            body.ticket-window-open #ticket-circle-btn { right: 374px; }
        }

        @media (max-width: 640px) {
            #chat-header { padding: 8px 12px; }
            #chat-header h3 { font-size: 13.5px; max-width: 150px; }
            #chat-container { padding: 14px 14px 185px 14px; gap: 14px; }
            #input-wrapper { padding: 8px 12px 14px 12px; padding-bottom: calc(14px + env(safe-area-inset-bottom)); }
            .hero-greeting h1 { font-size: 24px; }
            .quick-prompts-grid { grid-template-columns: 1fr; }
            .btn-action { min-width: 78px; padding: 8px 12px; font-size: 12px; }
            .msg-user { max-width: 92%; font-size: 13.5px; }
            .msg-bot { max-width: 100%; padding: 14px 15px; font-size: 13.5px; }
            #ticket-circle-btn { right: 12px; bottom: 16px; width: 42px; height: 42px; }
            body.ticket-window-open #ticket-circle-btn { right: calc(100vw - 56px); }
            #ticket-floating-window { width: 100vw; max-width: 100vw; }
            .admin-search-input { min-width: 100%; }
        }
    </style>
</head>
<body class="__BODY_ROLE_CLASS__">
    <div id="sidebar-overlay" onclick="toggleSidebar()"></div>
    <div id="toast-container"><div class="toast" id="toast-msg">Готово</div></div>

    <div id="model-menu-popover" onclick="event.stopPropagation()">
        <button type="button" class="model-option-card" id="mopt-fast" onclick="selectModelVersion('fast'); closeModelPopover();">
            <div class="model-opt-top">
                <span>Gemini 3.5 Flash-Lite</span>
                <span id="mopt-check-fast" style="font-size:11px; color:#6ee7b7;">Выбрана</span>
            </div>
            <div class="model-opt-desc">Быстрые повседневные задачи и ответы</div>
        </button>
        <button type="button" class="model-option-card" id="mopt-pro" onclick="selectModelVersion('pro'); closeModelPopover();">
            <div class="model-opt-top">
                <span>Gemini 3.8 Flash</span>
                <span id="mopt-check-pro" style="font-size:11px; color:#6ee7b7; display:none;">Выбрана</span>
            </div>
            <div class="model-opt-desc">Сложные задачи, анализ и код</div>
        </button>
    </div>

    <div id="chat-action-popover" onclick="event.stopPropagation()">
        <button type="button" class="chat-menu-option" onclick="menuExportChat()">
            <span>⬇</span><span>Экспорт переписки (.txt)</span>
        </button>
        <button type="button" class="chat-menu-option" onclick="menuShareChat()">
            <span>⤴</span><span>Скопировать чат</span>
        </button>
        <button type="button" class="chat-menu-option" onclick="menuTogglePinChat()">
            <span>📌</span><span id="cmenu-pin-label">Закрепить</span>
        </button>
        <button type="button" class="chat-menu-option" onclick="menuRenameChat()">
            <span>✎</span><span>Переименовать</span>
        </button>
        <button type="button" class="chat-menu-option" onclick="menuToggleUnreadChat()">
            <span>💬</span><span id="cmenu-unread-label">Отметить непрочитанным</span>
        </button>
        <button type="button" class="chat-menu-option" onclick="menuClearChat()">
            <span>↺</span><span>Очистить чат</span>
        </button>
        <div class="chat-menu-divider"></div>
        <button type="button" class="chat-menu-option" id="cmenu-delete" onclick="menuDeleteChat()">
            <span>🗑</span><span>Удалить</span>
        </button>
    </div>

    <button type="button" id="ticket-circle-btn" onclick="toggleTicketFloatingWindow()" title="Поддержка">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1">
            <path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/>
        </svg>
        <span id="ticket-circle-red-dot"></span>
    </button>

    ADMIN_MODALS_BLOCK

    <div id="sidebar">
        <div class="brand">
            <div class="brand-left">
                <svg class="brand-logo-svg" viewBox="0 0 100 100" fill="none" xmlns="http://www.w3.org/2000/svg">
                    <path d="M50 8 L88 35 L50 92 L12 35 Z" stroke="#ffffff" stroke-width="4.5" fill="rgba(255,255,255,0.08)" />
                    <path d="M12 35 L88 35 M50 8 L30 35 M50 8 L70 35 M50 92 L30 35 M50 92 L70 35" stroke="#ffffff" stroke-width="2.2" opacity="0.8" />
                </svg>
                <h2>Rubinov AI</h2>
            </div>
        </div>

        <button type="button" class="btn-new-chat" onclick="createNewChat()">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><path d="M12 5v14M5 12h14"/></svg>
            Новый чат
        </button>

        <div class="sidebar-search-box">
            <input type="text" class="sidebar-search-input" id="sidebar-chat-search" oninput="renderChats()" placeholder="Поиск по чатам..." />
        </div>

        <div class="chats-header"><span>История чатов (<span id="chat-count">1</span>)</span></div>
        <div id="chats-list"></div>

        <div class="sidebar-footer">
            USER_AUTH_BLOCK
            <div class="footer-info">
                <div style="display:flex; align-items:center; gap:6px;"><span class="status-dot"></span><span id="sidebar-model-label">Gemini 3.5 Flash-Lite</span></div>
            </div>
        </div>
    </div>

    <div id="main">
        <div id="chat-header">
            <div class="header-left">
                <button type="button" class="menu-toggle" onclick="toggleSidebar()" title="Меню">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 12h18M3 6h18M3 18h18"/></svg>
                </button>
                <h3 id="current-chat-title">Новый чат</h3>
            </div>
            <div class="header-right">
                <button type="button" class="model-selector-btn" id="active-model-badge" onclick="event.stopPropagation(); openModelPopover(this)">
                    <span>Gemini 3.5 Flash-Lite</span>
                    <span style="font-size:10px; opacity:0.75;">▾</span>
                </button>
            </div>
        </div>

        <div id="chat-container">
            <div class="welcome-dashboard" id="welcome-dashboard">
                <div class="hero-greeting">
                    <h1>Чем я могу помочь сегодня?</h1>
                    <p>Пишите вопросы, анализируйте задачи, генерируйте код и изображения в едином пространстве Rubinov AI.</p>
                </div>
                <div class="quick-prompts-grid">
                    <button type="button" class="quick-prompt-card" onclick="useQuickPrompt('Объясни сложное простыми словами: как работают нейросети и трансформеры?')">
                        <strong>Объяснить тему</strong>
                        <span>Разбор сложного простыми словами с примерами</span>
                    </button>
                    <button type="button" class="quick-prompt-card" onclick="useQuickPrompt('Напиши чистый скрипт на Python с пояснениями и обработкой ошибок')">
                        <strong>Написать код</strong>
                        <span>Структурированный код с комментариями и рисками</span>
                    </button>
                    <button type="button" class="quick-prompt-card" onclick="useQuickPrompt('Сравни плюсы и минусы монолита и микросервисов в таблице')">
                        <strong>Сравнить в таблице</strong>
                        <span>Наглядное сопоставление параметров и решений</span>
                    </button>
                    <button type="button" class="quick-prompt-card" onclick="useQuickPrompt('Нарисуй футуристичный город будущего в закатном свете, детальный арт')">
                        <strong>Сгенерировать арт</strong>
                        <span>Создание изображения по текстовому описанию</span>
                    </button>
                </div>
            </div>
        </div>

        <div id="input-wrapper">
            <div class="input-area-max">
                <div id="file-info-bar">
                    <span id="file-name-label"></span>
                    <button type="button" onclick="clearSelectedFile()" title="Убрать файл">✕</button>
                </div>
                <div id="input-container">
                    <div class="input-top-row">
                        <input type="text" id="prompt-input" placeholder="Спросите что-нибудь или опишите задачу..." autocomplete="off" onkeydown="handleInputKeyDown(event)" />
                    </div>
                    <div class="input-bottom-row">
                        <div class="input-tools-left">
                            <input type="file" id="file-input" accept="image/png,image/jpeg,image/gif,image/webp" style="display:none" onchange="handleFileSelected(event)" />
                            <button type="button" class="mini-btn" onclick="document.getElementById('file-input').click()" title="Прикрепить изображение (до 8 МБ)">
                                <span>📎</span><span>Фото</span>
                            </button>
                            <button type="button" class="mini-btn" id="voice-btn" onclick="toggleVoiceInput()" title="Голосовой ввод">
                                <span>🎤</span><span id="voice-label">Голос</span>
                            </button>
                            <select id="mode-select" class="mode-select" onchange="selectedMode = this.value" title="Режим работы">
                                <option value="general">Обычный</option>
                                <option value="code">Код</option>
                                <option value="study">Обучение</option>
                                <option value="docs">Документы</option>
                                <option value="translate">Перевод</option>
                            </select>
                        </div>
                        <div class="input-tools-right">
                            <button type="button" class="btn-action" id="action-btn" onclick="handleActionClick()">Отправить</button>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <div id="ticket-floating-window">
        <div class="tfw-header">
            <div>
                <div class="tfw-title">
                    <span>Поддержка Rubinov AI</span>
                    <span class="red-alert-badge" id="tfw-unread-badge">0</span>
                </div>
                <div class="tfw-subtitle" id="tfw-subtitle">Обращения в поддержку</div>
            </div>
            <button type="button" class="drawer-close-btn" onclick="toggleTicketFloatingWindow()">✕</button>
        </div>

        <div class="tfw-toolbar">
            <select id="tfw-ticket-select" class="tfw-select" onchange="selectUserTicket(this.value)">
                <option value="">Загрузка...</option>
            </select>
            <button type="button" class="tfw-new-btn" onclick="startNewTicketDraft()">+ Новый тикет</button>
        </div>

        <div class="tfw-body" id="tfw-messages-body"></div>

        <div class="tfw-footer">
            <div class="tfw-spam-hint" id="tfw-spam-hint"></div>
            <form onsubmit="sendFloatingTicketMessage(event)" style="display:flex; flex-direction:column; gap:7px;">
                <select id="tfw-category-select" class="tfw-select" style="max-width:100%;">
                    <option value="Общий вопрос">Общий вопрос</option>
                    <option value="Оплата и VIP">Оплата и VIP</option>
                    <option value="Ошибка / Баг">Ошибка / Баг</option>
                    <option value="Предложение">Предложение</option>
                </select>
                <div style="display:flex; gap:6px;">
                    <input type="text" id="tfw-input" placeholder="Напишите сообщение..." style="flex:1; background:rgba(0,0,0,0.45); border:1px solid var(--border-color); color:#fff; padding:8px 11px; border-radius:11px; font-size:12px; outline:none;" />
                    <button type="submit" class="btn-action" id="tfw-send-btn" style="min-width:74px; padding:8px 11px;">Отправить</button>
                </div>
            </form>
        </div>
    </div>

    <script>
        const STORAGE_CHATS_KEY = 'rubinov_ai_chats_v5';
        const STORAGE_ACTIVE_CHAT_KEY = 'rubinov_ai_active_chat_v5';
        const STORAGE_MODEL_KEY = 'rubinov_ai_model_v6';
        const ALLOWED_IMAGE_DATA_RE = /^data:image\/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+$/i;
        const ALLOWED_SOURCE_URL_RE = /^https?:\/\//i;

        let chats = [];
        let activeChatId = null;
        const rawSavedModel = localStorage.getItem(STORAGE_MODEL_KEY) || localStorage.getItem('rubinov_ai_model_v5') || 'fast';
        let selectedModelVersion = rawSavedModel === 'pro' || rawSavedModel === '3.5' ? 'pro' : 'fast';
        let selectedMode = 'general';
        let selectedFile = null;
        let selectedFileDataUrl = null;
        let isGenerating = false;
        let abortController = null;
        let activeStreamId = null;
        let csrfToken = '';
        let popoverTargetChatId = null;
        let isAuthenticated = false;
        let currentUserStatus = 'guest';
        let currentUserEmail = '';
        let isUnlimitedAccount = false;
        let userTickets = [];
        let activeTicketId = null;
        let isDraftingNewTicket = false;
        let adminUsersCache = [];
        let adminUserFilter = 'all';
        let adminTicketsCache = [];
        let adminTicketStatusFilter = 'all';
        let adminQueueSort = 'queue';
        let activeAdminTicketDetailId = null;
        let activeAdminTicketStatus = 'open';
        let recognition = null;
        let isRecording = false;
        let lastSpokenText = '';

        function applyCsrfHeader(headers = {}) {
            const h = { ...headers };
            if (csrfToken) h['X-CSRF-Token'] = csrfToken;
            return h;
        }

        function syncCsrfFromResponse(res) {
            if (!res || !res.headers) return;
            const hdr = res.headers.get('X-CSRF-Token');
            if (hdr) csrfToken = hdr;
        }

        async function apiFetch(url, options = {}) {
            const opts = { ...options };
            const method = (opts.method || 'GET').toUpperCase();
            if (method !== 'GET' && method !== 'HEAD') {
                opts.headers = applyCsrfHeader(opts.headers || {});
            }
            const res = await fetch(url, opts);
            syncCsrfFromResponse(res);
            return res;
        }

        function showToast(msg) {
            const box = document.getElementById('toast-container');
            const el = document.getElementById('toast-msg');
            el.textContent = msg;
            box.classList.add('active');
            clearTimeout(window.__toastTimer);
            window.__toastTimer = setTimeout(() => box.classList.remove('active'), 2600);
        }

        function escapeHtml(str) {
            return String(str || '')
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;');
        }

        function applyTextColors(text) {
            return String(text || '')
                .replace(/\[green:([\s\S]*?)\]/gi, '<span class="txt-green">$1</span>')
                .replace(/\[blue:([\s\S]*?)\]/gi, '<span class="txt-blue">$1</span>')
                .replace(/\[purple:([\s\S]*?)\]/gi, '<span class="txt-purple">$1</span>')
                .replace(/\[gold:([\s\S]*?)\]/gi, '<span class="txt-gold">$1</span>');
        }

        function sanitizeRenderedHtml(rawHtml) {
            if (!window.DOMPurify) return null;

            return window.DOMPurify.sanitize(rawHtml, {
                USE_PROFILES: { html: true },
                FORBID_TAGS: [
                    'script', 'style', 'iframe', 'object', 'embed', 'form',
                    'meta', 'link', 'svg', 'math', 'base'
                ],
                FORBID_ATTR: ['style', 'srcset', 'formaction'],
                ALLOW_DATA_ATTR: false
            });
        }

        function renderMarkdownInto(bubble, text) {
            const source = applyTextColors(text || '');

            if (!window.marked || !window.DOMPurify) {
                bubble.textContent = text || '';
                return;
            }

            const rawHtml = window.marked.parse(source);
            const safeHtml = sanitizeRenderedHtml(rawHtml);
            if (safeHtml === null) {
                bubble.textContent = text || '';
                return;
            }

            bubble.innerHTML = safeHtml;
            bubble.querySelectorAll('a').forEach(link => {
                link.setAttribute('target', '_blank');
                link.setAttribute('rel', 'noopener noreferrer nofollow');
            });

            enhanceTables(bubble);
            enhanceCodeBlocks(bubble);
        }

        function buildGroundingPanel(meta) {
            if (!meta || (meta.search_used === undefined && !meta.model_label && (!meta.sources || meta.sources.length === 0))) {
                return null;
            }
            const panel = document.createElement('div');
            panel.className = 'grounding-panel';

            const badgeRow = document.createElement('div');
            badgeRow.className = 'grounding-badge-row';

            const pill = document.createElement('span');
            if (meta.search_used) {
                pill.className = 'grounding-pill';
                pill.textContent = '🌐 Веб-поиск';
            } else {
                pill.className = 'grounding-pill knowledge-only';
                pill.textContent = '🧠 База знаний модели';
            }
            badgeRow.appendChild(pill);

            if (meta.model_label) {
                const mSpan = document.createElement('span');
                mSpan.textContent = `Модель: ${meta.model_label}`;
                badgeRow.appendChild(mSpan);
            }
            panel.appendChild(badgeRow);

            const sources = Array.isArray(meta.sources) ? meta.sources.filter(s => s && ALLOWED_SOURCE_URL_RE.test(s.url || '')) : [];
            if (sources.length > 0) {
                const list = document.createElement('div');
                list.className = 'grounding-sources-list';
                sources.forEach((src, idx) => {
                    const a = document.createElement('a');
                    a.className = 'grounding-source-link';
                    a.href = src.url;
                    a.target = '_blank';
                    a.rel = 'noopener noreferrer nofollow';
                    a.title = `${src.title || src.url} — ${src.url}`;

                    const numSpan = document.createElement('span');
                    numSpan.style.fontWeight = '700';
                    numSpan.textContent = `[${idx + 1}]`;

                    const titleSpan = document.createElement('span');
                    titleSpan.className = 'grounding-source-title';
                    titleSpan.textContent = src.title || src.url;

                    a.appendChild(numSpan);
                    a.appendChild(titleSpan);

                    if (src.date) {
                        const dateSpan = document.createElement('span');
                        dateSpan.className = 'grounding-source-date';
                        dateSpan.textContent = `· ${String(src.date).slice(0, 10)}`;
                        a.appendChild(dateSpan);
                    }

                    list.appendChild(a);
                });
                panel.appendChild(list);
            }

            return panel;
        }

        function enhanceTables(container) {
            container.querySelectorAll('table').forEach((tbl, idx) => {
                if (tbl.closest('.table-block')) return;
                const block = document.createElement('div');
                block.className = 'table-block';

                const toolbar = document.createElement('div');
                toolbar.className = 'table-toolbar';

                const lbl = document.createElement('span');
                lbl.className = 'table-toolbar-label';
                lbl.textContent = `Таблица ${idx + 1}`;

                const actions = document.createElement('div');
                actions.className = 'table-toolbar-actions';

                const copyBtn = document.createElement('button');
                copyBtn.type = 'button';
                copyBtn.className = 'table-mini-btn';
                copyBtn.textContent = 'Копировать';
                copyBtn.onclick = () => copyTableToClipboard(tbl, copyBtn);

                const csvBtn = document.createElement('button');
                csvBtn.type = 'button';
                csvBtn.className = 'table-mini-btn';
                csvBtn.textContent = 'CSV';
                csvBtn.onclick = () => exportTableToCsv(tbl, idx + 1);

                actions.appendChild(copyBtn);
                actions.appendChild(csvBtn);
                toolbar.appendChild(lbl);
                toolbar.appendChild(actions);

                const wrap = document.createElement('div');
                wrap.className = 'table-wrap';
                tbl.parentNode.insertBefore(block, tbl);
                wrap.appendChild(tbl);
                block.appendChild(toolbar);
                block.appendChild(wrap);
            });
        }

        function copyTableToClipboard(tableEl, btn) {
            const rows = Array.from(tableEl.querySelectorAll('tr')).map(tr =>
                Array.from(tr.querySelectorAll('th, td')).map(cell => (cell.textContent || '').trim()).join('\t')
            );
            navigator.clipboard.writeText(rows.join('\n')).then(() => {
                const prev = btn.textContent;
                btn.textContent = 'Скопировано';
                setTimeout(() => { btn.textContent = prev; }, 1400);
            });
        }

        function exportTableToCsv(tableEl, num) {
            const rows = Array.from(tableEl.querySelectorAll('tr')).map(tr =>
                Array.from(tr.querySelectorAll('th, td')).map(cell => {
                    const txt = (cell.textContent || '').replace(/"/g, '""').trim();
                    return `"${txt}"`;
                }).join(',')
            );
            const blob = new Blob(['\uFEFF' + rows.join('\n')], { type: 'text/csv;charset=utf-8;' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `rubinov_table_${num}.csv`;
            a.click();
            URL.revokeObjectURL(url);
        }

        function enhanceCodeBlocks(container) {
            container.querySelectorAll('pre').forEach(pre => {
                if (pre.querySelector('.copy-code-btn')) return;
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'copy-code-btn';
                btn.textContent = 'Копировать';
                btn.onclick = () => {
                    const codeEl = pre.querySelector('code');
                    navigator.clipboard.writeText((codeEl ? codeEl.textContent : pre.textContent) || '').then(() => {
                        btn.textContent = 'Скопировано';
                        setTimeout(() => { btn.textContent = 'Копировать'; }, 1400);
                    });
                };
                pre.appendChild(btn);
            });
        }

        function selectModelVersion(ver) {
            selectedModelVersion = ver === 'pro' ? 'pro' : 'fast';
            localStorage.setItem(STORAGE_MODEL_KEY, selectedModelVersion);
            const label = selectedModelVersion === 'pro' ? 'Gemini 3.8 Flash' : 'Gemini 3.5 Flash-Lite';
            const badge = document.getElementById('active-model-badge');
            if (badge) badge.innerHTML = `<span>${escapeHtml(label)}</span><span style="font-size:10px; opacity:0.75;">▾</span>`;
            const sideLbl = document.getElementById('sidebar-model-label');
            if (sideLbl) sideLbl.textContent = label;
            const cFast = document.getElementById('mopt-check-fast');
            const cPro = document.getElementById('mopt-check-pro');
            const oFast = document.getElementById('mopt-fast');
            const oPro = document.getElementById('mopt-pro');
            if (cFast) cFast.style.display = selectedModelVersion === 'fast' ? 'inline' : 'none';
            if (cPro) cPro.style.display = selectedModelVersion === 'pro' ? 'inline' : 'none';
            if (oFast) oFast.classList.toggle('selected', selectedModelVersion === 'fast');
            if (oPro) oPro.classList.toggle('selected', selectedModelVersion === 'pro');
        }

        function openModelPopover(anchorEl) {
            closeChatPopover();
            const pop = document.getElementById('model-menu-popover');
            if (!pop || !anchorEl) return;
            const rect = anchorEl.getBoundingClientRect();
            pop.style.top = `${rect.bottom + 8}px`;
            pop.style.left = `${Math.max(12, Math.min(window.innerWidth - 292, rect.right - 280))}px`;
            pop.classList.add('open');
        }

        function closeModelPopover() {
            const pop = document.getElementById('model-menu-popover');
            if (pop) pop.classList.remove('open');
        }

        function toggleSidebar() {
            const sb = document.getElementById('sidebar');
            const ov = document.getElementById('sidebar-overlay');
            if (window.innerWidth <= 1024) {
                sb.classList.toggle('mobile-open');
                ov.classList.toggle('active');
            } else {
                document.body.classList.toggle('sidebar-collapsed');
            }
        }

        function saveLocalChats() {
            try {
                const compactChats = chats.slice(0, 20).map(c => ({
                    id: c.id,
                    name: c.name,
                    pinned: !!c.pinned,
                    unread: !!c.unread,
                    messages: (c.messages || []).slice(-60).map(m => ({
                        role: m.role,
                        text: m.text,
                        file_name: m.file_name || null,
                        elapsed: m.elapsed || null,
                        vote: m.vote || null,
                        meta: m.meta || null,
                    })),
                }));
                localStorage.setItem(STORAGE_CHATS_KEY, JSON.stringify(compactChats));
                if (activeChatId) localStorage.setItem(STORAGE_ACTIVE_CHAT_KEY, activeChatId);
            } catch (e) {}
        }

        function getActiveChat() {
            return chats.find(c => c.id === activeChatId) || null;
        }

        function createNewChat() {
            const newId = String(Date.now());
            const newChat = { id: newId, name: 'Новый чат', pinned: false, unread: false, messages: [] };
            chats.unshift(newChat);
            activeChatId = newId;
            saveLocalChats();
            renderChats();
            renderActiveChat();
            if (isAuthenticated) {
                apiFetch('/api/chats/create', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ id: newId, name: 'Новый чат', pinned: false }),
                }).catch(() => {});
            }
            if (window.innerWidth <= 1024) {
                document.getElementById('sidebar').classList.remove('mobile-open');
                document.getElementById('sidebar-overlay').classList.remove('active');
            }
        }

        function selectChat(id) {
            activeChatId = id;
            const ch = getActiveChat();
            if (ch && ch.unread) {
                ch.unread = false;
                if (isAuthenticated) {
                    apiFetch(`/api/chats/${encodeURIComponent(id)}/meta`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ unread: false }),
                    }).catch(() => {});
                }
            }
            saveLocalChats();
            renderChats();
            renderActiveChat();
            if (window.innerWidth <= 1024) {
                document.getElementById('sidebar').classList.remove('mobile-open');
                document.getElementById('sidebar-overlay').classList.remove('active');
            }
        }

        function renderChats() {
            const listEl = document.getElementById('chats-list');
            const countEl = document.getElementById('chat-count');
            const query = (document.getElementById('sidebar-chat-search')?.value || '').trim().toLowerCase();

            const sorted = [...chats].sort((a, b) => {
                if (!!a.pinned !== !!b.pinned) return a.pinned ? -1 : 1;
                return Number(b.id) - Number(a.id);
            });

            const filtered = query
                ? sorted.filter(c => (c.name || '').toLowerCase().includes(query) || (c.messages || []).some(m => (m.text || '').toLowerCase().includes(query)))
                : sorted;

            if (countEl) countEl.textContent = String(filtered.length);
            listEl.textContent = '';

            filtered.forEach(c => {
                const item = document.createElement('div');
                item.className = `chat-item${c.id === activeChatId ? ' active' : ''}${c.pinned ? ' pinned' : ''}`;
                item.addEventListener('click', () => selectChat(c.id));

                const titleSpan = document.createElement('span');
                titleSpan.className = 'chat-item-title';
                titleSpan.textContent = `${c.pinned ? '📌 ' : ''}${c.name || 'Новый чат'}`;
                item.appendChild(titleSpan);

                if (c.unread) {
                    const dot = document.createElement('span');
                    dot.className = 'unread-dot';
                    item.appendChild(dot);
                }

                const moreBtn = document.createElement('button');
                moreBtn.type = 'button';
                moreBtn.className = 'chat-icon-btn';
                moreBtn.title = 'Действия';
                moreBtn.textContent = '⋯';
                moreBtn.addEventListener('click', (event) => {
                    event.stopPropagation();
                    openChatPopover(event, String(c.id));
                });
                item.appendChild(moreBtn);

                listEl.appendChild(item);
            });
        }

        function openChatPopover(ev, chatId) {
            closeModelPopover();
            popoverTargetChatId = chatId;
            const ch = chats.find(c => c.id === chatId);
            const pop = document.getElementById('chat-action-popover');
            const delBtn = document.getElementById('cmenu-delete');
            const pinLbl = document.getElementById('cmenu-pin-label');
            const unreadLbl = document.getElementById('cmenu-unread-label');
            if (delBtn) delBtn.style.display = chats.length > 1 ? 'flex' : 'none';
            if (pinLbl) pinLbl.textContent = ch && ch.pinned ? 'Открепить' : 'Закрепить';
            if (unreadLbl) unreadLbl.textContent = ch && ch.unread ? 'Отметить прочитанным' : 'Отметить непрочитанным';

            const rect = ev.currentTarget.getBoundingClientRect();
            pop.style.top = `${Math.min(window.innerHeight - 250, rect.bottom + 4)}px`;
            pop.style.left = `${Math.min(window.innerWidth - 235, Math.max(12, rect.left - 170))}px`;
            pop.classList.add('open');
        }

        function closeChatPopover() {
            const pop = document.getElementById('chat-action-popover');
            if (pop) pop.classList.remove('open');
        }

        function menuExportChat() {
            const ch = chats.find(c => c.id === popoverTargetChatId);
            closeChatPopover();
            if (!ch) return;
            const lines = (ch.messages || []).map(m => `[${m.role === 'user' ? 'Пользователь' : 'Rubinov AI'}]: ${m.text || ''}`);
            const blob = new Blob([lines.join('\n\n')], { type: 'text/plain;charset=utf-8' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `${(ch.name || 'chat').replace(/[^\wа-яА-ЯёЁ_-]+/g, '_')}.txt`;
            a.click();
            URL.revokeObjectURL(url);
            showToast('Чат экспортирован');
        }

        function menuShareChat() {
            const ch = chats.find(c => c.id === popoverTargetChatId);
            closeChatPopover();
            if (!ch) return;
            const txt = (ch.messages || []).map(m => `${m.role === 'user' ? 'Вы' : 'Rubinov AI'}: ${m.text || ''}`).join('\n\n');
            navigator.clipboard.writeText(txt).then(() => showToast('Переписка скопирована'));
        }

        function menuTogglePinChat() {
            const ch = chats.find(c => c.id === popoverTargetChatId);
            closeChatPopover();
            if (!ch) return;
            ch.pinned = !ch.pinned;
            saveLocalChats();
            renderChats();
            if (isAuthenticated) {
                apiFetch(`/api/chats/${encodeURIComponent(ch.id)}/pin`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ pinned: ch.pinned }),
                }).catch(() => {});
            }
        }

        function menuRenameChat() {
            const ch = chats.find(c => c.id === popoverTargetChatId);
            closeChatPopover();
            if (!ch) return;
            const nextName = prompt('Новое название чата:', ch.name || 'Новый чат');
            if (!nextName || !nextName.trim()) return;
            ch.name = nextName.trim().slice(0, 60);
            saveLocalChats();
            renderChats();
            if (ch.id === activeChatId) {
                document.getElementById('current-chat-title').textContent = ch.name;
            }
            if (isAuthenticated) {
                apiFetch(`/api/chats/${encodeURIComponent(ch.id)}/meta`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name: ch.name }),
                }).catch(() => {});
            }
        }

        function menuToggleUnreadChat() {
            const ch = chats.find(c => c.id === popoverTargetChatId);
            closeChatPopover();
            if (!ch) return;
            ch.unread = !ch.unread;
            saveLocalChats();
            renderChats();
            if (isAuthenticated) {
                apiFetch(`/api/chats/${encodeURIComponent(ch.id)}/meta`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ unread: ch.unread }),
                }).catch(() => {});
            }
        }

        function menuClearChat() {
            const ch = chats.find(c => c.id === popoverTargetChatId);
            closeChatPopover();
            if (!ch) return;
            if (!confirm('Очистить все сообщения в этом чате?')) return;
            ch.messages = [];
            ch.name = 'Новый чат';
            ch.unread = false;
            saveLocalChats();
            renderChats();
            if (ch.id === activeChatId) renderActiveChat();
            if (isAuthenticated) {
                apiFetch(`/api/chats/${encodeURIComponent(ch.id)}/clear`, { method: 'POST' }).catch(() => {});
            }
        }

        function menuDeleteChat() {
            const targetId = popoverTargetChatId;
            closeChatPopover();
            if (chats.length <= 1) return;
            chats = chats.filter(c => c.id !== targetId);
            if (activeChatId === targetId) activeChatId = chats[0].id;
            saveLocalChats();
            renderChats();
            renderActiveChat();
            if (isAuthenticated) {
                apiFetch(`/api/chats/${encodeURIComponent(targetId)}`, { method: 'DELETE' }).catch(() => {});
            }
        }

        function renderActiveChat() {
            const container = document.getElementById('chat-container');
            const welcome = document.getElementById('welcome-dashboard');
            const titleEl = document.getElementById('current-chat-title');
            const ch = getActiveChat();

            if (titleEl) titleEl.textContent = ch ? (ch.name || 'Новый чат') : 'Новый чат';

            Array.from(container.children).forEach(el => {
                if (el.id !== 'welcome-dashboard') el.remove();
            });

            if (!ch || !ch.messages || ch.messages.length === 0) {
                if (welcome) welcome.style.display = 'flex';
                return;
            }

            if (welcome) welcome.style.display = 'none';
            ch.messages.forEach((m, idx) => appendMessageToDOM(m.role, m.text, m.file_name, m.file_data, m.elapsed, m.vote, idx, m.meta || null));
            container.scrollTop = container.scrollHeight;
        }

        function appendMessageToDOM(role, text, fileName = null, fileDataUrl = null, elapsed = null, vote = null, msgIndex = null, meta = null) {
            const container = document.getElementById('chat-container');
            const welcome = document.getElementById('welcome-dashboard');
            if (welcome) welcome.style.display = 'none';

            const row = document.createElement('div');
            row.className = `msg-row ${role === 'user' ? 'user-row' : 'bot-row'}`;

            if (role === 'user') {
                const bubble = document.createElement('div');
                bubble.className = 'msg-user';

                if (fileDataUrl && ALLOWED_IMAGE_DATA_RE.test(fileDataUrl)) {
                    const img = document.createElement('img');
                    img.className = 'chat-image-thumb';
                    img.src = fileDataUrl;
                    img.alt = fileName || 'image';
                    bubble.appendChild(img);
                } else if (fileName) {
                    const tag = document.createElement('div');
                    tag.className = 'file-preview-tag';
                    tag.textContent = `📎 ${fileName}`;
                    bubble.appendChild(tag);
                }

                if (text) {
                    const txtDiv = document.createElement('div');
                    txtDiv.textContent = text;
                    bubble.appendChild(txtDiv);
                }
                row.appendChild(bubble);
            } else {
                if (elapsed) {
                    const timerDiv = document.createElement('div');
                    timerDiv.className = 'think-timer';
                    timerDiv.textContent = `Ответ за ${elapsed} сек.`;
                    row.appendChild(timerDiv);
                }
                const bubble = document.createElement('div');
                bubble.className = 'msg-bot';
                renderMarkdownInto(bubble, text);
                const gPanel = buildGroundingPanel(meta);
                if (gPanel) bubble.appendChild(gPanel);
                row.appendChild(bubble);

                const bar = document.createElement('div');
                bar.className = 'bot-actions-bar';

                const copyBtn = document.createElement('button');
                copyBtn.type = 'button';
                copyBtn.className = 'bot-quick-btn';
                copyBtn.textContent = 'Копировать';
                copyBtn.onclick = () => navigator.clipboard.writeText(text || '').then(() => showToast('Ответ скопирован'));

                const speakBtn = document.createElement('button');
                speakBtn.type = 'button';
                speakBtn.className = 'bot-quick-btn';
                speakBtn.textContent = 'Озвучить';
                speakBtn.onclick = () => speakText(text || '');

                const upBtn = document.createElement('button');
                upBtn.type = 'button';
                upBtn.className = `bot-quick-btn${vote === 'up' ? ' active-vote' : ''}`;
                upBtn.textContent = '👍';
                upBtn.onclick = () => setMessageVote(msgIndex, 'up');

                const downBtn = document.createElement('button');
                downBtn.type = 'button';
                downBtn.className = `bot-quick-btn${vote === 'down' ? ' active-vote' : ''}`;
                downBtn.textContent = '👎';
                downBtn.onclick = () => setMessageVote(msgIndex, 'down');

                bar.appendChild(copyBtn);
                bar.appendChild(speakBtn);
                bar.appendChild(upBtn);
                bar.appendChild(downBtn);
                row.appendChild(bar);
            }

            container.appendChild(row);
            container.scrollTop = container.scrollHeight;
        }

        function setMessageVote(msgIndex, voteVal) {
            const ch = getActiveChat();
            if (!ch || msgIndex === null || !ch.messages[msgIndex]) return;
            ch.messages[msgIndex].vote = ch.messages[msgIndex].vote === voteVal ? null : voteVal;
            saveLocalChats();
            renderActiveChat();
        }

        function speakText(text) {
            if (!('speechSynthesis' in window)) {
                showToast('Озвучивание не поддерживается в этом браузере');
                return;
            }
            const clean = String(text || '').replace(/<[^>]+>/g, ' ').replace(/[#*`>_-]+/g, ' ').trim();
            if (!clean) return;
            window.speechSynthesis.cancel();
            if (lastSpokenText === clean && window.speechSynthesis.speaking) {
                lastSpokenText = '';
                return;
            }
            lastSpokenText = clean;
            const utt = new SpeechSynthesisUtterance(clean.slice(0, 1500));
            utt.lang = 'ru-RU';
            window.speechSynthesis.speak(utt);
        }

        function toggleVoiceInput() {
            const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
            if (!SR) {
                showToast('Голосовой ввод недоступен в этом браузере');
                return;
            }
            const btn = document.getElementById('voice-btn');
            const lbl = document.getElementById('voice-label');
            if (isRecording && recognition) {
                recognition.stop();
                return;
            }
            recognition = new SR();
            recognition.lang = 'ru-RU';
            recognition.interimResults = false;
            recognition.onstart = () => {
                isRecording = true;
                btn.classList.add('recording');
                lbl.textContent = 'Стоп';
            };
            recognition.onresult = (e) => {
                const transcript = e.results?.[0]?.[0]?.transcript || '';
                const inp = document.getElementById('prompt-input');
                inp.value = (inp.value ? inp.value + ' ' : '') + transcript;
                inp.focus();
            };
            recognition.onend = () => {
                isRecording = false;
                btn.classList.remove('recording');
                lbl.textContent = 'Голос';
            };
            recognition.onerror = () => {
                isRecording = false;
                btn.classList.remove('recording');
                lbl.textContent = 'Голос';
            };
            recognition.start();
        }

        function useQuickPrompt(txt) {
            const inp = document.getElementById('prompt-input');
            inp.value = txt;
            inp.focus();
            handleActionClick();
        }

        function handleInputKeyDown(e) {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                if (!isGenerating) handleActionClick();
            }
        }

        function handleFileSelected(e) {
            const f = e.target.files?.[0];
            if (!f) return;
            const allowedTypes = ['image/png', 'image/jpeg', 'image/gif', 'image/webp'];
            if (!allowedTypes.includes(f.type)) {
                showToast('Поддерживаются только PNG, JPEG, GIF и WebP');
                e.target.value = '';
                return;
            }
            if (f.size > 8 * 1024 * 1024) {
                showToast('Файл больше 8 МБ');
                e.target.value = '';
                return;
            }
            selectedFile = f;
            document.getElementById('file-name-label').textContent = `📎 ${f.name}`;
            document.getElementById('file-info-bar').style.display = 'flex';
            const reader = new FileReader();
            reader.onload = () => { selectedFileDataUrl = reader.result; };
            reader.readAsDataURL(f);
        }

        function clearSelectedFile() {
            selectedFile = null;
            selectedFileDataUrl = null;
            document.getElementById('file-input').value = '';
            document.getElementById('file-info-bar').style.display = 'none';
        }

        function handleActionClick() {
            if (isGenerating) {
                if (activeStreamId) {
                    apiFetch('/api/chat/stop', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ stream_id: activeStreamId }),
                    }).catch(() => {});
                }
                if (abortController) abortController.abort();
                return;
            }
            sendMessage();
        }

        async function sendMessage() {
            const inp = document.getElementById('prompt-input');
            const promptText = (inp.value || '').trim();
            if (!promptText && !selectedFile) return;

            if (!csrfToken) await refreshStatusOnly();

            let ch = getActiveChat();
            if (!ch) {
                createNewChat();
                ch = getActiveChat();
            }

            if (!ch.name || ch.name === 'Новый чат') {
                const candidate = promptText.split(/[.!?\n]/)[0].trim().slice(0, 45);
                if (candidate) {
                    ch.name = candidate;
                    document.getElementById('current-chat-title').textContent = ch.name;
                }
            }

            const attachedFile = selectedFile;
            const attachedFileName = attachedFile ? attachedFile.name : null;
            const attachedFileUrl = selectedFileDataUrl;

            const historySnapshot = (ch.messages || []).slice(-6).map(m => ({ role: m.role, text: m.text }));
            ch.messages.push({ role: 'user', text: promptText, file_name: attachedFileName, file_data: attachedFileUrl });
            saveLocalChats();
            renderChats();
            renderActiveChat();

            inp.value = '';
            clearSelectedFile();

            isGenerating = true;
            abortController = new AbortController();
            activeStreamId = null;
            const actionBtn = document.getElementById('action-btn');
            actionBtn.textContent = 'Стоп';
            actionBtn.classList.add('cancel-mode');

            const container = document.getElementById('chat-container');
            const startedAt = Date.now();

            const streamRow = document.createElement('div');
            streamRow.className = 'msg-row bot-row';
            streamRow.id = 'active-stream-row';

            const timerDiv = document.createElement('div');
            timerDiv.className = 'think-timer';
            timerDiv.id = 'stream-timer';
            timerDiv.textContent = 'Генерация... 0.0с';
            streamRow.appendChild(timerDiv);

            const streamBubble = document.createElement('div');
            streamBubble.className = 'msg-bot';
            streamBubble.innerHTML = `<div class="loader-box"><div class="spinner"></div><span>Подключаюсь к модели...</span></div>`;
            streamRow.appendChild(streamBubble);
            container.appendChild(streamRow);
            container.scrollTop = container.scrollHeight;

            const timerInterval = setInterval(() => {
                const el = document.getElementById('stream-timer');
                if (el) el.textContent = `Генерация... ${((Date.now() - startedAt) / 1000).toFixed(1)}с`;
            }, 100);

            let streamedText = '';
            let streamMeta = null;
            let wasAborted = false;

            try {
                const formData = new FormData();
                formData.append('prompt', promptText);
                formData.append('model_version', selectedModelVersion);
                formData.append('mode', selectedMode);
                formData.append('chat_id', ch.id);
                formData.append('history_json', JSON.stringify(historySnapshot));
                if (attachedFile) formData.append('file', attachedFile);

                const res = await apiFetch('/api/chat', {
                    method: 'POST',
                    body: formData,
                    signal: abortController.signal,
                });

                if (!res.ok) {
                    const errData = await res.json().catch(() => ({}));
                    throw new Error(errData.detail || 'Ошибка сервера');
                }

                if (!res.body) {
                    throw new Error('Поток ответа недоступен');
                }

                const reader = res.body.getReader();
                const decoder = new TextDecoder('utf-8');
                let buffer = '';

                while (true) {
                    const { value, done } = await reader.read();
                    if (done) break;
                    buffer += decoder.decode(value, { stream: true });
                    const parts = buffer.split('\n\n');
                    buffer = parts.pop() || '';

                    for (const pkt of parts) {
                        const dataLines = pkt
                            .split('\n')
                            .filter(line => line.startsWith('data:'))
                            .map(line => line.slice(5).trim());
                        if (!dataLines.length) continue;
                        const payload = JSON.parse(dataLines.join('\n'));

                        if (payload.type === 'meta') {
                            activeStreamId = payload.stream_id || null;
                            streamMeta = {
                                model_id: payload.model_id,
                                model_label: payload.model_label,
                                search_used: false,
                                sources: [],
                            };
                        } else if (payload.type === 'reset') {
                            streamedText = '';
                            streamBubble.innerHTML = `<div class="loader-box"><div class="spinner"></div><span>Переключаю ключ и повторяю запрос...</span></div>`;
                        } else if (payload.type === 'chunk') {
                            streamedText += payload.text || '';
                            renderMarkdownInto(streamBubble, streamedText);
                            container.scrollTop = container.scrollHeight;
                        } else if (payload.type === 'done') {
                            if (typeof payload.response === 'string' && payload.response.trim()) {
                                streamedText = payload.response;
                            }
                            streamMeta = {
                                model_id: payload.model_id || (streamMeta && streamMeta.model_id) || '',
                                model_label: payload.model_label || (streamMeta && streamMeta.model_label) || '',
                                search_used: !!payload.search_used,
                                sources: Array.isArray(payload.sources) ? payload.sources : [],
                            };
                        } else if (payload.type === 'aborted') {
                            wasAborted = true;
                        } else if (payload.type === 'error') {
                            throw new Error(payload.detail || 'Ошибка генерации');
                        }
                    }
                }

                const elapsed = ((Date.now() - startedAt) / 1000).toFixed(1);
                const finalText = wasAborted
                    ? (streamedText ? `${streamedText}\n\n*Генерация остановлена.*` : 'Генерация остановлена.')
                    : streamedText;

                ch.messages.push({
                    role: 'bot',
                    text: finalText,
                    elapsed,
                    vote: null,
                    meta: streamMeta,
                });
                saveLocalChats();
                refreshStatusOnly();
            } catch (err) {
                const elapsed = ((Date.now() - startedAt) / 1000).toFixed(1);
                const isAbort = err.name === 'AbortError' || wasAborted;
                const msg = isAbort
                    ? (streamedText ? `${streamedText}\n\n*Генерация остановлена.*` : 'Генерация остановлена.')
                    : `Ошибка: ${err.message}`;
                ch.messages.push({ role: 'bot', text: msg, elapsed, vote: null, meta: streamMeta });
                saveLocalChats();
                refreshStatusOnly();
            } finally {
                clearInterval(timerInterval);
                const sRow = document.getElementById('active-stream-row');
                if (sRow) sRow.remove();
                isGenerating = false;
                abortController = null;
                activeStreamId = null;
                actionBtn.textContent = 'Отправить';
                actionBtn.classList.remove('cancel-mode');
                renderActiveChat();
            }
        }

        function toggleTicketFloatingWindow() {
            if (!isAuthenticated) {
                showToast('Войдите через Google, чтобы написать в поддержку');
                return;
            }
            document.body.classList.toggle('ticket-window-open');
            if (document.body.classList.contains('ticket-window-open')) {
                loadMyTickets();
            }
        }

        async function loadMyTickets() {
            if (!isAuthenticated) return;
            try {
                const res = await apiFetch('/api/tickets/my');
                const data = await res.json();
                userTickets = data.tickets || [];
                const sel = document.getElementById('tfw-ticket-select');
                if (!sel) return;
                sel.textContent = '';

                if (userTickets.length === 0) {
                    const opt = document.createElement('option');
                    opt.value = '';
                    opt.textContent = 'Новый тикет';
                    sel.appendChild(opt);
                    isDraftingNewTicket = true;
                    renderFloatingTicketThread(null);
                    return;
                }

                userTickets.forEach(t => {
                    const opt = document.createElement('option');
                    opt.value = String(t.id);
                    opt.textContent = `#${t.id} · ${t.category} (${t.status})`;
                    sel.appendChild(opt);
                });

                if (!activeTicketId || !userTickets.some(t => String(t.id) === String(activeTicketId))) {
                    activeTicketId = String(userTickets[0].id);
                }
                sel.value = isDraftingNewTicket ? '' : String(activeTicketId);
                const current = userTickets.find(t => String(t.id) === String(activeTicketId));
                renderFloatingTicketThread(isDraftingNewTicket ? null : current);

                if (userTickets.some(t => (t.unread_count || 0) > 0)) {
                    await apiFetch('/api/tickets/my/mark-read', { method: 'POST' });
                    refreshStatusOnly();
                }
            } catch (e) {}
        }

        function selectUserTicket(val) {
            if (!val) {
                startNewTicketDraft();
                return;
            }
            isDraftingNewTicket = false;
            activeTicketId = val;
            const current = userTickets.find(t => String(t.id) === String(val));
            renderFloatingTicketThread(current);
        }

        function startNewTicketDraft() {
            isDraftingNewTicket = true;
            const sel = document.getElementById('tfw-ticket-select');
            if (sel) sel.value = '';
            renderFloatingTicketThread(null);
        }

        function renderFloatingTicketThread(ticket) {
            const body = document.getElementById('tfw-messages-body');
            if (!body) return;
            body.textContent = '';

            if (!ticket) {
                const info = document.createElement('div');
                info.className = 'tg-bubble bot';
                info.textContent = 'Опишите ваш вопрос или проблему ниже — обращение попадёт в очередь поддержки.';
                body.appendChild(info);
                return;
            }

            (ticket.messages || []).forEach(m => {
                const b = document.createElement('div');
                const cls = m.sender_role === 'admin' ? 'admin' : (m.sender_role === 'bot' ? 'bot' : 'mine');
                b.className = `tg-bubble ${cls}`;

                const meta = document.createElement('div');
                meta.className = 'tg-meta';
                meta.textContent = `${m.sender} · ${String(m.created_at || '').slice(0, 16)}`;

                const txt = document.createElement('div');
                txt.textContent = m.message;

                b.appendChild(meta);
                b.appendChild(txt);
                body.appendChild(b);
            });
            body.scrollTop = body.scrollHeight;
        }

        async function sendFloatingTicketMessage(e) {
            e.preventDefault();
            const inp = document.getElementById('tfw-input');
            const hint = document.getElementById('tfw-spam-hint');
            const catSel = document.getElementById('tfw-category-select');
            const msg = (inp.value || '').trim();
            if (!msg) return;
            if (hint) { hint.style.display = 'none'; hint.textContent = ''; }

            try {
                let res;
                if (isDraftingNewTicket || !activeTicketId) {
                    res = await apiFetch('/api/tickets/create', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ message: msg, category: catSel ? catSel.value : 'Общий вопрос' }),
                    });
                } else {
                    res = await apiFetch(`/api/tickets/${encodeURIComponent(activeTicketId)}/reply`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ message: msg }),
                    });
                }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || 'Не удалось отправить');
                if (data.ticket_id) {
                    activeTicketId = String(data.ticket_id);
                    isDraftingNewTicket = false;
                }
                inp.value = '';
                await loadMyTickets();
            } catch (err) {
                if (hint) {
                    hint.textContent = err.message;
                    hint.style.display = 'block';
                } else {
                    showToast(err.message);
                }
            }
        }

        function toggleAdminModal(show) {
            const modal = document.getElementById('admin-modal');
            if (!modal) return;
            modal.classList.toggle('active', !!show);
            if (show) refreshAdminData();
        }

        function switchAdminTab(tabName) {
            ['users', 'tickets', 'logs'].forEach(t => {
                const el = document.getElementById(`admin-tab-${t}`);
                const btn = document.getElementById(`tab-${t}-btn`);
                if (el) el.style.display = t === tabName ? 'flex' : 'none';
                if (btn) btn.classList.toggle('active', t === tabName);
            });
        }

        async function refreshAdminData() {
            await Promise.all([loadAdminUsers(), loadAdminTickets(), loadAdminLogs()]);
            updateAdminStats();
        }

        function updateAdminStats() {
            const totalEl = document.getElementById('adm-stat-total');
            const vipEl = document.getElementById('adm-stat-vip');
            const banEl = document.getElementById('adm-stat-banned');
            const tktEl = document.getElementById('adm-stat-tickets');
            if (totalEl) totalEl.textContent = String(adminUsersCache.length);
            if (vipEl) vipEl.textContent = String(adminUsersCache.filter(u => u.status === 'vip' || u.status === 'admin').length);
            if (banEl) banEl.textContent = String(adminUsersCache.filter(u => u.status === 'banned').length);
            if (tktEl) tktEl.textContent = String(adminTicketsCache.filter(t => t.status === 'open').length);
        }

        async function loadAdminUsers() {
            try {
                const res = await apiFetch('/api/admin/users');
                const data = await res.json();
                adminUsersCache = data.users || [];
                renderUsersTable();
            } catch (e) {}
        }

        function filterAdminUsers(statusFilter, btnEl) {
            adminUserFilter = statusFilter;
            document.querySelectorAll('#admin-tab-users .filter-btn').forEach(b => b.classList.remove('active'));
            if (btnEl) btnEl.classList.add('active');
            renderUsersTable();
        }

        function handleAdminSearchInput() {
            renderUsersTable();
            renderAdminTickets();
        }

        function renderUsersTable() {
            const tbody = document.getElementById('admin-users-list');
            const shownEl = document.getElementById('adm-users-shown-count');
            if (!tbody) return;
            const q = (document.getElementById('admin-search-input')?.value || '').trim().toLowerCase();

            const list = adminUsersCache.filter(u => {
                if (adminUserFilter !== 'all' && u.status !== adminUserFilter) return false;
                if (q && !(u.email || '').toLowerCase().includes(q)) return false;
                return true;
            });

            if (shownEl) shownEl.textContent = String(list.length);
            tbody.textContent = '';

            list.forEach(u => {
                const tr = document.createElement('tr');

                const tdEmail = document.createElement('td');
                tdEmail.textContent = String(u.email || '');

                const tdStatus = document.createElement('td');
                const badge = document.createElement('span');
                badge.className = `status-badge badge-${u.status || 'free'}`;
                badge.textContent = String(u.status || 'free');
                tdStatus.appendChild(badge);

                const tdCounts = document.createElement('td');
                tdCounts.textContent = `${u.requests_count || 0} / +${u.bonus_requests || 0}`;

                const tdActions = document.createElement('td');
                tdActions.style.display = 'flex';
                tdActions.style.gap = '6px';
                tdActions.style.alignItems = 'center';

                const select = document.createElement('select');
                ['free', 'vip', 'admin', 'banned'].forEach(st => {
                    const opt = document.createElement('option');
                    opt.value = st;
                    opt.textContent = st;
                    if (u.status === st) opt.selected = true;
                    select.appendChild(opt);
                });
                select.addEventListener('change', () => updateUserStatus(String(u.email), select.value));

                const bonusBtn = document.createElement('button');
                bonusBtn.type = 'button';
                bonusBtn.className = 'filter-btn';
                bonusBtn.textContent = '+100';
                bonusBtn.addEventListener('click', () => grantBonus(String(u.email), 100));

                tdActions.appendChild(select);
                tdActions.appendChild(bonusBtn);

                tr.appendChild(tdEmail);
                tr.appendChild(tdStatus);
                tr.appendChild(tdCounts);
                tr.appendChild(tdActions);
                tbody.appendChild(tr);
            });
        }

        async function updateUserStatus(email, newStatus) {
            try {
                const res = await apiFetch('/api/admin/update-status', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email, status: newStatus }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || 'Ошибка');
                showToast(`Статус ${email} обновлён`);
                await loadAdminUsers();
                updateAdminStats();
            } catch (err) {
                showToast(err.message);
            }
        }

        async function grantBonus(email, bonus) {
            try {
                const res = await apiFetch('/api/admin/update-status', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email, add_bonus: bonus }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || 'Ошибка');
                showToast(`Начислено +${bonus} для ${email}`);
                await loadAdminUsers();
                updateAdminStats();
            } catch (err) {
                showToast(err.message);
            }
        }

        function setAdminTicketStatusFilter(st) {
            adminTicketStatusFilter = st;
            ['all', 'open', 'closed'].forEach(k => {
                const b = document.getElementById(`tfilter-${k}`);
                if (b) b.classList.toggle('active', k === st);
            });
            renderAdminTickets();
        }

        function setAdminQueueSort(sortMode) {
            adminQueueSort = sortMode;
            const qBtn = document.getElementById('admin-sort-queue-btn');
            const lBtn = document.getElementById('admin-sort-latest-btn');
            if (qBtn) qBtn.classList.toggle('active', sortMode === 'queue');
            if (lBtn) lBtn.classList.toggle('active', sortMode === 'latest');
            loadAdminTickets();
        }

        async function loadAdminTickets() {
            try {
                const res = await apiFetch(`/api/admin/tickets?sort=${encodeURIComponent(adminQueueSort)}`);
                const data = await res.json();
                adminTicketsCache = data.tickets || [];
                renderAdminTickets();
            } catch (e) {}
        }

        function renderAdminTickets() {
            const box = document.getElementById('admin-tickets-list');
            if (!box) return;
            const q = (document.getElementById('admin-search-input')?.value || '').trim().toLowerCase();

            const list = adminTicketsCache.filter(t => {
                if (adminTicketStatusFilter !== 'all' && t.status !== adminTicketStatusFilter) return false;
                if (q && !(`${t.id} ${t.user_email} ${t.category} ${t.message}`).toLowerCase().includes(q)) return false;
                return true;
            });

            box.textContent = '';
            list.forEach(t => {
                const card = document.createElement('div');
                card.className = `ticket-card${(t.unread_count || 0) > 0 ? ' has-unread' : ''}`;
                card.addEventListener('click', () => openTicketDetail(t.id));

                const hdr = document.createElement('div');
                hdr.className = 'ticket-header';

                const left = document.createElement('span');
                left.textContent = `#${t.id} · ${t.user_email} · ${t.category}`;

                const right = document.createElement('span');
                right.className = `status-badge badge-${t.status === 'open' ? 'open' : 'closed'}`;
                right.textContent = t.status;

                hdr.appendChild(left);
                hdr.appendChild(right);

                const msg = document.createElement('div');
                msg.className = 'ticket-msg';
                msg.textContent = t.message;

                card.appendChild(hdr);
                card.appendChild(msg);
                box.appendChild(card);
            });
        }

        async function openTicketDetail(ticketId) {
            activeAdminTicketDetailId = ticketId;
            const modal = document.getElementById('ticket-detail-modal');
            const body = document.getElementById('ticket-detail-body');
            if (modal) modal.classList.add('active');
            if (body) body.textContent = 'Загрузка...';

            try {
                const res = await apiFetch(`/api/tickets/${encodeURIComponent(ticketId)}`);
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'Ошибка загрузки');

                const t = data.ticket;
                activeAdminTicketStatus = t.status;
                document.getElementById('ticket-detail-title').textContent = `Тикет #${t.id}`;
                document.getElementById('ticket-detail-sub').textContent = `${t.user_email} · ${t.category}`;

                const badge = document.getElementById('ticket-detail-status-badge');
                badge.textContent = t.status;
                badge.className = `status-badge ${t.status === 'open' ? 'badge-open' : 'badge-closed'}`;

                const toggleBtn = document.getElementById('ticket-toggle-status-btn');
                if (toggleBtn) toggleBtn.textContent = t.status === 'open' ? 'Закрыть заявку' : 'Открыть заявку';

                body.textContent = '';
                const thread = document.createElement('div');
                thread.className = 'ticket-thread';

                (data.messages || []).forEach(m => {
                    const b = document.createElement('div');
                    b.className = `ticket-bubble${m.sender_role === 'admin' ? ' admin-msg' : ''}`;
                    const meta = document.createElement('div');
                    meta.className = 'ticket-bubble-meta';
                    meta.textContent = `${m.sender} (${m.sender_role}) · ${String(m.created_at || '').slice(0, 16)}`;
                    const txt = document.createElement('div');
                    txt.textContent = m.message;
                    b.appendChild(meta);
                    b.appendChild(txt);
                    thread.appendChild(b);
                });
                body.appendChild(thread);
                body.scrollTop = body.scrollHeight;
                await loadAdminTickets();
                updateAdminStats();
            } catch (err) {
                if (body) body.textContent = err.message;
            }
        }

        function closeTicketDetail() {
            const modal = document.getElementById('ticket-detail-modal');
            if (modal) modal.classList.remove('active');
            activeAdminTicketDetailId = null;
        }

        async function toggleTicketStatus() {
            if (!activeAdminTicketDetailId) return;
            const nextStatus = activeAdminTicketStatus === 'open' ? 'closed' : 'open';
            try {
                const res = await apiFetch(`/api/tickets/${encodeURIComponent(activeAdminTicketDetailId)}/reply`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ status: nextStatus }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || 'Ошибка');
                await openTicketDetail(activeAdminTicketDetailId);
            } catch (err) {
                showToast(err.message);
            }
        }

        async function sendTicketReply(e) {
            e.preventDefault();
            if (!activeAdminTicketDetailId) return;
            const inp = document.getElementById('ticket-reply-input');
            const msg = (inp.value || '').trim();
            if (!msg) return;
            try {
                const res = await apiFetch(`/api/tickets/${encodeURIComponent(activeAdminTicketDetailId)}/reply`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ message: msg }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || 'Ошибка');
                inp.value = '';
                await openTicketDetail(activeAdminTicketDetailId);
            } catch (err) {
                showToast(err.message);
            }
        }

        async function loadAdminLogs() {
            const box = document.getElementById('admin-logs-list');
            if (!box) return;
            try {
                const res = await apiFetch('/api/admin/logs');
                const data = await res.json();
                box.textContent = '';
                (data.logs || []).forEach(l => {
                    const row = document.createElement('div');
                    row.className = 'ticket-card';
                    row.style.cursor = 'default';
                    const hdr = document.createElement('div');
                    hdr.className = 'ticket-header';
                    hdr.textContent = `${l.admin_email} · ${String(l.created_at || '').slice(0, 19)}`;
                    const txt = document.createElement('div');
                    txt.className = 'ticket-msg';
                    txt.textContent = `${l.action}${l.target ? ' → ' + l.target : ''}`;
                    row.appendChild(hdr);
                    row.appendChild(txt);
                    box.appendChild(row);
                });
            } catch (e) {}
        }

        async function refreshStatusOnly() {
            try {
                const res = await apiFetch('/api/status-check');
                const st = await res.json();
                if (st.csrf_token) csrfToken = st.csrf_token;
                isAuthenticated = !!st.email;
                currentUserStatus = st.status || 'guest';
                currentUserEmail = st.email || '';
                isUnlimitedAccount = !!st.unlimited;

                if (currentUserStatus === 'admin') {
                    document.body.classList.add('role-admin');
                } else {
                    document.body.classList.remove('role-admin');
                }

                const limitInfo = document.getElementById('sidebar-limit-info');
                if (limitInfo) {
                    if (isUnlimitedAccount || currentUserStatus === 'vip' || currentUserStatus === 'admin') {
                        limitInfo.textContent = 'Безлимитный доступ';
                    } else {
                        const bonusText = st.bonus_requests ? ` (+${st.bonus_requests} бонус)` : '';
                        limitInfo.textContent = `Сегодня: ${st.requests_used || 0} / ${st.daily_limit || 50}${bonusText}`;
                    }
                }

                const userUnread = Number(st.unread_for_user || 0);
                const circleDot = document.getElementById('ticket-circle-red-dot');
                const tfwBadge = document.getElementById('tfw-unread-badge');
                if (circleDot) {
                    circleDot.textContent = userUnread > 0 ? String(userUnread) : '';
                    circleDot.classList.toggle('visible', userUnread > 0);
                }
                if (tfwBadge) {
                    tfwBadge.textContent = String(userUnread);
                    tfwBadge.classList.toggle('visible', userUnread > 0);
                }

                const adminUnread = Number(st.unread_for_admin || 0);
                const adminDot = document.getElementById('admin-btn-red-dot');
                const adminTabBadge = document.getElementById('admin-tab-ticket-badge');
                if (adminDot) adminDot.classList.toggle('visible', adminUnread > 0);
                if (adminTabBadge) {
                    adminTabBadge.textContent = String(adminUnread);
                    adminTabBadge.classList.toggle('visible', adminUnread > 0);
                }
            } catch (e) {}
        }

        async function initApp() {
            selectModelVersion(selectedModelVersion);
            await refreshStatusOnly();

            let loadedFromServer = false;
            if (isAuthenticated) {
                try {
                    const res = await apiFetch('/api/chats');
                    const data = await res.json();
                    if (data.authenticated && Array.isArray(data.chats) && data.chats.length > 0) {
                        chats = data.chats;
                        loadedFromServer = true;
                    }
                } catch (e) {}
            }

            if (!loadedFromServer) {
                try {
                    const raw = localStorage.getItem(STORAGE_CHATS_KEY);
                    if (raw) {
                        const parsed = JSON.parse(raw);
                        if (Array.isArray(parsed) && parsed.length > 0) chats = parsed;
                    }
                } catch (e) {}
            }

            if (!Array.isArray(chats) || chats.length === 0) {
                chats = [{ id: String(Date.now()), name: 'Новый чат', pinned: false, unread: false, messages: [] }];
            }

            const savedActive = localStorage.getItem(STORAGE_ACTIVE_CHAT_KEY);
            activeChatId = chats.some(c => c.id === savedActive) ? savedActive : chats[0].id;

            renderChats();
            renderActiveChat();

            setInterval(() => {
                refreshStatusOnly();
            }, 30000);
        }

        document.addEventListener('click', () => {
            closeChatPopover();
            closeModelPopover();
        });

        window.addEventListener('DOMContentLoaded', initApp);
    </script>
</body>
</html>
"""
