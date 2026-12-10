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
    secret_key=os.getenv("SESSION_SECRET_KEY", "rubinov-ai-prod-secret-key-2026-v6"),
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

MODEL_MAP = {
    "2.5": "gemini-2.5-flash",
    "3.5": "gemini-3.5-flash-lite",
}

GENERATED_DIR = "./generated_images"
os.makedirs(GENERATED_DIR, exist_ok=True)

TOUCH_BG_PATH = os.path.join(GENERATED_DIR, "touch_bg_332bb862f5c87aba62c47dffcf4979b0.jpg")


def _load_touch_bg_data_uri() -> str:
    candidates = [
        TOUCH_BG_PATH,
        "./332bb862f5c87aba62c47dffcf4979b0.jpg",
    ]
    for p in candidates:
        if os.path.isfile(p):
            with open(p, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("ascii")
            return f"data:image/jpeg;base64,{b64}"
    return "/generated/touch_bg_332bb862f5c87aba62c47dffcf4979b0.jpg"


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
        raise HTTPException(status_code=500, detail="База данных не подключена. Проверьте переменную DATABASE_URL.")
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
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_devices_device ON user_devices(device_id)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_devices_fp ON user_devices(fingerprint_hash)")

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
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_chats_user ON chats(user_email, pinned DESC, updated_at DESC)")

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
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_chat_msgs_chat ON chat_messages(chat_id, id ASC)")

                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS tickets (
                        id SERIAL PRIMARY KEY,
                        user_email TEXT NOT NULL,
                        message TEXT DEFAULT '',
                        status TEXT DEFAULT 'open',
                        unread_for_admin INTEGER DEFAULT 1,
                        unread_for_user INTEGER DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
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


def check_rate_limit(identifier: str, max_per_minute: int = 25):
    now = time.time()
    timestamps = [t for t in rate_limit_cache.get(identifier, []) if now - t < 60.0]
    if len(timestamps) >= max_per_minute:
        raise HTTPException(status_code=429, detail="Слишком частые запросы. Подождите 15 секунд и попробуйте снова.")
    timestamps.append(now)
    rate_limit_cache[identifier] = timestamps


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
                    SELECT 1
                    FROM user_devices d
                    JOIN users u ON LOWER(u.email) = LOWER(d.user_email)
                    WHERE d.device_id = %s AND u.status = 'banned'
                    LIMIT 1
                """, (dev_id,))
                if cursor.fetchone():
                    return True

            if fp_hash:
                cursor.execute("""
                    SELECT 1
                    FROM user_devices d
                    JOIN users u ON LOWER(u.email) = LOWER(d.user_email)
                    WHERE d.fingerprint_hash = %s AND u.status = 'banned'
                    LIMIT 1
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
        return "Изображение" if has_file else "Новый диалог"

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
    "Ты Rubinov AI — быстрый, точный и лаконичный ассистент. "
    "По умолчанию отвечай кратко и по существу (2–5 предложений или короткий список), без воды. "
    "Не используй цветные теги без запроса пользователя. "
    "Если пользователь просит выделить цветом («цветами», «выдели цветом», «раскрась»), используй теги "
    "[green:текст], [blue:текст], [purple:текст], [gold:текст] — они окрашивают сам текст без рамок и плашек. "
    "Если пользователь спросил «Какая погода?» без указания города — просто спроси, какой город его интересует. "
    "Если спросил «Какой курс валют?» без указания валюты — просто спроси, какая именно валюта и к какой валюте его интересует. "
    "Не вставляй таблицы без необходимости — используй таблицу только когда она реально помогает сравнить данные или цифры."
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
    candidates = getattr(response, "candidates", None) or []
    for cand in candidates:
        content = getattr(cand, "content", None)
        for p in getattr(content, "parts", None) or []:
            t = getattr(p, "text", None)
            if t:
                parts_text.append(t)
    return "\n".join(parts_text).strip()


def _friendly_error_message(raw_err: str, model_version: str) -> str:
    low = raw_err.lower()
    if "api_key_invalid" in low or "api key not valid" in low:
        return "Указан некорректный ключ API Gemini на сервере. Проверьте ключ в настройках окружения."
    if "404" in low or "not_found" in low or "no longer available" in low:
        return (
            f"Модель Gemini {model_version} сейчас недоступна для этого запроса. "
            f"Переключите версию внизу (Gemini 2.5 или 3.5) и попробуйте снова."
        )
    if "429" in low or "resource_exhausted" in low or "quota" in low:
        return (
            "Достигнут лимит запросов к Gemini. Подождите немного или переключите модель внизу."
        )
    return (
        f"Сервис Gemini {model_version} временно не смог ответить. "
        "Попробуйте повторить запрос или переключить версию модели внизу."
    )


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
                "You are an expert prompt engineer for photorealistic AI image generation (Imagen 3 / FLUX).\n"
                "Translate the user's brief request into a rich, detailed, vivid English description.\n"
                "Crucial rule: Describe the EXACT subject requested (if they ask for a car/vehicle, describe only the vehicle, environment, lighting, angle, NO random people, NO unrelated subjects).\n"
                "Include camera specifics (e.g. shot on 35mm lens, natural lighting, high dynamic range, crisp photography, volumetric lighting, photorealistic textures).\n"
                "Output ONLY the final expanded prompt text. Do NOT include explanations, introduction, quotes, or markdown formatting."
            )
            resp = client.models.generate_content(
                model=m_name,
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=clean_prompt)])],
                config=types.GenerateContentConfig(
                    system_instruction=expand_instruction,
                    temperature=0.6,
                ),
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
                    config=types.GenerateImagesConfig(
                        number_of_images=1,
                        aspect_ratio="1:1",
                    ),
                )
                if img_resp and getattr(img_resp, "generated_images", None):
                    img_bytes = img_resp.generated_images[0].image.image_bytes
                    with open(filepath, "wb") as f:
                        f.write(img_bytes)
                    generated_via_imagen = True
                    break
            except Exception as e:
                print(f"Ошибка Imagen 3: {e}")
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
        except Exception as e:
            print(f"Ошибка резервной генерации: {e}")
            return f"Не удалось сгенерировать изображение по запросу «{clean_prompt}». Попробуйте позже."

    web_url = f"/generated/{filename}"
    safe_alt = clean_prompt.replace('"', "&quot;")

    return (
        f"Сгенерировано по запросу: *{clean_prompt}*\n\n"
        f'<div style="margin-top:10px;">'
        f'<img src="{web_url}" alt="{safe_alt}" style="width:100%; max-width:540px; border-radius:14px; display:block; margin-bottom:10px; border: 1px solid rgba(255,255,255,0.16); box-shadow: 0 8px 24px rgba(0,0,0,0.45);" />'
        f'<a href="{web_url}" target="_blank" download="rubinov_image.png" style="display:inline-flex; align-items:center; gap:6px; background: rgba(255,255,255,0.08); border:1px solid rgba(255,255,255,0.18); color:#fff; padding:8px 14px; border-radius:10px; font-size:12px; text-decoration:none; font-weight:600;">Открыть в полном размере</a>'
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
    history: Optional[List[dict]] = None,
    file_bytes: Optional[bytes] = None,
    mime_type: Optional[str] = None,
) -> str:
    api_keys = get_api_keys()

    lowered = prompt.lower().strip()
    if lowered.startswith(("нарисуй", "draw", "сгенерируй картинку", "сгенерируй арт", "сгенерируй фото", "картинка", "нарисуй:")) or lowered.endswith(("нарисуй", "нарисуй картинку", "нарисуй фото")):
        return generate_image_response(prompt, api_keys, model_version)

    if not api_keys:
        raise HTTPException(status_code=500, detail="На сервере не настроен API-ключ Gemini.")

    clean_ver = "3.5" if model_version == "3.5" else "2.5"
    primary_model = MODEL_MAP[clean_ver]
    fallback_model = MODEL_MAP["2.5"] if clean_ver == "3.5" else MODEL_MAP["3.5"]

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    system_instruction = f"{BASE_SYSTEM_INSTRUCTION}\nТекущая дата и время: {now_str}."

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

    models_to_try = [primary_model, fallback_model]
    for m_name in models_to_try:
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
    touch_bg_uri = _load_touch_bg_data_uri()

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
            '<button type="button" class="btn-admin-panel" onclick="toggleAdminModal(true)">👑 Панель управления</button>'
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

    rendered_html = (
        HTML_TEMPLATE
        .replace("USER_AUTH_BLOCK", auth_block)
        .replace("__TOUCH_BG_URL__", touch_bg_uri)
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
        raise HTTPException(status_code=403, detail="Ошибка проверки безопасности сессии. Попробуйте войти снова.")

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
        raise HTTPException(status_code=403, detail="Доступ заблокирован (аккаунт или устройство в бане).")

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
    unread_tickets = 0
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

                if status == "admin":
                    cursor.execute("SELECT COALESCE(SUM(unread_for_admin), 0) FROM tickets WHERE status = 'open'")
                    unread_tickets = int(cursor.fetchone()[0] or 0)
                else:
                    cursor.execute(
                        "SELECT COALESCE(SUM(unread_for_user), 0) FROM tickets WHERE user_email = %s",
                        (user_email.lower(),),
                    )
                    unread_tickets = int(cursor.fetchone()[0] or 0)
            else:
                requests_used = int(request.cookies.get("guest_requests", "0"))

    return {
        "status": status,
        "email": user_email,
        "is_super_admin": is_super_admin,
        "requests_used": requests_used,
        "daily_limit": FREE_DAILY_LIMIT if user_email else GUEST_DAILY_LIMIT,
        "bonus_requests": bonus_requests,
        "unread_tickets": unread_tickets,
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
                "SELECT id, name, pinned, unread FROM chats WHERE user_email = %s ORDER BY pinned DESC, updated_at DESC LIMIT 10",
                (clean_email,),
            )
            chat_rows = cursor.fetchall()
            result = []
            for cid, cname, pinned, unread in chat_rows:
                cursor.execute(
                    "SELECT role, text, file_name FROM chat_messages WHERE chat_id = %s ORDER BY id ASC LIMIT 60",
                    (cid,),
                )
                msgs = [{"role": m[0], "text": m[1], "file_name": m[2]} for m in cursor.fetchall()]
                clean_name = "Новый диалог" if (cname or "").startswith("Новый диалог") else (cname or "Новый диалог")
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
    raw_name = (body.get("name") or "Новый диалог").strip()
    name = ("Новый диалог" if raw_name.startswith("Новый диалог") else raw_name)[:60]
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
        raw_name = (body.get("name") or "Новый диалог").strip()[:60] or "Новый диалог"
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
                "UPDATE chats SET name = 'Новый диалог', unread = FALSE, updated_at = CURRENT_TIMESTAMP WHERE id = %s AND user_email = %s",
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
            if new_status:
                allowed = ["free", "vip", "banned"]
                if user_email == SUPER_ADMIN:
                    allowed.append("admin")
                if new_status not in allowed:
                    raise HTTPException(status_code=400, detail="Недопустимый статус.")
                cursor.execute("UPDATE users SET status = %s WHERE email = %s", (new_status, target_email))

    return {"success": True}


@app.post("/api/tickets/create")
async def create_ticket(request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        raise HTTPException(status_code=401, detail="Войдите через Google.")
    if get_user_status(user_email, request) == "banned":
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")

    body = await request.json()
    message = (body.get("message") or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="Сообщение не может быть пустым.")

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO tickets (user_email, message, status, unread_for_admin, unread_for_user)
                VALUES (%s, %s, 'open', 1, 0)
                RETURNING id
                """,
                (user_email.lower(), message),
            )
            ticket_id = cursor.fetchone()[0]
            cursor.execute(
                "INSERT INTO ticket_messages (ticket_id, sender, sender_role, message) VALUES (%s, %s, 'user', %s)",
                (ticket_id, user_email.lower(), message),
            )
    return {"success": True, "ticket_id": ticket_id}


@app.get("/api/tickets/my")
def get_my_tickets(request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        return {"tickets": []}
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, message, status, unread_for_user, created_at
                FROM tickets
                WHERE user_email = %s
                ORDER BY CASE WHEN status = 'open' THEN 0 ELSE 1 END, updated_at DESC
                """,
                (user_email.lower(),),
            )
            rows = cursor.fetchall()
    return {
        "tickets": [
            {
                "id": r[0],
                "message": r[1],
                "status": r[2],
                "unread_count": r[3] or 0,
                "created_at": str(r[4]),
            }
            for r in rows
        ]
    }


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
                "SELECT id, user_email, message, status, created_at FROM tickets WHERE id = %s",
                (ticket_id,),
            )
            t_row = cursor.fetchone()
            if not t_row:
                raise HTTPException(status_code=404, detail="Тикет не найден.")
            if not is_admin and t_row[1].lower() != user_email:
                raise HTTPException(status_code=403, detail="Доступ запрещён.")

            if is_admin:
                cursor.execute("UPDATE tickets SET unread_for_admin = 0 WHERE id = %s", (ticket_id,))
            else:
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
            if not msgs and t_row[2] and t_row[3] != "closed":
                msgs.append({
                    "id": 0,
                    "sender": t_row[1],
                    "sender_role": "user",
                    "message": t_row[2],
                    "created_at": str(t_row[4]),
                })

    return {
        "ticket": {
            "id": t_row[0],
            "user_email": t_row[1],
            "message": t_row[2],
            "status": t_row[3],
            "created_at": str(t_row[4]),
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

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, user_email, status FROM tickets WHERE id = %s", (ticket_id,))
            t_row = cursor.fetchone()
            if not t_row:
                raise HTTPException(status_code=404, detail="Тикет не найден.")
            if not is_admin and t_row[1].lower() != user_email:
                raise HTTPException(status_code=403, detail="Доступ запрещён.")

            if message and t_row[2] != "closed":
                sender_role = "admin" if is_admin else "user"
                cursor.execute(
                    "INSERT INTO ticket_messages (ticket_id, sender, sender_role, message) VALUES (%s, %s, %s, %s)",
                    (ticket_id, user_email, sender_role, message),
                )
                if is_admin:
                    cursor.execute(
                        """
                        UPDATE tickets
                        SET unread_for_user = COALESCE(unread_for_user, 0) + 1,
                            unread_for_admin = 0,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s
                        """,
                        (ticket_id,),
                    )
                else:
                    cursor.execute(
                        """
                        UPDATE tickets
                        SET unread_for_admin = COALESCE(unread_for_admin, 0) + 1,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s
                        """,
                        (ticket_id,),
                    )

            if new_status == "closed" and (is_admin or t_row[1].lower() == user_email):
                cursor.execute("DELETE FROM ticket_messages WHERE ticket_id = %s", (ticket_id,))
                cursor.execute(
                    """
                    UPDATE tickets
                    SET status = 'closed',
                        message = 'Заявка закрыта, чат очищен',
                        unread_for_admin = 0,
                        unread_for_user = 0,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                    """,
                    (ticket_id,),
                )
            elif new_status == "open" and is_admin:
                cursor.execute(
                    "UPDATE tickets SET status = 'open', updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                    (ticket_id,),
                )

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
                SELECT id, user_email, message, status, unread_for_admin, created_at, updated_at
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
                "message": r[2],
                "status": r[3],
                "unread_count": r[4] or 0,
                "created_at": str(r[5]),
                "updated_at": str(r[6]),
            }
            for r in rows
        ]
    }


