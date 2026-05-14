"""
WHOOP + Claude + Telegram — Фитнес-ассистент
=============================================

Функции:
  - OAuth 2.0 авторизация через WHOOP прямо в Telegram
  - Ежедневный утренний отчёт с рекомендациями
  - Команды для получения данных по запросу
  - Персонализированные советы от Claude на основе реальных данных

Установка:
    pip install anthropic python-telegram-bot aiohttp aiohttp-session

Переменные окружения:
    TELEGRAM_TOKEN       — токен бота от @BotFather
    ANTHROPIC_API_KEY    — ключ Anthropic
    WHOOP_CLIENT_ID      — из developer.whoop.com
    WHOOP_CLIENT_SECRET  — из developer.whoop.com
    WHOOP_REDIRECT_URI   — например http://localhost:8080/callback
                           (должен совпадать с настройками в Developer Dashboard)

Запуск:
    python whoop_bot.py
"""

import asyncio
import hashlib
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
from anthropic import AsyncAnthropic
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

# ─── Настройки ────────────────────────────────────────────────────────────────

TELEGRAM_TOKEN      = os.getenv("TELEGRAM_TOKEN", "ВАШ_TELEGRAM_ТОКЕН")
ANTHROPIC_API_KEY   = os.getenv("ANTHROPIC_API_KEY", "ВАШ_ANTHROPIC_API_КЛЮЧ")
WHOOP_CLIENT_ID     = os.getenv("WHOOP_CLIENT_ID", "ВАШ_WHOOP_CLIENT_ID")
WHOOP_CLIENT_SECRET = os.getenv("WHOOP_CLIENT_SECRET", "ВАШ_WHOOP_CLIENT_SECRET")
WHOOP_REDIRECT_URI  = os.getenv("WHOOP_REDIRECT_URI", "http://localhost:8080/callback")

WHOOP_BASE   = "https://api.prod.whoop.com/developer"
WHOOP_AUTH   = "https://api.prod.whoop.com/oauth/oauth2/auth"
WHOOP_TOKEN  = "https://api.prod.whoop.com/oauth/oauth2/token"
WHOOP_SCOPES = "offline read:recovery read:cycles read:workout read:sleep read:profile read:body_measurement"

TOKENS_FILE  = Path("whoop_tokens.json")   # простое хранилище токенов
MORNING_HOUR = 8                            # час утреннего отчёта (локальное время сервера)

# ─── Логирование ─────────────────────────────────────────────────────────────

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ─── Клиент Anthropic ─────────────────────────────────────────────────────────

claude = AsyncAnthropic(api_key=ANTHROPIC_API_KEY)

# ─── Хранилище токенов (файл, для простоты) ────────────────────────────────────

def load_tokens() -> dict:
    if TOKENS_FILE.exists():
        return json.loads(TOKENS_FILE.read_text())
    return {}


def save_tokens(data: dict) -> None:
    TOKENS_FILE.write_text(json.dumps(data, indent=2))


def get_user_tokens(user_id: int) -> dict | None:
    return load_tokens().get(str(user_id))


def set_user_tokens(user_id: int, tokens: dict) -> None:
    data = load_tokens()
    data[str(user_id)] = tokens
    save_tokens(data)

# ─── WHOOP OAuth ──────────────────────────────────────────────────────────────

# Временное хранилище state → user_id для OAuth flow
oauth_states: dict[str, int] = {}


def build_auth_url(user_id: int) -> str:
    state = secrets.token_urlsafe(16)
    oauth_states[state] = user_id
    params = {
        "client_id":     WHOOP_CLIENT_ID,
        "redirect_uri":  WHOOP_REDIRECT_URI,
        "response_type": "code",
        "scope":         WHOOP_SCOPES,
        "state":         state,
    }
    return f"{WHOOP_AUTH}?{urlencode(params)}"


