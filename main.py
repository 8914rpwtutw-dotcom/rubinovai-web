import os
import json
import time
import base64
import hashlib
import secrets
import urllib.parse
import traceback
from datetime import datetime, timezone
from typing import Optional, List, Dict
from contextlib import contextmanager

from psycopg2 import pool
import httpx
from fastapi import FastAPI, HTTPException, File, Form, UploadFile, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, FileResponse
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from starlette.middleware.sessions import SessionMiddleware
from google import genai
from google.genai import types

app = FastAPI(title="Rubinov AI")

app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=["*"])
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET_KEY", "rubinov-ai-prod-secret-key-2026-v8"),
    https_only=True,
    same_site="lax",
    max_age=60 * 60 * 24 * 30,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DATABASE_URL = os.getenv("DATABASE_URL")
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")

SUPER_ADMIN = "8914rpwtutw@gmail.com".lower()
INITIAL_ADMINS = [
    "egrandr123123@gmail.com",
    "gorvov2003@gmail.com",
]

FREE_DAILY_LIMIT = 50
GUEST_DAILY_LIMIT = 10

TICKET_COOLDOWN_SECONDS = 4
TICKET_MAX_PER_MINUTE = 6

MODEL_MAP = {
    "2.5": "gemini-2.5-flash",
    "3.5": "gemini-3.5-flash-lite",
}

MODE_PROMPTS = {
    "general": "",
    "code": "Режим: Программирование. Объясняй назначение кода, давай чистые блоки с указанием языка, комментарии к сложным местам и предупреждения о частых ошибках.",
    "study": "Режим: Обучение. Сначала объясни суть простыми словами, затем раскрой детали, приведи пример и сделай краткий вывод.",
    "docs": "Режим: Работа с документами. Структурируй текст, выделяй главное тезисами и помогай аккуратно редактировать и оформлять материалы.",
    "translate": "Режим: Перевод. Делай точный, естественный перевод с сохранением смысла, нюансов и стиля оригинала.",
}

GENERATED_DIR = "./generated_images"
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
        print("ВНИМАНИЕ: DATABASE_URL не задана!")
        return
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
        raise HTTPException(status_code=500, detail="База данных не подключена.")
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
    try:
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

                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS chat_messages (
                        id SERIAL PRIMARY KEY,
                        chat_id TEXT REFERENCES chats(id) ON DELETE CASCADE,
                        role TEXT NOT NULL,
                        text TEXT DEFAULT '',
                        file_name TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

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
    except Exception as e:
        print(f"Ошибка инициализации БД: {e}")


init_pool()
init_db()

rate_limit_cache: Dict[str, List[float]] = {}
ticket_spam_cache: Dict[str, dict] = {}


def log_admin_action(cursor, admin_email: str, action: str, target: str = ""):
    cursor.execute(
        "INSERT INTO admin_logs (admin_email, action, target) VALUES (%s, %s, %s)",
        (admin_email, action, target),
    )


def check_rate_limit(identifier: str, max_per_minute: int = 25):
    now = time.time()
    timestamps = [t for t in rate_limit_cache.get(identifier, []) if now - t < 60.0]
    if len(timestamps) >= max_per_minute:
        raise HTTPException(status_code=429, detail="Слишком частые запросы. Подождите 15 секунд.")
    timestamps.append(now)
    rate_limit_cache[identifier] = timestamps


def enforce_ticket_antispam(user_email: str, message_text: str):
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


def extract_device_signals(request: Request) -> tuple[str, str]:
    raw_dev = (request.headers.get("X-Device-Id") or request.cookies.get("rubinov_dev_id") or "").strip()[:128]
    raw_fp = (request.headers.get("X-Device-Fp") or "").strip()[:128]
    ua = (request.headers.get("user-agent") or "").strip()
    server_fp = hashlib.sha256(f"{raw_fp}|{ua}".encode("utf-8")).hexdigest()[:32] if (raw_fp or ua) else ""
    return raw_dev, server_fp


def record_and_check_ban(request: Request, user_email: Optional[str]) -> bool:
    clean_email = (user_email or "").lower().strip()
    if clean_email == SUPER_ADMIN:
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
    if clean_email == SUPER_ADMIN:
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
        return response.text.strip()
    parts_text = []
    for cand in getattr(response, "candidates", None) or []:
        content = getattr(cand, "content", None)
        for p in getattr(content, "parts", None) or []:
            t = getattr(p, "text", None)
            if t:
                parts_text.append(t)
    return "\n".join(parts_text).strip()


def _friendly_error_message(raw_err: str, model_version: str) -> str:
    low = raw_err.lower()
    if "api_key_invalid" in low or "api key not valid" in low:
        return "Указан некорректный ключ API Gemini на сервере."
    if "404" in low or "not_found" in low or "no longer available" in low:
        return "Выбранная модель сейчас недоступна. Переключите модель в меню и попробуйте снова."
    if "429" in low or "resource_exhausted" in low or "quota" in low:
        return "Достигнут лимит запросов к нейросети. Подождите немного или переключите модель."
    return "Нейросеть временно не смогла ответить. Попробуйте повторить запрос."


def generate_image_response(raw_prompt: str, api_keys: List[str], model_version: str) -> str:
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

    english_prompt = clean_prompt
    if api_keys:
        try:
            client = genai.Client(api_key=api_keys[0])
            m_name = MODEL_MAP.get(model_version, "gemini-2.5-flash")
            expand_instruction = (
                "Translate the user's brief image request into a detailed, vivid English prompt for photorealistic AI image generation. "
                "Describe the exact subject, environment, lighting and camera angle. Output ONLY the final prompt text."
            )
            resp = client.models.generate_content(
                model=m_name,
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=clean_prompt)])],
                config=types.GenerateContentConfig(system_instruction=expand_instruction, temperature=0.6),
            )
            expanded = _extract_text(resp)
            if expanded and len(expanded) > 5:
                english_prompt = expanded
        except Exception:
            pass

    filename = f"gen_{int(time.time())}_{secrets.token_hex(4)}.png"
    filepath = os.path.join(GENERATED_DIR, filename)

    generated_via_imagen = False
    if api_keys:
        for key in api_keys[:2]:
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

    if not generated_via_imagen:
        try:
            encoded = urllib.parse.quote(english_prompt)
            seed = int(time.time() * 1000) % 1000000
            fallback_url = f"https://image.pollinations.ai/prompt/{encoded}?width=1024&height=1024&model=flux&nologo=true&enhance=true&seed={seed}"
            with httpx.Client(timeout=30.0) as http_client:
                r = http_client.get(fallback_url)
                if r.status_code == 200:
                    with open(filepath, "wb") as f:
                        f.write(r.content)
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


def generate_ai_response(
    prompt: str,
    model_version: str = "2.5",
    mode: str = "general",
    history: Optional[List[dict]] = None,
    file_bytes: Optional[bytes] = None,
    mime_type: Optional[str] = None,
) -> str:
    api_keys = get_api_keys()

    lowered = prompt.lower().strip()
    if lowered.startswith(("нарисуй", "draw", "сгенерируй картинку", "сгенерируй арт", "сгенерируй фото", "нарисуй:")) or lowered.endswith(("нарисуй", "нарисуй картинку", "нарисуй фото")):
        return generate_image_response(prompt, api_keys, model_version)

    if not api_keys:
        raise HTTPException(status_code=500, detail="На сервере не настроен API-ключ Gemini.")

    clean_ver = "3.5" if model_version == "3.5" else "2.5"
    primary_model = MODEL_MAP[clean_ver]
    fallback_model = MODEL_MAP["2.5"] if clean_ver == "3.5" else MODEL_MAP["3.5"]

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

    search_tool = types.Tool(google_search=types.GoogleSearch())
    last_err = ""

    for m_name in [primary_model, fallback_model]:
        for api_key in api_keys[:2]:
            try:
                client = genai.Client(api_key=api_key)
                if not file_bytes:
                    try:
                        resp = client.models.generate_content(
                            model=m_name,
                            contents=contents,
                            config=types.GenerateContentConfig(
                                system_instruction=system_instruction,
                                tools=[search_tool],
                                temperature=0.65,
                            ),
                        )
                        out_text = _extract_text(resp)
                        if out_text:
                            return out_text
                    except Exception:
                        pass

                resp = client.models.generate_content(
                    model=m_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        temperature=0.65,
                    ),
                )
                out_text = _extract_text(resp)
                if out_text:
                    return out_text
            except Exception as exc:
                last_err = str(exc)
                continue

    raise HTTPException(status_code=502, detail=_friendly_error_message(last_err, clean_ver))


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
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

        user_email = (user_res.json().get("email") or "").lower().strip()

    if not user_email:
        raise HTTPException(status_code=400, detail="Google не вернул адрес электронной почты.")

    status = get_user_status(user_email, request)
    if status == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    request.session["user_email"] = user_email
    return RedirectResponse(url=str(request.base_url), status_code=303)