@app.post("/api/chat")
async def chat_endpoint(
    request: Request,
    prompt: str = Form(""),
    model_version: str = Form("2.5"),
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
            raise HTTPException(status_code=403, detail="Доступ заблокирован: на аккаунте или устройстве действует бан.")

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
                raise HTTPException(status_code=403, detail="Отправка фото доступна на тарифе VIP.")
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
                        raise HTTPException(
                            status_code=403,
                            detail="Суточный лимит (50 запросов) исчерпан.",
                        )

        file_bytes = await file.read() if file else None
        mime_type = file.content_type if file else None
        file_name = file.filename if file else None

        try:
            history = json.loads(history_json) if history_json else []
        except Exception:
            history = []

        answer = generate_ai_response(prompt, model_version, history, file_bytes, mime_type)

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
                                WHEN chats.name LIKE 'Новый диалог%%' THEN EXCLUDED.name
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
    except Exception as exc:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Сервис временно не отвечает. Попробуйте через пару секунд.")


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
            --bg-main: #060607;
            --bg-sidebar: #0b0b0d;
            --border-color: rgba(255, 255, 255, 0.14);
            --border-strong: rgba(255, 255, 255, 0.28);
            --accent-primary: #ffffff;
            --accent-secondary: #d4d4d8;
            --accent-gradient: linear-gradient(135deg, #ffffff 0%, #d4d4d8 100%);
            --accent-soft: rgba(255, 255, 255, 0.14);
            --accent-text: #ffffff;
            --text-main: #ffffff;
            --text-muted: #a1a1aa;
            --user-msg-bg: rgba(255, 255, 255, 0.14);
            --bot-msg-bg: rgba(12, 12, 15, 0.88);
            --touch-bg-image: url("__TOUCH_BG_URL__");
        }

        * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Plus Jakarta Sans', -apple-system, sans-serif; -webkit-tap-highlight-color: transparent; }
        html, body { height: 100%; height: 100dvh; overflow: hidden; background: var(--bg-main); color: var(--text-main); }
        body { display: flex; position: relative; }

        ::-webkit-scrollbar { width: 4px; height: 4px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.2); border-radius: 20px; }

        #sidebar-overlay {
            display: none; position: fixed; inset: 0;
            background: rgba(0, 0, 0, 0.78); backdrop-filter: blur(8px); z-index: 40;
        }
        #sidebar-overlay.active { display: block; }

        #sidebar {
            width: 280px; min-width: 280px; background: var(--bg-sidebar);
            border-right: 1px solid var(--border-color); display: flex; flex-direction: column;
            padding: 18px 12px; z-index: 50; height: 100dvh; position: relative;
            transition: transform 0.28s cubic-bezier(0.16, 1, 0.3, 1), margin-left 0.28s cubic-bezier(0.16, 1, 0.3, 1);
            box-shadow: 20px 0 50px rgba(0, 0, 0, 0.75);
        }
        body.sidebar-collapsed #sidebar { margin-left: -280px; }

        .brand { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 16px; padding: 0 4px; }
        .brand-left { display: flex; align-items: center; gap: 10px; }
        .brand-logo-svg { width: 32px; height: 32px; filter: drop-shadow(0 0 10px rgba(255, 255, 255, 0.18)); flex-shrink: 0; }
        .brand h2 { font-size: 16.5px; font-weight: 800; color: #ffffff; letter-spacing: -0.2px; }
        .engine-chip {
            font-size: 9.5px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.7px;
            padding: 3px 8px; border-radius: 8px; background: rgba(255, 255, 255, 0.06); color: #ffffff;
            border: 1px solid var(--border-color);
        }

        .btn-new-chat {
            background: #ffffff; color: #09090b; border: 1px solid #ffffff; padding: 11px 14px;
            border-radius: 12px; font-size: 12.5px; font-weight: 800; cursor: pointer;
            display: flex; align-items: center; justify-content: center; gap: 7px; margin-bottom: 10px;
            transition: transform 0.18s, background 0.18s;
        }
        .btn-new-chat:hover { transform: translateY(-1px); background: #e4e4e7; }

        .sidebar-quick-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-bottom: 14px; }
        .btn-side-action {
            position: relative;
            background: rgba(255, 255, 255, 0.04); border: 1px solid var(--border-color); color: #ffffff;
            padding: 8px; border-radius: 10px; font-size: 11px; font-weight: 600; cursor: pointer;
            display: flex; align-items: center; justify-content: center; gap: 5px; transition: all 0.18s;
        }
        .btn-side-action:hover { background: rgba(255, 255, 255, 0.1); border-color: var(--border-strong); }
        .btn-side-vip { border-color: rgba(255, 255, 255, 0.24); background: rgba(255, 255, 255, 0.06); color: #ffffff; }

        .red-alert-badge {
            display: none;
            align-items: center;
            justify-content: center;
            min-width: 16px;
            height: 16px;
            padding: 0 5px;
            border-radius: 999px;
            background: #ffffff;
            color: #09090b;
            font-size: 10px;
            font-weight: 800;
            border: 1px solid #09090b;
        }
        .red-alert-badge.visible { display: inline-flex; }

        .chats-header { display: flex; justify-content: space-between; font-size: 10px; color: var(--text-muted); font-weight: 700; margin-bottom: 6px; padding: 0 4px; text-transform: uppercase; letter-spacing: 0.8px; }
        #chats-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 5px; padding-bottom: 24px; }

        .chat-item {
            position: relative;
            background: rgba(255, 255, 255, 0.02); border: 1px solid var(--border-color);
            border-radius: 10px; padding: 9px 10px; font-size: 12px; color: #e4e4e7;
            display: flex; justify-content: space-between; align-items: center; gap: 6px; cursor: pointer; transition: all 0.18s;
        }
        .chat-item.pinned { border-color: rgba(255, 255, 255, 0.34); background: rgba(255, 255, 255, 0.06); }
        .chat-item.active { background: rgba(255, 255, 255, 0.12); border-color: #ffffff; color: #ffffff; font-weight: 600; }
        .chat-item:hover { background: rgba(255, 255, 255, 0.07); color: #ffffff; }
        .chat-item-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; min-width: 0; }
        .unread-dot { width: 7px; height: 7px; border-radius: 50%; background: #ffffff; flex-shrink: 0; }

        .chat-item-actions { display: flex; align-items: center; gap: 2px; flex-shrink: 0; }
        .chat-icon-btn {
            color: var(--text-muted); font-size: 13px; cursor: pointer; border-radius: 6px;
            width: 24px; height: 24px; display: flex; align-items: center; justify-content: center;
            background: transparent; border: none; font-weight: 700;
        }
        .chat-icon-btn:hover { color: #ffffff; background: rgba(255, 255, 255, 0.14); }
        .chat-icon-btn.pinned-active { color: #ffffff; }

        #chat-action-popover {
            display: none;
            position: fixed;
            z-index: 150;
            width: 220px;
            background: #141417;
            border: 1px solid rgba(255, 255, 255, 0.22);
            border-radius: 14px;
            padding: 6px;
            box-shadow: 0 18px 44px rgba(0, 0, 0, 0.85);
            backdrop-filter: blur(18px);
        }
        #chat-action-popover.open { display: flex; flex-direction: column; gap: 2px; }
        .chat-menu-option {
            width: 100%;
            background: transparent;
            border: none;
            color: #f4f4f5;
            padding: 9px 11px;
            border-radius: 9px;
            font-size: 12.5px;
            font-weight: 500;
            display: flex;
            align-items: center;
            gap: 10px;
            cursor: pointer;
            text-align: left;
            transition: background 0.15s;
        }
        .chat-menu-option:hover { background: rgba(255, 255, 255, 0.1); color: #ffffff; }
        .chat-menu-option.danger { color: #e4e4e7; }
        .chat-menu-option.danger:hover { background: rgba(255, 255, 255, 0.16); color: #ffffff; }
        .chat-menu-divider { height: 1px; background: rgba(255, 255, 255, 0.12); margin: 3px 6px; }

        .sidebar-footer { font-size: 11px; color: var(--text-muted); display: flex; flex-direction: column; gap: 7px; margin-top: auto; padding-top: 10px; border-top: 1px solid var(--border-color); }
        .user-profile-card { background: rgba(255,255,255,0.04); border: 1px solid var(--border-color); border-radius: 11px; padding: 9px 10px; }
        .footer-info { display: flex; align-items: center; justify-content: space-between; width: 100%; padding: 0 2px; }
        .status-dot { width: 6px; height: 6px; background: #ffffff; border-radius: 50%; }

        .btn-google-login {
            background: rgba(255, 255, 255, 0.06); border: 1px solid rgba(255, 255, 255, 0.22);
            color: #ffffff; padding: 9px 10px; border-radius: 10px; font-size: 12px; font-weight: 600;
            text-decoration: none; display: flex; align-items: center; justify-content: center; gap: 7px; transition: all 0.18s;
        }
        .btn-google-login:hover { background: rgba(255, 255, 255, 0.14); }

        .btn-admin-panel {
            background: rgba(255, 255, 255, 0.1);
            border: 1px solid rgba(255, 255, 255, 0.3); color: #ffffff; padding: 8px 10px;
            border-radius: 10px; font-size: 11.5px; font-weight: 700; cursor: pointer;
            display: flex; align-items: center; justify-content: center; gap: 6px; width: 100%; margin-bottom: 6px;
        }
        .btn-admin-panel:hover { background: rgba(255, 255, 255, 0.18); }

        .status-badge { padding: 2px 7px; border-radius: 6px; font-size: 9.5px; font-weight: 800; text-transform: uppercase; display: inline-block; }
        .badge-vip, .badge-admin { background: #ffffff; color: #09090b; border: 1px solid #ffffff; }
        .badge-free { background: rgba(255, 255, 255, 0.1); color: #e4e4e7; border: 1px solid rgba(255, 255, 255, 0.22); }
        .badge-banned { background: #18181b; color: #ffffff; border: 1px solid #ffffff; }
        .badge-open, .badge-pending { background: #ffffff; color: #09090b; border: 1px solid #ffffff; }
        .badge-closed, .badge-replied { background: rgba(255, 255, 255, 0.08); color: #a1a1aa; border: 1px solid rgba(255, 255, 255, 0.16); }

        /* Кнопка в правом нижнем углу */
        #drawer-pill-btn {
            position: fixed;
            right: 18px;
            bottom: 18px;
            z-index: 65;
            background: rgba(12, 12, 14, 0.95);
            border: 1px solid rgba(255, 255, 255, 0.26);
            color: #ffffff;
            padding: 10px 15px;
            border-radius: 14px;
            font-size: 12px;
            font-weight: 700;
            display: inline-flex;
            align-items: center;
            gap: 8px;
            cursor: pointer;
            box-shadow: 0 12px 32px rgba(0, 0, 0, 0.72);
            backdrop-filter: blur(16px);
            transition: transform 0.2s, border-color 0.2s, background 0.2s;
        }
        #drawer-pill-btn:hover {
            transform: translateY(-2px);
            border-color: #ffffff;
            background: rgba(24, 24, 28, 0.98);
        }
        #drawer-pill-btn.hidden-pill {
            opacity: 0;
            pointer-events: none;
            transform: translateY(8px);
        }
        .pill-online-dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: #ffffff;
        }

        #right-drawer {
            position: fixed;
            top: 0;
            right: 0;
            width: 410px;
            max-width: 100vw;
            height: 100dvh;
            background: rgba(10, 10, 12, 0.98);
            backdrop-filter: blur(24px);
            border-left: 1px solid var(--border-color);
            box-shadow: -20px 0 60px rgba(0, 0, 0, 0.85);
            z-index: 85;
            display: flex;
            flex-direction: column;
            transform: translateX(100%);
            transition: transform 0.28s cubic-bezier(0.16, 1, 0.3, 1);
        }
        #right-drawer.open { transform: translateX(0); }

        .drawer-top {
            padding: 12px 14px;
            border-bottom: 1px solid var(--border-color);
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            background: #0d0d10;
        }
        .drawer-tabs { display: flex; align-items: center; gap: 6px; }
        .drawer-tab-wrap { position: relative; display: inline-flex; flex-direction: column; align-items: center; }
        .drawer-above-indicator {
            display: none;
            align-items: center;
            gap: 4px;
            font-size: 9.5px;
            font-weight: 800;
            color: #ffffff;
            background: rgba(255, 255, 255, 0.14);
            border: 1px solid rgba(255, 255, 255, 0.35);
            padding: 1px 6px;
            border-radius: 999px;
            margin-bottom: 3px;
        }
        .drawer-above-indicator.visible { display: inline-flex; }
        .drawer-tab {
            background: rgba(255, 255, 255, 0.04);
            border: 1px solid var(--border-color);
            color: var(--text-muted);
            padding: 6px 11px;
            border-radius: 9px;
            font-size: 11.5px;
            font-weight: 700;
            cursor: pointer;
            transition: all 0.18s;
            display: inline-flex;
            align-items: center;
            gap: 6px;
        }
        .drawer-tab.active {
            background: #ffffff;
            color: #09090b;
            border-color: #ffffff;
        }
        .drawer-close-btn {
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid var(--border-color);
            color: #e4e4e7;
            width: 30px;
            height: 30px;
            border-radius: 9px;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 14px;
        }
        .drawer-close-btn:hover { background: rgba(255, 255, 255, 0.14); color: #ffffff; }

        .drawer-subbar {
            padding: 8px 14px;
            border-bottom: 1px solid var(--border-color);
            background: rgba(255, 255, 255, 0.04);
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            font-size: 11.5px;
            color: #e4e4e7;
            flex-wrap: wrap;
        }

        .drawer-queue-bar {
            padding: 8px 14px;
            border-bottom: 1px solid var(--border-color);
            background: #09090b;
            display: none;
            flex-direction: column;
            gap: 6px;
        }
        .drawer-queue-bar.visible { display: flex; }

        .drawer-body {
            flex: 1;
            overflow-y: auto;
            padding: 12px 14px;
            display: flex;
            flex-direction: column;
            gap: 10px;
        }

        .drawer-msg-card {
            background: rgba(255, 255, 255, 0.04);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            padding: 9px 11px;
            font-size: 12.5px;
            line-height: 1.45;
            color: #f4f4f5;
        }
        .drawer-msg-card.user {
            background: rgba(255, 255, 255, 0.12);
            border-color: rgba(255, 255, 255, 0.28);
        }
        .drawer-msg-role { font-size: 10.5px; font-weight: 700; color: var(--text-muted); margin-bottom: 3px; }

        .drawer-footer {
            padding: 10px 14px 14px 14px;
            border-top: 1px solid var(--border-color);
            background: #0d0d10;
            display: flex;
            flex-direction: column;
            gap: 8px;
        }

        .quick-macros { display: none; gap: 5px; flex-wrap: wrap; }
        .quick-macros.visible { display: flex; }
        .macro-chip {
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid var(--border-color);
            color: #e4e4e7;
            padding: 4px 8px;
            border-radius: 7px;
            font-size: 10.5px;
            cursor: pointer;
        }
        .macro-chip:hover { background: rgba(255, 255, 255, 0.14); color: #ffffff; }

        #admin-modal, #user-support-modal, #vip-modal, #ticket-detail-modal, #toast-container {
            display: none; position: fixed; inset: 0;
            background: rgba(0, 0, 0, 0.84); backdrop-filter: blur(10px); z-index: 100;
            align-items: center; justify-content: center; padding: 14px;
        }
        #ticket-detail-modal { z-index: 120; }
        #toast-container { z-index: 9999; pointer-events: none; justify-content: flex-end; align-items: flex-end; padding: 20px; background: transparent; backdrop-filter: none; }
        .toast {
            background: #141417; border: 1px solid rgba(255, 255, 255, 0.26); color: #ffffff; padding: 11px 16px;
            border-radius: 12px; font-size: 12.5px; box-shadow: 0 12px 35px rgba(0,0,0,0.75); pointer-events: auto;
        }
        #admin-modal.active, #user-support-modal.active, #vip-modal.active, #ticket-detail-modal.active, #toast-container.active { display: flex; }

        .admin-box {
            background: #0b0b0e; border: 1px solid rgba(255, 255, 255, 0.2); border-radius: 20px;
            width: 100%; max-width: 960px; height: 84dvh; display: flex; flex-direction: column; overflow: hidden;
            box-shadow: 0 24px 80px rgba(0, 0, 0, 0.9);
        }
        .soon-modal-box {
            background: #0d0d10; border: 1px solid var(--border-color); border-radius: 20px;
            width: 100%; max-width: 420px; padding: 26px; text-align: center;
        }
        .soon-pill {
            display: inline-block; background: rgba(255, 255, 255, 0.08); color: #ffffff;
            border: 1px solid rgba(255, 255, 255, 0.25); padding: 4px 12px; border-radius: 999px;
            font-size: 11px; font-weight: 700; margin-bottom: 12px;
        }
        .admin-header {
            padding: 15px 20px; border-bottom: 1px solid var(--border-color);
            display: flex; justify-content: space-between; align-items: center; background: #101014;
        }
        .admin-header h3 { font-size: 15px; color: #ffffff; font-weight: 800; }
        .admin-close { background: rgba(255,255,255,0.04); border: 1px solid var(--border-color); color: var(--text-muted); font-size: 20px; cursor: pointer; line-height: 1; width: 32px; height: 32px; border-radius: 9px; display: inline-flex; align-items: center; justify-content: center; }
        .admin-close:hover { color: #ffffff; background: rgba(255,255,255,0.12); }

        .admin-stats-strip {
            display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px;
            padding: 10px 18px; background: #0d0d10; border-bottom: 1px solid var(--border-color);
        }
        .admin-stat-card {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color);
            border-radius: 12px; padding: 9px 12px; display: flex; flex-direction: column; gap: 2px;
        }
        .admin-stat-label { font-size: 10.5px; color: var(--text-muted); font-weight: 600; }
        .admin-stat-val { font-size: 16px; font-weight: 800; color: #ffffff; }

        .admin-nav-tabs, .admin-filters {
            display: flex; gap: 6px; padding: 10px 18px; background: #09090b;
            border-bottom: 1px solid var(--border-color); flex-wrap: wrap; align-items: center; justify-content: space-between;
        }
        .admin-nav-left, .admin-filters-left, .admin-filters-right { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }

        .admin-search-input {
            background: rgba(255, 255, 255, 0.05); border: 1px solid var(--border-color);
            color: #ffffff; padding: 6px 11px; border-radius: 9px; font-size: 12px; outline: none; min-width: 210px;
        }
        .admin-search-input:focus { border-color: #ffffff; }

        .tab-btn, .filter-btn {
            background: rgba(255, 255, 255, 0.04); border: 1px solid var(--border-color); color: var(--text-muted);
            padding: 6px 12px; border-radius: 9px; font-size: 11.5px; font-weight: 600; cursor: pointer;
            display: inline-flex; align-items: center; gap: 6px;
        }
        .tab-btn:hover, .filter-btn:hover { color: #ffffff; border-color: var(--border-strong); }
        .tab-btn.active { background: #ffffff; color: #09090b; border-color: #ffffff; font-weight: 700; }
        .filter-btn.active { background: rgba(255, 255, 255, 0.16); border-color: #ffffff; color: #ffffff; }

        .admin-content { padding: 16px 18px; overflow-y: auto; flex: 1; }
        .admin-table-wrap { border: 1px solid var(--border-color); border-radius: 14px; overflow-x: auto; background: rgba(255,255,255,0.015); }
        .admin-table { width: 100%; border-collapse: collapse; font-size: 12px; }
        .admin-table th, .admin-table td { padding: 11px 12px; text-align: left; border-bottom: 1px solid var(--border-color); color: #f4f4f5; vertical-align: middle; }
        .admin-table th { color: var(--text-muted); font-weight: 700; background: rgba(255,255,255,0.04); font-size: 11px; text-transform: uppercase; letter-spacing: 0.4px; }
        .admin-table tr:last-child td { border-bottom: none; }
        .admin-table tr:hover td { background: rgba(255,255,255,0.025); }
        .admin-table select {
            background: #141418; border: 1px solid var(--border-strong); color: #ffffff;
            padding: 6px 9px; border-radius: 8px; font-size: 11.5px; outline: none; cursor: pointer;
        }

        .ticket-card {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color);
            border-radius: 12px; padding: 12px 14px; margin-bottom: 9px; display: flex; flex-direction: column; gap: 7px;
            cursor: pointer; transition: all 0.18s;
        }
        .ticket-card.has-unread { border-color: #ffffff; background: rgba(255, 255, 255, 0.08); }
        .ticket-card:hover { background: rgba(255, 255, 255, 0.07); border-color: var(--border-strong); }
        .ticket-header { display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: var(--text-muted); gap: 8px; }
        .ticket-msg { font-size: 12.5px; color: #f4f4f5; line-height: 1.45; background: rgba(0,0,0,0.45); padding: 8px 10px; border-radius: 8px; }
        .ticket-thread { display: flex; flex-direction: column; gap: 8px; margin-bottom: 14px; }
        .ticket-bubble {
            background: rgba(255, 255, 255, 0.04); border: 1px solid var(--border-color);
            border-radius: 10px; padding: 9px 12px; font-size: 12.5px; line-height: 1.45;
        }
        .ticket-bubble.admin-msg { border-color: rgba(255, 255, 255, 0.35); background: rgba(255, 255, 255, 0.1); }
        .ticket-bubble-meta { font-size: 10.5px; color: var(--text-muted); margin-bottom: 4px; display: flex; justify-content: space-between; }

        /* Основная область с деликатным полупрозрачным фоном */
        #main {
            flex: 1; display: flex; flex-direction: column; position: relative;
            height: 100dvh; overflow: hidden; z-index: 1; min-width: 0;
            background-color: #060608;
        }
        #main::before {
            content: '';
            position: absolute;
            inset: 0;
            background-image: var(--touch-bg-image);
            background-size: cover;
            background-position: center;
            background-repeat: no-repeat;
            opacity: 0.11;
            filter: grayscale(100%) contrast(1.02);
            pointer-events: none;
            z-index: 0;
        }
        #main::after {
            content: '';
            position: absolute;
            inset: 0;
            background: linear-gradient(180deg, rgba(6, 6, 8, 0.84) 0%, rgba(6, 6, 8, 0.78) 50%, rgba(6, 6, 8, 0.92) 100%);
            pointer-events: none;
            z-index: 0;
        }

        #chat-header {
            min-height: 58px; border-bottom: 1px solid var(--border-color);
            display: flex; align-items: center; justify-content: space-between; gap: 10px;
            padding: 8px 20px; background: rgba(9, 9, 11, 0.86); backdrop-filter: blur(16px); z-index: 10;
        }
        .header-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
        .header-right { display: flex; align-items: center; gap: 8px; }
        .menu-toggle {
            background: rgba(255, 255, 255, 0.04); border: 1px solid var(--border-color);
            color: #ffffff; border-radius: 10px; padding: 7px; cursor: pointer; display: flex; align-items: center; justify-content: center; flex-shrink: 0;
        }
        .menu-toggle:hover { border-color: var(--border-strong); background: rgba(255, 255, 255, 0.1); }
        #chat-header h3 { font-size: 14px; font-weight: 700; color: #ffffff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 340px; }

        .model-pill {
            background: rgba(255, 255, 255, 0.07); border: 1px solid var(--border-color);
            color: #ffffff; padding: 5px 12px; border-radius: 18px; font-size: 11px; font-weight: 700;
            display: flex; align-items: center; gap: 6px; white-space: nowrap;
        }

        #chat-container {
            flex: 1; overflow-y: auto; padding: 20px 20px 145px 20px;
            display: flex; flex-direction: column; gap: 16px; max-width: 920px; width: 100%; margin: 0 auto; z-index: 2;
        }

        .welcome-dashboard { display: flex; flex-direction: column; gap: 14px; width: 100%; margin: auto 0; padding: 10px 0; }
        .hero-banner {
            background: rgba(12, 12, 15, 0.88); backdrop-filter: blur(14px);
            border: 1px solid var(--border-color); border-radius: 20px; padding: 22px 24px;
        }
        .hero-badge {
            display: inline-flex; align-items: center; gap: 6px; background: rgba(255, 255, 255, 0.08);
            border: 1px solid var(--border-color); color: #ffffff; font-size: 10.5px; font-weight: 700;
            padding: 4px 10px; border-radius: 20px; margin-bottom: 10px; text-transform: uppercase; letter-spacing: 0.5px;
        }
        .hero-banner h1 { font-size: 22px; font-weight: 800; color: #ffffff; line-height: 1.25; margin-bottom: 6px; }
        .hero-banner p { font-size: 13px; color: #d4d4d8; line-height: 1.5; }

        .quick-prompts-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
        .quick-prompt-card {
            background: rgba(12, 12, 15, 0.86); backdrop-filter: blur(12px); border: 1px solid var(--border-color);
            border-radius: 14px; padding: 13px 14px; text-align: left; cursor: pointer; transition: all 0.18s;
            color: #ffffff; display: flex; flex-direction: column; gap: 3px;
        }
        .quick-prompt-card:hover { background: rgba(24, 24, 28, 0.94); border-color: #ffffff; }
        .quick-prompt-card strong { font-size: 12.5px; color: #ffffff; }
        .quick-prompt-card span { font-size: 11px; color: var(--text-muted); }

        .msg-row { display: flex; flex-direction: column; width: 100%; }
        .msg-row.user-row { align-items: flex-end; }
        .msg-row.bot-row { align-items: flex-start; }

        .think-timer {
            font-size: 11px;
            color: var(--text-muted);
            margin-bottom: 4px;
            padding-left: 2px;
            font-variant-numeric: tabular-nums;
        }

        .msg-user {
            background: var(--user-msg-bg); backdrop-filter: blur(12px); color: #ffffff; border: 1px solid rgba(255, 255, 255, 0.24);
            border-radius: 16px 16px 4px 16px; padding: 11px 15px; font-size: 13.5px; line-height: 1.5; max-width: 82%; word-break: break-word;
        }
        .msg-bot {
            background: var(--bot-msg-bg); backdrop-filter: blur(14px); border: 1px solid var(--border-color); color: #f4f4f5;
            border-radius: 16px 16px 16px 4px; padding: 15px 18px; font-size: 13.5px; line-height: 1.62; max-width: 92%; word-break: break-word;
        }
        .msg-info-notice {
            background: rgba(16, 16, 20, 0.92); border: 1px solid rgba(255, 255, 255, 0.25);
            color: #ffffff; border-radius: 13px; padding: 12px 15px; font-size: 12.5px; line-height: 1.5;
        }
        .msg-bot p { margin-bottom: 8px; }
        .msg-bot p:last-child { margin-bottom: 0; }
        .msg-bot ul, .msg-bot ol { margin: 6px 0 10px 18px; }
        .msg-bot li { margin-bottom: 4px; }
        .msg-bot code { background: rgba(255, 255, 255, 0.1); padding: 2px 6px; border-radius: 6px; font-family: 'JetBrains Mono', monospace; font-size: 12px; color: #ffffff; }
        .msg-bot pre { background: #050506; padding: 13px; border-radius: 12px; overflow-x: auto; margin: 10px 0; border: 1px solid rgba(255,255,255,0.16); position: relative; }
        .msg-bot pre code { background: transparent; padding: 0; color: #f4f4f5; }

        .txt-green { color: #ffffff; text-decoration: underline; text-underline-offset: 3px; font-weight: 700; }
        .txt-blue { color: #e4e4e7; font-weight: 700; font-style: italic; }
        .txt-purple { color: #ffffff; font-weight: 800; }
        .txt-gold { color: #d4d4d8; font-weight: 700; }

        .table-wrap { width: 100%; overflow-x: auto; margin: 10px 0; border-radius: 12px; border: 1px solid rgba(255, 255, 255, 0.16); }
        .msg-bot table {
            width: 100%; border-collapse: collapse; font-size: 12.5px;
            background: rgba(10, 10, 13, 0.88);
        }
        .msg-bot th {
            background: rgba(255, 255, 255, 0.08); color: #ffffff; font-weight: 700;
            text-align: left; padding: 9px 12px; border-bottom: 1px solid rgba(255, 255, 255, 0.18);
        }
        .msg-bot td {
            padding: 8px 12px; border-bottom: 1px solid rgba(255, 255, 255, 0.08);
            color: #e4e4e7; vertical-align: top;
        }
        .msg-bot tr:last-child td { border-bottom: none; }

        .chat-image-thumb { max-width: 100%; max-height: 260px; border-radius: 12px; display: block; margin-bottom: 8px; border: 1px solid rgba(255,255,255,0.2); object-fit: cover; }
        .copy-code-btn {
            position: absolute; top: 8px; right: 8px; background: rgba(255,255,255,0.1);
            border: 1px solid rgba(255,255,255,0.2); color: #ffffff; font-size: 10.5px; font-weight: 600;
            padding: 4px 9px; border-radius: 7px; cursor: pointer;
        }
        .copy-code-btn:hover { background: rgba(255, 255, 255, 0.22); }
        .file-preview-tag { display: inline-flex; align-items: center; gap: 6px; background: rgba(255, 255, 255, 0.1); padding: 4px 9px; border-radius: 8px; font-size: 11px; margin-bottom: 6px; color: #ffffff; }

        .loader-box {
            display: flex; align-items: center; gap: 10px; background: var(--bot-msg-bg); backdrop-filter: blur(12px);
            border: 1px solid var(--border-color); border-radius: 16px 16px 16px 4px; padding: 12px 16px; font-size: 12.5px; color: var(--text-muted);
            font-variant-numeric: tabular-nums;
        }
        .spinner { width: 14px; height: 14px; border: 2px solid rgba(255,255,255,0.2); border-top-color: #ffffff; border-radius: 50%; animation: spin 0.75s linear infinite; }
        @keyframes spin { to { transform: rotate(360deg); } }

        #input-wrapper {
            position: absolute; bottom: 0; left: 0; right: 0;
            padding: 8px 20px 16px 20px; padding-bottom: calc(16px + env(safe-area-inset-bottom));
            background: linear-gradient(180deg, rgba(6, 6, 8, 0) 0%, rgba(6, 6, 8, 0.92) 78%);
            z-index: 20;
        }
        .input-area-max { max-width: 920px; margin: 0 auto; display: flex; flex-direction: column; gap: 7px; }

        .bottom-controls-bar {
            display: flex; align-items: center; justify-content: flex-end; gap: 8px;
        }

        .gemini-version-switch {
            display: inline-flex; align-items: center; background: rgba(14, 14, 17, 0.95);
            border: 1px solid var(--border-color); border-radius: 12px; padding: 3px; gap: 3px; flex-shrink: 0;
        }
        .ver-btn {
            border: none; background: transparent; color: var(--text-muted); font-size: 11px; font-weight: 700;
            padding: 5px 10px; border-radius: 9px; cursor: pointer; transition: all 0.18s; white-space: nowrap;
        }
        .ver-btn.active { background: #ffffff; color: #09090b; }

        #input-container {
            background: rgba(12, 12, 15, 0.95); backdrop-filter: blur(22px);
            border: 1px solid var(--border-color); border-radius: 17px;
            padding: 7px 10px; display: flex; flex-direction: column; gap: 6px;
        }
        #input-container:focus-within { border-color: #ffffff; }
        #file-info-bar { display: none; align-items: center; justify-content: space-between; background: rgba(255, 255, 255, 0.08); padding: 5px 10px; border-radius: 8px; font-size: 11px; color: #ffffff; }
        #file-info-bar button { background: none; border: none; color: #ffffff; cursor: pointer; font-size: 13px; }

        .input-row { display: flex; gap: 7px; align-items: center; width: 100%; }
        .mini-btn {
            background: rgba(255, 255, 255, 0.04); border: 1px solid var(--border-color); color: var(--text-muted);
            padding: 9px; border-radius: 11px; cursor: pointer; display: flex; align-items: center; justify-content: center; flex-shrink: 0;
        }
        .mini-btn:hover { background: rgba(255, 255, 255, 0.12); color: #ffffff; }
        #prompt-input { flex: 1; background: transparent; border: none; color: #ffffff; font-size: 14px; outline: none; min-width: 0; padding: 5px; }
        #prompt-input::placeholder { color: var(--text-muted); }

        .btn-action {
            background: #ffffff; color: #09090b; border: 1px solid #ffffff; border-radius: 11px;
            padding: 10px 18px; font-size: 12.5px; font-weight: 800; cursor: pointer; flex-shrink: 0;
            display: flex; align-items: center; justify-content: center; min-width: 96px;
        }
        .btn-action:hover { background: #e4e4e7; }
        .btn-action.cancel-mode { background: rgba(255, 255, 255, 0.12); border: 1px solid var(--border-strong); color: #ffffff; }

        @media (max-width: 1024px) {
            #sidebar { position: fixed; top: 0; left: 0; margin-left: 0 !important; transform: translateX(-100%); }
            #sidebar.mobile-open { transform: translateX(0); }
            #chat-container { padding: 16px 16px 155px 16px; }
            .admin-stats-strip { grid-template-columns: repeat(2, 1fr); }
        }

        @media (max-width: 640px) {
            #chat-header { padding: 8px 12px; }
            #chat-header h3 { font-size: 13px; max-width: 150px; }
            .model-pill { font-size: 10px; padding: 4px 8px; }
            #chat-container { padding: 12px 12px 175px 12px; gap: 12px; }
            #input-wrapper { padding: 8px 12px 14px 12px; padding-bottom: calc(14px + env(safe-area-inset-bottom)); }
            .hero-banner { padding: 16px; border-radius: 16px; }
            .hero-banner h1 { font-size: 18px; }
            .quick-prompts-grid { grid-template-columns: 1fr; }
            .btn-action { min-width: 78px; padding: 9px 12px; font-size: 12px; }
            .msg-user { max-width: 92%; font-size: 13px; }
            .msg-bot { max-width: 100%; padding: 13px 14px; font-size: 13px; }
            #drawer-pill-btn { right: 12px; bottom: 14px; padding: 8px 12px; font-size: 11px; }
            .admin-stats-strip { grid-template-columns: repeat(2, 1fr); }
            .admin-search-input { min-width: 100%; }
        }
    </style>
</head>
<body>
    <div id="sidebar-overlay" onclick="toggleSidebar()"></div>
    <div id="toast-container"><div class="toast" id="toast-msg">Готово</div></div>

    <div id="chat-action-popover" onclick="event.stopPropagation()">
        <button type="button" class="chat-menu-option" id="cmenu-share" onclick="menuShareChat()">
            <span>⤴</span><span>Поделиться чатом</span>
        </button>
        <button type="button" class="chat-menu-option" id="cmenu-pin" onclick="menuTogglePinChat()">
            <span>📌</span><span id="cmenu-pin-label">Закрепить</span>
        </button>
        <button type="button" class="chat-menu-option" id="cmenu-rename" onclick="menuRenameChat()">
            <span>✎</span><span>Переименовать</span>
        </button>
        <button type="button" class="chat-menu-option" id="cmenu-unread" onclick="menuToggleUnreadChat()">
            <span>💬</span><span id="cmenu-unread-label">Отметить непрочитанным</span>
        </button>
        <button type="button" class="chat-menu-option" id="cmenu-clear" onclick="menuClearChat()">
            <span>↺</span><span>Очистить чат</span>
        </button>
        <div class="chat-menu-divider"></div>
        <button type="button" class="chat-menu-option danger" id="cmenu-delete" onclick="menuDeleteChat()">
            <span>🗑</span><span>Удалить</span>
        </button>
    </div>

    <button type="button" id="drawer-pill-btn" onclick="toggleRightDrawer(true)">
        <span class="pill-online-dot"></span>
        <span>Панель • Чат и тикеты</span>
        <span class="red-alert-badge" id="pill-unread-badge">0</span>
    </button>

    <aside id="right-drawer">
        <div class="drawer-top">
            <div class="drawer-tabs">
                <div class="drawer-tab-wrap">
                    <button type="button" class="drawer-tab active" id="dtab-chat" onclick="switchDrawerTab('chat')">💬 Чат</button>
                </div>
                <div class="drawer-tab-wrap">
                    <span class="drawer-above-indicator" id="drawer-above-ticket-alert">● Новый тикет</span>
                    <button type="button" class="drawer-tab" id="dtab-tickets" onclick="switchDrawerTab('tickets')">
                        <span>🎫 Тикеты</span>
                        <span class="red-alert-badge" id="drawer-ticket-badge">0</span>
                    </button>
                </div>
            </div>
            <button type="button" class="drawer-close-btn" title="Скрыть панель" onclick="toggleRightDrawer(false)">→</button>
        </div>

        <div class="drawer-subbar">
            <span id="drawer-status-line">Быстрый доступ к чату и тикетам</span>
            <div style="display:flex; gap:6px; align-items:center;">
                <button type="button" class="filter-btn" id="drawer-clear-chat-btn" style="padding:3px 8px; font-size:10.5px;" onclick="clearCurrentChat()">Очистить чат</button>
                <button type="button" class="filter-btn" id="drawer-back-btn" style="display:none; padding:3px 8px; font-size:10.5px;" onclick="drawerBackToTickets()">← К списку</button>
            </div>
        </div>

        <div class="drawer-queue-bar" id="drawer-queue-bar">
            <div style="display:flex; gap:6px; align-items:center; justify-content:space-between;">
                <div style="display:flex; gap:5px;">
                    <button type="button" class="filter-btn active" id="qsort-queue" style="padding:4px 8px; font-size:10.5px;" onclick="setDrawerQueueSort('queue')">Очередь (FIFO)</button>
                    <button type="button" class="filter-btn" id="qsort-latest" style="padding:4px 8px; font-size:10.5px;" onclick="setDrawerQueueSort('latest')">Свежие</button>
                </div>
                <input type="text" id="drawer-ticket-search" oninput="renderDrawerContent()" placeholder="Поиск #ID / email..." style="width:140px; background:rgba(255,255,255,0.05); border:1px solid var(--border-color); color:#fff; padding:4px 8px; border-radius:7px; font-size:11px; outline:none;" />
            </div>
        </div>

        <div class="drawer-body" id="drawer-body"></div>

        <div class="drawer-footer" id="drawer-footer">
            <div class="quick-macros" id="drawer-quick-macros">
                <button type="button" class="macro-chip" onclick="insertDrawerMacro('Принял в работу, разбираюсь с вопросом.')">Принял в работу</button>
                <button type="button" class="macro-chip" onclick="insertDrawerMacro('Уточните, пожалуйста, подробности или скриншот.')">Уточнить детали</button>
                <button type="button" class="macro-chip" onclick="insertDrawerMacro('Вопрос решён, закрываю заявку.')">Закрыть после ответа</button>
            </div>
            <form onsubmit="handleDrawerSubmit(event)" style="display:flex; gap:7px; align-items:center;">
                <input type="text" id="drawer-input" placeholder="Написать сообщение..." style="flex:1; background:rgba(255,255,255,0.05); border:1px solid var(--border-color); color:#fff; padding:9px 11px; border-radius:10px; font-size:12.5px; outline:none;" />
                <button type="submit" class="btn-action" id="drawer-send-btn" style="min-width:74px; padding:9px 12px; font-size:12px;">Ок</button>
            </form>
        </div>
    </aside>

    <div id="vip-modal" onclick="if(event.target.id==='vip-modal') toggleVipModal(false)">
        <div class="soon-modal-box" onclick="event.stopPropagation()">
            <span class="soon-pill">Скоро</span>
            <h3 style="font-size:18px; font-weight:800; color:#fff; margin-bottom:8px;">Тарифы и оплата</h3>
            <p style="font-size:13px; color:#a1a1aa; line-height:1.55; margin-bottom:18px;">
                Раздел оплаты и тарифов в разработке и появится скоро.
            </p>
            <button type="button" class="btn-action" style="width:100%;" onclick="toggleVipModal(false)">Понятно</button>
        </div>
    </div>

    <div id="ticket-detail-modal" onclick="if(event.target.id==='ticket-detail-modal') closeTicketDetail()">
        <div class="admin-box" style="max-width:580px; height:76dvh;" onclick="event.stopPropagation()">
            <div class="admin-header">
                <h3 id="ticket-detail-title">Тикет</h3>
                <button type="button" class="admin-close" onclick="closeTicketDetail()">×</button>
            </div>
            <div class="admin-content" id="ticket-detail-body">Загрузка...</div>
            <div style="padding:12px 16px; border-top:1px solid var(--border-color); background:#101014; display:flex; flex-direction:column; gap:8px;">
                <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
                    <span id="ticket-detail-status-badge" class="status-badge badge-open">open</span>
                    <button type="button" class="filter-btn" id="ticket-toggle-status-btn" onclick="toggleTicketStatus()">Закрыть и очистить</button>
                </div>
                <form onsubmit="sendTicketReply(event)" style="display:flex; gap:8px;">
                    <input type="text" id="ticket-reply-input" placeholder="Написать ответ в тикет..." style="flex:1; background:rgba(0,0,0,0.45); border:1px solid var(--border-color); color:#fff; padding:9px 12px; border-radius:10px; font-size:12.5px; outline:none;" />
                    <button type="submit" class="btn-action">Ответить</button>
                </form>
            </div>
        </div>
    </div>

    <div id="user-support-modal" onclick="if(event.target.id==='user-support-modal') toggleUserSupportModal(false)">
        <div class="admin-box" style="max-width:540px;" onclick="event.stopPropagation()">
            <div class="admin-header">
                <h3>🆘 Поддержка Rubinov AI</h3>
                <button type="button" class="admin-close" onclick="toggleUserSupportModal(false)">×</button>
            </div>
            <div class="admin-content">
                <form onsubmit="submitUserTicket(event)" style="margin-bottom: 14px;">
                    <label style="font-size: 12px; color: var(--text-muted); display: block; margin-bottom: 6px;">Опишите ваш вопрос:</label>
                    <textarea id="user-ticket-input" style="width: 100%; background: rgba(0,0,0,0.45); border: 1px solid var(--border-color); color: #fff; padding: 10px; border-radius: 10px; font-size: 12.5px; outline: none; resize: vertical; min-height: 75px;" placeholder="Напишите сообщение..."></textarea>
                    <button type="submit" class="btn-action" style="margin-top: 8px; width: 100%;">Отправить</button>
                </form>
                <hr style="border: none; border-top: 1px solid var(--border-color); margin: 14px 0;">
                <h4 style="font-size: 12.5px; color: #fff; margin-bottom: 8px;">Ваши обращения (нажмите, чтобы открыть):</h4>
                <div id="user-tickets-list">Загрузка...</div>
            </div>
        </div>
    </div>

    <!-- Улучшенная админ-панель -->
    <div id="admin-modal" onclick="if(event.target.id==='admin-modal') toggleAdminModal(false)">
        <div class="admin-box" onclick="event.stopPropagation()">
            <div class="admin-header">
                <div>
                    <h3>Панель управления Rubinov AI</h3>
                    <div style="font-size:11px; color:var(--text-muted); margin-top:2px;">Управление аккаунтами, лимитами и очередью обращений</div>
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
                    <div style="display:inline-flex; flex-direction:column; align-items:center;">
                        <span class="drawer-above-indicator" id="admin-above-ticket-alert">● Новые тикеты</span>
                        <button type="button" class="tab-btn" id="tab-tickets-btn" onclick="switchAdminTab('tickets')">
                            <span>Тикеты</span>
                            <span class="red-alert-badge" id="admin-tab-ticket-badge">0</span>
                        </button>
                    </div>
                </div>
                <input type="text" class="admin-search-input" id="admin-search-input" oninput="handleAdminSearchInput()" placeholder="Поиск по email или тексту тикета..." />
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
                        <button type="button" class="filter-btn active" id="admin-sort-queue-btn" onclick="setAdminQueueSort('queue')">FIFO (сначала старые)</button>
                        <button type="button" class="filter-btn" id="admin-sort-latest-btn" onclick="setAdminQueueSort('latest')">Свежие сверху</button>
                    </div>
                </div>
                <div class="admin-content" id="admin-tickets-list"></div>
            </div>
        </div>
    </div>

    <div id="sidebar">
        <div class="brand">
            <div class="brand-left">
                <svg class="brand-logo-svg" viewBox="0 0 100 100" fill="none" xmlns="http://www.w3.org/2000/svg">
                    <path d="M50 8 L88 35 L50 92 L12 35 Z" stroke="#ffffff" stroke-width="4" fill="rgba(255,255,255,0.08)" />
                    <path d="M12 35 L88 35 M50 8 L30 35 M50 8 L70 35 M50 92 L30 35 M50 92 L70 35" stroke="#ffffff" stroke-width="2" opacity="0.75" />
                </svg>
                <h2>Rubinov AI</h2>
            </div>
            <span class="engine-chip">GEMINI</span>
        </div>

        <button type="button" class="btn-new-chat" onclick="createNewChat()">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><path d="M12 5v14M5 12h14"/></svg>
            Новый диалог
        </button>

        <div class="sidebar-quick-actions">
            <button type="button" class="btn-side-action btn-side-vip" onclick="toggleVipModal(true)">Скоро • Тарифы</button>
            <button type="button" class="btn-side-action" onclick="toggleUserSupportModal(true)">
                <span>🆘 Поддержка</span>
                <span class="red-alert-badge" id="sidebar-support-badge">0</span>
            </button>
        </div>

        <div class="chats-header"><span>История чатов (<span id="chat-count">1</span>/10)</span></div>
        <div id="chats-list"></div>

        <div class="sidebar-footer">
            USER_AUTH_BLOCK
            <div class="footer-info">
                <div style="display:flex; align-items:center; gap:6px;"><span class="status-dot"></span><span id="sidebar-model-label">Gemini 2.5 Online</span></div>
                <span style="font-size:10px; opacity:0.65;">v4.3</span>
            </div>
        </div>
    </div>

    <div id="main">
        <div id="chat-header">
            <div class="header-left">
                <button type="button" class="menu-toggle" onclick="toggleSidebar()" title="Меню">
                    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 12h18M3 6h18M3 18h18"/></svg>
                </button>
                <h3 id="current-chat-title">Новый диалог</h3>
            </div>
            <div class="header-right">
                <button type="button" class="filter-btn" onclick="toggleRightDrawer(true)">☰ Окно</button>
                <span class="model-pill" id="active-model-badge">Gemini 2.5</span>
            </div>
        </div>

        <div id="chat-container"></div>

        <div id="input-wrapper">
            <div class="input-area-max">
                <div class="bottom-controls-bar">
                    <div class="gemini-version-switch" title="Выберите версию Gemini">
                        <button type="button" class="ver-btn active" id="btn-ver-25" onclick="selectModelVersion('2.5')">Gemini 2.5</button>
                        <button type="button" class="ver-btn" id="btn-ver-35" onclick="selectModelVersion('3.5')">Gemini 3.5</button>
                    </div>
                </div>

                <div id="input-container">
                    <div id="file-info-bar">
                        <span id="file-name-text">Файл прикреплен</span>
                        <button type="button" onclick="removeSelectedFile()">✕</button>
                    </div>
                    <div class="input-row">
                        <input type="file" id="file-input" accept="image/*" style="display: none;" onchange="handleFileSelect(event)" />
                        <button type="button" class="mini-btn" onclick="checkFilePermissionAndOpen()" title="Загрузить фото">
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/></svg>
                        </button>
                        <button type="button" class="mini-btn" onclick="triggerImageGenerationPrompt()" title="Сгенерировать изображение">
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
                        </button>
                        <input type="text" id="prompt-input" placeholder="Напишите вопрос или задачу..." onkeydown="handleKeyPress(event)" />
                        <button type="button" class="btn-action" id="action-btn" onclick="handleActionButton()">Отправить</button>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script>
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

        let chats = JSON.parse(localStorage.getItem('rubinov_chats_v43') || localStorage.getItem('rubinov_chats_v42') || localStorage.getItem('rubinov_chats_v40') || '[]');
        let currentChatId = localStorage.getItem('rubinov_active_chat_v43') || localStorage.getItem('rubinov_active_chat_v42') || localStorage.getItem('rubinov_active_chat_v40') || null;
        let selectedModelVersion = localStorage.getItem('rubinov_gemini_ver_v43') || localStorage.getItem('rubinov_gemini_ver_v42') || localStorage.getItem('rubinov_gemini_ver_v40') || '2.5';
        let selectedFile = null;
        let selectedFileBase64 = null;
        let activeController = null;
        let isGenerating = false;
        let streamInterval = null;
        let loaderTimerInterval = null;
        let allUsersCache = [];
        let adminTicketsCache = [];
        let currentFilter = 'all';
        let adminTicketStatusFilter = 'all';
        let adminSearchQuery = '';
        let myCurrentStatus = 'guest';
        let windowCurrentUserEmail = '';
        let statusDataCache = { requests_used: 0, daily_limit: 50, bonus_requests: 0, unread_tickets: 0 };
        let activeTicketId = null;
        let activeTicketStatus = 'open';
        let drawerTab = 'chat';
        let drawerSelectedTicketId = null;
        let drawerQueueSort = 'queue';
        let adminQueueSort = 'queue';
        let drawerTicketsCache = [];
        let popoverChatId = null;

        const SUPER_ADMIN_EMAIL = "8914rpwtutw@gmail.com".toLowerCase();

        function showToast(text) {
            const container = document.getElementById('toast-container');
            document.getElementById('toast-msg').textContent = text;
            container.classList.add('active');
            setTimeout(() => container.classList.remove('active'), 2200);
        }

        function closeChatActionPopover() {
            popoverChatId = null;
            document.getElementById('chat-action-popover').classList.remove('open');
        }

        document.addEventListener('click', () => {
            closeChatActionPopover();
        });

        function openChatActionPopover(chatId, anchorEl) {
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
            const popW = 220;
            const popH = 230;
            let left = rect.right + 6;
            if (left + popW > window.innerWidth - 12) {
                left = Math.max(12, rect.left - popW - 4);
            }
            let top = rect.top;
            if (top + popH > window.innerHeight - 12) {
                top = Math.max(12, window.innerHeight - popH - 12);
            }
            pop.style.left = `${left}px`;
            pop.style.top = `${top}px`;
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
            }).catch(() => {
                showToast('Не удалось скопировать');
            });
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
            const clean = nextName.trim().slice(0, 60) || 'Новый диалог';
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
            showToast(target.unread ? 'Чат отмечен непрочитанным' : 'Отметка снята');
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
            target.name = 'Новый диалог';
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

        function applyUnreadBadges(count) {
            const n = Math.max(0, Number(count || 0));
            const label = n > 0 ? String(n) : '0';
            ['pill-unread-badge', 'drawer-ticket-badge', 'admin-tab-ticket-badge', 'sidebar-support-badge'].forEach(id => {
                const el = document.getElementById(id);
                if (!el) return;
                el.textContent = label;
                el.classList.toggle('visible', n > 0);
            });
            const aboveDrawer = document.getElementById('drawer-above-ticket-alert');
            if (aboveDrawer) {
                aboveDrawer.textContent = `● Новых: ${n}`;
                aboveDrawer.classList.toggle('visible', n > 0 && myCurrentStatus === 'admin');
            }
            const aboveAdmin = document.getElementById('admin-above-ticket-alert');
            if (aboveAdmin) {
                aboveAdmin.textContent = `● Ожидают ответа: ${n}`;
                aboveAdmin.classList.toggle('visible', n > 0 && myCurrentStatus === 'admin');
            }
        }

        function toggleRightDrawer(open) {
            const drawer = document.getElementById('right-drawer');
            const pill = document.getElementById('drawer-pill-btn');
            drawer.classList.toggle('open', open);
            pill.classList.toggle('hidden-pill', open);
            if (open) {
                renderDrawerContent();
            }
        }

        function switchDrawerTab(tab) {
            drawerTab = tab;
            drawerSelectedTicketId = null;
            document.getElementById('dtab-chat').classList.toggle('active', tab === 'chat');
            document.getElementById('dtab-tickets').classList.toggle('active', tab === 'tickets');
            document.getElementById('drawer-back-btn').style.display = 'none';
            renderDrawerContent();
        }

        function drawerBackToTickets() {
            drawerSelectedTicketId = null;
            document.getElementById('drawer-back-btn').style.display = 'none';
            renderDrawerContent();
        }

        function setDrawerQueueSort(sortMode) {
            drawerQueueSort = sortMode;
            document.getElementById('qsort-queue').classList.toggle('active', sortMode === 'queue');
            document.getElementById('qsort-latest').classList.toggle('active', sortMode === 'latest');
            drawerTicketsCache = [];
            renderDrawerContent();
        }

        function insertDrawerMacro(text) {
            const inp = document.getElementById('drawer-input');
            inp.value = text;
            inp.focus();
        }

        async function clearCurrentChat() {
            const activeChat = chats.find(c => c.id === currentChatId);
            if (!activeChat) return;
            activeChat.messages = [];
            activeChat.name = 'Новый диалог';
            activeChat.unread = false;
            saveState();
            fetch(`/api/chats/${activeChat.id}/clear`, { method: 'POST' }).catch(() => {});
            showToast('Чат очищен');
            if (drawerTab === 'chat') renderDrawerContent();
        }

        async function renderDrawerContent() {
            const bodyEl = document.getElementById('drawer-body');
            const statusLine = document.getElementById('drawer-status-line');
            const inputEl = document.getElementById('drawer-input');
            const sendBtn = document.getElementById('drawer-send-btn');
            const queueBar = document.getElementById('drawer-queue-bar');
            const macrosEl = document.getElementById('drawer-quick-macros');

            if (drawerTab === 'chat') {
                queueBar.classList.remove('visible');
                macrosEl.classList.remove('visible');
                const activeChat = chats.find(c => c.id === currentChatId);
                statusLine.textContent = `Чат: ${sanitizeChatName(activeChat ? activeChat.name : 'Новый диалог')}`;
                inputEl.placeholder = 'Быстрый вопрос в чат...';
                sendBtn.textContent = 'Спросить';

                const msgs = (activeChat && activeChat.messages) ? activeChat.messages.slice(-12) : [];
                if (msgs.length === 0) {
                    bodyEl.innerHTML = '<div style="color:var(--text-muted); font-size:12px; text-align:center; padding:24px 8px;">Сообщений пока нет. Напишите ниже, чтобы начать диалог.</div>';
                    return;
                }
                bodyEl.innerHTML = msgs.map(m => `
                    <div class="drawer-msg-card ${m.role === 'user' ? 'user' : ''}">
                        <div class="drawer-msg-role">${m.role === 'user' ? 'Вы' : 'Rubinov AI'}</div>
                        <div>${escapeHtml(stripColorTagsForStream(m.text || '')).slice(0, 500)}</div>
                    </div>
                `).join('');
                bodyEl.scrollTop = bodyEl.scrollHeight;
                return;
            }

            if (!windowCurrentUserEmail) {
                queueBar.classList.remove('visible');
                macrosEl.classList.remove('visible');
                statusLine.textContent = 'Требуется вход через Google';
                bodyEl.innerHTML = '<div style="color:var(--text-muted); font-size:12px; padding:12px;">Войдите через Google, чтобы просматривать и создавать тикеты.</div>';
                return;
            }

            if (drawerSelectedTicketId) {
                queueBar.classList.remove('visible');
                macrosEl.classList.toggle('visible', myCurrentStatus === 'admin');
                document.getElementById('drawer-back-btn').style.display = 'inline-block';
                statusLine.textContent = `Тикет #${drawerSelectedTicketId}`;
                inputEl.placeholder = 'Написать ответ в тикет...';
                sendBtn.textContent = 'Ответить';
                bodyEl.innerHTML = '<div style="color:var(--text-muted); font-size:12px;">Загрузка переписки...</div>';

                try {
                    const res = await fetch(`/api/tickets/${drawerSelectedTicketId}`);
                    if (!res.ok) {
                        bodyEl.innerHTML = '<div style="color:#ffffff; font-size:12px;">Не удалось загрузить тикет.</div>';
                        return;
                    }
                    const data = await res.json();
                    const st = data.ticket.status || 'open';
                    const topHtml = `
                        <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; margin-bottom:4px;">
                            <span class="status-badge badge-${st}">${st}</span>
                            <button type="button" class="filter-btn" style="padding:4px 8px; font-size:10.5px;" onclick="drawerToggleTicketStatus(${drawerSelectedTicketId}, '${st}')">${st === 'open' ? 'Закрыть и стереть чат' : 'Открыть снова'}</button>
                        </div>
                    `;
                    const msgsHtml = (data.messages || []).map(m => `
                        <div class="ticket-bubble ${m.sender_role === 'admin' ? 'admin-msg' : ''}">
                            <div class="ticket-bubble-meta">
                                <span><b>${escapeHtml(m.sender)}</b></span>
                                <span>${escapeHtml((m.created_at || '').slice(0, 16))}</span>
                            </div>
                            <div>${escapeHtml(m.message)}</div>
                        </div>
                    `).join('');
                    bodyEl.innerHTML = topHtml + `<div class="ticket-thread">${msgsHtml || '<div style="color:var(--text-muted);">Переписка пуста или очищена после закрытия.</div>'}</div>`;
                    bodyEl.scrollTop = bodyEl.scrollHeight;
                    checkUserStatusRealtime();
                } catch (e) {
                    bodyEl.innerHTML = '<div style="color:#ffffff; font-size:12px;">Ошибка сети.</div>';
                }
                return;
            }

            macrosEl.classList.remove('visible');
            queueBar.classList.toggle('visible', myCurrentStatus === 'admin');
            statusLine.textContent = myCurrentStatus === 'admin' ? 'Очередь тикетов (Админ)' : 'Мои тикеты';
            inputEl.placeholder = 'Новый тикет: опишите вопрос...';
            sendBtn.textContent = 'Создать';

            try {
                const endpoint = myCurrentStatus === 'admin'
                    ? `/api/admin/tickets?sort=${encodeURIComponent(drawerQueueSort)}`
                    : '/api/tickets/my';
                const res = await fetch(endpoint);
                const data = await res.json();
                drawerTicketsCache = data.tickets || [];
                const q = (document.getElementById('drawer-ticket-search')?.value || '').trim().toLowerCase();
                const list = q
                    ? drawerTicketsCache.filter(t =>
                        String(t.id).includes(q) ||
                        (t.user_email || '').toLowerCase().includes(q) ||
                        (t.message || '').toLowerCase().includes(q)
                    )
                    : drawerTicketsCache;

                if (list.length === 0) {
                    bodyEl.innerHTML = '<div style="color:var(--text-muted); font-size:12px; padding:12px;">Тикетов пока нет. Напишите текст ниже, чтобы создать обращение.</div>';
                    return;
                }
                bodyEl.innerHTML = list.map((t, idx) => `
                    <div class="ticket-card ${(t.unread_count || 0) > 0 ? 'has-unread' : ''}" style="margin-bottom:0;" onclick="drawerOpenTicket(${t.id})">
                        <div class="ticket-header">
                            <span><b>#${t.id}</b>${myCurrentStatus === 'admin' ? ` • поз. ${idx + 1}` : ''}${t.user_email ? ' • ' + escapeHtml(t.user_email) : ''}</span>
                            <div style="display:flex; align-items:center; gap:5px;">
                                ${(t.unread_count || 0) > 0 ? `<span class="red-alert-badge visible">${t.unread_count}</span>` : ''}
                                <span class="status-badge badge-${t.status}">${t.status}</span>
                            </div>
                        </div>
                        <div class="ticket-msg">${escapeHtml(t.message)}</div>
                    </div>
                `).join('');
            } catch (e) {
                bodyEl.innerHTML = '<div style="color:#ffffff; font-size:12px;">Ошибка загрузки тикетов.</div>';
            }
        }

        function drawerOpenTicket(ticketId) {
            drawerSelectedTicketId = ticketId;
            document.getElementById('drawer-back-btn').style.display = 'inline-block';
            renderDrawerContent();
        }

        async function drawerToggleTicketStatus(ticketId, currentSt) {
            const nextSt = currentSt === 'open' ? 'closed' : 'open';
            const res = await fetch(`/api/tickets/${ticketId}/reply`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ status: nextSt })
            });
            if (res.ok) {
                showToast(nextSt === 'closed' ? 'Заявка закрыта, переписка стёрта' : 'Тикет открыт');
                renderDrawerContent();
                checkUserStatusRealtime();
            }
        }

        async function handleDrawerSubmit(e) {
            e.preventDefault();
            const input = document.getElementById('drawer-input');
            const text = input.value.trim();
            if (!text) return;

            if (drawerTab === 'chat') {
                input.value = '';
                document.getElementById('prompt-input').value = text;
                handleActionButton();
                setTimeout(() => renderDrawerContent(), 400);
                return;
            }

            if (!windowCurrentUserEmail) {
                alert('Войдите через Google.');
                return;
            }

            if (drawerSelectedTicketId) {
                const res = await fetch(`/api/tickets/${drawerSelectedTicketId}/reply`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ message: text })
                });
                if (res.ok) {
                    input.value = '';
                    showToast('Ответ отправлен');
                    renderDrawerContent();
                    checkUserStatusRealtime();
                }
            } else {
                const res = await fetch('/api/tickets/create', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ message: text })
                });
                if (res.ok) {
                    input.value = '';
                    showToast('Тикет отправлен в очередь');
                    renderDrawerContent();
                    checkUserStatusRealtime();
                }
            }
        }

        function sanitizeChatName(name) {
            const trimmed = (name || '').trim();
            if (!trimmed || /^Новый диалог(\s+\d+)?$/i.test(trimmed)) {
                return 'Новый диалог';
            }
            return trimmed;
        }

        function buildTitleFromFirstSentence(text, hasFile) {
            const clean = (text || '').replace(/\s+/g, ' ').trim();
            if (!clean) {
                return hasFile ? 'Изображение' : 'Новый диалог';
            }
            const match = clean.match(/^[^.!?]+/);
            let firstSentence = (match ? match[0] : clean).trim();
            firstSentence = firstSentence.replace(/^[\s"'«».,!?:;—–-]+|[\s"'«».,!?:;—–-]+$/g, '');
            if (!firstSentence) firstSentence = clean;
            if (firstSentence.length > 45) {
                firstSentence = firstSentence.slice(0, 42).trim() + '...';
            }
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
            localStorage.setItem('rubinov_gemini_ver_v43', selectedModelVersion);
            document.getElementById('btn-ver-25').classList.toggle('active', selectedModelVersion === '2.5');
            document.getElementById('btn-ver-35').classList.toggle('active', selectedModelVersion === '3.5');
            document.getElementById('sidebar-model-label').textContent = `Gemini ${selectedModelVersion} Online`;
            document.getElementById('active-model-badge').textContent = `Gemini ${selectedModelVersion}`;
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
                limitEl.style.color = '#a1a1aa';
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

        function wrapTables(container) {
            container.querySelectorAll('table').forEach(tbl => {
                if (tbl.parentElement && tbl.parentElement.classList.contains('table-wrap')) return;
                const wrap = document.createElement('div');
                wrap.className = 'table-wrap';
                tbl.parentNode.insertBefore(wrap, tbl);
                wrap.appendChild(tbl);
            });
        }

        async function syncChatsFromServer(forceRender = false) {
            if (isGenerating || streamInterval) return;
            const promptEl = document.getElementById('prompt-input');
            if (promptEl && document.activeElement === promptEl && promptEl.value.trim().length > 0) {
                return;
            }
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
                        if (!currentChatId || !chats.find(c => c.id === currentChatId)) {
                            currentChatId = chats[0].id;
                        }
                        localStorage.setItem('rubinov_chats_v43', JSON.stringify(chats));
                        localStorage.setItem('rubinov_active_chat_v43', currentChatId);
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
                        unread_tickets: data.unread_tickets || 0
                    };
                    if (myCurrentStatus !== 'guest' && myCurrentStatus !== data.status) {
                        location.reload();
                    }
                    myCurrentStatus = data.status;
                    updateLimitLabel();
                    applyUnreadBadges(statusDataCache.unread_tickets);
                }
            } catch (e) {}
        }

        setInterval(checkUserStatusRealtime, 10000);
        setInterval(() => syncChatsFromServer(false), 5000);
        checkUserStatusRealtime();
        syncChatsFromServer(true);

        chats = chats.map(c => ({ ...c, name: sanitizeChatName(c.name), pinned: Boolean(c.pinned), unread: Boolean(c.unread) }));
        if (chats.length === 0) {
            const initialChat = { id: Date.now().toString(), name: 'Новый диалог', pinned: false, unread: false, messages: [] };
            chats.push(initialChat);
            currentChatId = initialChat.id;
            saveState();
        } else if (!currentChatId || !chats.find(c => c.id === currentChatId)) {
            sortChatsList();
            currentChatId = chats[0].id;
        }

        function saveState() {
            sortChatsList();
            localStorage.setItem('rubinov_chats_v43', JSON.stringify(chats));
            localStorage.setItem('rubinov_active_chat_v43', currentChatId);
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
            if (streamInterval) {
                clearInterval(streamInterval);
                streamInterval = null;
            }
            if (loaderTimerInterval) {
                clearInterval(loaderTimerInterval);
                loaderTimerInterval = null;
            }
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

        function toggleVipModal(show) {
            document.getElementById('vip-modal').classList.toggle('active', show);
        }

        function toggleAdminModal(show) {
            const modal = document.getElementById('admin-modal');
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
        }

        function handleAdminSearchInput() {
            adminSearchQuery = (document.getElementById('admin-search-input')?.value || '').trim().toLowerCase();
            renderUsersTable();
            renderAdminTicketsList();
        }

        function updateAdminStats() {
            const total = allUsersCache.length;
            const vipOrAdmin = allUsersCache.filter(u => u.status === 'vip' || u.status === 'admin').length;
            const banned = allUsersCache.filter(u => u.status === 'banned').length;
            const openTickets = adminTicketsCache.filter(t => t.status === 'open').length;

            const elTotal = document.getElementById('adm-stat-total');
            const elVip = document.getElementById('adm-stat-vip');
            const elBanned = document.getElementById('adm-stat-banned');
            const elTickets = document.getElementById('adm-stat-tickets');

            if (elTotal) elTotal.textContent = String(total);
            if (elVip) elVip.textContent = String(vipOrAdmin);
            if (elBanned) elBanned.textContent = String(banned);
            if (elTickets) elTickets.textContent = String(openTickets);
        }

        function switchAdminTab(tab) {
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            document.getElementById('admin-tab-users').style.display = tab === 'users' ? 'flex' : 'none';
            document.getElementById('admin-tab-tickets').style.display = tab === 'tickets' ? 'flex' : 'none';

            if (tab === 'users') {
                document.getElementById('tab-users-btn').classList.add('active');
                loadAdminUsers();
            } else {
                document.getElementById('tab-tickets-btn').classList.add('active');
                loadAdminTickets(false);
            }
        }

        function setAdminQueueSort(mode) {
            adminQueueSort = mode;
            document.getElementById('admin-sort-queue-btn').classList.toggle('active', mode === 'queue');
            document.getElementById('admin-sort-latest-btn').classList.toggle('active', mode === 'latest');
            loadAdminTickets(false);
        }

        function setAdminTicketStatusFilter(st) {
            adminTicketStatusFilter = st;
            ['all', 'open', 'closed'].forEach(k => {
                const btn = document.getElementById(`tfilter-${k}`);
                if (btn) btn.classList.toggle('active', k === st);
            });
            renderAdminTicketsList();
        }

        async function loadAdminUsers() {
            const tbody = document.getElementById('admin-users-list');
            tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; color:var(--text-muted);">Загрузка пользователей...</td></tr>';
            try {
                const res = await fetch('/api/admin/users');
                const data = await res.json();
                allUsersCache = data.users || [];
                updateAdminStats();
                renderUsersTable();
            } catch (e) {
                tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; color:var(--text-muted);">Ошибка загрузки списка.</td></tr>';
            }
        }

        function filterAdminUsers(filter, btn) {
            currentFilter = filter;
            btn.parentElement.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            renderUsersTable();
        }

        function renderUsersTable() {
            const tbody = document.getElementById('admin-users-list');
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

            if (filtered.length === 0) {
                tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; color:var(--text-muted); padding:20px;">По вашему запросу ничего не найдено.</td></tr>';
                return;
            }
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
                        <button type="button" class="filter-btn" onclick="grantCustomBonus('${u.email}')">+Свой</button>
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
            checkUserStatusRealtime();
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

        function grantCustomBonus(email) {
            const raw = prompt(`Сколько бонусных запросов начислить для ${email}?`, '250');
            if (raw === null) return;
            const num = parseInt(raw, 10);
            if (!Number.isFinite(num) || num <= 0) {
                showToast('Введите положительное число');
                return;
            }
            grantBonus(email, num);
        }

        async function loadAdminTickets(silentStatsOnly = false) {
            const res = await fetch(`/api/admin/tickets?sort=${encodeURIComponent(adminQueueSort)}`);
            const data = await res.json();
            adminTicketsCache = data.tickets || [];
            updateAdminStats();
            if (!silentStatsOnly) {
                renderAdminTicketsList();
            }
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
            if (list.length === 0) {
                container.innerHTML = '<div style="text-align:center; color:var(--text-muted); padding:24px;">Тикетов по заданным фильтрам нет.</div>';
                return;
            }
            list.forEach((t, idx) => {
                const card = document.createElement('div');
                card.className = `ticket-card ${(t.unread_count || 0) > 0 ? 'has-unread' : ''}`;
                card.onclick = () => openTicketDetail(t.id);
                card.innerHTML = `
                    <div class="ticket-header">
                        <span><b>#${idx + 1}</b> • Тикет #${t.id} • <b>${escapeHtml(t.user_email)}</b></span>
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

        function toggleUserSupportModal(show) {
            const modal = document.getElementById('user-support-modal');
            if (show) {
                if (!windowCurrentUserEmail) {
                    alert('Войдите через Google.');
                    return;
                }
                modal.classList.add('active');
                loadMyTickets();
            } else {
                modal.classList.remove('active');
            }
        }

        async function loadMyTickets() {
            const container = document.getElementById('user-tickets-list');
            const res = await fetch('/api/tickets/my');
            const data = await res.json();
            if (data.tickets.length === 0) {
                container.innerHTML = '<span style="color:var(--text-muted); font-size:11.5px;">Нет обращений.</span>';
                return;
            }
            container.innerHTML = '';
            data.tickets.forEach(t => {
                const item = document.createElement('div');
                item.className = `ticket-card ${(t.unread_count || 0) > 0 ? 'has-unread' : ''}`;
                item.onclick = () => openTicketDetail(t.id);
                item.innerHTML = `
                    <div class="ticket-header">
                        <span>Тикет #${t.id}</span>
                        <div style="display:flex; align-items:center; gap:6px;">
                            ${(t.unread_count || 0) > 0 ? `<span class="red-alert-badge visible">${t.unread_count}</span>` : ''}
                            <span class="status-badge badge-${t.status}">${t.status}</span>
                        </div>
                    </div>
                    <div class="ticket-msg">${escapeHtml(t.message)}</div>
                `;
                container.appendChild(item);
            });
        }

        async function openTicketDetail(ticketId) {
            activeTicketId = ticketId;
            const modal = document.getElementById('ticket-detail-modal');
            const bodyEl = document.getElementById('ticket-detail-body');
            document.getElementById('ticket-detail-title').textContent = `Тикет #${ticketId}`;
            bodyEl.innerHTML = '<div style="color:var(--text-muted); font-size:12.5px;">Загрузка переписки...</div>';
            modal.classList.add('active');

            try {
                const res = await fetch(`/api/tickets/${ticketId}`);
                if (!res.ok) {
                    const err = await res.json().catch(() => ({ detail: 'Не удалось открыть тикет.' }));
                    bodyEl.innerHTML = `<div style="color:#ffffff;">${escapeHtml(err.detail)}</div>`;
                    return;
                }
                const data = await res.json();
                activeTicketStatus = data.ticket.status || 'open';
                document.getElementById('ticket-detail-title').textContent = `Тикет #${data.ticket.id} — ${data.ticket.user_email}`;

                const badge = document.getElementById('ticket-detail-status-badge');
                badge.textContent = activeTicketStatus;
                badge.className = `status-badge badge-${activeTicketStatus}`;

                const toggleBtn = document.getElementById('ticket-toggle-status-btn');
                toggleBtn.textContent = activeTicketStatus === 'open' ? 'Закрыть и стереть чат' : 'Открыть тикет';

                if (!data.messages || data.messages.length === 0) {
                    bodyEl.innerHTML = '<div style="color:var(--text-muted);">Переписка пуста или очищена при закрытии заявки.</div>';
                    return;
                }

                bodyEl.innerHTML = '';
                const thread = document.createElement('div');
                thread.className = 'ticket-thread';
                data.messages.forEach(m => {
                    const b = document.createElement('div');
                    b.className = `ticket-bubble ${m.sender_role === 'admin' ? 'admin-msg' : ''}`;
                    b.innerHTML = `
                        <div class="ticket-bubble-meta">
                            <span><b>${escapeHtml(m.sender)}</b> (${m.sender_role === 'admin' ? 'Админ' : 'Пользователь'})</span>
                            <span>${escapeHtml((m.created_at || '').slice(0, 16))}</span>
                        </div>
                        <div>${escapeHtml(m.message)}</div>
                    `;
                    thread.appendChild(b);
                });
                bodyEl.appendChild(thread);
                bodyEl.scrollTop = bodyEl.scrollHeight;
                checkUserStatusRealtime();
            } catch (e) {
                bodyEl.innerHTML = '<div style="color:#ffffff;">Ошибка сети при загрузке тикета.</div>';
            }
        }

        function closeTicketDetail() {
            activeTicketId = null;
            document.getElementById('ticket-detail-modal').classList.remove('active');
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
                if (myCurrentStatus === 'admin') loadAdminTickets(false);
                loadMyTickets();
                checkUserStatusRealtime();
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
                showToast(nextStatus === 'closed' ? 'Заявка закрыта, чат очищен' : 'Тикет открыт');
                openTicketDetail(activeTicketId);
                if (myCurrentStatus === 'admin') loadAdminTickets(false);
                loadMyTickets();
                checkUserStatusRealtime();
            }
        }

        async function submitUserTicket(e) {
            e.preventDefault();
            const input = document.getElementById('user-ticket-input');
            const message = input.value.trim();
            if (!message) return;
            const res = await fetch('/api/tickets/create', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message })
            });
            if (res.ok) {
                input.value = '';
                loadMyTickets();
                checkUserStatusRealtime();
                showToast('Обращение отправлено');
            }
        }

        function checkFilePermissionAndOpen() {
            if (myCurrentStatus === 'banned') {
                alert('Доступ заблокирован.');
                return;
            }
            if (myCurrentStatus === 'free' || myCurrentStatus === 'guest') {
                toggleVipModal(true);
                return;
            }
            document.getElementById('file-input').click();
        }

        function renderChats() {
            sortChatsList();
            const list = document.getElementById('chats-list');
            list.innerHTML = '';
            document.getElementById('chat-count').textContent = chats.length;

            chats.forEach(chat => {
                const displayName = sanitizeChatName(chat.name);
                chat.name = displayName;
                const item = document.createElement('div');
                item.className = `chat-item ${chat.id === currentChatId ? 'active' : ''} ${chat.pinned ? 'pinned' : ''}`;
                item.onclick = () => switchChat(chat.id);
                item.innerHTML = `
                    ${chat.unread ? '<span class="unread-dot" title="Непрочитанный чат"></span>' : ''}
                    <span class="chat-item-title">${chat.pinned ? '📌 ' : ''}${escapeHtml(displayName)}</span>
                    <div class="chat-item-actions">
                        <button type="button" class="chat-icon-btn" title="Действия с чатом" onclick="event.stopPropagation(); openChatActionPopover('${chat.id}', this)">⋮</button>
                    </div>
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
            if (chats.length >= 10) {
                alert('Достигнут лимит в 10 активных диалогов.');
                return;
            }
            if (activeController) activeController.abort();
            stopActiveAnimations();
            const newId = Date.now().toString();
            const newName = 'Новый диалог';
            const newChat = { id: newId, name: newName, pinned: false, unread: false, messages: [] };
            chats.unshift(newChat);
            currentChatId = newId;
            setGeneratingState(false);
            saveState();
            if (window.innerWidth <= 1024) toggleSidebar();

            fetch('/api/chats/create', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: newId, name: newName, pinned: false })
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

        function sendQuickPrompt(text) {
            const input = document.getElementById('prompt-input');
            input.value = text;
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
            bubble.innerHTML = marked.parse(applyTextColors(text || ''));
            wrapTables(bubble);
            enhanceCodeBlocks(bubble);
        }

        function renderMessages(messages) {
            const chatContainer = document.getElementById('chat-container');
            chatContainer.innerHTML = '';

            if (messages.length === 0) {
                const welcome = document.createElement('div');
                welcome.className = 'welcome-dashboard';
                welcome.innerHTML = `
                    <div class="hero-banner">
                        <div class="hero-badge">✦ RUBINOV AI</div>
                        <h1>Чем помочь?</h1>
                        <p>По умолчанию отвечаю кратко и по делу. Если нужно подробнее или выделить цветом — просто напиши.</p>
                    </div>
                    <div class="quick-prompts-grid">
                        <button type="button" class="quick-prompt-card" onclick="sendQuickPrompt('Какая погода?')">
                            <strong>🌤 Какая погода?</strong>
                            <span>Уточню город и подскажу прогноз</span>
                        </button>
                        <button type="button" class="quick-prompt-card" onclick="sendQuickPrompt('Какой курс валют?')">
                            <strong>💱 Какой курс валют?</strong>
                            <span>Уточню валюту и покажу курс</span>
                        </button>
                        <button type="button" class="quick-prompt-card" onclick="triggerImageGenerationPrompt()">
                            <strong>🎨 Нарисовать картинку</strong>
                            <span>Подставит шаблон для генерации</span>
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
                    if (msg.file_data) {
                        html += `<img src="${msg.file_data}" class="chat-image-thumb" alt="Фото" />`;
                    } else if (msg.file_name) {
                        html += `<div class="file-preview-tag">📎 ${escapeHtml(msg.file_name)}</div>`;
                    }
                    if (msg.text) {
                        html += `<div>${escapeHtml(msg.text)}</div>`;
                    }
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
                }

                chatContainer.appendChild(row);
            });

            chatContainer.scrollTop = chatContainer.scrollHeight;
        }

        function streamBotResponse(activeChat, fullText, elapsedSec, isNotice) {
            stopActiveAnimations();
            activeChat.messages.forEach(m => {
                if (m.role === 'bot') delete m.elapsedSec;
            });

            const msgObj = {
                role: 'bot',
                text: fullText,
                isNotice: isNotice,
                elapsedSec: elapsedSec
            };
            activeChat.messages.push(msgObj);
            localStorage.setItem('rubinov_chats_v43', JSON.stringify(chats));
            localStorage.setItem('rubinov_active_chat_v43', currentChatId);

            renderMessages(activeChat.messages);

            const botBubbles = document.querySelectorAll('#chat-container .msg-row.bot-row .msg-bot');
            const targetBubble = botBubbles[botBubbles.length - 1];
            if (!targetBubble) return;

            const plain = stripColorTagsForStream(fullText || '');
            if (!plain || plain.includes('<img ')) {
                renderMarkdownInto(targetBubble, fullText);
                return;
            }

            let pos = 0;
            const step = Math.max(2, Math.ceil(plain.length / 90));
            targetBubble.textContent = '';

            streamInterval = setInterval(() => {
                pos = Math.min(plain.length, pos + step);
                targetBubble.textContent = plain.slice(0, pos);
                document.getElementById('chat-container').scrollTop = document.getElementById('chat-container').scrollHeight;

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
            activeChat.messages.forEach(m => {
                if (m.role === 'bot') delete m.elapsedSec;
            });

            const historySnapshot = activeChat.messages
                .filter(m => !m.isNotice)
                .slice(-6)
                .map(m => ({ role: m.role, text: m.text }));

            const isFirstMessage = activeChat.messages.length === 0 || /^Новый диалог(\s+\d+)?$/i.test((activeChat.name || '').trim());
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
                    <span id="loader-timer-text">Gemini ${selectedModelVersion} думает... 0.0 сек</span>
                </div>
            `;
            container.appendChild(loaderRow);
            container.scrollTop = container.scrollHeight;

            loaderTimerInterval = setInterval(() => {
                const el = document.getElementById('loader-timer-text');
                if (!el) return;
                const sec = ((performance.now() - startTime) / 1000).toFixed(1);
                el.textContent = `Gemini ${selectedModelVersion} думает... ${sec} сек`;
            }, 100);
        }

        function removeLoader() {
            if (loaderTimerInterval) {
                clearInterval(loaderTimerInterval);
                loaderTimerInterval = null;
            }
            const loader = document.getElementById('active-loader');
            if (loader) loader.remove();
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
        renderChats();
    </script>
</body>
</html>"""
