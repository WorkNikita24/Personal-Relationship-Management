"""Foreground launcher application. Transport secrets arrive only through stdin."""

import asyncio
import signal
import socket
import ssl
from contextlib import ExitStack
from datetime import UTC, datetime

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramUnauthorizedError
from aiogram.methods import GetMe, GetUpdates, SendMessage
from aiogram.types import Chat, Message, Update, User
from aiohttp import ClientConnectorCertificateError, ClientConnectorDNSError, ClientConnectorSSLError

from pcintel.config import Settings
from pcintel.db import Database
from pcintel.poller_lock import poller_lock
from pcintel.query import SearchQuery
from pcintel.runtime import StartupError, startup_phase
from pcintel.service import ContactService


def telegram_network_code(error: Exception) -> str:
    """Classify typed transport causes only. Never parse or display token-bearing URLs."""
    seen: set[int] = set()
    code = "telegram_network"
    current: BaseException | None = error
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        if isinstance(current, (ClientConnectorCertificateError, ClientConnectorSSLError, ssl.SSLError)):
            return "telegram_tls"
        if isinstance(current, (ClientConnectorDNSError, socket.gaierror)):
            return "telegram_dns"
        if isinstance(current, TimeoutError):
            code = "telegram_timeout"
        elif isinstance(current, OSError) and code == "telegram_network":
            code = "telegram_connect"
        current = current.__cause__ or current.__context__
    return code


async def get_me_with_retry(bot):
    """A bounded retry of getMe only, before any writes, providers or Telegram sends."""
    for attempt in range(3):
        try:
            return await bot.get_me(request_timeout=15)
        except TelegramUnauthorizedError:
            raise StartupError("telegram_auth") from None
        except TelegramNetworkError as error:
            code = telegram_network_code(error)
            if code == "telegram_tls" or attempt == 2:
                raise StartupError(code) from None
            print(f"Telegram: временный сетевой сбой; повтор проверки {attempt + 2}/3. Повторный ввод ключей не нужен.",
                  flush=True)
            # Recreate the connector as well as the request after DNS/VPN changes.
            await bot.session.close()
            await asyncio.sleep(attempt + 1)
        except TelegramAPIError:
            raise StartupError("telegram_request") from None
    raise StartupError("telegram_network")  # pragma: no cover - bounded loop always returns/raises


def validate_providers(service: ContactService, *, live_smoke: bool):
    from pcintel.llm import ProviderError

    manager = service.interpreter.manager
    for name, provider in manager.providers.items():
        try:
            models = provider.list_supported_models()
            if not provider.supports_model(models):
                raise ProviderError("model_unavailable")
            status = "локальный API доступен" if provider.config.is_local else "ключ принят"
            print(f"AI {name}: {status}, модель найдена.", flush=True)
            if live_smoke:
                provider.generate_text("Ответь одним словом: тест.")
                provider.generate_structured(
                    "Найди Андрея из фонда в Казани", SearchQuery,
                    system="Extract the contact query, Russian city and name. Never invent. Return JSON.",
                )
                previous = manager.active_provider
                previous_fallback = manager.fallback_enabled
                try:
                    manager.switch_provider(name)
                    # A provider's probe must be answered by that provider;
                    # otherwise a successful fallback would hide its failure.
                    manager.fallback_enabled = False
                    manager.extract_facts(
                        "Вроде Андрей из какого-то фонда, кажется познакомились в 2023 году", consent=True,
                    )
                finally:
                    manager.fallback_enabled = previous_fallback
                    manager.switch_provider(previous)
                print(f"AI {name}: LIVE synthetic text/query JSON/note schema checks passed.", flush=True)
            else:
                print(f"AI {name}: генерация NOT LIVE TESTED (проверка пропущена).", flush=True)
        except ProviderError as error:
            # AI is optional. A failed probe must not prevent local search or
            # Telegram startup, nor resubmit a possibly billed operation.
            code = error.code if error.code in ProviderError.MESSAGES else "unavailable"
            print(f"AI {name}: [stage=provider_check; code={code}] {ProviderError.MESSAGES[code]} "
                  "Проверка AI не пройдена; Parley продолжает запуск с базовым поиском.", flush=True)