async def exchange_code(code: str) -> dict:
    async with aiohttp.ClientSession() as session:
        resp = await session.post(WHOOP_TOKEN, data={
            "grant_type":    "authorization_code",
            "code":          code,
            "redirect_uri":  WHOOP_REDIRECT_URI,
            "client_id":     WHOOP_CLIENT_ID,
            "client_secret": WHOOP_CLIENT_SECRET,
        })
        resp.raise_for_status()
        return await resp.json()


async def refresh_access_token(user_id: int) -> str | None:
    tokens = get_user_tokens(user_id)
    if not tokens or "refresh_token" not in tokens:
        return None
    async with aiohttp.ClientSession() as session:
        resp = await session.post(WHOOP_TOKEN, data={
            "grant_type":    "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id":     WHOOP_CLIENT_ID,
            "client_secret": WHOOP_CLIENT_SECRET,
            "scope":         "offline",
        })
        if resp.status != 200:
            return None
        new_tokens = await resp.json()
        new_tokens.setdefault("refresh_token", tokens["refresh_token"])
        set_user_tokens(user_id, new_tokens)
        return new_tokens["access_token"]


async def whoop_get(path: str, user_id: int, params: dict = None) -> dict | None:
    tokens = get_user_tokens(user_id)
    if not tokens:
        return None
    access_token = tokens.get("access_token")

    async def _get(token):
        async with aiohttp.ClientSession() as session:
            resp = await session.get(
                f"{WHOOP_BASE}/{path}",
                headers={"Authorization": f"Bearer {token}"},
                params=params or {},
            )
            if resp.status == 401:
                return None, 401
            resp.raise_for_status()
            return await resp.json(), resp.status

    data, status = await _get(access_token)
    if status == 401:
        access_token = await refresh_access_token(user_id)
        if not access_token:
            return None
        data, _ = await _get(access_token)
    return data

# ─── Получение данных WHOOP ───────────────────────────────────────────────────

async def fetch_whoop_data(user_id: int) -> dict:
    """Собирает все ключевые данные за последние 7 дней."""
    now = datetime.now(timezone.utc)
    week_ago = (now - timedelta(days=7)).isoformat()

    profile, recovery, sleep, cycles, workout = await asyncio.gather(
        whoop_get("v2/user/profile/basic", user_id),
        whoop_get("v2/recovery", user_id, {"limit": 7, "start": week_ago}),
        whoop_get("v2/activity/sleep", user_id, {"limit": 7, "start": week_ago}),
        whoop_get("v2/cycle", user_id, {"limit": 7, "start": week_ago}),
        whoop_get("v2/activity/workout", user_id, {"limit": 7, "start": week_ago}),
    )
    return {
        "profile":  profile,
        "recovery": recovery,
        "sleep":    sleep,
        "cycles":   cycles,
        "workout":  workout,
    }

# ─── Анализ данных через Claude ───────────────────────────────────────────────

SYSTEM_PROMPT = """Ты — персональный фитнес-ассистент и коуч по здоровью.
Ты анализируешь данные с браслета WHOOP и даёшь конкретные, научно обоснованные рекомендации.

Стиль:
- Говори по-русски, дружелюбно, но по делу
- Используй эмодзи умеренно для читаемости
- Давай конкретные советы, а не общие фразы
- Объясняй, ПОЧЕМУ ты рекомендуешь то или иное
- Учитывай тренды за 7 дней, а не только последний день

Метрики WHOOP:
- Recovery Score (0–100%): <33 красный, 34–66 жёлтый, 67+ зелёный
- Sleep Performance: насколько сон восстановил тело
- HRV (вариабельность ЧСС): чем выше — тем лучше готовность
- Resting HR: чем ниже — тем лучше восстановление
- Strain (0–21): дневная нагрузка на тело
"""