@app.get("/auth/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url=str(request.base_url), status_code=303)


@app.get("/api/status-check")
def status_check(request: Request):
    user_email = request.session.get("user_email")
    status = get_user_status(user_email, request)
    is_super_admin = bool(user_email and user_email.lower() == SUPER_ADMIN)
    requests_used = 0
    bonus_requests = 0
    unread_for_user = 0
    unread_for_admin = 0
    today = time.strftime("%Y-%m-%d")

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
                requests_used = int(request.cookies.get("guest_requests", "0"))

    return {
        "status": status,
        "email": user_email,
        "is_super_admin": is_super_admin,
        "requests_used": requests_used,
        "daily_limit": FREE_DAILY_LIMIT if user_email else GUEST_DAILY_LIMIT,
        "bonus_requests": bonus_requests,
        "unread_for_user": unread_for_user,
        "unread_for_admin": unread_for_admin,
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
                    "SELECT role, text, file_name FROM chat_messages WHERE chat_id = %s ORDER BY id ASC LIMIT 80",
                    (cid,),
                )
                msgs = [{"role": m[0], "text": m[1], "file_name": m[2]} for m in cursor.fetchall()]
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
    user_email = request.session.get("user_email")
    if not user_email or get_user_status(user_email, request) == "banned":
        return {"success": True, "local": True}
    body = await request.json()
    chat_id = str(body.get("id") or int(time.time() * 1000))
    raw_name = (body.get("name") or "Новый чат").strip()
    name = ("Новый чат" if raw_name.startswith(("Новый диалог", "Новый чат")) else raw_name)[:60]
    pinned = bool(body.get("pinned", False))

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO chats (id, user_email, name, pinned, updated_at)
                VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)
                ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, pinned = EXCLUDED.pinned, updated_at = CURRENT_TIMESTAMP
                """,
                (chat_id, user_email.lower(), name, pinned),
            )
    return {"success": True, "id": chat_id}


@app.post("/api/chats/{chat_id}/meta")
async def update_chat_meta(chat_id: str, request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        return {"success": True, "local": True}
    body = await request.json()
    updates = []
    params = []

    if "name" in body:
        raw_name = (body.get("name") or "Новый чат").strip()[:60] or "Новый чат"
        updates.append("name = %s")
        params.append(raw_name)
    if "pinned" in body:
        updates.append("pinned = %s")
        params.append(bool(body.get("pinned")))
    if "unread" in body:
        updates.append("unread = %s")
        params.append(bool(body.get("unread")))

    if not updates:
        return {"success": True}

    params.extend([chat_id, user_email.lower()])
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"UPDATE chats SET {', '.join(updates)} WHERE id = %s AND user_email = %s",
                tuple(params),
            )
    return {"success": True}


@app.post("/api/chats/{chat_id}/clear")
def clear_user_chat(chat_id: str, request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        return {"success": True}
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM chat_messages WHERE chat_id = %s", (chat_id,))
            cursor.execute(
                "UPDATE chats SET name = 'Новый чат', unread = FALSE, updated_at = CURRENT_TIMESTAMP WHERE id = %s AND user_email = %s",
                (chat_id, user_email.lower()),
            )
    return {"success": True}


@app.post("/api/chats/{chat_id}/pin")
async def pin_user_chat(chat_id: str, request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        return {"success": True, "local": True}
    body = await request.json()
    pinned = bool(body.get("pinned", False))

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE chats SET pinned = %s WHERE id = %s AND user_email = %s",
                (pinned, chat_id, user_email.lower()),
            )
    return {"success": True, "pinned": pinned}


@app.delete("/api/chats/{chat_id}")
def delete_user_chat(chat_id: str, request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        return {"success": True}
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM chats WHERE id = %s AND user_email = %s", (chat_id, user_email.lower()))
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


@app.post("/api/chat")
async def chat_endpoint(
    request: Request,
    prompt: str = Form(""),
    model_version: str = Form("2.5"),
    mode: str = Form("general"),
    chat_id: str = Form(""),
    history_json: str = Form("[]"),
    file: Optional[UploadFile] = File(None),
):
    try:
        user_email = request.session.get("user_email")
        clean_email = (user_email or "").lower().strip()
        client_ip = request.client.host if request.client else "unknown"
        check_rate_limit(clean_email or client_ip, max_per_minute=25)

        status = get_user_status(user_email, request)
        if status == "banned":
            raise HTTPException(status_code=403, detail="Доступ заблокирован.")

        if not prompt.strip() and not file:
            raise HTTPException(status_code=400, detail="Введите сообщение или прикрепите изображение.")

        if not user_email:
            guest_count = int(request.cookies.get("guest_requests", "0"))
            if guest_count >= GUEST_DAILY_LIMIT:
                raise HTTPException(
                    status_code=403,
                    detail=f"Лимит для гостей ({GUEST_DAILY_LIMIT} запросов) закончился. Войдите через Google, чтобы получить 50 запросов в день.",
                )
            if file:
                raise HTTPException(status_code=403, detail="Загрузка фото доступна на тарифе VIP.")
        elif status == "free":
            if file:
                raise HTTPException(status_code=403, detail="Анализ фото доступен на тарифе VIP.")

            today = time.strftime("%Y-%m-%d")
            with get_db() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT requests_count, last_reset_date, bonus_requests FROM users WHERE email = %s",
                        (clean_email,),
                    )
                    row = cursor.fetchone()
                    req_count = row[0] if row else 0
                    last_date = row[1] if row else ""
                    bonus_req = row[2] if row else 0

                    if last_date != today:
                        req_count = 0
                        cursor.execute(
                            "UPDATE users SET requests_count = 0, last_reset_date = %s WHERE email = %s",
                            (today, clean_email),
                        )

                    if req_count < FREE_DAILY_LIMIT:
                        cursor.execute(
                            "UPDATE users SET requests_count = %s WHERE email = %s",
                            (req_count + 1, clean_email),
                        )
                    elif bonus_req > 0:
                        cursor.execute(
                            "UPDATE users SET bonus_requests = %s WHERE email = %s",
                            (bonus_req - 1, clean_email),
                        )
                    else:
                        raise HTTPException(status_code=403, detail="Суточный лимит (50 запросов) исчерпан.")

        file_bytes = await file.read() if file else None
        mime_type = file.content_type if file else None
        file_name = file.filename if file else None

        try:
            history = json.loads(history_json) if history_json else []
        except Exception:
            history = []

        answer = generate_ai_response(prompt, model_version, mode, history, file_bytes, mime_type)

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
                        """,
                        (chat_id, clean_email, chat_title),
                    )
                    cursor.execute(
                        "INSERT INTO chat_messages (chat_id, role, text, file_name) VALUES (%s, 'user', %s, %s)",
                        (chat_id, prompt, file_name),
                    )
                    cursor.execute(
                        "INSERT INTO chat_messages (chat_id, role, text) VALUES (%s, 'bot', %s)",
                        (chat_id, answer),
                    )

        json_resp = JSONResponse(content={"response": answer})
        if not user_email:
            guest_count = int(request.cookies.get("guest_requests", "0"))
            json_resp.set_cookie(key="guest_requests", value=str(guest_count + 1), max_age=86400, httponly=False)

        return json_resp

    except HTTPException:
        raise
    except Exception:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Сервис временно не отвечает. Попробуйте через пару секунд.")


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
        #model-menu-popover { width: 270px; }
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
        .msg-info-notice {
            background: rgba(25, 26, 32, 0.9); border: 1px solid rgba(255, 255, 255, 0.22);
            color: #ffffff; border-radius: 16px; padding: 12px 16px; font-size: 13px; line-height: 1.5;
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
        <button type="button" class="model-option-card" id="mopt-25" onclick="selectModelVersion('2.5'); closeModelPopover();">
            <div class="model-opt-top">
                <span>Gemini 2.5</span>
                <span id="mopt-check-25" style="font-size:11px; color:#6ee7b7;">Выбрана</span>
            </div>
            <div class="model-opt-desc">Быстрые повседневные запросы</div>
        </button>
        <button type="button" class="model-option-card" id="mopt-35" onclick="selectModelVersion('3.5'); closeModelPopover();">
            <div class="model-opt-top">
                <span>Продвинутая модель</span>
                <span id="mopt-check-35" style="font-size:11px; color:#6ee7b7; display:none;">Выбрана</span>
            </div>
            <div class="model-opt-desc">Сложные задачи и глубокий анализ</div>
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
                <div style="display:flex; align-items:center; gap:6px;"><span class="status-dot"></span><span id="sidebar-model-label">Gemini 2.5</span></div>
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
                    <span>Gemini 2.5</span>
                    <span style="font-size:10px; opacity:0.75;">▾</span>
                </button>
            </div>
        </div>

        <div id="chat-container"></div>

        <div id="input-wrapper">
            <div class="input-area-max">
                <div id="input-container">
                    <div id="file-info-bar">
                        <span id="file-name-text">Файл прикреплен</span>
                        <button type="button" onclick="removeSelectedFile()">✕</button>
                    </div>
                    <div class="input-top-row">
                        <input type="text" id="prompt-input" placeholder="Спросите Rubinov AI..." onkeydown="handleKeyPress(event)" />
                    </div>
                    <div class="input-bottom-row">
                        <div class="input-tools-left">
                            <input type="file" id="file-input" accept="image/*" style="display: none;" onchange="handleFileSelect(event)" />
                            <button type="button" class="mini-btn" onclick="checkFilePermissionAndOpen()" title="Загрузить фото">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>
                                <span>Фото</span>
                            </button>
                            <button type="button" class="mini-btn" onclick="triggerImageGenerationPrompt()" title="Создать картинку">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
                                <span>Картинка</span>
                            </button>
                            <select id="mode-select" class="mode-select" onchange="selectChatMode(this.value)" title="Режим работы">
                                <option value="general">Обычный режим</option>
                                <option value="code">Программирование</option>
                                <option value="study">Обучение</option>
                                <option value="docs">Документы</option>
                                <option value="translate">Перевод</option>
                            </select>
                        </div>
                        <div class="input-tools-right">
                            <button type="button" class="mini-btn" id="voice-input-btn" onclick="toggleVoiceInput()" title="Голосовой ввод">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="23"/></svg>
                            </button>
                            <button type="button" class="btn-action" id="action-btn" onclick="handleActionButton()">Отправить</button>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <aside id="ticket-floating-window">
        <div class="tfw-header">
            <div>
                <div class="tfw-title">
                    <span>Тикеты поддержки</span>
                    <span class="red-dot-badge" id="tfw-header-red-dot"></span>
                </div>
                <div class="tfw-subtitle" id="tfw-subtitle">Каждый запрос — отдельный тикет</div>
            </div>
            <button type="button" class="drawer-close-btn" onclick="toggleTicketFloatingWindow(false)" title="Закрыть">✕</button>
        </div>

        <div class="tfw-toolbar">
            <select id="tfw-ticket-select" class="tfw-select" onchange="selectUserTicket(this.value)"></select>
            <select id="tfw-category-select" class="tfw-select" title="Категория обращения">
                <option value="Общий вопрос">Общий вопрос</option>
                <option value="Ошибка / баг">Ошибка / баг</option>
                <option value="Аккаунт и доступ">Аккаунт и доступ</option>
                <option value="Предложение">Предложение</option>
            </select>
            <button type="button" class="tfw-new-btn" onclick="startNewUserTicketMode()">+ Новый</button>
        </div>

        <div class="tfw-body" id="tfw-body"></div>

        <div class="tfw-footer">
            <div class="tfw-spam-hint" id="tfw-spam-hint"></div>
            <form id="tfw-form" onsubmit="sendTicketFloatingMessage(event)" style="display:flex; gap:7px; align-items:center;">
                <input type="text" id="tfw-input" placeholder="Написать в поддержку..." maxlength="1200" autocomplete="off" style="flex:1; min-width:0; background:rgba(255,255,255,0.05); border:1px solid var(--border-color); color:#fff; padding:9px 11px; border-radius:12px; font-size:12.5px; outline:none;" />
                <button type="submit" id="tfw-send-btn" class="btn-action" style="min-width:90px; padding:9px 12px; font-size:12px;">Отправить</button>
            </form>
        </div>
    </aside>

    <script>
        if (window.marked && typeof window.marked.setOptions === 'function') {
            window.marked.setOptions({
                gfm: true,
                breaks: true,
                mangle: false,
                headerIds: false
            });
        }

        function getOrCreateDeviceSignals() {
            let devId = localStorage.getItem('rubinov_device_id_v1');
            if (!devId) {
                devId = 'dev_' + Math.random().toString(36).slice(2) + '_' + Date.now().toString(36);
                localStorage.setItem('rubinov_device_id_v1', devId);
            }
            document.cookie = `rubinov_dev_id=${encodeURIComponent(devId)}; path=/; max-age=31536000; SameSite=Lax`;
            const rawFp = [
                screen.width + 'x' + screen.height,
                navigator.language || '',
                Intl.DateTimeFormat().resolvedOptions().timeZone || '',
                navigator.platform || ''
            ].join('|');
            let hash = 0;
            for (let i = 0; i < rawFp.length; i++) {
                hash = ((hash << 5) - hash) + rawFp.charCodeAt(i);
                hash |= 0;
            }
            return { devId, fpHash: 'fp_' + Math.abs(hash).toString(16) };
        }

        const DEVICE_SIGNALS = getOrCreateDeviceSignals();
        const originalFetch = window.fetch.bind(window);
        window.fetch = function(url, options = {}) {
            const headers = new Headers(options.headers || {});
            headers.set('X-Device-Id', DEVICE_SIGNALS.devId);
            headers.set('X-Device-Fp', DEVICE_SIGNALS.fpHash);
            return originalFetch(url, { ...options, headers });
        };

        let chats = JSON.parse(localStorage.getItem('rubinov_chats_v60') || localStorage.getItem('rubinov_chats_v50') || '[]');
        let currentChatId = localStorage.getItem('rubinov_active_chat_v60') || localStorage.getItem('rubinov_active_chat_v50') || null;
        let selectedModelVersion = localStorage.getItem('rubinov_gemini_ver_v60') || '2.5';
        let selectedChatMode = localStorage.getItem('rubinov_chat_mode_v60') || 'general';
        let selectedFile = null;
        let selectedFileBase64 = null;
        let activeController = null;
        let isGenerating = false;
        let streamInterval = null;
        let loaderTimerInterval = null;
        let allUsersCache = [];
        let adminTicketsCache = [];
        let myTicketsCache = [];
        let currentFilter = 'all';
        let adminTicketStatusFilter = 'all';
        let adminSearchQuery = '';
        let myCurrentStatus = 'guest';
        let windowCurrentUserEmail = '';
        let statusDataCache = { requests_used: 0, daily_limit: 50, bonus_requests: 0, unread_for_user: 0, unread_for_admin: 0 };
        let activeTicketId = null;
        let activeTicketStatus = 'open';
        let adminQueueSort = 'queue';
        let popoverChatId = null;
        let currentUserTicketId = null;
        let ticketDraftNewMode = false;
        let ticketCooldownTimer = null;
        let ticketCooldownUntil = 0;
        let lastSentTicketText = '';
        let speechRecognition = null;
        let isRecordingVoice = false;

        const SUPER_ADMIN_EMAIL = "8914rpwtutw@gmail.com".toLowerCase();

        function showToast(text) {
            const container = document.getElementById('toast-container');
            document.getElementById('toast-msg').textContent = text;
            container.classList.add('active');
            setTimeout(() => container.classList.remove('active'), 2400);
        }

        function openModelPopover(anchorEl) {
            closeChatActionPopover();
            const pop = document.getElementById('model-menu-popover');
            if (pop.classList.contains('open')) {
                pop.classList.remove('open');
                return;
            }
            const rect = anchorEl.getBoundingClientRect();
            pop.classList.add('open');
            pop.style.left = `${Math.max(12, rect.right - 270)}px`;
            pop.style.top = `${rect.bottom + 8}px`;
        }

        function closeModelPopover() {
            document.getElementById('model-menu-popover')?.classList.remove('open');
        }

        function selectChatMode(mode) {
            selectedChatMode = mode || 'general';
            localStorage.setItem('rubinov_chat_mode_v60', selectedChatMode);
            const sel = document.getElementById('mode-select');
            if (sel) sel.value = selectedChatMode;
        }

        function startModeFromCard(mode, placeholderText) {
            selectChatMode(mode);
            const input = document.getElementById('prompt-input');
            input.placeholder = placeholderText;
            input.focus();
            showToast(`Включён режим: ${document.getElementById('mode-select').selectedOptions[0].text}`);
        }

        function toggleVoiceInput() {
            const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
            if (!SpeechRec) {
                showToast('Голосовой ввод не поддерживается в этом браузере');
                return;
            }
            const btn = document.getElementById('voice-input-btn');
            if (isRecordingVoice && speechRecognition) {
                speechRecognition.stop();
                return;
            }
            speechRecognition = new SpeechRec();
            speechRecognition.lang = 'ru-RU';
            speechRecognition.interimResults = false;
            speechRecognition.onstart = () => {
                isRecordingVoice = true;
                btn.classList.add('recording');
                showToast('Говорите...');
            };
            speechRecognition.onresult = (event) => {
                const transcript = event.results[0][0].transcript;
                const input = document.getElementById('prompt-input');
                input.value = (input.value ? input.value + ' ' : '') + transcript;
            };
            speechRecognition.onend = () => {
                isRecordingVoice = false;
                btn.classList.remove('recording');
            };
            speechRecognition.onerror = () => {
                isRecordingVoice = false;
                btn.classList.remove('recording');
            };
            speechRecognition.start();
        }

        function speakText(text) {
            if (!('speechSynthesis' in window)) {
                showToast('Озвучивание не поддерживается');
                return;
            }
            window.speechSynthesis.cancel();
            const utter = new SpeechSynthesisUtterance(stripColorTagsForStream(text || '').replace(/[*#`]/g, ''));
            utter.lang = 'ru-RU';
            window.speechSynthesis.speak(utter);
            showToast('Озвучиваю ответ');
        }

        function showTicketSpamHint(text) {
            const hint = document.getElementById('tfw-spam-hint');
            if (!hint) return;
            hint.textContent = text;
            hint.style.display = text ? 'block' : 'none';
            if (text) {
                setTimeout(() => {
                    if (hint.textContent === text) hint.style.display = 'none';
                }, 3500);
            }
        }

        function startTicketCooldown(seconds = 4) {
            ticketCooldownUntil = Date.now() + seconds * 1000;
            const btn = document.getElementById('tfw-send-btn');
            if (ticketCooldownTimer) clearInterval(ticketCooldownTimer);

            const tick = () => {
                const left = Math.ceil((ticketCooldownUntil - Date.now()) / 1000);
                if (!btn) return;
                if (left > 0) {
                    btn.disabled = true;
                    btn.textContent = `${left} сек...`;
                } else {
                    btn.disabled = false;
                    btn.textContent = 'Отправить';
                    clearInterval(ticketCooldownTimer);
                    ticketCooldownTimer = null;
                }
            };
            tick();
            ticketCooldownTimer = setInterval(tick, 250);
        }

        function closeChatActionPopover() {
            popoverChatId = null;
            document.getElementById('chat-action-popover')?.classList.remove('open');
        }

        document.addEventListener('click', () => {
            closeChatActionPopover();
            closeModelPopover();
        });

        function openChatActionPopover(chatId, anchorEl) {
            closeModelPopover();
            const pop = document.getElementById('chat-action-popover');
            if (popoverChatId === chatId && pop.classList.contains('open')) {
                closeChatActionPopover();
                return;
            }
            const target = chats.find(c => c.id === chatId);
            if (!target) return;

            popoverChatId = chatId;
            document.getElementById('cmenu-pin-label').textContent = target.pinned ? 'Открепить' : 'Закрепить';
            document.getElementById('cmenu-unread-label').textContent = target.unread ? 'Отметить прочитанным' : 'Отметить непрочитанным';
            document.getElementById('cmenu-delete').style.display = chats.length > 1 ? 'flex' : 'none';

            const rect = anchorEl.getBoundingClientRect();
            pop.classList.add('open');
            let left = rect.right + 6;
            if (left + 220 > window.innerWidth - 12) left = Math.max(12, rect.left - 224);
            let top = rect.top;
            if (top + 260 > window.innerHeight - 12) top = Math.max(12, window.innerHeight - 272);
            pop.style.left = `${left}px`;
            pop.style.top = `${top}px`;
        }

        function menuExportChat() {
            const target = chats.find(c => c.id === popoverChatId);
            closeChatActionPopover();
            if (!target) return;
            const content = `${sanitizeChatName(target.name)}\n\n` + (target.messages || [])
                .map(m => `[${m.role === 'user' ? 'Вы' : 'Rubinov AI'}]\n${stripColorTagsForStream(m.text || '')}`)
                .join('\n\n---\n\n');
            const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `${sanitizeChatName(target.name).slice(0, 30)}.txt`;
            a.click();
            URL.revokeObjectURL(url);
            showToast('Переписка экспортирована');
        }

        function menuShareChat() {
            const target = chats.find(c => c.id === popoverChatId);
            closeChatActionPopover();
            if (!target) return;
            const shareText = `${sanitizeChatName(target.name)}\n\n` + (target.messages || [])
                .map(m => `${m.role === 'user' ? 'Вы' : 'Rubinov AI'}: ${stripColorTagsForStream(m.text || '')}`)
                .join('\n\n');
            navigator.clipboard.writeText(shareText || window.location.href).then(() => {
                showToast('Чат скопирован в буфер обмена');
            }).catch(() => {});
        }

        function menuTogglePinChat() {
            const id = popoverChatId;
            closeChatActionPopover();
            if (id) togglePinChat(id);
        }

        function menuRenameChat() {
            const target = chats.find(c => c.id === popoverChatId);
            closeChatActionPopover();
            if (!target) return;
            const nextName = prompt('Новое название чата:', sanitizeChatName(target.name));
            if (nextName === null) return;
            const clean = nextName.trim().slice(0, 60) || 'Новый чат';
            target.name = clean;
            saveState();
            showToast('Название обновлено');
            fetch(`/api/chats/${target.id}/meta`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name: clean })
            }).catch(() => {});
        }

        function menuToggleUnreadChat() {
            const target = chats.find(c => c.id === popoverChatId);
            closeChatActionPopover();
            if (!target) return;
            target.unread = !target.unread;
            saveState();
            fetch(`/api/chats/${target.id}/meta`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ unread: target.unread })
            }).catch(() => {});
        }

        function menuClearChat() {
            const target = chats.find(c => c.id === popoverChatId);
            closeChatActionPopover();
            if (!target) return;
            target.messages = [];
            target.name = 'Новый чат';
            target.unread = false;
            saveState();
            showToast('Чат очищен');
            fetch(`/api/chats/${target.id}/clear`, { method: 'POST' }).catch(() => {});
        }

        function menuDeleteChat() {
            const id = popoverChatId;
            closeChatActionPopover();
            if (id && chats.length > 1) deleteChat(id);
        }

        function applyTicketIndicators(userUnreadCount, adminUnreadCount) {
            const uCount = Math.max(0, Number(userUnreadCount || 0));
            const aCount = Math.max(0, Number(adminUnreadCount || 0));

            if (myCurrentStatus === 'admin') {
                document.body.classList.add('role-admin');
                document.body.classList.remove('ticket-window-open');
            } else {
                document.body.classList.remove('role-admin');
            }

            const circleDot = document.getElementById('ticket-circle-red-dot');
            if (circleDot) {
                circleDot.textContent = uCount > 9 ? '9+' : (uCount > 0 ? String(uCount) : '');
                circleDot.classList.toggle('visible', uCount > 0 && myCurrentStatus !== 'admin');
            }

            const tfwDot = document.getElementById('tfw-header-red-dot');
            if (tfwDot) tfwDot.classList.toggle('visible', uCount > 0 && myCurrentStatus !== 'admin');

            const adminBtnDot = document.getElementById('admin-btn-red-dot');
            if (adminBtnDot) adminBtnDot.classList.toggle('visible', aCount > 0 && myCurrentStatus === 'admin');

            const adminBadge = document.getElementById('admin-tab-ticket-badge');
            if (adminBadge) {
                adminBadge.textContent = String(aCount);
                adminBadge.classList.toggle('visible', aCount > 0 && myCurrentStatus === 'admin');
            }
        }

        function toggleTicketFloatingWindow(forceOpen) {
            if (myCurrentStatus === 'admin') return;
            const shouldOpen = typeof forceOpen === 'boolean'
                ? forceOpen
                : !document.body.classList.contains('ticket-window-open');
            document.body.classList.toggle('ticket-window-open', shouldOpen);
            if (shouldOpen) loadFloatingTicketChat();
        }

        function startNewUserTicketMode() {
            ticketDraftNewMode = true;
            currentUserTicketId = null;
            const sel = document.getElementById('tfw-ticket-select');
            if (sel) sel.value = '__new__';
            renderUserTicketThread(null);
            document.getElementById('tfw-input')?.focus();
        }

        function selectUserTicket(val) {
            if (val === '__new__') {
                startNewUserTicketMode();
                return;
            }
            ticketDraftNewMode = false;
            currentUserTicketId = Number(val);
            const found = myTicketsCache.find(t => Number(t.id) === currentUserTicketId);
            renderUserTicketThread(found || null);
        }

        function renderUserTicketThread(ticket) {
            const bodyEl = document.getElementById('tfw-body');
            const subEl = document.getElementById('tfw-subtitle');
            const inputEl = document.getElementById('tfw-input');
            const sendBtn = document.getElementById('tfw-send-btn');

            if (!windowCurrentUserEmail) {
                subEl.textContent = 'Войдите через Google';
                bodyEl.innerHTML = '<div style="color:var(--text-muted); font-size:12px; text-align:center; margin:auto 0; padding:16px;">Войдите через Google, чтобы открыть тикеты.</div>';
                return;
            }

            if (!ticket) {
                subEl.textContent = `Новый тикет • ${windowCurrentUserEmail}`;
                if (inputEl) {
                    inputEl.disabled = false;
                    inputEl.placeholder = 'Опишите проблему — создастся новый тикет...';
                }
                if (sendBtn && Date.now() >= ticketCooldownUntil) sendBtn.disabled = false;
                bodyEl.innerHTML = '<div style="color:var(--text-muted); font-size:12px; text-align:center; margin:auto 0; padding:16px;">Выберите категорию и напишите сообщение — создастся новый тикет.</div>';
                return;
            }

            const isClosed = ticket.status === 'closed';
            subEl.textContent = `Тикет #${ticket.id} (${ticket.category || 'Общий'}) • ${ticket.status}`;
            if (inputEl) {
                inputEl.disabled = isClosed;
                inputEl.placeholder = isClosed ? 'Тикет закрыт. Нажмите «+ Новый»' : 'Написать в этот тикет...';
            }
            if (sendBtn && Date.now() >= ticketCooldownUntil) sendBtn.disabled = isClosed;

            const msgs = ticket.messages || [];
            bodyEl.innerHTML = msgs.map(m => {
                const isMine = m.sender_role === 'user';
                const isBot = m.sender_role === 'bot';
                const cls = isMine ? 'mine' : (isBot ? 'bot' : 'admin');
                const roleLabel = isMine ? 'Вы' : (isBot ? 'Бот' : 'Админ');
                return `
                    <div class="tg-bubble ${cls}">
                        <div class="tg-meta">${roleLabel} • ID #${m.id || 0}</div>
                        <div>${escapeHtml(m.message)}</div>
                    </div>
                `;
            }).join('');
            bodyEl.scrollTop = bodyEl.scrollHeight;
        }

        async function loadFloatingTicketChat() {
            if (myCurrentStatus === 'admin') return;
            const sel = document.getElementById('tfw-ticket-select');
            if (!windowCurrentUserEmail) {
                renderUserTicketThread(null);
                return;
            }
            try {
                await fetch('/api/tickets/my/mark-read', { method: 'POST' }).catch(() => {});
                const res = await fetch('/api/tickets/my');
                if (!res.ok) return;
                const data = await res.json();
                myTicketsCache = data.tickets || [];

                if (sel) {
                    const opts = ['<option value="__new__">+ Новый тикет</option>'];
                    myTicketsCache.forEach(t => {
                        const stText = t.status === 'closed' ? 'закрыт' : 'открыт';
                        opts.push(`<option value="${t.id}">#${t.id} (${stText})</option>`);
                    });
                    sel.innerHTML = opts.join('');
                }

                if (ticketDraftNewMode) {
                    if (sel) sel.value = '__new__';
                    renderUserTicketThread(null);
                } else {
                    const selected = myTicketsCache.find(t => Number(t.id) === Number(currentUserTicketId))
                        || myTicketsCache.find(t => t.status === 'open')
                        || myTicketsCache[0]
                        || null;
                    currentUserTicketId = selected ? selected.id : null;
                    if (sel) sel.value = currentUserTicketId ? String(currentUserTicketId) : '__new__';
                    renderUserTicketThread(selected);
                }
                checkUserStatusRealtime();
            } catch (e) {}
        }

        async function sendTicketFloatingMessage(e) {
            e.preventDefault();
            if (myCurrentStatus === 'admin') return;
            if (!windowCurrentUserEmail) {
                alert('Войдите через Google.');
                return;
            }
            if (Date.now() < ticketCooldownUntil) {
                const sec = Math.ceil((ticketCooldownUntil - Date.now()) / 1000);
                showTicketSpamHint(`Подождите ${sec} сек. перед следующей отправкой.`);
                return;
            }

            const input = document.getElementById('tfw-input');
            const category = document.getElementById('tfw-category-select')?.value || 'Общий вопрос';
            const text = (input.value || '').trim();
            if (!text) return;

            const norm = text.toLowerCase().replace(/\s+/g, ' ');
            if (lastSentTicketText && lastSentTicketText === norm) {
                showTicketSpamHint('Нельзя отправлять одинаковое сообщение подряд.');
                return;
            }

            const useCreate = ticketDraftNewMode || !currentUserTicketId;
            const endpoint = useCreate ? '/api/tickets/create' : `/api/tickets/${currentUserTicketId}/reply`;

            const res = await fetch(endpoint, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message: text, category })
            });

            if (!res.ok) {
                const err = await res.json().catch(() => ({ detail: 'Ошибка отправки' }));
                showTicketSpamHint(err.detail || 'Ошибка отправки');
                return;
            }

            const data = await res.json().catch(() => ({}));
            if (data.ticket_id) {
                currentUserTicketId = data.ticket_id;
                ticketDraftNewMode = false;
            }
            lastSentTicketText = norm;
            input.value = '';
            startTicketCooldown(4);
            await loadFloatingTicketChat();
            checkUserStatusRealtime();
        }

        function sanitizeChatName(name) {
            const trimmed = (name || '').trim();
            if (!trimmed || /^Новый (диалог|чат)(\s+\d+)?$/i.test(trimmed)) return 'Новый чат';
            return trimmed;
        }

        function buildTitleFromFirstSentence(text, hasFile) {
            const clean = (text || '').replace(/\s+/g, ' ').trim();
            if (!clean) return hasFile ? 'Изображение' : 'Новый чат';
            const match = clean.match(/^[^.!?]+/);
            let firstSentence = (match ? match[0] : clean).trim();
            firstSentence = firstSentence.replace(/^[\s"'«».,!?:;—–-]+|[\s"'«».,!?:;—–-]+$/g, '');
            if (!firstSentence) firstSentence = clean;
            if (firstSentence.length > 45) firstSentence = firstSentence.slice(0, 42).trim() + '...';
            return firstSentence;
        }

        function sortChatsList() {
            chats.sort((a, b) => {
                const pinDiff = (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0);
                if (pinDiff !== 0) return pinDiff;
                return Number(b.id || 0) - Number(a.id || 0);
            });
        }

        function selectModelVersion(ver) {
            selectedModelVersion = ver === '3.5' ? '3.5' : '2.5';
            localStorage.setItem('rubinov_gemini_ver_v60', selectedModelVersion);
            const label = selectedModelVersion === '3.5' ? 'Продвинутая модель' : 'Gemini 2.5';
            document.getElementById('sidebar-model-label').textContent = label;
            document.getElementById('active-model-badge').innerHTML = `<span>${label}</span><span style="font-size:10px; opacity:0.75;">▾</span>`;
            document.getElementById('mopt-25')?.classList.toggle('selected', selectedModelVersion === '2.5');
            document.getElementById('mopt-35')?.classList.toggle('selected', selectedModelVersion === '3.5');
            const c25 = document.getElementById('mopt-check-25');
            const c35 = document.getElementById('mopt-check-35');
            if (c25) c25.style.display = selectedModelVersion === '2.5' ? 'inline' : 'none';
            if (c35) c35.style.display = selectedModelVersion === '3.5' ? 'inline' : 'none';
        }

        function updateLimitLabel() {
            const limitEl = document.getElementById('sidebar-limit-info');
            if (!limitEl) return;
            if (myCurrentStatus === 'banned') {
                limitEl.textContent = '⛔ Заблокирован';
                limitEl.style.color = '#ffffff';
            } else if (myCurrentStatus === 'vip' || myCurrentStatus === 'admin') {
                limitEl.textContent = '♾ Безлимит';
                limitEl.style.color = '#ffffff';
            } else {
                const bonusStr = statusDataCache.bonus_requests > 0 ? ` (+${statusDataCache.bonus_requests})` : '';
                limitEl.textContent = `Запросы: ${statusDataCache.requests_used}/${statusDataCache.daily_limit}${bonusStr}`;
                limitEl.style.color = '#9aa0a6';
            }
        }

        function applyTextColors(rawText) {
            if (!rawText) return '';
            return rawText
                .replace(/\[green:([\s\S]*?)\]/gi, '<span class="txt-green">$1</span>')
                .replace(/\[blue:([\s\S]*?)\]/gi, '<span class="txt-blue">$1</span>')
                .replace(/\[purple:([\s\S]*?)\]/gi, '<span class="txt-purple">$1</span>')
                .replace(/\[gold:([\s\S]*?)\]/gi, '<span class="txt-gold">$1</span>');
        }

        function stripColorTagsForStream(rawText) {
            if (!rawText) return '';
            return rawText.replace(/\[(green|blue|purple|gold):([\s\S]*?)\]/gi, '$2');
        }

        function sanitizeRenderedHtml(container) {
            container.querySelectorAll('script, iframe, object, embed, form, meta, link').forEach(el => el.remove());
            container.querySelectorAll('*').forEach(el => {
                [...el.attributes].forEach(attr => {
                    const name = attr.name.toLowerCase();
                    const val = (attr.value || '').trim().toLowerCase();
                    if (name.startsWith('on')) {
                        el.removeAttribute(attr.name);
                    }
                    if ((name === 'href' || name === 'src') && val.startsWith('javascript:')) {
                        el.removeAttribute(attr.name);
                    }
                });
                if (el.tagName === 'A') {
                    el.setAttribute('target', '_blank');
                    el.setAttribute('rel', 'noopener noreferrer');
                }
            });
        }

        function extractTableMatrix(tableEl) {
            const rows = [];
            tableEl.querySelectorAll('tr').forEach(tr => {
                const cells = [...tr.querySelectorAll('th, td')].map(cell =>
                    (cell.innerText || '').replace(/\r?\n/g, ' ').trim()
                );
                if (cells.length) rows.push(cells);
            });
            return rows;
        }

        function copyTableMatrix(tableEl) {
            const rows = extractTableMatrix(tableEl);
            if (!rows.length) return;
            const tsv = rows.map(r => r.join('\t')).join('\n');
            navigator.clipboard.writeText(tsv).then(() => {
                showToast('Таблица скопирована');
            }).catch(() => {});
        }

        function exportTableToCsv(tableEl, index = 1) {
            const rows = extractTableMatrix(tableEl);
            if (!rows.length) return;
            const csv = rows.map(r => r.map(cell => {
                const escaped = String(cell).replace(/"/g, '""');
                return /[",\n\r;]/.test(escaped) ? `"${escaped}"` : escaped;
            }).join(',')).join('\r\n');
            const blob = new Blob(['\uFEFF' + csv], { type: 'text/csv;charset=utf-8;' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `rubinov_table_${index}.csv`;
            a.click();
            URL.revokeObjectURL(url);
            showToast('Таблица скачана в CSV');
        }

        function enhanceTables(container) {
            let tblIndex = 0;
            container.querySelectorAll('table').forEach(tbl => {
                if (tbl.closest('.table-block')) return;
                tblIndex += 1;
                const currentIdx = tblIndex;

                const block = document.createElement('div');
                block.className = 'table-block';

                const toolbar = document.createElement('div');
                toolbar.className = 'table-toolbar';

                const label = document.createElement('span');
                label.className = 'table-toolbar-label';
                label.textContent = `Таблица #${currentIdx}`;

                const actions = document.createElement('div');
                actions.className = 'table-toolbar-actions';

                const copyBtn = document.createElement('button');
                copyBtn.type = 'button';
                copyBtn.className = 'table-mini-btn';
                copyBtn.textContent = 'Копировать';
                copyBtn.onclick = () => copyTableMatrix(tbl);

                const csvBtn = document.createElement('button');
                csvBtn.type = 'button';
                csvBtn.className = 'table-mini-btn';
                csvBtn.textContent = 'CSV';
                csvBtn.onclick = () => exportTableToCsv(tbl, currentIdx);

                actions.appendChild(copyBtn);
                actions.appendChild(csvBtn);
                toolbar.appendChild(label);
                toolbar.appendChild(actions);

                const wrap = document.createElement('div');
                wrap.className = 'table-wrap';

                tbl.parentNode.insertBefore(block, tbl);
                wrap.appendChild(tbl);
                block.appendChild(toolbar);
                block.appendChild(wrap);
            });
        }

        function exportBotAnswerToDoc(bubbleEl) {
            if (!bubbleEl) return;
            const clone = bubbleEl.cloneNode(true);
            clone.querySelectorAll('.copy-code-btn, .table-toolbar').forEach(el => el.remove());
            const htmlDoc = `<!DOCTYPE html><html><head><meta charset="utf-8"><style>body{font-family:Arial,sans-serif;line-height:1.5;color:#111;}table{border-collapse:collapse;width:100%;margin:12px 0;}th,td{border:1px solid #888;padding:6px 10px;text-align:left;}pre{background:#f4f4f4;padding:10px;border-radius:6px;}</style></head><body>${clone.innerHTML}</body></html>`;
            const blob = new Blob([htmlDoc], { type: 'application/msword;charset=utf-8' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `rubinov_answer_${Date.now()}.doc`;
            a.click();
            URL.revokeObjectURL(url);
            showToast('Ответ сохранён в документ (.doc)');
        }

        function exportBotAnswerToPdf(bubbleEl) {
            if (!bubbleEl) return;
            const clone = bubbleEl.cloneNode(true);
            clone.querySelectorAll('.copy-code-btn, .table-toolbar').forEach(el => el.remove());
            const printWin = window.open('', '_blank', 'width=800,height=900');
            if (!printWin) {
                showToast('Разрешите всплывающие окна для PDF');
                return;
            }
            printWin.document.write(`<!DOCTYPE html><html><head><meta charset="utf-8"><title>Rubinov AI — Ответ</title><style>body{font-family:'Plus Jakarta Sans',Arial,sans-serif;line-height:1.6;color:#111;padding:28px;max-width:780px;margin:0 auto;}h1,h2,h3{margin-top:18px;}table{border-collapse:collapse;width:100%;margin:14px 0;}th,td{border:1px solid #bbb;padding:8px 10px;text-align:left;}pre{background:#f3f4f6;padding:12px;border-radius:8px;overflow:auto;}blockquote{border-left:3px solid #666;padding-left:12px;color:#444;margin:12px 0;}</style></head><body>${clone.innerHTML}<script>window.onload=function(){window.print();};<\/script></body></html>`);
            printWin.document.close();
        }

        async function syncChatsFromServer(forceRender = false) {
            if (isGenerating || streamInterval) return;
            const promptEl = document.getElementById('prompt-input');
            if (promptEl && document.activeElement === promptEl && promptEl.value.trim().length > 0) return;
            try {
                const res = await fetch('/api/chats');
                if (!res.ok) return;
                const data = await res.json();
                if (data.authenticated && Array.isArray(data.chats) && data.chats.length > 0) {
                    const serverNormalized = data.chats.map(c => ({
                        ...c,
                        name: sanitizeChatName(c.name),
                        pinned: Boolean(c.pinned),
                        unread: Boolean(c.unread)
                    }));
                    const prevSnapshot = JSON.stringify(chats.map(c => ({ id: c.id, name: c.name, pinned: c.pinned, unread: c.unread, len: (c.messages || []).length })));
                    const nextSnapshot = JSON.stringify(serverNormalized.map(c => ({ id: c.id, name: c.name, pinned: c.pinned, unread: c.unread, len: (c.messages || []).length })));

                    if (forceRender || prevSnapshot !== nextSnapshot) {
                        const localById = new Map(chats.map(c => [c.id, c]));
                        chats = serverNormalized.map(sc => {
                            const localChat = localById.get(sc.id);
                            if (localChat && Array.isArray(localChat.messages) && localChat.messages.length > (sc.messages || []).length) {
                                return { ...sc, messages: localChat.messages };
                            }
                            return sc;
                        });
                        sortChatsList();
                        if (!currentChatId || !chats.find(c => c.id === currentChatId)) currentChatId = chats[0].id;
                        localStorage.setItem('rubinov_chats_v60', JSON.stringify(chats));
                        localStorage.setItem('rubinov_active_chat_v60', currentChatId);
                        renderChats();
                    }
                }
            } catch (e) {}
        }

        async function checkUserStatusRealtime() {
            try {
                const res = await fetch('/api/status-check');
                if (res.ok) {
                    const data = await res.json();
                    windowCurrentUserEmail = (data.email || '').toLowerCase();
                    statusDataCache = {
                        requests_used: data.requests_used || 0,
                        daily_limit: data.daily_limit || 50,
                        bonus_requests: data.bonus_requests || 0,
                        unread_for_user: data.unread_for_user || 0,
                        unread_for_admin: data.unread_for_admin || 0
                    };
                    if (myCurrentStatus !== 'guest' && myCurrentStatus !== data.status) location.reload();
                    myCurrentStatus = data.status;
                    updateLimitLabel();
                    applyTicketIndicators(statusDataCache.unread_for_user, statusDataCache.unread_for_admin);
                }
            } catch (e) {}
        }

        setInterval(checkUserStatusRealtime, 5000);
        setInterval(() => {
            if (document.body.classList.contains('ticket-window-open') && myCurrentStatus !== 'admin') loadFloatingTicketChat();
        }, 4500);
        setInterval(() => syncChatsFromServer(false), 5000);
        checkUserStatusRealtime();
        syncChatsFromServer(true);

        chats = chats.map(c => ({ ...c, name: sanitizeChatName(c.name), pinned: Boolean(c.pinned), unread: Boolean(c.unread) }));
        if (chats.length === 0) {
            const initialChat = { id: Date.now().toString(), name: 'Новый чат', pinned: false, unread: false, messages: [] };
            chats.push(initialChat);
            currentChatId = initialChat.id;
            saveState();
        } else if (!currentChatId || !chats.find(c => c.id === currentChatId)) {
            sortChatsList();
            currentChatId = chats[0].id;
        }

        function saveState() {
            sortChatsList();
            localStorage.setItem('rubinov_chats_v60', JSON.stringify(chats));
            localStorage.setItem('rubinov_active_chat_v60', currentChatId);
            renderChats();
        }

        function togglePinChat(id) {
            const target = chats.find(c => c.id === id);
            if (!target) return;
            target.pinned = !target.pinned;
            saveState();
            showToast(target.pinned ? 'Чат закреплён' : 'Чат откреплён');
            fetch(`/api/chats/${id}/pin`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ pinned: target.pinned })
            }).catch(() => {});
        }

        function stopActiveAnimations() {
            if (streamInterval) { clearInterval(streamInterval); streamInterval = null; }
            if (loaderTimerInterval) { clearInterval(loaderTimerInterval); loaderTimerInterval = null; }
        }

        function toggleSidebar() {
            closeChatActionPopover();
            if (window.innerWidth <= 1024) {
                document.getElementById('sidebar').classList.toggle('mobile-open');
                document.getElementById('sidebar-overlay').classList.toggle('active');
            } else {
                document.body.classList.toggle('sidebar-collapsed');
            }
        }

        function toggleAdminModal(show) {
            const modal = document.getElementById('admin-modal');
            if (!modal) return;
            if (show) {
                modal.classList.add('active');
                refreshAdminData();
            } else {
                modal.classList.remove('active');
            }
        }

        function refreshAdminData() {
            loadAdminUsers();
            loadAdminTickets(true);
            loadAdminLogs();
        }

        function handleAdminSearchInput() {
            adminSearchQuery = (document.getElementById('admin-search-input')?.value || '').trim().toLowerCase();
            renderUsersTable();
            renderAdminTicketsList();
        }

        function updateAdminStats() {
            const elTotal = document.getElementById('adm-stat-total');
            if (!elTotal) return;
            elTotal.textContent = String(allUsersCache.length);
            document.getElementById('adm-stat-vip').textContent = String(allUsersCache.filter(u => u.status === 'vip' || u.status === 'admin').length);
            document.getElementById('adm-stat-banned').textContent = String(allUsersCache.filter(u => u.status === 'banned').length);
            document.getElementById('adm-stat-tickets').textContent = String(adminTicketsCache.filter(t => t.status === 'open').length);
        }

        function switchAdminTab(tab) {
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            document.getElementById('admin-tab-users').style.display = tab === 'users' ? 'flex' : 'none';
            document.getElementById('admin-tab-tickets').style.display = tab === 'tickets' ? 'flex' : 'none';
            document.getElementById('admin-tab-logs').style.display = tab === 'logs' ? 'flex' : 'none';

            if (tab === 'users') {
                document.getElementById('tab-users-btn').classList.add('active');
                loadAdminUsers();
            } else if (tab === 'tickets') {
                document.getElementById('tab-tickets-btn').classList.add('active');
                loadAdminTickets(false);
            } else {
                document.getElementById('tab-logs-btn').classList.add('active');
                loadAdminLogs();
            }
        }

        async function loadAdminLogs() {
            const container = document.getElementById('admin-logs-list');
            if (!container) return;
            try {
                const res = await fetch('/api/admin/logs');
                if (!res.ok) return;
                const data = await res.json();
                const logs = data.logs || [];
                if (!logs.length) {
                    container.innerHTML = '<div style="color:var(--text-muted); text-align:center; padding:24px;">Журнал действий пока пуст.</div>';
                    return;
                }
                container.innerHTML = logs.map(l => `
                    <div class="ticket-card" style="cursor:default;">
                        <div class="ticket-header">
                            <span><b>${escapeHtml(l.admin_email)}</b> → ${escapeHtml(l.action)}</span>
                            <span>${escapeHtml((l.created_at || '').slice(0, 16))}</span>
                        </div>
                        ${l.target ? `<div style="font-size:11.5px; color:var(--text-muted);">Цель: ${escapeHtml(l.target)}</div>` : ''}
                    </div>
                `).join('');
            } catch (e) {}
        }

        function setAdminQueueSort(mode) {
            adminQueueSort = mode;
            document.getElementById('admin-sort-queue-btn').classList.toggle('active', mode === 'queue');
            document.getElementById('admin-sort-latest-btn').classList.toggle('active', mode === 'latest');
            loadAdminTickets(false);
        }

        function setAdminTicketStatusFilter(st) {
            adminTicketStatusFilter = st;
            ['all', 'open', 'closed'].forEach(k => document.getElementById(`tfilter-${k}`)?.classList.toggle('active', k === st));
            renderAdminTicketsList();
        }

        async function loadAdminUsers() {
            const tbody = document.getElementById('admin-users-list');
            if (!tbody) return;
            try {
                const res = await fetch('/api/admin/users');
                const data = await res.json();
                allUsersCache = data.users || [];
                updateAdminStats();
                renderUsersTable();
            } catch (e) {}
        }

        function filterAdminUsers(filter, btn) {
            currentFilter = filter;
            btn.parentElement.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            renderUsersTable();
        }

        function renderUsersTable() {
            const tbody = document.getElementById('admin-users-list');
            if (!tbody) return;
            tbody.innerHTML = '';
            const filtered = allUsersCache.filter(u => {
                const statusMatch = currentFilter === 'all' ? true : u.status === currentFilter;
                const queryMatch = !adminSearchQuery
                    ? true
                    : (u.email || '').toLowerCase().includes(adminSearchQuery) || (u.status || '').toLowerCase().includes(adminSearchQuery);
                return statusMatch && queryMatch;
            });

            const shownEl = document.getElementById('adm-users-shown-count');
            if (shownEl) shownEl.textContent = String(filtered.length);

            filtered.forEach(u => {
                const tr = document.createElement('tr');
                const isSuper = (u.email.toLowerCase() === SUPER_ADMIN_EMAIL);
                let actionHtml = isSuper
                    ? '<span style="color:#ffffff; font-weight:700; font-size:11.5px;">Главный администратор</span>'
                    : `
                    <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
                        <select onchange="updateUserStatus('${u.email}', this.value)">
                            <option value="free" ${u.status === 'free' ? 'selected' : ''}>Free</option>
                            <option value="vip" ${u.status === 'vip' ? 'selected' : ''}>VIP</option>
                            <option value="admin" ${u.status === 'admin' ? 'selected' : ''}>Admin</option>
                            <option value="banned" ${u.status === 'banned' ? 'selected' : ''}>Ban</option>
                        </select>
                        <button type="button" class="filter-btn" onclick="grantBonus('${u.email}', 100)">+100</button>
                    </div>
                `;
                tr.innerHTML = `
                    <td style="word-break:break-all; font-weight:600;">${escapeHtml(u.email)}</td>
                    <td><span class="status-badge badge-${u.status}">${u.status}</span></td>
                    <td><b>${u.requests_count}</b> запр. • бонус: <b>+${u.bonus_requests}</b></td>
                    <td>${actionHtml}</td>
                `;
                tbody.appendChild(tr);
            });
        }

        async function updateUserStatus(email, status) {
            await fetch('/api/admin/update-status', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ email, status })
            });
            showToast(`Статус ${email}: ${status}`);
            loadAdminUsers();
        }

        async function grantBonus(email, amount = 100) {
            await fetch('/api/admin/update-status', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ email, add_bonus: amount })
            });
            showToast(`Начислено +${amount} запросов`);
            loadAdminUsers();
        }

        async function loadAdminTickets(silentStatsOnly = false) {
            const res = await fetch(`/api/admin/tickets?sort=${encodeURIComponent(adminQueueSort)}`);
            const data = await res.json();
            adminTicketsCache = data.tickets || [];
            updateAdminStats();
            if (!silentStatsOnly) renderAdminTicketsList();
        }

        function renderAdminTicketsList() {
            const container = document.getElementById('admin-tickets-list');
            if (!container) return;
            const list = adminTicketsCache.filter(t => {
                const stMatch = adminTicketStatusFilter === 'all' ? true : t.status === adminTicketStatusFilter;
                const qMatch = !adminSearchQuery
                    ? true
                    : String(t.id).includes(adminSearchQuery) ||
                      (t.user_email || '').toLowerCase().includes(adminSearchQuery) ||
                      (t.message || '').toLowerCase().includes(adminSearchQuery);
                return stMatch && qMatch;
            });

            container.innerHTML = '';
            list.forEach((t, idx) => {
                const card = document.createElement('div');
                card.className = `ticket-card ${(t.unread_count || 0) > 0 ? 'has-unread' : ''}`;
                card.onclick = () => openTicketDetail(t.id);
                card.innerHTML = `
                    <div class="ticket-header">
                        <span><b>Тикет #${t.id}</b> [${escapeHtml(t.category || 'Общий')}] • <b>${escapeHtml(t.user_email)}</b></span>
                        <div style="display:flex; align-items:center; gap:6px;">
                            ${(t.unread_count || 0) > 0 ? `<span class="red-alert-badge visible">${t.unread_count}</span>` : ''}
                            <span class="status-badge badge-${t.status}">${t.status}</span>
                        </div>
                    </div>
                    <div class="ticket-msg">${escapeHtml(t.message)}</div>
                `;
                container.appendChild(card);
            });
        }

        async function openTicketDetail(ticketId) {
            activeTicketId = ticketId;
            const modal = document.getElementById('ticket-detail-modal');
            const bodyEl = document.getElementById('ticket-detail-body');
            modal.classList.add('active');

            const res = await fetch(`/api/tickets/${ticketId}`);
            if (!res.ok) return;
            const data = await res.json();
            activeTicketStatus = data.ticket.status || 'open';
            document.getElementById('ticket-detail-title').textContent = `Тикет #${data.ticket.id} (${data.ticket.category || 'Общий'})`;
            document.getElementById('ticket-detail-sub').textContent = `Отправитель: ${data.ticket.user_email}`;

            const badge = document.getElementById('ticket-detail-status-badge');
            badge.textContent = activeTicketStatus;
            badge.className = `status-badge badge-${activeTicketStatus}`;
            document.getElementById('ticket-toggle-status-btn').textContent = activeTicketStatus === 'open' ? 'Закрыть заявку' : 'Открыть повторно';

            bodyEl.innerHTML = '';
            const thread = document.createElement('div');
            thread.className = 'ticket-thread';
            (data.messages || []).forEach(m => {
                const b = document.createElement('div');
                b.className = `ticket-bubble ${m.sender_role === 'admin' ? 'admin-msg' : ''}`;
                b.innerHTML = `
                    <div class="ticket-bubble-meta">
                        <span><b>${escapeHtml(m.sender)}</b></span>
                        <span>${escapeHtml((m.created_at || '').slice(0, 16))}</span>
                    </div>
                    <div>${escapeHtml(m.message)}</div>
                `;
                thread.appendChild(b);
            });
            bodyEl.appendChild(thread);
            bodyEl.scrollTop = bodyEl.scrollHeight;
            checkUserStatusRealtime();
            loadAdminTickets(false);
        }

        function closeTicketDetail() {
            activeTicketId = null;
            document.getElementById('ticket-detail-modal')?.classList.remove('active');
        }

        async function sendTicketReply(e) {
            e.preventDefault();
            if (!activeTicketId) return;
            const input = document.getElementById('ticket-reply-input');
            const message = input.value.trim();
            if (!message) return;
            const res = await fetch(`/api/tickets/${activeTicketId}/reply`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message })
            });
            if (res.ok) {
                input.value = '';
                showToast('Ответ отправлен');
                openTicketDetail(activeTicketId);
            }
        }

        async function toggleTicketStatus() {
            if (!activeTicketId) return;
            const nextStatus = activeTicketStatus === 'open' ? 'closed' : 'open';
            const res = await fetch(`/api/tickets/${activeTicketId}/reply`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ status: nextStatus })
            });
            if (res.ok) {
                showToast(nextStatus === 'closed' ? 'Заявка закрыта' : 'Заявка открыта повторно');
                openTicketDetail(activeTicketId);
            }
        }

        function checkFilePermissionAndOpen() {
            if (myCurrentStatus === 'banned') {
                alert('Доступ заблокирован.');
                return;
            }
            if (myCurrentStatus === 'free' || myCurrentStatus === 'guest') {
                showToast('Загрузка фото доступна для VIP-аккаунтов');
                return;
            }
            document.getElementById('file-input').click();
        }

        function renderChats() {
            sortChatsList();
            const list = document.getElementById('chats-list');
            const searchQ = (document.getElementById('sidebar-chat-search')?.value || '').trim().toLowerCase();
            list.innerHTML = '';
            document.getElementById('chat-count').textContent = chats.length;

            const filteredChats = chats.filter(c => {
                if (!searchQ) return true;
                const titleMatch = sanitizeChatName(c.name).toLowerCase().includes(searchQ);
                const msgMatch = (c.messages || []).some(m => (m.text || '').toLowerCase().includes(searchQ));
                return titleMatch || msgMatch;
            });

            filteredChats.forEach(chat => {
                const displayName = sanitizeChatName(chat.name);
                chat.name = displayName;
                const item = document.createElement('div');
                item.className = `chat-item ${chat.id === currentChatId ? 'active' : ''} ${chat.pinned ? 'pinned' : ''}`;
                item.onclick = () => switchChat(chat.id);
                item.innerHTML = `
                    ${chat.unread ? '<span class="unread-dot"></span>' : ''}
                    <span class="chat-item-title">${chat.pinned ? '📌 ' : ''}${escapeHtml(displayName)}</span>
                    <button type="button" class="chat-icon-btn" onclick="event.stopPropagation(); openChatActionPopover('${chat.id}', this)">⋮</button>
                `;
                list.appendChild(item);
            });

            const active = chats.find(c => c.id === currentChatId);
            if (active) {
                const titleText = sanitizeChatName(active.name);
                document.getElementById('current-chat-title').textContent = (active.pinned ? '📌 ' : '') + titleText;
                renderMessages(active.messages);
            }
        }

        function switchChat(id) {
            closeChatActionPopover();
            if (activeController) activeController.abort();
            stopActiveAnimations();
            currentChatId = id;
            const target = chats.find(c => c.id === id);
            if (target && target.unread) {
                target.unread = false;
                fetch(`/api/chats/${id}/meta`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ unread: false })
                }).catch(() => {});
            }
            setGeneratingState(false);
            saveState();
            if (window.innerWidth <= 1024) toggleSidebar();
        }

        async function createNewChat() {
            closeChatActionPopover();
            if (activeController) activeController.abort();
            stopActiveAnimations();
            const newId = Date.now().toString();
            const newChat = { id: newId, name: 'Новый чат', pinned: false, unread: false, messages: [] };
            chats.unshift(newChat);
            currentChatId = newId;
            setGeneratingState(false);
            saveState();
            if (window.innerWidth <= 1024) toggleSidebar();

            fetch('/api/chats/create', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: newId, name: 'Новый чат', pinned: false })
            }).catch(() => {});
        }

        function deleteChat(id) {
            chats = chats.filter(c => c.id !== id);
            if (currentChatId === id) currentChatId = chats[0].id;
            saveState();
            fetch(`/api/chats/${id}`, { method: 'DELETE' }).catch(() => {});
        }

        function triggerImageGenerationPrompt() {
            const input = document.getElementById('prompt-input');
            input.value = "Нарисуй: ";
            input.focus();
        }

        function copyBotMessage(text) {
            navigator.clipboard.writeText(stripColorTagsForStream(text || '')).then(() => {
                showToast('Ответ скопирован');
            }).catch(() => {});
        }

        function continueDiscussion() {
            if (isGenerating) return;
            document.getElementById('prompt-input').value = 'Продолжи подробнее';
            handleActionButton();
        }

        function regenerateLastPrompt() {
            if (isGenerating) return;
            const activeChat = chats.find(c => c.id === currentChatId);
            if (!activeChat || !activeChat.messages.length) return;
            let lastUserMsg = '';
            for (let i = activeChat.messages.length - 1; i >= 0; i--) {
                if (activeChat.messages[i].role === 'user') {
                    lastUserMsg = activeChat.messages[i].text || '';
                    break;
                }
            }
            if (!lastUserMsg) return;
            document.getElementById('prompt-input').value = lastUserMsg;
            handleActionButton();
        }

        function enhanceCodeBlocks(container) {
            container.querySelectorAll('pre').forEach(pre => {
                if (pre.querySelector('.copy-code-btn')) return;
                const btn = document.createElement('button');
                btn.className = 'copy-code-btn';
                btn.textContent = 'Копировать';
                btn.onclick = () => {
                    const codeText = pre.querySelector('code') ? pre.querySelector('code').innerText : pre.innerText;
                    navigator.clipboard.writeText(codeText);
                    btn.textContent = 'Скопировано ✓';
                    setTimeout(() => btn.textContent = 'Копировать', 1500);
                };
                pre.appendChild(btn);
            });
        }

        function renderMarkdownInto(bubble, text) {
            const rawHtml = window.marked ? window.marked.parse(applyTextColors(text || '')) : escapeHtml(text || '');
            bubble.innerHTML = rawHtml;
            sanitizeRenderedHtml(bubble);
            enhanceTables(bubble);
            enhanceCodeBlocks(bubble);
        }

        function renderMessages(messages) {
            const chatContainer = document.getElementById('chat-container');
            chatContainer.innerHTML = '';

            if (messages.length === 0) {
                const welcome = document.createElement('div');
                welcome.className = 'welcome-dashboard';
                welcome.innerHTML = `
                    <div class="hero-greeting">
                        <h1>Чем займёмся сегодня?</h1>
                        <p>Ваш персональный AI-помощник: код, обучение, работа с документами и генерация картинок.</p>
                    </div>
                    <div class="quick-prompts-grid">
                        <button type="button" class="quick-prompt-card" onclick="startModeFromCard('code', 'Опишите задачу по коду или вставьте ошибку...')">
                            <strong>💻 Программирование</strong>
                            <span>Помощь с кодом, отладка и архитектура</span>
                        </button>
                        <button type="button" class="quick-prompt-card" onclick="triggerImageGenerationPrompt()">
                            <strong>🎨 Изображения</strong>
                            <span>Создание картинок по описанию</span>
                        </button>
                        <button type="button" class="quick-prompt-card" onclick="startModeFromCard('study', 'Какую тему разобрать простыми словами?')">
                            <strong>📚 Обучение</strong>
                            <span>Объяснения сложного и разбор задач</span>
                        </button>
                        <button type="button" class="quick-prompt-card" onclick="startModeFromCard('docs', 'Вставьте текст для анализа или оформления...')">
                            <strong>📄 Документы</strong>
                            <span>Анализ текста, тезисы и редактура</span>
                        </button>
                    </div>
                `;
                chatContainer.appendChild(welcome);
                return;
            }

            const lastBotIdx = (() => {
                for (let i = messages.length - 1; i >= 0; i--) {
                    if (messages[i].role === 'bot') return i;
                }
                return -1;
            })();

            messages.forEach((msg, idx) => {
                const row = document.createElement('div');
                row.className = `msg-row ${msg.role === 'user' ? 'user-row' : 'bot-row'}`;

                if (msg.role === 'user') {
                    const bubble = document.createElement('div');
                    bubble.className = 'msg-user';
                    let html = '';
                    if (msg.file_data) html += `<img src="${msg.file_data}" class="chat-image-thumb" alt="Фото" />`;
                    else if (msg.file_name) html += `<div class="file-preview-tag">📎 ${escapeHtml(msg.file_name)}</div>`;
                    if (msg.text) html += `<div>${escapeHtml(msg.text)}</div>`;
                    bubble.innerHTML = html;
                    row.appendChild(bubble);
                } else {
                    if (idx === lastBotIdx && typeof msg.elapsedSec === 'number') {
                        const timerEl = document.createElement('div');
                        timerEl.className = 'think-timer';
                        timerEl.textContent = `Думал ${msg.elapsedSec.toFixed(1)} сек`;
                        row.appendChild(timerEl);
                    }
                    const bubble = document.createElement('div');
                    bubble.className = msg.isNotice ? 'msg-bot msg-info-notice' : 'msg-bot';
                    renderMarkdownInto(bubble, msg.text || '');
                    row.appendChild(bubble);

                    if (!msg.isNotice) {
                        const actions = document.createElement('div');
                        actions.className = 'bot-actions-bar';

                        const copyBtn = document.createElement('button');
                        copyBtn.type = 'button';
                        copyBtn.className = 'bot-quick-btn';
                        copyBtn.textContent = 'Копировать';
                        copyBtn.onclick = () => copyBotMessage(msg.text || '');
                        actions.appendChild(copyBtn);

                        const speakBtn = document.createElement('button');
                        speakBtn.type = 'button';
                        speakBtn.className = 'bot-quick-btn';
                        speakBtn.textContent = 'Озвучить';
                        speakBtn.onclick = () => speakText(msg.text || '');
                        actions.appendChild(speakBtn);

                        const docBtn = document.createElement('button');
                        docBtn.type = 'button';
                        docBtn.className = 'bot-quick-btn';
                        docBtn.textContent = 'DOC';
                        docBtn.onclick = () => exportBotAnswerToDoc(bubble);
                        actions.appendChild(docBtn);

                        const pdfBtn = document.createElement('button');
                        pdfBtn.type = 'button';
                        pdfBtn.className = 'bot-quick-btn';
                        pdfBtn.textContent = 'PDF';
                        pdfBtn.onclick = () => exportBotAnswerToPdf(bubble);
                        actions.appendChild(pdfBtn);

                        const upBtn = document.createElement('button');
                        upBtn.type = 'button';
                        upBtn.className = `bot-quick-btn ${msg.vote === 'up' ? 'active-vote' : ''}`;
                        upBtn.textContent = '👍';
                        upBtn.onclick = () => { msg.vote = 'up'; saveState(); showToast('Оценка учтена'); };
                        actions.appendChild(upBtn);

                        const downBtn = document.createElement('button');
                        downBtn.type = 'button';
                        downBtn.className = `bot-quick-btn ${msg.vote === 'down' ? 'active-vote' : ''}`;
                        downBtn.textContent = '👎';
                        downBtn.onclick = () => { msg.vote = 'down'; saveState(); showToast('Оценка учтена'); };
                        actions.appendChild(downBtn);

                        if (idx === lastBotIdx) {
                            const regenBtn = document.createElement('button');
                            regenBtn.type = 'button';
                            regenBtn.className = 'bot-quick-btn';
                            regenBtn.textContent = 'Повторить';
                            regenBtn.onclick = () => regenerateLastPrompt();
                            actions.appendChild(regenBtn);

                            const contBtn = document.createElement('button');
                            contBtn.type = 'button';
                            contBtn.className = 'bot-quick-btn';
                            contBtn.textContent = 'Продолжить';
                            contBtn.onclick = () => continueDiscussion();
                            actions.appendChild(contBtn);
                        }
                        row.appendChild(actions);
                    }
                }

                chatContainer.appendChild(row);
            });

            chatContainer.scrollTop = chatContainer.scrollHeight;
        }

        function streamBotResponse(activeChat, fullText, elapsedSec, isNotice) {
            stopActiveAnimations();
            activeChat.messages.forEach(m => { if (m.role === 'bot') delete m.elapsedSec; });

            activeChat.messages.push({ role: 'bot', text: fullText, isNotice, elapsedSec });
            localStorage.setItem('rubinov_chats_v60', JSON.stringify(chats));
            localStorage.setItem('rubinov_active_chat_v60', currentChatId);

            renderMessages(activeChat.messages);

            const botBubbles = document.querySelectorAll('#chat-container .msg-row.bot-row .msg-bot');
            const targetBubble = botBubbles[botBubbles.length - 1];
            if (!targetBubble) return;

            const plain = stripColorTagsForStream(fullText || '');
            const hasRichBlocks = plain.includes('<img ') || /(^|\n)\s*\|.+\|/.test(plain) || /(^|\n)\s*```/.test(plain);
            if (!plain || hasRichBlocks) {
                renderMarkdownInto(targetBubble, fullText);
                return;
            }

            let pos = 0;
            const step = Math.max(3, Math.ceil(plain.length / 75));
            targetBubble.textContent = '';

            streamInterval = setInterval(() => {
                pos = Math.min(plain.length, pos + step);
                targetBubble.textContent = plain.slice(0, pos);

                if (pos >= plain.length) {
                    clearInterval(streamInterval);
                    streamInterval = null;
                    renderMarkdownInto(targetBubble, fullText);
                    document.getElementById('chat-container').scrollTop = document.getElementById('chat-container').scrollHeight;
                }
            }, 18);
        }

        function handleKeyPress(e) {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                handleActionButton();
            }
        }

        function handleFileSelect(e) {
            const file = e.target.files[0];
            if (!file) return;
            selectedFile = file;
            const reader = new FileReader();
            reader.onload = function(uploadEvent) {
                selectedFileBase64 = uploadEvent.target.result;
                document.getElementById('file-name-text').textContent = `📎 ${file.name}`;
                document.getElementById('file-info-bar').style.display = 'flex';
            };
            reader.readAsDataURL(file);
        }

        function removeSelectedFile() {
            selectedFile = null;
            selectedFileBase64 = null;
            document.getElementById('file-input').value = '';
            document.getElementById('file-info-bar').style.display = 'none';
        }

        function setGeneratingState(generating) {
            isGenerating = generating;
            const btn = document.getElementById('action-btn');
            if (generating) {
                btn.textContent = 'Стоп';
                btn.classList.add('cancel-mode');
            } else {
                btn.textContent = 'Отправить';
                btn.classList.remove('cancel-mode');
            }
        }

        function handleActionButton() {
            closeChatActionPopover();
            closeModelPopover();
            if (isGenerating) {
                if (activeController) {
                    activeController.abort();
                    activeController = null;
                }
                stopActiveAnimations();
                setGeneratingState(false);
                removeLoader();
                return;
            }

            const input = document.getElementById('prompt-input');
            const text = input.value.trim();
            if (!text && !selectedFile) return;

            const activeChat = chats.find(c => c.id === currentChatId);
            if (!activeChat) return;

            stopActiveAnimations();
            activeChat.messages.forEach(m => { if (m.role === 'bot') delete m.elapsedSec; });

            const historySnapshot = activeChat.messages
                .filter(m => !m.isNotice)
                .slice(-6)
                .map(m => ({ role: m.role, text: m.text }));

            const isFirstMessage = activeChat.messages.length === 0 || /^Новый (диалог|чат)(\s+\d+)?$/i.test((activeChat.name || '').trim());
            if (isFirstMessage) {
                activeChat.name = buildTitleFromFirstSentence(text, Boolean(selectedFile));
            }

            const currentFile = selectedFile;
            const currentFileBase64 = selectedFileBase64;

            activeChat.messages.push({
                role: 'user',
                text: text,
                file_name: currentFile ? currentFile.name : null,
                file_data: currentFileBase64
            });
            saveState();

            input.value = '';
            removeSelectedFile();

            const startTime = performance.now();
            showLoader(startTime);
            setGeneratingState(true);

            activeController = new AbortController();
            const formData = new FormData();
            formData.append('prompt', text);
            formData.append('model_version', selectedModelVersion);
            formData.append('mode', selectedChatMode);
            formData.append('chat_id', activeChat.id);
            formData.append('history_json', JSON.stringify(historySnapshot));
            if (currentFile) formData.append('file', currentFile);

            fetch('/api/chat', {
                method: 'POST',
                body: formData,
                signal: activeController.signal
            })
            .then(async res => {
                if (!res.ok) {
                    const errData = await res.json().catch(() => ({ detail: 'Не удалось получить ответ от сервера.' }));
                    throw new Error(errData.detail || 'Не удалось получить ответ от сервера.');
                }
                return res.json();
            })
            .then(data => {
                const elapsedSec = (performance.now() - startTime) / 1000;
                removeLoader();
                setGeneratingState(false);
                activeController = null;
                streamBotResponse(activeChat, data.response, elapsedSec, false);
                checkUserStatusRealtime();
            })
            .catch(err => {
                const elapsedSec = (performance.now() - startTime) / 1000;
                removeLoader();
                setGeneratingState(false);
                if (err.name === 'AbortError') {
                    streamBotResponse(activeChat, 'Генерация остановлена.', elapsedSec, true);
                    return;
                }
                activeController = null;
                streamBotResponse(activeChat, `**Подсказка:** ${err.message}`, elapsedSec, true);
            });
        }

        function showLoader(startTime) {
            removeLoader();
            const container = document.getElementById('chat-container');
            const loaderRow = document.createElement('div');
            loaderRow.className = 'msg-row bot-row';
            loaderRow.id = 'active-loader';
            loaderRow.innerHTML = `
                <div class="loader-box">
                    <div class="spinner"></div>
                    <span id="loader-timer-text">Думаю... 0.0 сек</span>
                </div>
            `;
            container.appendChild(loaderRow);
            container.scrollTop = container.scrollHeight;

            loaderTimerInterval = setInterval(() => {
                const el = document.getElementById('loader-timer-text');
                if (!el) return;
                const sec = ((performance.now() - startTime) / 1000).toFixed(1);
                el.textContent = `Думаю... ${sec} сек`;
            }, 100);
        }

        function removeLoader() {
            if (loaderTimerInterval) { clearInterval(loaderTimerInterval); loaderTimerInterval = null; }
            document.getElementById('active-loader')?.remove();
        }

        function escapeHtml(str) {
            if (!str) return '';
            return str
                .replace(/&/g, "&amp;")
                .replace(/</g, "&lt;")
                .replace(/>/g, "&gt;")
                .replace(/"/g, "&quot;")
                .replace(/'/g, "&#039;");
        }

        selectModelVersion(selectedModelVersion);
        selectChatMode(selectedChatMode);
        renderChats();
    </script>
</body>
</html>"""
