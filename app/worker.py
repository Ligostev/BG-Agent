"""Воркер очереди проверок: arq app.worker.WorkerSettings"""

from __future__ import annotations

from arq import cron
from arq.connections import RedisSettings

from .captcha import RedisCaptchaBroker
from .checks import CheckRunner
from .config import settings
from .db import create_tables, make_engine, make_sessionmaker
from .main import default_sources


async def startup(ctx: dict) -> None:
    ctx["engine"] = make_engine(settings.database_url)
    await create_tables(ctx["engine"])
    ctx["sources"] = default_sources()
    ctx["runner"] = CheckRunner(make_sessionmaker(ctx["engine"]), ctx["sources"],
                                RedisCaptchaBroker(ctx["redis"]), settings.captcha_timeout)


async def shutdown(ctx: dict) -> None:
    for source in ctx["sources"]:
        if hasattr(source, "aclose"):
            await source.aclose()
    await ctx["engine"].dispose()


async def run_check(ctx: dict, check_id: int) -> None:
    await ctx["runner"].run(check_id)


async def crm_reminders(ctx: dict) -> dict:
    """Задачи «гарантия истекает» и напоминания сотрудникам в Telegram."""
    from .crm_tasks import send_reminders, telegram_sender
    send, close = telegram_sender(settings.bot_token) if settings.bot_token else (None, None)
    try:
        return await send_reminders(make_sessionmaker(ctx["engine"]), send, settings.public_url)
    finally:
        if close:
            await close()


async def fns_opendata_sync(ctx: dict) -> list[dict]:
    """Раз в сутки: новые версии наборов открытых данных ФНС (обычно версия не менялась)."""
    import asyncio
    from dataclasses import asdict

    from fnsdata.sync import sync_enabled
    # Разбор архива — синхронный код на минуты и часы, держим его вне цикла событий воркера.
    return [asdict(r) for r in await asyncio.to_thread(sync_enabled)]


class WorkerSettings:
    functions = [run_check]
    cron_jobs = [cron(crm_reminders, minute=set(range(0, 60, 5)), run_at_startup=True),
                 # 01:10 UTC = 04:10 МСК; первый разбор большого набора идёт долго.
                 cron(fns_opendata_sync, hour=1, minute=10, timeout=6 * 3600, unique=True)]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url or "redis://localhost:6379")
    # Капча ждёт пользователя до CAPTCHA_TIMEOUT, поэтому задаче нужен запас по времени.
    job_timeout = 900
    max_tries = 1
    # Все источники делят один клиент с лимитом запросов, много параллельных задач не нужно.
    max_jobs = 4