async def get_ai_recommendations(data: dict, request_type: str = "daily") -> str:
    prompts = {
        "daily": f"""Проанализируй данные WHOOP за последние 7 дней и дай утренний отчёт.

Данные:
{json.dumps(data, ensure_ascii=False, indent=2)}

Структура ответа:
1. 📊 Краткая сводка (Recovery, сон, нагрузка)
2. 💡 3 конкретные рекомендации на сегодня
3. 📈 Тренд за неделю (что улучшилось / ухудшилось)
4. 🎯 Одна приоритетная задача на день

Будь конкретным: вместо "больше спи" — "ложись до 22:30, тебе нужно 8ч 15м по данным WHOOP".""",

        "sleep": f"""Детально проанализируй данные сна за последние 7 дней.

Данные о сне:
{json.dumps(data.get('sleep'), ensure_ascii=False, indent=2)}

Данные восстановления:
{json.dumps(data.get('recovery'), ensure_ascii=False, indent=2)}

Дай:
1. Анализ качества сна (стадии, длительность, эффективность)
2. Оптимальное время отхода ко сну и пробуждения
3. Что мешает восстановлению
4. Конкретные действия для улучшения сна""",

        "training": f"""Проанализируй тренировочную нагрузку и готовность к тренировкам.

Данные тренировок:
{json.dumps(data.get('workout'), ensure_ascii=False, indent=2)}

Данные цикла (Strain):
{json.dumps(data.get('cycles'), ensure_ascii=False, indent=2)}

Восстановление:
{json.dumps(data.get('recovery'), ensure_ascii=False, indent=2)}

Дай:
1. Оценку текущей формы и готовности
2. Рекомендацию: тренироваться или отдохнуть сегодня
3. Если тренироваться — какой тип и интенсивность
4. Баланс нагрузки и восстановления за неделю""",

        "recovery": f"""Детальный анализ восстановления и стресса.

Данные восстановления (HRV, RHR, recovery score):
{json.dumps(data.get('recovery'), ensure_ascii=False, indent=2)}

Дай:
1. Анализ HRV — тренд и что это значит
2. Анализ ЧСС покоя
3. Факторы, влияющие на восстановление
4. Конкретные действия для улучшения HRV""",
    }

    prompt = prompts.get(request_type, prompts["daily"])
    response = await claude.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=1000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
    )
    return response.content[0].text