async def run_application(settings: Settings, *, live_smoke=False, strict=False, worker_only=False):
    from pcintel.__main__ import configure_bot, migrate
    from pcintel.bot import build_dispatcher
    from pcintel.engagement import EngagementService
    from pcintel.scheduler import EnrichmentScheduler

    bot = None
    database = None
    try:
        with startup_phase("telegram_getme"):
            bot = Bot(settings.bot_token, session=AiohttpSession(timeout=30))
            me = await get_me_with_retry(bot)
        print("Telegram getMe: успешно.", flush=True)
        with startup_phase("database"):
            database = Database(settings.database_url)
        # All poller entrypoints share the same lifetime lock. Workers do not poll.
        with ExitStack() as lifetime:
            if not worker_only:
                with startup_phase("database"):
                    lifetime.enter_context(poller_lock(database, me.id))
            with startup_phase("migration"):
                migrate(settings.database_url)
            print("База готова; миграции выполнены.", flush=True)
            with startup_phase("settings"):
                service = ContactService(database, settings)
            if strict and settings.llm_enabled:
                with startup_phase("provider_check"):
                    await asyncio.to_thread(validate_providers, service, live_smoke=live_smoke)
            engagement = EngagementService(service)
            scheduler = EnrichmentScheduler(
                engagement, bot, interval_seconds=settings.scheduler_interval_seconds,
            )
            try:
                if not worker_only:
                    with startup_phase("telegram_setup"):
                        await configure_bot(bot)
                if settings.scheduler_enabled:
                    scheduler.start()
                if worker_only:
                    await asyncio.Event().wait()
                else:
                    dispatcher = build_dispatcher(service, settings, engagement=engagement)
                    @dispatcher.startup()
                    async def ready():
                        print("PARLEY_READY — Parley работает. Откройте бота в Telegram. Ctrl+C — остановка.", flush=True)
                    with startup_phase("polling"):
                        await dispatcher.start_polling(bot, tasks_concurrency_limit=16, close_bot_session=False)
            finally:
                await scheduler.stop()
    finally:
        if bot is not None:
            await bot.session.close()
        if database is not None:
            database.engine.dispose()


class CanarySession(BaseSession):
    """No-network synthetic Bot API used only by the explicit launch-smoke command."""

    def __init__(self):
        super().__init__()
        self.delivered = asyncio.Event()
        self.emitted = False
        self.messages: list[str] = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            return User(id=123456789, is_bot=True, first_name="Synthetic", username="synthetic_parley_bot")
        if isinstance(method, GetUpdates):
            if not self.emitted:
                self.emitted = True
                return [Update.model_validate({"update_id": 1, "message": {
                    "message_id": 1, "date": 1700000000,
                    "chat": {"id": 7300000000026, "type": "private"},
                    "from": {"id": 7300000000026, "is_bot": False, "first_name": "Synthetic"},
                    "text": "/start",
                }})]
            await asyncio.sleep(0.05)
            return []
        if isinstance(method, SendMessage):
            self.messages.append(method.text)
            self.delivered.set()
            return Message(message_id=1, date=datetime.now(UTC),
                           chat=Chat(id=int(method.chat_id), type="private"), text=method.text)
        return True

    async def stream_content(self, *args, **kwargs):
        raise RuntimeError("Network disabled in canary smoke")
        yield b""  # pragma: no cover


async def run_canary(settings: Settings, hold_seconds: int):
    # Always separate from the persistent user database. No provider is called.
    from dataclasses import replace

    from pcintel.__main__ import configure_bot
    from pcintel.bot import build_dispatcher
    database = Database("sqlite:///:memory:")
    database.create_schema()
    service = ContactService(database, replace(settings, database_url="sqlite:///:memory:", llm_enabled=False))
    session = CanarySession()
    bot = Bot(settings.bot_token, session=session)
    dispatcher = build_dispatcher(service, service.settings)
    try:
        await bot.get_me()
        await configure_bot(bot)
        polling = asyncio.create_task(dispatcher.start_polling(
            bot, handle_signals=False, close_bot_session=False,
        ))
        await asyncio.wait_for(session.delivered.wait(), 10)
        await dispatcher.stop_polling()
        await polling
        if not any("Parley" in message and "контакт" in message.casefold() for message in session.messages):
            raise StartupError("canary")
        print("PARLEY_CANARY_READY fake_getMe=true dispatcher=true polling_lifecycle=true network=false", flush=True)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(signum, stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            await asyncio.wait_for(stop.wait(), max(0, min(300, hold_seconds)))
        except TimeoutError:
            pass
    finally:
        await bot.session.close()
        database.engine.dispose()
