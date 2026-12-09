import os
import json
import time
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
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from starlette.middleware.sessions import SessionMiddleware
from google import genai
from google.genai import types

app = FastAPI(title="Rubinov AI")

app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=["*"])
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET_KEY", "rubinov-ai-prod-secret-key-2026-v3"),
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
PAYMENT_URL = os.getenv("PAYMENT_URL", "")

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
                    CREATE TABLE IF NOT EXISTS chats (
                        id TEXT PRIMARY KEY,
                        user_email TEXT NOT NULL,
                        name TEXT NOT NULL,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_chats_user ON chats(user_email, updated_at DESC)")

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
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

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
                    CREATE TABLE IF NOT EXISTS vip_requests (
                        id SERIAL PRIMARY KEY,
                        user_email TEXT NOT NULL,
                        plan TEXT DEFAULT 'vip_month',
                        comment TEXT DEFAULT '',
                        status TEXT DEFAULT 'pending',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("ALTER TABLE vip_requests ADD COLUMN IF NOT EXISTS plan TEXT DEFAULT 'vip_month'")
                cursor.execute("ALTER TABLE vip_requests ADD COLUMN IF NOT EXISTS comment TEXT DEFAULT ''")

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


def get_user_status(email: Optional[str]) -> str:
    if not email:
        return "guest"
    clean_email = email.lower().strip()
    if clean_email == SUPER_ADMIN:
        return "admin"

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


PERSONA_INSTRUCTIONS = {
    "default": (
        "Ты Rubinov AI — быстрый и структурированный ИИ-ассистент. "
        "Всегда начинай с **🎯 Главной темы / сути** (1–2 чётких предложения, на чём заострить внимание). "
        "Когда сравниваешь варианты, даёшь характеристики, цены, параметры или списки — оформляй данные в **Markdown-таблицу**. "
        "Для удобного чтения используй цветные выделения: "
        "[green:плюс / выгодно / готово], [blue:факт / цифра / параметр], "
        "[purple:главный вывод / акцент], [gold:важно / риск / совет]. "
        "Если спрашивают погоду, курсы валют или актуальные события — используй поиск Google, если он доступен."
    ),
    "tables_focus": (
        "Ты визуальный аналитик Rubinov AI. Твоя главная задача — делать ответы максимально наглядными и понятными:\n"
        "1. **🎯 Главный акцент:** в самом начале в 1–2 предложениях сформулируй главную тему и суть ответа — на что смотреть в первую очередь.\n"
        "2. **📊 Таблицы с данными:** своди ключевые факты, сравнения, этапы, параметры или цифры в аккуратную Markdown-таблицу.\n"
        "3. **🎨 Разноцветные акценты:** выделяй разные смыслы разными цветами через теги:\n"
        "   - [green:текст] — зелёное выделение (преимущества, позитив, решение);\n"
        "   - [blue:текст] — синее выделение (данные, факты, детали, цифры);\n"
        "   - [purple:текст] — фиолетовое выделение (ключевая мысль / главная тема);\n"
        "   - [gold:текст] — золотое выделение (предупреждение, нюанс, на что обратить внимание)."
    ),
    "coder": (
        "Ты Senior Fullstack & Python архитектор. Сначала выдели главную суть задачи, затем дай чистый рабочий код, "
        "а при сравнении подходов используй таблицы и цветные маркеры [green:...], [blue:...], [purple:...], [gold:...]."
    ),
    "copywriter": (
        "Ты креативный копирайтер и маркетолог. Выдели главный оффер и ключевую идею в начале, а варианты или форматы подавай наглядно и структурированно с цветными акцентами."
    ),
    "translator": (
        "Ты профессиональный переводчик. Давай точный перевод, а нюансы, оттенки смысла и разницу вариантов оформляй таблицей и цветными пометками."
    ),
}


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
    if "404" in low or "not_found" in low or "no longer available" in low:
        return (
            f"Модель Gemini {model_version} сейчас недоступна для вашего API-ключа. "
            f"Переключите версию модели внизу экрана (на Gemini 2.5 или 3.5) или проверьте доступность модели в Google AI Studio."
        )
    if "429" in low or "resource_exhausted" in low or "quota" in low:
        return (
            "Превышен лимит запросов к API Gemini (квота исчерпана). "
            "Подождите немного или переключитесь на другую версию Gemini внизу экрана."
        )
    if "api_key_invalid" in low or "401" in low or "403" in low or "permission" in low:
        return (
            "Проблема с ключом доступа Gemini на сервере. Проверьте API-ключ в настройках окружения."
        )
    return (
        f"Не удалось получить ответ от Gemini {model_version}. "
        "Попробуйте повторить запрос или переключить версию модели внизу."
    )


def generate_ai_response(
    prompt: str,
    model_version: str = "2.5",
    persona: str = "default",
    history: Optional[List[dict]] = None,
    file_bytes: Optional[bytes] = None,
    mime_type: Optional[str] = None,
) -> str:
    lowered = prompt.lower().strip()
    if lowered.startswith(("нарисуй", "draw", "сгенерируй картинку", "сгенерируй арт", "сгенерируй фото")):
        clean_prompt = prompt
        for prefix in [
            "Сгенерируй картинку:", "сгенерируй картинку:", "Сгенерируй картинку", "сгенерируй картинку",
            "Сгенерируй арт:", "сгенерируй арт:", "Сгенерируй фото:", "сгенерируй фото:",
            "Нарисуй:", "нарисуй:", "Нарисуй", "нарисуй", "Draw:", "draw:"
        ]:
            if clean_prompt.startswith(prefix):
                clean_prompt = clean_prompt[len(prefix):].strip()
                break
        if not clean_prompt:
            clean_prompt = "futuristic luxury ruby crystal neon cyberpunk landscape, 8k resolution"

        encoded_prompt = urllib.parse.quote(clean_prompt)
        seed = int(time.time()) % 100000
        img_url = f"https://image.pollinations.ai/prompt/{encoded_prompt}?width=1280&height=1280&nologo=true&enhance=true&seed={seed}"

        return f"""Вот ваше сгенерированное изображение по запросу: *«{clean_prompt}»*

<div style="margin-top:14px;">
    <img src="{img_url}" alt="AI Art" style="max-width:100%; border-radius:16px; display:block; margin-bottom:12px; box-shadow: 0 14px 45px rgba(244, 63, 94, 0.25); border: 1px solid rgba(255,255,255,0.12);" />
    <a href="{img_url}" target="_blank" download="rubinov_ai.jpg" style="display:inline-flex; align-items: center; gap: 8px; background: linear-gradient(135deg, #f43f5e, #8b5cf6); color:#fff; padding:10px 20px; border-radius:12px; font-size:12.5px; text-decoration:none; font-weight:700;">📥 Открыть и скачать в HD</a>
</div>"""

    api_keys = get_api_keys()
    if not api_keys:
        raise HTTPException(status_code=500, detail="На сервере не настроен API-ключ Gemini.")

    clean_ver = "3.5" if model_version == "3.5" else "2.5"
    primary_model = MODEL_MAP[clean_ver]
    fallback_model = MODEL_MAP["2.5"] if clean_ver == "3.5" else MODEL_MAP["3.5"]

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    base_instruction = PERSONA_INSTRUCTIONS.get(persona, PERSONA_INSTRUCTIONS["default"])
    system_instruction = f"{base_instruction}\nТекущая дата и время: {now_str}."

    contents = []
    if history:
        for item in history[-6:]:
            role = "user" if item.get("role") == "user" else "model"
            txt = (item.get("text") or "").strip()
            if txt and not txt.startswith("Вот ваше сгенерированное изображение") and not txt.startswith("**Подсказка:**"):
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
                try:
                    resp = client.models.generate_content(
                        model=m_name,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            system_instruction=system_instruction,
                            tools=[search_tool] if not file_bytes else None,
                            temperature=0.7,
                        ),
                    )
                except Exception:
                    resp = client.models.generate_content(
                        model=m_name,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            system_instruction=system_instruction,
                            temperature=0.7,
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
    status = get_user_status(user_email)

    if not user_email:
        auth_block = """
        <a href="/auth/google" class="btn-google-login">
            <svg width="15" height="15" viewBox="0 0 24 24"><path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"/><path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/><path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.06H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.94l2.85-2.22.81-.63z"/><path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.06l3.66 2.84c.87-2.6 3.3-4.52 6.16-4.52z"/></svg>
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
                <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:145px; color:#f8fafc; font-weight:600;">{user_email}</span>
                <span class="status-badge {badge_class}">{status}</span>
            </div>
            <div style="display:flex; justify-content:space-between; align-items:center; margin-top:6px;">
                <span id="sidebar-limit-info" style="font-size:10.5px; color:#94a3b8;">Загрузка лимита...</span>
                <a href="/auth/logout" style="color:#cbd5e1; font-size:11px; text-decoration:none; font-weight:600;">Выйти</a>
            </div>
        </div>
        """

    rendered_html = HTML_TEMPLATE.replace("USER_AUTH_BLOCK", auth_block).replace(
        "PAYMENT_LINK_PLACEHOLDER", PAYMENT_URL
    )
    return HTMLResponse(content=rendered_html)


@app.get("/health")
def health_check():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/auth/google")
def login_google(request: Request):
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

    get_user_status(user_email)
    request.session["user_email"] = user_email
    return RedirectResponse(url=str(request.base_url), status_code=303)


@app.get("/auth/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url=str(request.base_url), status_code=303)


@app.get("/api/status-check")
def status_check(request: Request):
    user_email = request.session.get("user_email")
    status = get_user_status(user_email)
    is_super_admin = bool(user_email and user_email.lower() == SUPER_ADMIN)
    requests_used = 0
    bonus_requests = 0
    today = time.strftime("%Y-%m-%d")

    if user_email:
        with get_db() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT requests_count, last_reset_date, bonus_requests FROM users WHERE email = %s",
                    (user_email.lower(),),
                )
                row = cursor.fetchone()
                if row:
                    if row[1] == today:
                        requests_used = row[0] or 0
                    bonus_requests = row[2] or 0
    else:
        requests_used = int(request.cookies.get("guest_requests", "0"))

    return {
        "status": status,
        "email": user_email,
        "is_super_admin": is_super_admin,
        "requests_used": requests_used,
        "daily_limit": FREE_DAILY_LIMIT if user_email else GUEST_DAILY_LIMIT,
        "bonus_requests": bonus_requests,
    }


@app.get("/api/chats")
def get_user_chats(request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        return {"authenticated": False, "chats": []}

    clean_email = user_email.lower()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, name FROM chats WHERE user_email = %s ORDER BY updated_at DESC LIMIT 10",
                (clean_email,),
            )
            chat_rows = cursor.fetchall()
            result = []
            for cid, cname in chat_rows:
                cursor.execute(
                    "SELECT role, text, file_name FROM chat_messages WHERE chat_id = %s ORDER BY id ASC LIMIT 60",
                    (cid,),
                )
                msgs = [{"role": m[0], "text": m[1], "file_name": m[2]} for m in cursor.fetchall()]
                result.append({"id": cid, "name": cname, "messages": msgs})

    return {"authenticated": True, "chats": result}


@app.post("/api/chats/create")
async def create_user_chat(request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        return {"success": True, "local": True}
    body = await request.json()
    chat_id = str(body.get("id") or int(time.time() * 1000))
    name = (body.get("name") or "Новый диалог")[:60]

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO chats (id, user_email, name, updated_at)
                VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, updated_at = CURRENT_TIMESTAMP
                """,
                (chat_id, user_email.lower(), name),
            )
    return {"success": True, "id": chat_id}


@app.delete("/api/chats/{chat_id}")
def delete_user_chat(chat_id: str, request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        return {"success": True}
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM chats WHERE id = %s AND user_email = %s", (chat_id, user_email.lower()))
    return {"success": True}


@app.post("/api/vip/request")
async def request_vip(request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        raise HTTPException(status_code=401, detail="Войдите через Google для оформления тарифа.")

    body = await request.json()
    plan = (body.get("plan") or "vip_month").strip()
    comment = (body.get("comment") or "").strip()[:300]

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM vip_requests WHERE user_email = %s AND status = 'pending'",
                (user_email.lower(),),
            )
            if cursor.fetchone():
                raise HTTPException(status_code=400, detail="У вас уже есть заявка на проверке.")

            cursor.execute(
                "INSERT INTO vip_requests (user_email, plan, comment, status) VALUES (%s, %s, %s, 'pending')",
                (user_email.lower(), plan, comment),
            )
    return {"success": True}


@app.get("/api/admin/users")
def admin_get_users(request: Request):
    if get_user_status(request.session.get("user_email")) != "admin":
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
    if get_user_status(user_email) != "admin":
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


@app.get("/api/admin/vip-requests")
def admin_get_vip_requests(request: Request):
    if get_user_status(request.session.get("user_email")) != "admin":
        raise HTTPException(status_code=403, detail="Доступ запрещён")

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, user_email, plan, comment, status, created_at FROM vip_requests ORDER BY created_at DESC"
            )
            rows = cursor.fetchall()
    return {
        "requests": [
            {
                "id": r[0],
                "user_email": r[1],
                "plan": r[2] or "vip_month",
                "comment": r[3] or "",
                "status": r[4],
                "created_at": str(r[5]),
            }
            for r in rows
        ]
    }


@app.post("/api/admin/vip-requests/decide")
async def admin_decide_vip_request(request: Request):
    if get_user_status(request.session.get("user_email")) != "admin":
        raise HTTPException(status_code=403, detail="Доступ запрещён")

    body = await request.json()
    req_id = body.get("request_id")
    action = body.get("action")

    if action not in ["approve", "reject"]:
        raise HTTPException(status_code=400, detail="Неверное действие.")

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT user_email, plan FROM vip_requests WHERE id = %s", (req_id,))
            row = cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Заявка не найдена.")

            target_email, plan = row[0], row[1]
            new_req_status = "approved" if action == "approve" else "rejected"
            cursor.execute("UPDATE vip_requests SET status = %s WHERE id = %s", (new_req_status, req_id))

            if action == "approve":
                if plan == "pack_200":
                    cursor.execute(
                        "UPDATE users SET bonus_requests = COALESCE(bonus_requests, 0) + 200 WHERE email = %s",
                        (target_email,),
                    )
                else:
                    cursor.execute("UPDATE users SET status = 'vip' WHERE email = %s", (target_email,))

    return {"success": True}


@app.post("/api/tickets/create")
async def create_ticket(request: Request):
    user_email = request.session.get("user_email")
    if not user_email:
        raise HTTPException(status_code=401, detail="Войдите через Google.")
    body = await request.json()
    message = (body.get("message") or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="Сообщение не может быть пустым.")

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO tickets (user_email, message, status) VALUES (%s, %s, 'open') RETURNING id",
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
                "SELECT id, message, status, created_at FROM tickets WHERE user_email = %s ORDER BY updated_at DESC",
                (user_email.lower(),),
            )
            rows = cursor.fetchall()
    return {"tickets": [{"id": r[0], "message": r[1], "status": r[2], "created_at": str(r[3])} for r in rows]}


@app.get("/api/admin/tickets")
def admin_get_tickets(request: Request):
    if get_user_status(request.session.get("user_email")) != "admin":
        raise HTTPException(status_code=403, detail="Доступ запрещён")
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, user_email, message, status, updated_at FROM tickets ORDER BY updated_at DESC")
            rows = cursor.fetchall()
    return {
        "tickets": [
            {"id": r[0], "user_email": r[1], "message": r[2], "status": r[3], "created_at": str(r[4])}
            for r in rows
        ]
    }


@app.post("/api/admin/tickets/reply")
async def admin_reply_ticket(request: Request):
    user_email = request.session.get("user_email")
    if get_user_status(user_email) != "admin":
        raise HTTPException(status_code=403, detail="Доступ запрещён")
    body = await request.json()
    ticket_id = body.get("ticket_id")
    reply = (body.get("reply") or "").strip()
    close_ticket = body.get("close", False)

    with get_db() as conn:
        with conn.cursor() as cursor:
            if reply:
                cursor.execute(
                    "INSERT INTO ticket_messages (ticket_id, sender, sender_role, message) VALUES (%s, %s, 'admin', %s)",
                    (ticket_id, user_email.lower(), reply),
                )
            new_status = "closed" if close_ticket else "replied"
            cursor.execute(
                "UPDATE tickets SET status = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (new_status, ticket_id),
            )
    return {"success": True}


@app.post("/api/chat")
async def chat_endpoint(
    request: Request,
    prompt: str = Form(""),
    model_version: str = Form("2.5"),
    persona: str = Form("default"),
    chat_id: str = Form(""),
    history_json: str = Form("[]"),
    file: Optional[UploadFile] = File(None),
):
    try:
        user_email = request.session.get("user_email")
        clean_email = (user_email or "").lower().strip()
        client_ip = request.client.host if request.client else "unknown"
        check_rate_limit(clean_email or client_ip, max_per_minute=25)

        status = get_user_status(user_email)
        if status == "banned":
            raise HTTPException(status_code=403, detail="Ваш аккаунт заблокирован.")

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
                            detail="Суточный лимит (50 запросов) исчерпан. Подключите VIP или пакет запросов.",
                        )

        file_bytes = await file.read() if file else None
        mime_type = file.content_type if file else None
        file_name = file.filename if file else None

        try:
            history = json.loads(history_json) if history_json else []
        except Exception:
            history = []

        answer = generate_ai_response(prompt, model_version, persona, history, file_bytes, mime_type)

        if user_email and chat_id:
            chat_title = (prompt[:32] + "...") if len(prompt) > 32 else (prompt or "Изображение")
            with get_db() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        """
                        INSERT INTO chats (id, user_email, name, updated_at)
                        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (id) DO UPDATE SET updated_at = CURRENT_TIMESTAMP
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


HTML_TEMPLATE = """
<!DOCTYPE html>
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
            --bg-main: #030408;
            --bg-sidebar: rgba(7, 9, 15, 0.97);
            --border-color: rgba(255, 255, 255, 0.08);
            --accent-primary: #f43f5e;
            --accent-secondary: #8b5cf6;
            --accent-gradient: linear-gradient(135deg, #f43f5e 0%, #8b5cf6 100%);
            --accent-soft: rgba(244, 63, 94, 0.14);
            --accent-text: #fda4af;
            --text-main: #f8fafc;
            --text-muted: #94a3b8;
            --user-msg-bg: linear-gradient(135deg, rgba(244, 63, 94, 0.2) 0%, rgba(139, 92, 246, 0.2) 100%);
            --bot-msg-bg: rgba(11, 15, 25, 0.92);
        }

        * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Plus Jakarta Sans', -apple-system, sans-serif; -webkit-tap-highlight-color: transparent; }
        html, body { height: 100%; height: 100dvh; overflow: hidden; background: var(--bg-main); color: var(--text-main); }
        body { display: flex; position: relative; }

        body::before {
            content: ''; position: fixed; top: -15vh; left: 10vw; width: 45vw; height: 45vh;
            background: radial-gradient(circle, rgba(244, 63, 94, 0.1) 0%, transparent 72%);
            z-index: 0; pointer-events: none; filter: blur(95px);
        }

        ::-webkit-scrollbar { width: 4px; height: 4px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.14); border-radius: 20px; }

        #sidebar-overlay {
            display: none; position: fixed; inset: 0;
            background: rgba(2, 3, 7, 0.82); backdrop-filter: blur(8px); z-index: 40;
        }
        #sidebar-overlay.active { display: block; }

        #sidebar {
            width: 280px; min-width: 280px; background: var(--bg-sidebar); backdrop-filter: blur(28px);
            border-right: 1px solid var(--border-color); display: flex; flex-direction: column;
            padding: 18px 12px; z-index: 50; height: 100dvh;
            transition: transform 0.28s cubic-bezier(0.16, 1, 0.3, 1), margin-left 0.28s cubic-bezier(0.16, 1, 0.3, 1);
            box-shadow: 20px 0 50px rgba(0, 0, 0, 0.65);
        }
        body.sidebar-collapsed #sidebar { margin-left: -280px; }

        .brand { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 16px; padding: 0 4px; }
        .brand-left { display: flex; align-items: center; gap: 10px; }
        .brand-logo-svg { width: 32px; height: 32px; filter: drop-shadow(0 0 12px var(--accent-soft)); flex-shrink: 0; }
        .brand h2 { font-size: 16.5px; font-weight: 800; background: linear-gradient(90deg, #fff, var(--accent-text)); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
        .engine-chip {
            font-size: 9.5px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.6px;
            padding: 3px 8px; border-radius: 8px; background: rgba(255, 255, 255, 0.05); color: #cbd5e1;
            border: 1px solid var(--border-color);
        }

        .btn-new-chat {
            background: var(--accent-gradient); color: #ffffff; border: none; padding: 11px 14px;
            border-radius: 12px; font-size: 12.5px; font-weight: 700; cursor: pointer;
            display: flex; align-items: center; justify-content: center; gap: 7px; margin-bottom: 10px;
            transition: transform 0.2s, filter 0.2s; box-shadow: 0 4px 20px var(--accent-soft);
        }
        .btn-new-chat:hover { transform: translateY(-1px); filter: brightness(1.08); }

        .sidebar-quick-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-bottom: 14px; }
        .btn-side-action {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color); color: #e2e8f0;
            padding: 8px; border-radius: 10px; font-size: 11px; font-weight: 600; cursor: pointer;
            display: flex; align-items: center; justify-content: center; gap: 5px; transition: all 0.2s;
        }
        .btn-side-action:hover { background: rgba(255, 255, 255, 0.07); color: #fff; }
        .btn-side-vip { border-color: rgba(168, 85, 247, 0.35); background: rgba(168, 85, 247, 0.1); color: #f3e8ff; }

        .chats-header { display: flex; justify-content: space-between; font-size: 10px; color: var(--text-muted); font-weight: 700; margin-bottom: 6px; padding: 0 4px; text-transform: uppercase; letter-spacing: 0.8px; }
        #chats-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 5px; }
        .chat-item {
            background: rgba(255, 255, 255, 0.015); border: 1px solid var(--border-color);
            border-radius: 10px; padding: 10px 11px; font-size: 12px; color: #cbd5e1;
            display: flex; justify-content: space-between; align-items: center; cursor: pointer; transition: all 0.2s;
        }
        .chat-item.active { background: rgba(255, 255, 255, 0.07); border-color: rgba(255, 255, 255, 0.2); color: #ffffff; }
        .chat-item:hover { background: rgba(255, 255, 255, 0.05); color: #ffffff; }
        .chat-item .close-btn { color: var(--text-muted); font-size: 15px; cursor: pointer; border-radius: 5px; width: 22px; height: 22px; display: flex; align-items: center; justify-content: center; }
        .chat-item .close-btn:hover { color: #fff; background: rgba(255, 255, 255, 0.1); }

        .sidebar-footer { font-size: 11px; color: var(--text-muted); display: flex; flex-direction: column; gap: 7px; margin-top: auto; padding-top: 10px; border-top: 1px solid var(--border-color); }
        .user-profile-card { background: rgba(255,255,255,0.03); border: 1px solid var(--border-color); border-radius: 11px; padding: 9px 10px; }
        .footer-info { display: flex; align-items: center; justify-content: space-between; width: 100%; padding: 0 2px; }
        .status-dot { width: 6px; height: 6px; background: #10b981; border-radius: 50%; box-shadow: 0 0 8px rgba(16, 185, 129, 0.85); }

        .btn-google-login {
            background: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.14);
            color: #ffffff; padding: 9px 10px; border-radius: 10px; font-size: 12px; font-weight: 600;
            text-decoration: none; display: flex; align-items: center; justify-content: center; gap: 7px; transition: all 0.2s;
        }
        .btn-google-login:hover { background: rgba(255, 255, 255, 0.1); }

        .btn-admin-panel {
            background: rgba(234, 179, 8, 0.14);
            border: 1px solid rgba(234, 179, 8, 0.35); color: #fde047; padding: 8px 10px;
            border-radius: 10px; font-size: 11.5px; font-weight: 700; cursor: pointer;
            display: flex; align-items: center; justify-content: center; gap: 6px; width: 100%; margin-bottom: 6px;
        }

        .status-badge { padding: 2px 7px; border-radius: 6px; font-size: 9.5px; font-weight: 800; text-transform: uppercase; display: inline-block; }
        .badge-vip { background: rgba(168, 85, 247, 0.22); color: #e9d5ff; border: 1px solid rgba(168,85,247,0.4); }
        .badge-free { background: rgba(148, 163, 184, 0.15); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.25); }
        .badge-admin { background: rgba(234, 179, 8, 0.22); color: #fde047; border: 1px solid rgba(234,179,8,0.4); }
        .badge-banned { background: rgba(148, 163, 184, 0.2); color: #e2e8f0; }
        .badge-open, .badge-pending { background: rgba(59, 130, 246, 0.2); color: #93c5fd; border: 1px solid rgba(59, 130, 246, 0.4); }
        .badge-approved { background: rgba(16, 185, 129, 0.2); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.4); }
        .badge-rejected { background: rgba(148, 163, 184, 0.2); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.35); }
        .badge-closed, .badge-replied { background: rgba(100, 116, 139, 0.2); color: #cbd5e1; }

        #admin-modal, #user-support-modal, #vip-modal, #toast-container {
            display: none; position: fixed; inset: 0;
            background: rgba(1, 2, 4, 0.85); backdrop-filter: blur(10px); z-index: 100;
            align-items: center; justify-content: center; padding: 14px;
        }
        #toast-container { z-index: 9999; pointer-events: none; justify-content: flex-end; align-items: flex-end; padding: 20px; background: transparent; backdrop-filter: none; }
        .toast {
            background: #0f1420; border: 1px solid var(--border-color); color: #fff; padding: 12px 18px;
            border-radius: 13px; font-size: 13px; box-shadow: 0 12px 35px rgba(0,0,0,0.6); pointer-events: auto;
            animation: slideUp 0.25s ease;
        }
        @keyframes slideUp { from { transform: translateY(16px); opacity: 0; } to { transform: translateY(0); opacity: 1; } }

        #admin-modal.active, #user-support-modal.active, #vip-modal.active, #toast-container.active { display: flex; }

        .admin-box {
            background: #070a12; border: 1px solid var(--border-color); border-radius: 22px;
            width: 100%; max-width: 880px; height: 85dvh; display: flex; flex-direction: column; overflow: hidden;
            box-shadow: 0 25px 65px rgba(0,0,0,0.92);
        }
        .vip-modal-box {
            background: linear-gradient(180deg, #0d1220 0%, #05070d 100%);
            border: 1px solid var(--border-color); border-radius: 24px;
            width: 100%; max-width: 650px; padding: 26px; box-shadow: 0 25px 65px rgba(0,0,0,0.75);
            max-height: 92dvh; overflow-y: auto;
        }
        .admin-header {
            padding: 15px 20px; border-bottom: 1px solid var(--border-color);
            display: flex; justify-content: space-between; align-items: center; background: rgba(10, 14, 23, 0.95);
        }
        .admin-header h3 { font-size: 14.5px; color: #fff; font-weight: 700; }
        .admin-close { background: none; border: none; color: var(--text-muted); font-size: 24px; cursor: pointer; line-height: 1; padding: 2px 6px; }
        .admin-close:hover { color: #fff; }

        .admin-nav-tabs, .admin-filters {
            display: flex; gap: 6px; padding: 10px 18px; background: rgba(5, 7, 13, 0.96);
            border-bottom: 1px solid var(--border-color); flex-wrap: wrap;
        }
        .tab-btn, .filter-btn {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color); color: var(--text-muted);
            padding: 6px 12px; border-radius: 9px; font-size: 11.5px; font-weight: 600; cursor: pointer;
        }
        .tab-btn.active { background: var(--accent-gradient); color: #fff; border-color: transparent; }
        .filter-btn.active { background: rgba(255, 255, 255, 0.1); border-color: rgba(255, 255, 255, 0.25); color: #fff; }

        .admin-content { padding: 16px; overflow-y: auto; flex: 1; }
        .admin-table { width: 100%; border-collapse: collapse; font-size: 12px; }
        .admin-table th, .admin-table td { padding: 10px; text-align: left; border-bottom: 1px solid var(--border-color); color: #f1f5f9; }
        .admin-table th { color: var(--text-muted); font-weight: 600; background: rgba(255,255,255,0.02); }
        .admin-table select {
            background: #111622; border: 1px solid var(--border-color); color: #ffffff;
            padding: 5px 8px; border-radius: 7px; font-size: 11.5px; outline: none; cursor: pointer;
        }

        .ticket-card {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color);
            border-radius: 12px; padding: 12px 14px; margin-bottom: 9px; display: flex; flex-direction: column; gap: 7px;
        }
        .ticket-header { display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: var(--text-muted); }
        .ticket-msg { font-size: 12.5px; color: #f1f5f9; line-height: 1.45; background: rgba(0,0,0,0.28); padding: 8px 10px; border-radius: 8px; }

        .pricing-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin: 16px 0; }
        .plan-card {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color);
            border-radius: 14px; padding: 14px; cursor: pointer; transition: all 0.2s;
            display: flex; flex-direction: column; justify-content: space-between; gap: 8px;
        }
        .plan-card.selected {
            background: var(--accent-soft); border-color: var(--accent-primary);
            box-shadow: 0 8px 25px rgba(244, 63, 94, 0.18);
        }
        .plan-price { font-size: 18px; font-weight: 800; color: #fff; }
        .plan-desc { font-size: 11px; color: var(--text-muted); line-height: 1.4; }

        #main { flex: 1; display: flex; flex-direction: column; background: transparent; position: relative; height: 100dvh; overflow: hidden; z-index: 1; min-width: 0; }

        #chat-header {
            min-height: 58px; border-bottom: 1px solid var(--border-color);
            display: flex; align-items: center; justify-content: space-between; gap: 10px;
            padding: 8px 20px; background: rgba(5, 7, 13, 0.82); backdrop-filter: blur(16px); z-index: 10;
        }
        .header-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
        .header-right { display: flex; align-items: center; gap: 8px; }
        .menu-toggle {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color);
            color: #ffffff; border-radius: 10px; padding: 7px; cursor: pointer; display: flex; align-items: center; justify-content: center; flex-shrink: 0;
        }
        .menu-toggle:hover { border-color: rgba(255, 255, 255, 0.2); }
        #chat-header h3 { font-size: 14px; font-weight: 700; color: #ffffff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 260px; }

        .model-pill {
            background: rgba(255, 255, 255, 0.05); border: 1px solid var(--border-color);
            color: #e2e8f0; padding: 5px 12px; border-radius: 18px; font-size: 11px; font-weight: 700;
            display: flex; align-items: center; gap: 6px; white-space: nowrap;
        }

        #chat-container {
            flex: 1; overflow-y: auto; padding: 20px 20px 150px 20px;
            display: flex; flex-direction: column; gap: 18px; max-width: 960px; width: 100%; margin: 0 auto; z-index: 2;
        }

        .welcome-dashboard { display: flex; flex-direction: column; gap: 16px; width: 100%; margin: auto 0; padding: 10px 0; }
        .hero-banner {
            background: linear-gradient(135deg, rgba(244, 63, 94, 0.1) 0%, rgba(16, 19, 31, 0.92) 65%, rgba(8, 10, 17, 0.96) 100%);
            border: 1px solid var(--border-color); border-radius: 22px; padding: 24px 26px;
            display: flex; align-items: center; justify-content: space-between; gap: 20px;
            box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
        }
        .hero-text { max-width: 620px; }
        .hero-badge {
            display: inline-flex; align-items: center; gap: 6px; background: rgba(255, 255, 255, 0.06);
            border: 1px solid var(--border-color); color: #e2e8f0; font-size: 11px; font-weight: 700;
            padding: 4px 10px; border-radius: 20px; margin-bottom: 10px; text-transform: uppercase; letter-spacing: 0.5px;
        }
        .hero-banner h1 { font-size: 24px; font-weight: 800; color: #ffffff; line-height: 1.22; margin-bottom: 8px; }
        .hero-banner p { font-size: 13.5px; color: #cbd5e1; line-height: 1.55; }
        .hero-ruby-art { width: 78px; height: 78px; flex-shrink: 0; filter: drop-shadow(0 0 20px rgba(244, 63, 94, 0.25)); }

        .quick-prompts-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
        .quick-prompt-card {
            background: rgba(255, 255, 255, 0.025); border: 1px solid var(--border-color);
            border-radius: 14px; padding: 14px; text-align: left; cursor: pointer; transition: all 0.2s;
            color: #e2e8f0; display: flex; flex-direction: column; gap: 4px;
        }
        .quick-prompt-card:hover { background: rgba(255, 255, 255, 0.06); border-color: rgba(255, 255, 255, 0.2); transform: translateY(-1px); }
        .quick-prompt-card strong { font-size: 12.5px; color: #fff; }
        .quick-prompt-card span { font-size: 11px; color: var(--text-muted); }

        .msg-row { display: flex; flex-direction: column; width: 100%; }
        .msg-row.user-row { align-items: flex-end; }
        .msg-row.bot-row { align-items: flex-start; }

        .msg-user {
            background: var(--user-msg-bg); color: #ffffff; border: 1px solid rgba(255, 255, 255, 0.14);
            border-radius: 18px 18px 4px 18px; padding: 12px 16px; font-size: 13.5px; line-height: 1.55; max-width: 82%; word-break: break-word;
        }
        .msg-bot {
            background: var(--bot-msg-bg); border: 1px solid var(--border-color); color: #e2e8f0;
            border-radius: 18px 18px 18px 4px; padding: 18px 22px; font-size: 13.5px; line-height: 1.68; max-width: 92%; word-break: break-word;
            box-shadow: 0 8px 30px rgba(0,0,0,0.3);
        }
        .msg-info-notice {
            background: rgba(15, 23, 42, 0.9); border: 1px solid rgba(148, 163, 184, 0.28);
            color: #e2e8f0; border-radius: 14px; padding: 13px 16px; font-size: 13px; line-height: 1.55;
        }
        .msg-bot p { margin-bottom: 10px; }
        .msg-bot p:last-child { margin-bottom: 0; }
        .msg-bot ul, .msg-bot ol { margin: 8px 0 10px 20px; }
        .msg-bot code { background: rgba(255, 255, 255, 0.08); padding: 2px 6px; border-radius: 6px; font-family: 'JetBrains Mono', monospace; font-size: 12px; color: #e2e8f0; }
        .msg-bot pre { background: #040509; padding: 14px; border-radius: 12px; overflow-x: auto; margin: 12px 0; border: 1px solid rgba(255,255,255,0.1); position: relative; }
        .msg-bot pre code { background: transparent; padding: 0; color: #e2e8f0; }

        /* Цветные выделения внутри ответов нейросети */
        .hl-green {
            background: rgba(16, 185, 129, 0.16); color: #6ee7b7;
            border: 1px solid rgba(16, 185, 129, 0.35); padding: 1px 7px; border-radius: 6px; font-weight: 600;
        }
        .hl-blue {
            background: rgba(59, 130, 246, 0.16); color: #93c5fd;
            border: 1px solid rgba(59, 130, 246, 0.35); padding: 1px 7px; border-radius: 6px; font-weight: 600;
        }
        .hl-purple {
            background: rgba(168, 85, 247, 0.18); color: #e9d5ff;
            border: 1px solid rgba(168, 85, 247, 0.38); padding: 1px 7px; border-radius: 6px; font-weight: 600;
        }
        .hl-gold {
            background: rgba(245, 158, 11, 0.16); color: #fde68a;
            border: 1px solid rgba(245, 158, 11, 0.36); padding: 1px 7px; border-radius: 6px; font-weight: 600;
        }

        /* Таблицы с данными внутри ответов нейросети */
        .msg-bot table {
            width: 100%; border-collapse: collapse; margin: 12px 0; font-size: 12.5px;
            background: rgba(6, 9, 16, 0.88); border-radius: 12px; overflow: hidden;
            border: 1px solid rgba(255, 255, 255, 0.12); display: block; overflow-x: auto;
        }
        .msg-bot th {
            background: rgba(244, 63, 94, 0.16); color: #fff; font-weight: 700;
            text-align: left; padding: 10px 12px; border-bottom: 1px solid rgba(255, 255, 255, 0.14);
        }
        .msg-bot td {
            padding: 9px 12px; border-bottom: 1px solid rgba(255, 255, 255, 0.07);
            color: #e2e8f0; vertical-align: top;
        }
        .msg-bot tr:last-child td { border-bottom: none; }
        .msg-bot tr:hover td { background: rgba(255, 255, 255, 0.03); }

        .chat-image-thumb { max-width: 100%; max-height: 280px; border-radius: 12px; display: block; margin-bottom: 8px; border: 1px solid rgba(255,255,255,0.15); object-fit: cover; }
        .copy-code-btn {
            position: absolute; top: 8px; right: 8px; background: rgba(255,255,255,0.08);
            border: 1px solid rgba(255,255,255,0.14); color: #cbd5e1; font-size: 10.5px; font-weight: 600;
            padding: 4px 9px; border-radius: 7px; cursor: pointer;
        }
        .copy-code-btn:hover { background: rgba(255, 255, 255, 0.16); color: #fff; }
        .file-preview-tag { display: inline-flex; align-items: center; gap: 6px; background: rgba(255, 255, 255, 0.08); padding: 4px 9px; border-radius: 8px; font-size: 11px; margin-bottom: 6px; color: #e2e8f0; }

        .loader-box {
            display: flex; align-items: center; gap: 12px; background: var(--bot-msg-bg);
            border: 1px solid var(--border-color); border-radius: 18px 18px 18px 4px; padding: 13px 18px; font-size: 13px; color: var(--text-muted);
        }
        .spinner { width: 15px; height: 15px; border: 2px solid rgba(255,255,255,0.15); border-top-color: #f43f5e; border-radius: 50%; animation: spin 0.75s linear infinite; }
        @keyframes spin { to { transform: rotate(360deg); } }

        #input-wrapper {
            position: absolute; bottom: 0; left: 0; right: 0;
            padding: 8px 20px 14px 20px; padding-bottom: calc(14px + env(safe-area-inset-bottom));
            background: linear-gradient(180deg, rgba(3, 4, 8, 0) 0%, var(--bg-main) 88%);
            z-index: 20;
        }
        .input-area-max { max-width: 960px; margin: 0 auto; display: flex; flex-direction: column; gap: 7px; }

        .bottom-controls-bar {
            display: flex; align-items: center; justify-content: space-between; gap: 8px;
            flex-wrap: wrap;
        }
        .persona-bar { display: flex; align-items: center; gap: 6px; overflow-x: auto; padding-bottom: 2px; flex: 1; min-width: 220px; }
        .persona-pill {
            background: rgba(11, 15, 24, 0.92); border: 1px solid var(--border-color); color: var(--text-muted);
            padding: 5px 11px; border-radius: 20px; font-size: 11.5px; font-weight: 600; cursor: pointer;
            white-space: nowrap; transition: all 0.2s;
        }
        .persona-pill:hover { border-color: rgba(255, 255, 255, 0.22); color: #fff; }
        .persona-pill.active { background: rgba(255, 255, 255, 0.1); border-color: rgba(255, 255, 255, 0.28); color: #ffffff; }

        .gemini-version-switch {
            display: inline-flex; align-items: center; background: rgba(11, 15, 24, 0.95);
            border: 1px solid var(--border-color); border-radius: 12px; padding: 3px; gap: 3px; flex-shrink: 0;
        }
        .ver-btn {
            border: none; background: transparent; color: var(--text-muted); font-size: 11px; font-weight: 700;
            padding: 5px 10px; border-radius: 9px; cursor: pointer; transition: all 0.2s; white-space: nowrap;
        }
        .ver-btn.active { background: var(--accent-gradient); color: #ffffff; }

        #input-container {
            background: rgba(10, 13, 22, 0.96); backdrop-filter: blur(26px);
            border: 1px solid var(--border-color); border-radius: 17px;
            padding: 7px 10px; display: flex; flex-direction: column; gap: 6px; box-shadow: 0 12px 35px rgba(0, 0, 0, 0.7);
        }
        #input-container:focus-within { border-color: rgba(244, 63, 94, 0.45); }
        #file-info-bar { display: none; align-items: center; justify-content: space-between; background: rgba(255, 255, 255, 0.06); padding: 5px 10px; border-radius: 8px; font-size: 11px; color: #e2e8f0; }
        #file-info-bar button { background: none; border: none; color: #cbd5e1; cursor: pointer; font-size: 13px; }

        .input-row { display: flex; gap: 7px; align-items: center; width: 100%; }
        .mini-btn {
            background: rgba(255, 255, 255, 0.03); border: 1px solid var(--border-color); color: var(--text-muted);
            padding: 9px; border-radius: 11px; cursor: pointer; display: flex; align-items: center; justify-content: center; flex-shrink: 0;
        }
        .mini-btn:hover { background: rgba(255, 255, 255, 0.08); color: #fff; }
        #prompt-input { flex: 1; background: transparent; border: none; color: #ffffff; font-size: 14px; outline: none; min-width: 0; padding: 5px; }
        #prompt-input::placeholder { color: var(--text-muted); }

        .btn-action {
            background: var(--accent-gradient); color: #ffffff; border: none; border-radius: 11px;
            padding: 10px 18px; font-size: 12.5px; font-weight: 700; cursor: pointer; flex-shrink: 0;
            display: flex; align-items: center; justify-content: center; min-width: 96px;
        }
        .btn-action:hover { filter: brightness(1.08); }
        .btn-action.cancel-mode { background: rgba(255, 255, 255, 0.1); border: 1px solid var(--border-color); color: #f8fafc; }

        @media (max-width: 1024px) {
            #sidebar { position: fixed; top: 0; left: 0; margin-left: 0 !important; transform: translateX(-100%); }
            #sidebar.mobile-open { transform: translateX(0); }
            #chat-container { padding: 16px 16px 160px 16px; }
            .hero-banner h1 { font-size: 21px; }
        }

        @media (max-width: 640px) {
            #chat-header { padding: 8px 12px; }
            #chat-header h3 { font-size: 13px; max-width: 140px; }
            .model-pill { font-size: 10px; padding: 4px 8px; }
            #chat-container { padding: 12px 12px 170px 12px; gap: 14px; }
            #input-wrapper { padding: 8px 12px 12px 12px; padding-bottom: calc(12px + env(safe-area-inset-bottom)); }
            .hero-ruby-art { display: none; }
            .hero-banner { padding: 16px; border-radius: 16px; }
            .hero-banner h1 { font-size: 18px; }
            .quick-prompts-grid { grid-template-columns: 1fr; }
            .pricing-grid { grid-template-columns: 1fr; }
            .btn-action { min-width: 78px; padding: 9px 12px; font-size: 12px; }
            .msg-user { max-width: 92%; font-size: 13px; }
            .msg-bot { max-width: 100%; padding: 14px 15px; font-size: 13px; }
        }
    </style>
</head>
<body>
    <div id="sidebar-overlay" onclick="toggleSidebar()"></div>
    <div id="toast-container"><div class="toast" id="toast-msg">Готово</div></div>

    <div id="vip-modal" onclick="if(event.target.id==='vip-modal') toggleVipModal(false)">
        <div class="vip-modal-box" onclick="event.stopPropagation()">
            <div style="display:flex; justify-content:space-between; align-items:center;">
                <h3 style="font-size:18px; font-weight:800; color:#fff;">💎 Тарифы и VIP-доступ Rubinov AI</h3>
                <button type="button" class="admin-close" onclick="toggleVipModal(false)">×</button>
            </div>
            <p style="font-size:12.5px; color:#94a3b8; margin-top:4px;">Выберите подходящий пакет для безлимитной работы, анализа фото и приоритетной скорости.</p>

            <div class="pricing-grid">
                <div class="plan-card selected" data-plan="vip_month" onclick="selectPlan('vip_month', this)">
                    <div>
                        <div style="font-size:11px; font-weight:700; color:#fda4af; text-transform:uppercase;">Популярный</div>
                        <strong style="font-size:14px; color:#fff;">VIP на 30 дней</strong>
                    </div>
                    <div class="plan-price">299 ₽</div>
                    <div class="plan-desc">Безлимит запросов, загрузка фото и скриншотов, приоритет.</div>
                </div>

                <div class="plan-card" data-plan="vip_forever" onclick="selectPlan('vip_forever', this)">
                    <div>
                        <div style="font-size:11px; font-weight:700; color:#c084fc; text-transform:uppercase;">Максимум</div>
                        <strong style="font-size:14px; color:#fff;">VIP Навсегда</strong>
                    </div>
                    <div class="plan-price">990 ₽</div>
                    <div class="plan-desc">Пожизненный VIP-статус без ежемесячных платежей.</div>
                </div>

                <div class="plan-card" data-plan="pack_200" onclick="selectPlan('pack_200', this)">
                    <div>
                        <div style="font-size:11px; font-weight:700; color:#93c5fd; text-transform:uppercase;">Пакет</div>
                        <strong style="font-size:14px; color:#fff;">+200 запросов</strong>
                    </div>
                    <div class="plan-price">149 ₽</div>
                    <div class="plan-desc">Несгораемый пакет запросов поверх суточного лимита.</div>
                </div>
            </div>

            <div style="margin-bottom:12px;">
                <label style="font-size:11.5px; color:#94a3b8; display:block; margin-bottom:5px;">Комментарий к оплате (необязательно):</label>
                <input type="text" id="vip-payment-comment" placeholder="Например: оплатил картой, последние 4 цифры 4219" style="width:100%; background:rgba(0,0,0,0.35); border:1px solid var(--border-color); color:#fff; padding:9px 12px; border-radius:10px; font-size:12.5px; outline:none;" />
            </div>

            <div style="display:flex; gap:8px; flex-wrap:wrap;">
                <a id="direct-pay-link" href="PAYMENT_LINK_PLACEHOLDER" target="_blank" style="display:none; flex:1; text-align:center; background:rgba(255,255,255,0.08); border:1px solid var(--border-color); color:#fff; padding:12px; border-radius:12px; font-size:13px; font-weight:700; text-decoration:none;">💳 Перейти к оплате</a>
                <button type="button" class="btn-action" style="flex:1; padding:12px; font-size:13px;" onclick="submitVipRequest()">Подтвердить оплату / Запросить доступ</button>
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
                    <textarea id="user-ticket-input" style="width: 100%; background: rgba(0,0,0,0.35); border: 1px solid var(--border-color); color: #fff; padding: 10px; border-radius: 10px; font-size: 12.5px; outline: none; resize: vertical; min-height: 75px;" placeholder="Здравствуйте! У меня вопрос по..."></textarea>
                    <button type="submit" class="btn-action" style="margin-top: 8px; width: 100%;">Отправить тикет</button>
                </form>
                <hr style="border: none; border-top: 1px solid var(--border-color); margin: 14px 0;">
                <h4 style="font-size: 12.5px; color: #fff; margin-bottom: 8px;">Ваши обращения:</h4>
                <div id="user-tickets-list">Загрузка...</div>
            </div>
        </div>
    </div>

    <div id="admin-modal" onclick="if(event.target.id==='admin-modal') toggleAdminModal(false)">
        <div class="admin-box" onclick="event.stopPropagation()">
            <div class="admin-header">
                <h3>👑 Панель управления Rubinov AI</h3>
                <button type="button" class="admin-close" onclick="toggleAdminModal(false)">×</button>
            </div>

            <div class="admin-nav-tabs">
                <button type="button" class="tab-btn active" id="tab-users-btn" onclick="switchAdminTab('users')">👥 Пользователи</button>
                <button type="button" class="tab-btn" id="tab-vip-btn" onclick="switchAdminTab('vip')">💎 Оплаты и VIP</button>
                <button type="button" class="tab-btn" id="tab-tickets-btn" onclick="switchAdminTab('tickets')">💬 Тикеты</button>
            </div>

            <div id="admin-tab-users" style="display: flex; flex-direction: column; flex: 1; overflow: hidden;">
                <div class="admin-filters">
                    <button type="button" class="filter-btn active" onclick="filterAdminUsers('all', this)">Все</button>
                    <button type="button" class="filter-btn" onclick="filterAdminUsers('admin', this)">👑 Админы</button>
                    <button type="button" class="filter-btn" onclick="filterAdminUsers('vip', this)">💎 VIP</button>
                    <button type="button" class="filter-btn" onclick="filterAdminUsers('free', this)">👤 Free</button>
                </div>
                <div class="admin-content">
                    <table class="admin-table">
                        <thead>
                            <tr>
                                <th>Email</th>
                                <th>Статус</th>
                                <th>Запросы / Бонус</th>
                                <th>Управление</th>
                            </tr>
                        </thead>
                        <tbody id="admin-users-list"></tbody>
                    </table>
                </div>
            </div>

            <div id="admin-tab-vip" style="display: none; flex-direction: column; flex: 1; overflow: hidden;">
                <div class="admin-content" id="admin-vip-requests-list"></div>
            </div>

            <div id="admin-tab-tickets" style="display: none; flex-direction: column; flex: 1; overflow: hidden;">
                <div class="admin-content" id="admin-tickets-list"></div>
            </div>
        </div>
    </div>

    <div id="sidebar">
        <div class="brand">
            <div class="brand-left">
                <svg class="brand-logo-svg" viewBox="0 0 100 100" fill="none" xmlns="http://www.w3.org/2000/svg">
                    <defs>
                        <linearGradient id="brandGrad" x1="0%" y1="0%" x2="100%" y2="100%">
                            <stop offset="0%" stop-color="#f43f5e" />
                            <stop offset="100%" stop-color="#8b5cf6" />
                        </linearGradient>
                    </defs>
                    <path d="M50 8 L88 35 L50 92 L12 35 Z" stroke="url(#brandGrad)" stroke-width="4" fill="rgba(244,63,94,0.1)" />
                    <path d="M12 35 L88 35 M50 8 L30 35 M50 8 L70 35 M50 92 L30 35 M50 92 L70 35" stroke="url(#brandGrad)" stroke-width="2" opacity="0.75" />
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
            <button type="button" class="btn-side-action btn-side-vip" onclick="toggleVipModal(true)">💎 VIP-Тариф</button>
            <button type="button" class="btn-side-action" onclick="toggleUserSupportModal(true)">🆘 Поддержка</button>
        </div>

        <div class="chats-header"><span>История чатов (<span id="chat-count">1</span>/10)</span></div>
        <div id="chats-list"></div>

        <div class="sidebar-footer">
            USER_AUTH_BLOCK
            <div class="footer-info">
                <div style="display:flex; align-items:center; gap:6px;"><span class="status-dot"></span><span id="sidebar-model-label">Gemini 2.5 Online</span></div>
                <span style="font-size:10px; opacity:0.65;">v3.3</span>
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
                <span class="model-pill" id="active-persona-badge">🤖 Универсальный</span>
            </div>
        </div>

        <div id="chat-container"></div>

        <div id="input-wrapper">
            <div class="input-area-max">
                <div class="bottom-controls-bar">
                    <div class="persona-bar">
                        <button type="button" class="persona-pill active" onclick="selectPersona('default', '🤖 Универсальный', this)">🤖 Универсальный</button>
                        <button type="button" class="persona-pill" onclick="selectPersona('tables_focus', '🎯 Фокус и таблицы', this)">🎯 Фокус и таблицы</button>
                        <button type="button" class="persona-pill" onclick="selectPersona('coder', '💻 Программист', this)">💻 Программист</button>
                        <button type="button" class="persona-pill" onclick="selectPersona('copywriter', '✍️ Копирайтер', this)">✍️ Копирайтер</button>
                        <button type="button" class="persona-pill" onclick="selectPersona('translator', '🌍 Переводчик', this)">🌍 Переводчик</button>
                    </div>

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
                        <button type="button" class="mini-btn" onclick="checkFilePermissionAndOpen()" title="Загрузить фото (VIP)">
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/></svg>
                        </button>
                        <button type="button" class="mini-btn" onclick="triggerImageGenerationPrompt()" title="Сгенерировать изображение">
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
                        </button>
                        <input type="text" id="prompt-input" placeholder="Спросите погоду, новости, код или любую задачу..." onkeydown="handleKeyPress(event)" />
                        <button type="button" class="btn-action" id="action-btn" onclick="handleActionButton()">Отправить</button>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script>
        let chats = JSON.parse(localStorage.getItem('rubinov_chats_v33') || '[]');
        let currentChatId = localStorage.getItem('rubinov_active_chat_v33') || null;
        let selectedModelVersion = localStorage.getItem('rubinov_gemini_ver_v33') || '2.5';
        let selectedFile = null;
        let selectedFileBase64 = null;
        let activeController = null;
        let isGenerating = false;
        let currentPersona = 'default';
        let selectedPlan = 'vip_month';
        let allUsersCache = [];
        let currentFilter = 'all';
        let myCurrentStatus = 'guest';
        let windowCurrentUserEmail = '';
        let statusDataCache = { requests_used: 0, daily_limit: 50, bonus_requests: 0 };

        const SUPER_ADMIN_EMAIL = "8914rpwtutw@gmail.com".toLowerCase();
        const DIRECT_PAY_URL = "PAYMENT_LINK_PLACEHOLDER";

        if (DIRECT_PAY_URL && DIRECT_PAY_URL.startsWith("http")) {
            document.getElementById('direct-pay-link').style.display = 'inline-block';
        }

        function showToast(text) {
            const container = document.getElementById('toast-container');
            document.getElementById('toast-msg').textContent = text;
            container.classList.add('active');
            setTimeout(() => container.classList.remove('active'), 2500);
        }

        function selectModelVersion(ver) {
            selectedModelVersion = ver === '3.5' ? '3.5' : '2.5';
            localStorage.setItem('rubinov_gemini_ver_v33', selectedModelVersion);
            document.getElementById('btn-ver-25').classList.toggle('active', selectedModelVersion === '2.5');
            document.getElementById('btn-ver-35').classList.toggle('active', selectedModelVersion === '3.5');
            document.getElementById('sidebar-model-label').textContent = `Gemini ${selectedModelVersion} Online`;
            showToast(`Выбрана модель Gemini ${selectedModelVersion}`);
        }

        function selectPlan(planId, el) {
            selectedPlan = planId;
            document.querySelectorAll('.plan-card').forEach(c => c.classList.remove('selected'));
            if (el) el.classList.add('selected');
        }

        function updateLimitLabel() {
            const limitEl = document.getElementById('sidebar-limit-info');
            if (!limitEl) return;
            if (myCurrentStatus === 'vip' || myCurrentStatus === 'admin') {
                limitEl.textContent = '♾ Безлимит';
                limitEl.style.color = '#c084fc';
            } else {
                const bonusStr = statusDataCache.bonus_requests > 0 ? ` (+${statusDataCache.bonus_requests})` : '';
                limitEl.textContent = `Запросы: ${statusDataCache.requests_used}/${statusDataCache.daily_limit}${bonusStr}`;
                limitEl.style.color = '#94a3b8';
            }
        }

        function selectPersona(key, label, btn) {
            currentPersona = key;
            document.querySelectorAll('.persona-pill').forEach(p => p.classList.remove('active'));
            if (btn) btn.classList.add('active');
            document.getElementById('active-persona-badge').textContent = label;
        }

        function formatColoredTags(rawText) {
            if (!rawText) return '';
            return rawText
                .replace(/\[green:([\s\S]*?)\]/gi, '<span class="hl-green">$1</span>')
                .replace(/\[blue:([\s\S]*?)\]/gi, '<span class="hl-blue">$1</span>')
                .replace(/\[purple:([\s\S]*?)\]/gi, '<span class="hl-purple">$1</span>')
                .replace(/\[gold:([\s\S]*?)\]/gi, '<span class="hl-gold">$1</span>');
        }

        async function syncChatsFromServer() {
            try {
                const res = await fetch('/api/chats');
                if (!res.ok) return;
                const data = await res.json();
                if (data.authenticated && Array.isArray(data.chats) && data.chats.length > 0) {
                    chats = data.chats;
                    if (!currentChatId || !chats.find(c => c.id === currentChatId)) {
                        currentChatId = chats[0].id;
                    }
                    saveState();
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
                        bonus_requests: data.bonus_requests || 0
                    };
                    if (myCurrentStatus !== 'guest' && myCurrentStatus !== data.status) {
                        location.reload();
                    }
                    myCurrentStatus = data.status;
                    updateLimitLabel();
                }
            } catch (e) {}
        }

        setInterval(checkUserStatusRealtime, 10000);
        checkUserStatusRealtime();
        syncChatsFromServer();

        if (chats.length === 0) {
            const initialChat = { id: Date.now().toString(), name: 'Новый диалог 1', messages: [] };
            chats.push(initialChat);
            currentChatId = initialChat.id;
            saveState();
        } else if (!currentChatId || !chats.find(c => c.id === currentChatId)) {
            currentChatId = chats[0].id;
        }

        function saveState() {
            localStorage.setItem('rubinov_chats_v33', JSON.stringify(chats));
            localStorage.setItem('rubinov_active_chat_v33', currentChatId);
            renderChats();
        }

        function toggleSidebar() {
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

        async function submitVipRequest() {
            if (!windowCurrentUserEmail) {
                alert('Пожалуйста, сначала войдите через Google.');
                return;
            }
            const comment = document.getElementById('vip-payment-comment').value.trim();
            try {
                const res = await fetch('/api/vip/request', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ plan: selectedPlan, comment })
                });
                if (res.ok) {
                    toggleVipModal(false);
                    showToast('Заявка отправлена! Администратор скоро активирует доступ.');
                } else {
                    const err = await res.json();
                    alert(err.detail || 'Ошибка отправки.');
                }
            } catch (e) {
                alert('Ошибка соединения.');
            }
        }

        function toggleAdminModal(show) {
            const modal = document.getElementById('admin-modal');
            if (show) {
                modal.classList.add('active');
                loadAdminUsers();
            } else {
                modal.classList.remove('active');
            }
        }

        function switchAdminTab(tab) {
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            document.getElementById('admin-tab-users').style.display = tab === 'users' ? 'flex' : 'none';
            document.getElementById('admin-tab-vip').style.display = tab === 'vip' ? 'flex' : 'none';
            document.getElementById('admin-tab-tickets').style.display = tab === 'tickets' ? 'flex' : 'none';

            if (tab === 'users') {
                document.getElementById('tab-users-btn').classList.add('active');
                loadAdminUsers();
            } else if (tab === 'vip') {
                document.getElementById('tab-vip-btn').classList.add('active');
                loadAdminVipRequests();
            } else {
                document.getElementById('tab-tickets-btn').classList.add('active');
                loadAdminTickets();
            }
        }

        async function loadAdminUsers() {
            const tbody = document.getElementById('admin-users-list');
            tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; color:var(--text-muted);">Загрузка...</td></tr>';
            try {
                const res = await fetch('/api/admin/users');
                const data = await res.json();
                allUsersCache = data.users;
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
            const filtered = allUsersCache.filter(u => currentFilter === 'all' ? true : u.status === currentFilter);
            if (filtered.length === 0) {
                tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; color:var(--text-muted);">Нет пользователей.</td></tr>';
                return;
            }
            filtered.forEach(u => {
                const tr = document.createElement('tr');
                const isSuper = (u.email.toLowerCase() === SUPER_ADMIN_EMAIL);
                let actionHtml = isSuper ? '<span style="color:#fde047; font-weight:bold;">Главный админ</span>' : `
                    <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
                        <select onchange="updateUserStatus('${u.email}', this.value)">
                            <option value="free" ${u.status === 'free' ? 'selected' : ''}>Free</option>
                            <option value="vip" ${u.status === 'vip' ? 'selected' : ''}>VIP</option>
                            <option value="admin" ${u.status === 'admin' ? 'selected' : ''}>Admin</option>
                            <option value="banned" ${u.status === 'banned' ? 'selected' : ''}>Ban</option>
                        </select>
                        <button type="button" class="filter-btn" onclick="grantBonus('${u.email}')">+100 запр.</button>
                    </div>
                `;
                tr.innerHTML = `
                    <td style="word-break:break-all;">${escapeHtml(u.email)}</td>
                    <td><span class="status-badge badge-${u.status}">${u.status}</span></td>
                    <td><b>${u.requests_count}</b> / +${u.bonus_requests}</td>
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
            showToast('Статус обновлён');
            loadAdminUsers();
        }

        async function grantBonus(email) {
            await fetch('/api/admin/update-status', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ email, add_bonus: 100 })
            });
            showToast('Начислено +100 запросов');
            loadAdminUsers();
        }

        async function loadAdminVipRequests() {
            const container = document.getElementById('admin-vip-requests-list');
            container.innerHTML = '<div style="text-align:center; color:var(--text-muted);">Загрузка...</div>';
            const res = await fetch('/api/admin/vip-requests');
            const data = await res.json();
            container.innerHTML = '';
            if (data.requests.length === 0) {
                container.innerHTML = '<div style="text-align:center; color:var(--text-muted); padding:20px;">Нет заявок.</div>';
                return;
            }
            data.requests.forEach(r => {
                const card = document.createElement('div');
                card.className = 'ticket-card';
                card.innerHTML = `
                    <div class="ticket-header">
                        <span><b>Заявка #${r.id}</b> | ${escapeHtml(r.user_email)} | Тариф: <b>${escapeHtml(r.plan)}</b></span>
                        <span class="status-badge badge-${r.status}">${r.status}</span>
                    </div>
                    ${r.comment ? `<div class="ticket-msg">${escapeHtml(r.comment)}</div>` : ''}
                    <div style="display:flex; gap:8px; margin-top:4px;">
                        ${r.status === 'pending' ? `
                            <button type="button" class="btn-action" style="padding:6px 14px; font-size:11.5px;" onclick="decideVip(${r.id}, 'approve')">Активировать</button>
                            <button type="button" class="btn-action cancel-mode" style="padding:6px 14px; font-size:11.5px;" onclick="decideVip(${r.id}, 'reject')">Отклонить</button>
                        ` : '<span style="font-size:11.5px; color:var(--text-muted);">Обработано</span>'}
                    </div>
                `;
                container.appendChild(card);
            });
        }

        async function decideVip(requestId, action) {
            const res = await fetch('/api/admin/vip-requests/decide', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ request_id: requestId, action })
            });
            if (res.ok) {
                showToast(action === 'approve' ? 'Тариф активирован' : 'Заявка отклонена');
                loadAdminVipRequests();
            }
        }

        async function loadAdminTickets() {
            const container = document.getElementById('admin-tickets-list');
            const res = await fetch('/api/admin/tickets');
            const data = await res.json();
            container.innerHTML = '';
            if (data.tickets.length === 0) {
                container.innerHTML = '<div style="text-align:center; color:var(--text-muted); padding:20px;">Нет тикетов.</div>';
                return;
            }
            data.tickets.forEach(t => {
                const card = document.createElement('div');
                card.className = 'ticket-card';
                card.innerHTML = `
                    <div class="ticket-header">
                        <span><b>Тикет #${t.id}</b> | ${escapeHtml(t.user_email)}</span>
                        <span class="status-badge badge-${t.status}">${t.status}</span>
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
                item.className = 'ticket-card';
                item.innerHTML = `
                    <div class="ticket-header"><span>Тикет #${t.id}</span><span class="status-badge badge-${t.status}">${t.status}</span></div>
                    <div class="ticket-msg">${escapeHtml(t.message)}</div>
                `;
                container.appendChild(item);
            });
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
                showToast('Обращение отправлено');
            }
        }

        function checkFilePermissionAndOpen() {
            if (myCurrentStatus === 'free' || myCurrentStatus === 'guest') {
                toggleVipModal(true);
                return;
            }
            document.getElementById('file-input').click();
        }

        function renderChats() {
            const list = document.getElementById('chats-list');
            list.innerHTML = '';
            document.getElementById('chat-count').textContent = chats.length;

            chats.forEach(chat => {
                const item = document.createElement('div');
                item.className = `chat-item ${chat.id === currentChatId ? 'active' : ''}`;
                item.onclick = () => switchChat(chat.id);
                item.innerHTML = `
                    <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:170px;">${escapeHtml(chat.name)}</span>
                    ${chats.length > 1 ? `<span class="close-btn" onclick="event.stopPropagation(); deleteChat('${chat.id}')">×</span>` : ''}
                `;
                list.appendChild(item);
            });

            const active = chats.find(c => c.id === currentChatId);
            if (active) {
                document.getElementById('current-chat-title').textContent = active.name;
                renderMessages(active.messages);
            }
        }

        function switchChat(id) {
            if (activeController) activeController.abort();
            currentChatId = id;
            setGeneratingState(false);
            saveState();
            if (window.innerWidth <= 1024) toggleSidebar();
        }

        async function createNewChat() {
            if (chats.length >= 10) {
                alert('Достигнут лимит в 10 активных диалогов.');
                return;
            }
            if (activeController) activeController.abort();
            const newId = Date.now().toString();
            const newName = `Новый диалог ${chats.length + 1}`;
            const newChat = { id: newId, name: newName, messages: [] };
            chats.unshift(newChat);
            currentChatId = newId;
            setGeneratingState(false);
            saveState();
            if (window.innerWidth <= 1024) toggleSidebar();

            fetch('/api/chats/create', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: newId, name: newName })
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

        function renderMessages(messages) {
            const chatContainer = document.getElementById('chat-container');
            chatContainer.innerHTML = '';

            if (messages.length === 0) {
                const welcome = document.createElement('div');
                welcome.className = 'welcome-dashboard';
                welcome.innerHTML = `
                    <div class="hero-banner">
                        <div class="hero-text">
                            <div class="hero-badge">✦ RUBINOV AI</div>
                            <h1>Чем я могу помочь вам сегодня?</h1>
                            <p>Переключайте Gemini 2.5 и Gemini 3.5 внизу экрана, выбирайте «🎯 Фокус и таблицы» для наглядных таблиц и цветных акцентов.</p>
                        </div>
                        <svg class="hero-ruby-art" viewBox="0 0 100 100" fill="none" xmlns="http://www.w3.org/2000/svg">
                            <path d="M50 6 L90 34 L50 94 L10 34 Z" stroke="url(#brandGrad)" stroke-width="3.5" fill="rgba(244,63,94,0.14)" />
                            <path d="M10 34 L90 34 M50 6 L30 34 M50 6 L70 34 M50 94 L30 34 M50 94 L70 34" stroke="url(#brandGrad)" stroke-width="2" opacity="0.85" />
                        </svg>
                    </div>
                    <div class="quick-prompts-grid">
                        <button type="button" class="quick-prompt-card" onclick="sendQuickPrompt('Какая сейчас погода в Комсомольске-на-Амуре?')">
                            <strong>🌤 Погода сегодня</strong>
                            <span>Актуальный прогноз погоды</span>
                        </button>
                        <button type="button" class="quick-prompt-card" onclick="sendQuickPrompt('Сравни Python, Go и Rust в таблице с плюсами и минусами')">
                            <strong>📊 Таблица сравнения</strong>
                            <span>Наглядный разбор с акцентами</span>
                        </button>
                        <button type="button" class="quick-prompt-card" onclick="sendQuickPrompt('Нарисуй: футуристический ночной мегаполис с неоновым рубиновым светом')">
                            <strong>🎨 Генерация арта</strong>
                            <span>Создать картинку в высоком разрешении</span>
                        </button>
                    </div>
                `;
                chatContainer.appendChild(welcome);
                return;
            }

            messages.forEach(msg => {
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
                    const bubble = document.createElement('div');
                    bubble.className = msg.isNotice ? 'msg-bot msg-info-notice' : 'msg-bot';
                    bubble.innerHTML = marked.parse(formatColoredTags(msg.text || ''));
                    enhanceCodeBlocks(bubble);
                    row.appendChild(bubble);
                }

                chatContainer.appendChild(row);
            });

            chatContainer.scrollTop = chatContainer.scrollHeight;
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
            if (isGenerating) {
                if (activeController) {
                    activeController.abort();
                    activeController = null;
                }
                setGeneratingState(false);
                removeLoader();
                return;
            }

            const input = document.getElementById('prompt-input');
            const text = input.value.trim();
            if (!text && !selectedFile) return;

            const activeChat = chats.find(c => c.id === currentChatId);
            if (!activeChat) return;

            const historySnapshot = activeChat.messages
                .filter(m => !m.isNotice)
                .slice(-6)
                .map(m => ({ role: m.role, text: m.text }));

            if (activeChat.messages.length === 0 && text) {
                activeChat.name = text.length > 26 ? text.substring(0, 26) + '...' : text;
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

            showLoader();
            setGeneratingState(true);

            activeController = new AbortController();
            const formData = new FormData();
            formData.append('prompt', text);
            formData.append('model_version', selectedModelVersion);
            formData.append('persona', currentPersona);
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
                removeLoader();
                setGeneratingState(false);
                activeController = null;
                activeChat.messages.push({ role: 'bot', text: data.response, isNotice: false });
                saveState();
                checkUserStatusRealtime();
            })
            .catch(err => {
                removeLoader();
                setGeneratingState(false);
                if (err.name === 'AbortError') {
                    activeChat.messages.push({ role: 'bot', text: 'Генерация остановлена.', isNotice: true });
                    saveState();
                    return;
                }
                activeController = null;
                activeChat.messages.push({ role: 'bot', text: `**Подсказка:** ${err.message}`, isNotice: true });
                saveState();
            });
        }

        function showLoader() {
            removeLoader();
            const container = document.getElementById('chat-container');
            const loaderRow = document.createElement('div');
            loaderRow.className = 'msg-row bot-row';
            loaderRow.id = 'active-loader';
            loaderRow.innerHTML = `
                <div class="loader-box">
                    <div class="spinner"></div>
                    <span>Gemini ${selectedModelVersion} готовит ответ...</span>
                </div>
            `;
            container.appendChild(loaderRow);
            container.scrollTop = container.scrollHeight;
        }

        function removeLoader() {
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
</html>
"""

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