# ─── Команды бота ─────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    tokens = get_user_tokens(user.id)
    if tokens:
        await update.message.reply_text(
            f"👋 Привет, {user.first_name}! Твой WHOOP уже подключён.\n\n"
            "Команды:\n"
            "/report — утренний отчёт\n"
            "/sleep — анализ сна\n"
            "/training — готовность к тренировке\n"
            "/recovery — анализ восстановления\n"
            "/disconnect — отключить WHOOP"
        )
    else:
        auth_url = build_auth_url(user.id)
        keyboard = [[InlineKeyboardButton("🔗 Подключить WHOOP", url=auth_url)]]
        await update.message.reply_text(
            f"👋 Привет, {user.first_name}!\n\n"
            "Я анализирую данные твоего браслета WHOOP и даю персональные рекомендации "
            "по сну, тренировкам и восстановлению.\n\n"
            "Для начала подключи свой WHOOP аккаунт:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_analysis(update, context, "daily", "⏳ Анализирую данные за неделю...")


async def cmd_sleep(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_analysis(update, context, "sleep", "😴 Анализирую твой сон...")


async def cmd_training(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_analysis(update, context, "training", "🏋️ Оцениваю готовность к тренировке...")


async def cmd_recovery(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_analysis(update, context, "recovery", "💚 Анализирую восстановление...")


async def cmd_disconnect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    data = load_tokens()
    if str(user_id) in data:
        del data[str(user_id)]
        save_tokens(data)
    await update.message.reply_text("✅ WHOOP аккаунт отключён. /start — чтобы подключить снова.")


async def _send_analysis(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    analysis_type: str,
    loading_text: str,
) -> None:
    user_id = update.effective_user.id
    if not get_user_tokens(user_id):
        await update.message.reply_text("❗ Сначала подключи WHOOP: /start")
        return

    msg = await update.message.reply_text(loading_text)
    try:
        data = await fetch_whoop_data(user_id)
        text = await get_ai_recommendations(data, analysis_type)
        await msg.edit_text(text)
    except Exception as e:
        logger.error(f"Ошибка анализа: {e}")
        await msg.edit_text("😔 Не удалось получить данные. Попробуй позже.")

# ─── OAuth callback сервер ────────────────────────────────────────────────────

async def oauth_callback_server(application) -> None:
    """Мини HTTP-сервер для приёма OAuth redirect."""
    async def handle_callback(request: aiohttp.web.Request):
        code  = request.rel_url.query.get("code")
        state = request.rel_url.query.get("error")  # на случай ошибки
        state = request.rel_url.query.get("state")

        user_id = oauth_states.pop(state, None)
        if not code or not user_id:
            return aiohttp.web.Response(text="❌ Ошибка авторизации. Вернись в Telegram.", status=400)

        try:
            tokens = await exchange_code(code)
            set_user_tokens(user_id, tokens)
            await application.bot.send_message(
                chat_id=user_id,
                text="✅ WHOOP успешно подключён!\n\n"
                     "Теперь доступны команды:\n"
                     "/report — утренний отчёт\n"
                     "/sleep — анализ сна\n"
                     "/training — готовность к тренировке\n"
                     "/recovery — анализ восстановления",
            )
            return aiohttp.web.Response(
                text="✅ Готово! WHOOP подключён. Вернись в Telegram.",
                content_type="text/html",
            )
        except Exception as e:
            logger.error(f"OAuth error: {e}")
            return aiohttp.web.Response(text="❌ Ошибка. Попробуй снова.", status=500)

    app = aiohttp.web.Application()
    app.router.add_get("/callback", handle_callback)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "0.0.0.0", 8080)
    await site.start()
    logger.info("OAuth сервер запущен на порту 8080")

# ─── Утренний отчёт по расписанию ─────────────────────────────────────────────

async def morning_report_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отправляет утренний отчёт всем подключённым пользователям."""
    tokens_data = load_tokens()
    for user_id_str in tokens_data:
        user_id = int(user_id_str)
        try:
            data = await fetch_whoop_data(user_id)
            text = await get_ai_recommendations(data, "daily")
            await context.bot.send_message(chat_id=user_id, text=f"🌅 *Утренний отчёт WHOOP*\n\n{text}", parse_mode="Markdown")
        except Exception as e:
            logger.warning(f"Не удалось отправить отчёт пользователю {user_id}: {e}")

# ─── Запуск ───────────────────────────────────────────────────────────────────

async def post_init(application) -> None:
    # Запускаем OAuth сервер параллельно
    asyncio.create_task(oauth_callback_server(application))

    # Ежедневный утренний отчёт
    application.job_queue.run_daily(
        morning_report_job,
        time=datetime.strptime(f"{MORNING_HOUR}:00", "%H:%M").time(),
    )
    logger.info(f"Утренний отчёт запланирован на {MORNING_HOUR}:00")

    await application.bot.set_my_commands([
        ("start",      "Начало / подключить WHOOP"),
        ("report",     "Утренний отчёт"),
        ("sleep",      "Анализ сна"),
        ("training",   "Готовность к тренировке"),
        ("recovery",   "Анализ восстановления"),
        ("disconnect", "Отключить WHOOP"),
    ])


def main() -> None:
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start",      cmd_start))
    app.add_handler(CommandHandler("report",     cmd_report))
    app.add_handler(CommandHandler("sleep",      cmd_sleep))
    app.add_handler(CommandHandler("training",   cmd_training))
    app.add_handler(CommandHandler("recovery",   cmd_recovery))
    app.add_handler(CommandHandler("disconnect", cmd_disconnect))

    logger.info("Бот запущен.")
    app.run_polling()


if __name__ == "__main__":
    main()
