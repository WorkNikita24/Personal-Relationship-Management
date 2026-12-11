"""Private-chat Telegram UI. All persistence goes through an owner-scoped service."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Buffer
from io import BytesIO
from pathlib import PurePath
from typing import Any

import phonenumbers
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from pcintel.data_management import DataManagementError
from pcintel.importers import _ImportFailure

logger = logging.getLogger(__name__)
PAGE_SIZE = 5
TOKEN_LIFETIME = 1800


class UploadTooLarge(ValueError):
    pass


class BoundedBuffer(BytesIO):
    """Enforce the byte limit on real download chunks, even without file_size."""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def write(self, data: Buffer, /) -> int:
        if self.tell() + memoryview(data).nbytes > self.limit:
            raise UploadTooLarge("upload limit exceeded")
        return super().write(data)


class PrivateChatOnly(BaseMiddleware):
    async def __call__(self, handler, event, data):
        message = event.message if isinstance(event, CallbackQuery) else event
        user = event.from_user
        if (
            not isinstance(message, Message)
            or message.chat.type != "private"
            or not user
            or message.chat.id != user.id
        ):
            if isinstance(event, CallbackQuery):
                await event.answer("Откройте личный чат с ботом.", show_alert=True)
            elif isinstance(message, Message):
                await message.answer("Работа с контактами доступна в личном чате с ботом.")
            return
        return await handler(event, data)


def _short(value: Any, length: int = 160) -> str:
    return str(value or "").replace("\x00", "")[:length]


def _owner_id(message: Message) -> int:
    """Middleware validates this too; retain a typed fail-closed guard here."""
    user = message.from_user
    if user is None or message.chat.type != "private" or message.chat.id != user.id:
        raise ValueError("private sender required")
    return user.id


def _values(items: Any, *keys: str) -> str:
    values = []
    for item in items or []:
        if isinstance(item, dict):
            item = next((item[key] for key in keys if item.get(key) is not None), "")
        if item:
            values.append(_short(item))
    return "; ".join(values[:6])


def format_card(card: dict, *, brief: bool = False) -> str:
    """Plain text prevents imported content from becoming Telegram markup."""
    lines = [_short(card.get("name") or "Без имени", 220)]
    category_labels = {
        "DISCOVERED": "Участник общего чата; личное знакомство не подтверждено.",
        "INFERRED": "Предполагаемая связь; требуется подтверждение.",
        "ARCHIVED": "Архивный контакт.",
    }
    category_label = category_labels.get(str(card.get("category", "")).upper())
    if category_label:
        lines.append(category_label)
    for label, field, keys in (
        ("Телефон", "phones", ("value", "normalized_value", "raw_value")),
        ("Telegram", "telegram_usernames", ("value",)),
        ("Telegram ID", "telegram_ids", ("value",)),
        ("Email", "emails", ("value", "normalized_value", "raw_value")),
        ("Организация", "organizations", ("name", "value")),
        ("Теги", "tags", ("value",)),
        ("Источник", "sources", ("filename", "name", "source_type", "kind")),
        ("Основание", "reasons", ("reason", "value")),
    ):
        text = _values(card.get(field), *keys)
        if text:
            lines.append(f"{label}: {text}")
    if card.get("unverified_phones"):
        lines.append("Номер без подтверждённого международного формата: " + _values(card["unverified_phones"]))
    if not brief and not card.get("telegram_usernames"):
        lines.append("Telegram: @username не указан в источнике.")
    if not brief:
        for note in (card.get("manual_notes") or [])[:3]:
            if note.get("status") == "ACTIVE":
                lines.append("Твоя заметка: " + _short(note.get("text"), 500))
        facts = card.get("facts") or []
        for fact in [item for item in facts if isinstance(item, dict) and item.get("kind") != "tags"][:8]:
            if isinstance(fact, dict):
                kind = _short(fact.get("kind") or fact.get("predicate") or fact.get("field") or "Факт", 50)
                kind = {
                    "name": "Имя в источнике",
                    "organization": "Организация",
                    "phone_number_region": "Страна нумерации (местонахождение неизвестно)",
                    "country": "Страна в источнике",
                    "city": "Город",
                    "note": "Заметка",
                    "notes": "Заметка",
                    "role": "Занятие или должность",
                    "region": "Регион",
                    "meeting_context": "Где познакомились",
                    "meeting_period": "Период знакомства",
                    "relationship_context": "Как связаны",
                    "possible_affiliation": "Возможная связь",
                    "industry": "Сфера деятельности",
                    "topic": "Тема",
                    "activity": "Сфера деятельности",
                    "meeting_event": "Мероприятие знакомства",
                    "last_contact_context": "Последнее общение",
                    "telegram_id": "Telegram",
                    "telegram_username": "Имя в Telegram",
                    "phone": "Телефон",
                    "email": "Email",
                    "tags": "Теги",
                }.get(kind, kind)
                value = _short(fact.get("value") or fact.get("raw_value") or "", 220)
                confidence = fact.get("confidence")
                uncertain = fact.get("method") == "INFERRED" or (confidence is not None and confidence < 1)
                suffix = (" (подтверждено тобой)" if fact.get("method") == "USER_CONFIRMED" else
                          " (предположение)" if uncertain else "")
                if fact.get("source"):
                    suffix += "; источник: " + _short(fact["source"], 80)
                if value:
                    lines.append(f"{kind}: {value}{suffix}")
        interactions = card.get("interactions") or []
        if interactions:
            lines.append("Последние взаимодействия:")
        for interaction in interactions[:4]:
            if isinstance(interaction, dict):
                date = _short(interaction.get("date") or interaction.get("occurred_at"), 30)
                text = _short(interaction.get("text") or interaction.get("summary"), 220)
                prefix = "Переслано (не слова отправителя): " if interaction.get("is_forwarded") else ""
                lines.append(f"{date} {prefix}{text}".strip())
    return "\n".join(lines)[:3800]


async def build_notification(engagement, owner: int, task: dict) -> tuple[str, InlineKeyboardMarkup]:
    """The scheduler and manual UI share the same scoped question buttons."""
    text = "🧩 Вспомним знакомого\n\n" + format_card(task["card"], brief=True)[:1800]
    text += "\n\n" + _short(task["question"], 450) + "\nМожно ответить текстом или выбрать вариант."
    rows = []
    options = task.get("options") or []
    specs: list[list[tuple[Any, ...]]] = []
    for offset in range(0, len(options), 2):
        specs.append([(option["label"], "answer_category", {"task_id": task["id"], "category": option["value"]})
                      for option in options[offset:offset + 2]])
    specs.extend([
        [("✍️ Расскажу сам", "write_answer", task["id"])],
        [("🤷 Не помню", "task_status", {"task_id": task["id"], "status": "UNKNOWN"}),
         ("⏭ Пропустить", "task_status", {"task_id": task["id"], "status": "SKIPPED"})],
        [("⏳ Позже", "task_status", {"task_id": task["id"], "status": "SNOOZED"}),
         ("🚫 Больше не спрашивать", "task_status", {"task_id": task["id"], "status": "NEVER_ASK"})],
        [("🏠 Главное меню", "ui_home", None)],
    ])
    for specs_row in specs:
        row = []
        for label, action, payload in specs_row:
            value = await asyncio.to_thread(engagement.create_callback, owner, action, payload)
            row.append(InlineKeyboardButton(text=label, callback_data=value))
        rows.append(row)
    return text[:3800], InlineKeyboardMarkup(inline_keyboard=rows)


def build_dispatcher(service, settings, engagement=None) -> Dispatcher:
    """Build without Bot or network calls, allowing feed_update integration tests."""
    if engagement is None and hasattr(service, "db"):
        from pcintel.engagement import EngagementService

        engagement = EngagementService(service)
    router = Router(name="private_contacts")
    router.message.outer_middleware(PrivateChatOnly())
    router.callback_query.outer_middleware(PrivateChatOnly())
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    tokens: OrderedDict[str, tuple[int, float, str, Any]] = OrderedDict()
    locks: dict[int, asyncio.Lock] = {}
    regions: dict[int, str | None] = {}
    dialogs: dict[int, dict] = {}

    def token(owner: int, action: str, value: Any) -> str:
        if engagement:
            return engagement.create_callback(owner, action, value)
        now = time.monotonic()
        for key, entry in list(tokens.items()):
            if now - entry[1] > TOKEN_LIFETIME:
                tokens.pop(key, None)
        while len(tokens) >= 2000:
            tokens.popitem(last=False)
        key = secrets.token_urlsafe(12)
        tokens[key] = (owner, now, action, value)
        return f"{action}:{key}"

    def resolve(owner: int, payload: str | None):
        if engagement:
            entry = engagement.resolve_callback(owner, payload or "")
            return (owner, time.monotonic(), *entry) if entry else None
        action, _, key = (payload or "").partition(":")
        entry = tokens.get(key)
        if (
            not entry
            or entry[0] != owner
            or entry[2] != action
            or time.monotonic() - entry[1] > TOKEN_LIFETIME
        ):
            return None
        return entry

    def buttons(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=list(rows))

    def kb(owner: int, *rows):
        return buttons(*[
            [InlineKeyboardButton(text=spec[0], callback_data=token(owner, spec[1], spec[2] if len(spec) > 2 else None),
                style=spec[3] if len(spec) > 3 else None) for spec in row]
            for row in rows
        ])

    async def engage(owner: int, method: str, *args, **kwargs):
        if engagement:
            return await asyncio.to_thread(getattr(engagement, method), owner, *args, **kwargs)
        return None

    async def set_dialog(owner: int, mode: str, data=None):
        if engagement:
            await engage(owner, "set_dialog", mode, data or {})
        else:
            dialogs[owner] = {"mode": mode, "data": data or {}}

    async def clear_dialog(owner: int):
        await engage(owner, "clear_dialog")
        dialogs.pop(owner, None)

    async def consume(owner: int, payload: str | None):
        await engage(owner, "consume_callback", payload or "")
        tokens.pop((payload or "").partition(":")[2], None)

    async def render(message: Message, text: str, markup=None, *, edit=False):
        if edit:
            try:
                return await message.edit_text(text[:3900], reply_markup=markup, parse_mode=None)
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return message
                logger.info("Screen edit unavailable: %s", type(exc).__name__)
        return await message.answer(text[:3900], reply_markup=markup, parse_mode=None)

    async def activity_render(message, owner, text, markup=None, *, edit=False):
        awards = await engage(owner, "claim_achievement_notifications") or []
        if awards:
            banner = "\n\n🏆 Достижение открыто!\n" + "\n".join(
                item["icon"] + " " + item["name"] for item in awards[:6])
            if len(awards) > 6:
                banner += f"\nИ ещё: {len(awards) - 6}. Открой коллекцию."
            text = text[:3000] + banner
            rows = list(markup.inline_keyboard) if isinstance(markup, InlineKeyboardMarkup) else []
            rows.extend(kb(owner, [("🏆 Мои достижения", "ui_achievements")]).inline_keyboard)
            markup = buttons(*rows)
        return await render(message, text, markup, edit=edit)

    def back(owner: int, action="ui_home"):
        return kb(owner, [("← Назад", action), ("🏠 Главное меню", "ui_home")])

    async def call(owner: int, method: str, *args, **kwargs):
        async with locks.setdefault(owner, asyncio.Lock()):
            return await asyncio.to_thread(getattr(service, method), owner, *args, **kwargs)

    async def files(owner: int, method: str, *args, **kwargs):
        from pcintel.file_analysis import FileAnalysisService

        return await asyncio.to_thread(getattr(FileAnalysisService(service), method), owner, *args, **kwargs)

    def file_context(job):
        return {"batch_id": job["batch_id"], "provider_name": job["provider"],
                "selection": job.get("selection", {}), "mode": job.get("mode", "extract")}

    async def file_consent_screen(message, owner, job, *, edit=True):
        local = job.get("is_local", False)
        text = ("🤖 Проанализировать файл с помощью ИИ?\n\n" +
                ("🏠 Локальная модель: выбранный текст обрабатывается локальным AI endpoint. Облачного резерва нет.\n\n"
                 if local else "⚠️ Обработка сторонним ИИ\nДанные будут переданы внешнему AI-сервису. "
                 "Переписка может содержать личные данные других людей. Условия хранения зависят от провайдера. "
                 "Обработка может быть платной. Передавай только сведения, которыми вправе распоряжаться.\n\n") +
                f"Провайдер: {_short(job['provider'])}\nМодель: {_short(job['model'])}\nФайл: {_short(job['filename'])}\n"
                f"Текстовых фрагментов: {job.get('item_count', 0)}\nСимволов: {job.get('char_count', 0)}\n"
                f"Частей: {job.get('chunks', job.get('chunk_count', 0))}\n"
                f"Способ: {'файл выбранного текста selection.txt' if job.get('mode') == 'direct' else 'извлечённый текст частями'}\n\n"
                "Отправляются только выбранные текстовые записи и имена из этого файла. Медиа, пересылки, служебные сообщения, "
                "сообщения каналов и другие источники исключены. "
                "До подтверждения AI не вызывается; сохранение предложений потребует отдельного подтверждения.")
        rows: list[list[tuple[Any, ...]]] = [
            [("🏠 Только локальная обработка", "ui_file_local", job["id"])],
            [("👁 Что будет отправлено?", "ui_file_preview", job["id"])],
            [("📂 Выбрать чаты / даты", "ui_file_scope", job["id"])],
            [("🔄 Выбрать провайдера", "ui_file_providers", job["id"])],
        ]
        if not job.get("too_large") and job["status"] == "DRAFT":
            rows.insert(0, [("🤖 Разрешить AI-анализ", "ui_file_ai_allow", {"job_id": job["id"], "hash": job["hash"]}, "primary")])
        if job.get("too_large"):
            text += "\n\nВыбранный объём слишком велик для одного задания. Выбери отдельный чат или меньший диапазон дат."
        manager = service.interpreter.manager
        provider = manager.providers.get(job["provider"])
        if provider and provider.supports_file_analysis_upload:
            rows.append([("📄 Файлом / текстом", "ui_file_mode", job["id"])])
        rows.extend([[("❌ Отмена", "ui_file_cancel", job["id"])]])
        await render(message, text, kb(owner, *rows), edit=edit)

    async def file_result_screen(message, owner, job_id, page=0, *, edit=True):
        job = await files(owner, "get", job_id)
        facts = job.get("results", [])
        page = max(0, int(page))
        text = (f"👁 Предложения AI · {_short(job['filename'], 120)}\n"
                f"Статус: {_short(job['status'])}\nОбработано частей: {job.get('processed', 0)}\n\n"
                + ("Сведения уже подтверждены тобой. Исходные наблюдения сохранены.\n" if job["status"] == "CONFIRMED" else
                   "Это предложения с цитатами, а не подтверждённые сведения. Проверь перед сохранением.\n"))
        rows: list[list[tuple[Any, ...]]] = []
        for index, fact in enumerate(facts[page * 5:page * 5 + 5], page * 5):
            text += f"\n{index + 1}. {_short(fact.get('kind'), 40)}: {_short(fact.get('value'), 200)}\n"
            text += "Цитата: «" + _short(fact.get("quote"), 220) + "»\n"
            text += "Источник: " + _short(fact.get("record_ref"), 40) + "\n"
            if not fact.get("entity_id"):
                text += "Контакт не определён — выбери его сам; имя не используется для автосклейки.\n"
                rows.append([(f"Связать предложение №{index + 1}", "ui_file_bind", {"job_id": job_id, "index": index})])
        if not facts:
            text += "\nПодходящих предложений нет. Импортированные данные сохранены."
        if job["status"] in {"RUNNING", "APPROVED"}:
            text += "\nНезавершённое задание не возобновляется автоматически. Можно отменить его; повторная отправка требует нового согласия."
        if job.get("error_code"):
            from pcintel.file_analysis import FileAnalysisError
            from pcintel.llm import ProviderError

            text += "\n" + FileAnalysisError.MESSAGES.get(job["error_code"],
                ProviderError.MESSAGES.get(job["error_code"], "AI-анализ не завершён. Импортированные данные сохранены."))
        navigation = []
        if page:
            navigation.append(("← Назад", "ui_file_result", {"job_id": job_id, "page": page - 1}))
        if (page + 1) * 5 < len(facts):
            navigation.append(("Далее →", "ui_file_result", {"job_id": job_id, "page": page + 1}))
        if navigation:
            rows.append(navigation)
        if job["status"] == "PREVIEW" and facts:
            rows.append([("✅ Подтвердить сведения", "ui_file_ai_save",
                          {"job_id": job_id, "hash": job.get("save_hash", job["hash"])}, "success")])
        if job["status"] in {"FAILED", "CANCELED"} and job.get("batch_id"):
            rows.append([("Создать новое задание", "ui_file_ai", {"batch_id": job["batch_id"]})])
        if job.get("unassigned_count"):
            text += f"\nБез выбранного контакта: {job['unassigned_count']}. Такие предложения не будут сохранены."
        if any(item.get("status") != "deleted" for item in job.get("external_files", [])):
            text += "\nУдаление некоторых внешних файлов ещё не подтверждено. Технические ID сохранены для повторной очистки."
            rows.append([("🧹 Повторить очистку файлов", "ui_file_cleanup", job_id)])
        rows.extend([[("❌ Отмена / закончить", "ui_file_cancel", job_id)], [("🏠 Главное меню", "ui_home")]])
        await render(message, text, kb(owner, *rows), edit=edit)

    async def fail(message: Message, exc: Exception):
        # Do not log imported contact data, network responses, credentials or SQL.
        logger.warning("Telegram operation failed: %s", type(exc).__name__)
        await message.answer(
            "Не удалось выполнить действие. Проверьте файл или повторите запрос. Данные других пользователей недоступны.",
            parse_mode=None,
            reply_markup=back(message.chat.id),
        )

    async def main_menu(message, owner, *, edit=False):
        await clear_dialog(owner)
        stats = await call(owner, "stats")
        progress = await engage(owner, "progress") or {}
        count = stats.get("entities", stats.get("people", 0))
        text = (f"С возвращением! В твоей базе {count} контактов.\n"
                f"Уже {progress.get('enriched', 0)} знакомых стали понятнее. Что сделаем?" if count else
                "Пока здесь пусто. Загрузи адресную книгу или экспорт Telegram — и я помогу искать людей.\n"
                "🔒 Твоя база доступна только тебе.")
        rows = [[("🔎 Найти человека", "ui_search", None, "primary")],
                [("📥 Загрузить контакты", "ui_import", None, None if count else "primary")],
                [("🧩 Вспомнить знакомых", "ui_discover")], [("👥 Моя база", "ui_base")],
                [("🏆 Достижения", "ui_achievements")],
                [("⚙️ Настройки", "ui_settings")]]
        if not count:
            rows[0], rows[1] = rows[1], rows[0]
        await render(message, text, kb(owner, *rows), edit=edit)

    async def import_screen(message, owner, *, edit=False):
        await clear_dialog(owner)
        await render(message, "📥 Загрузка контактов\n\nОтправьте файл прямо сюда, в этот чат.\n"
            "📱 VCF — Android и iPhone\n📊 Excel / CSV — таблицы\n✈️ JSON / HTML / ZIP — экспорт Telegram\n\n"
            "Можно загрузить несколько файлов подряд. Совпадающие записи я постараюсь объединить.",
            kb(owner, [("📱 VCF — телефонная книга", "ui_import_help", "phone")],
               [("📊 Excel / CSV", "ui_import_help", "table")],
               [("✈️ Telegram: переписки и экспорт", "ui_telegram_import")],
               [("📊 Пример таблицы", "ui_example", "csv")],
               [("🧠 Задания AI", "ui_file_jobs")],
               [("🌍 Номера без кода страны", "ui_region")], [("← Назад", "ui_home")]), edit=edit)

    async def search_prompt(message, owner, *, edit=False):
        await set_dialog(owner, "search")
        await render(message, "🔎 Кого найдём?\n\nНапиши имя, город, организацию или тему разговора.\n"
            "Например: «Кто у меня из фондов?» или «Найди Андрея из Москвы».\n"
            "Можно использовать /search Дмитриенко.", back(owner), edit=edit)

    async def settings_screen(message, owner, *, edit=False):
        await clear_dialog(owner)
        await render(message, "⚙️ Настройки", kb(owner,
            [("🔔 Напоминания", "ui_notifications")], [("👤 Мой профиль", "ui_profile")],
            [("📂 Управление источниками", "ui_sources")], [("🎮 Геймификация", "ui_game")],
            [("🛡 Мои данные", "ui_data")], [("🌍 Страна номеров", "ui_region")],
            [("🔎 AI-разбор поиска", "ui_llm")], [("❓ Помощь", "ui_help")],
            [("🧠 Задания анализа файлов", "ui_file_jobs")],
            [("🛠 Первичная настройка", "ui_setup")],
            [("🏠 Главное меню", "ui_home")]), edit=edit)

    async def setup_screen(message, owner, *, edit=False):
        await clear_dialog(owner)
        profile = await engage(owner, "profile") or {}
        reminders = await engage(owner, "notification_settings") or {}
        game_on = bool(profile.get("gamification_enabled", True))
        ai_on = bool(profile.get("llm_enabled", False))
        reminder_on = bool(reminders.get("enabled", False))
        def state(enabled):
            return "✅ Включены" if enabled else "⏸ Выключены"
        text = ("👋 Привет! Я Parley — твоя память о людях.\nСоберу контакты и помогу найти знакомых.\n\n🛠 Первичная настройка\n\n"
                f"🏆 Достижения: {state(game_on)}\n🔎 Запросы к AI: {state(ai_on)}\n"
                f"🔔 Напоминания: {state(reminder_on)}\n"
                f"🌍 Страна номеров без кода: {profile.get('default_region') or 'не определять'}\n\n"
                "AI-поиск получает только текст запроса после разрешения. Анализ файлов всегда требует отдельного согласия. "
                "Напоминания включаются только после выбора частоты, времени и часового пояса. "
                "Можно продолжить с выключенными AI и напоминаниями. Настройки можно изменить позже.")
        await render(message, text, kb(owner,
            [("🏆 " + ("Выключить достижения" if game_on else "Включить достижения"), "ui_setup_game", not game_on)],
            [("🔎 Настроить запросы к AI", "ui_setup_ai")],
            [("🔔 Настроить напоминания", "ui_setup_reminders")],
            [("🌍 Страна телефонных номеров", "ui_setup_region")],
            [("🔒 AI-файлы: спрашивать каждый раз", "ui_setup_files")],
            [("✅ Сохранить и продолжить", "ui_setup_done", None, "success")],
            [("📥 Загрузить контакты", "ui_import")], [("📖 Короткое обучение", "ui_tutorial", 0)]), edit=edit)

    async def base_screen(message, owner, *, edit=False):
        progress = await engage(owner, "progress") or {}
        stats = await call(owner, "stats")
        count = progress.get("contacts", stats.get("entities", stats.get("people", 0)))
        text = (f"👥 Моя база\n\nВсего контактов: {count}\nДополнено тобой: {progress.get('enriched', 0)}\n"
                f"С известной организацией: {progress.get('organizations', 0)}\n"
                f"Доступны для поиска: {progress.get('searchable', count)}")
        if progress.get("game_enabled", True) and progress.get("achievements"):
            text += "\n\n🏅 " + "\n🏅 ".join(item["name"] for item in progress["achievements"])
        if not count:
            text += "\n\nПока здесь пусто. Добавь контакты — и начнём."
        await render(message, text, kb(owner, [("🔎 Найти человека", "ui_search", None, "primary")],
            [("📥 Загрузить контакты", "ui_import")], [("🧩 Вспомнить знакомых", "ui_discover")],
            [("🔀 Проверить дубли", "ui_duplicates")], [("📂 Источники", "ui_sources")],
            [("🗑 Удалить все контакты", "ui_clear_contacts", None, "danger")],
            [("🏠 Главное меню", "ui_home")]), edit=edit)

    async def achievements_screen(message, owner, value=None, *, edit=True):
        value = value if isinstance(value, dict) else {}
        view = value.get("view", "all")
        board = await engage(owner, "achievement_board", view) or {"earned": 0, "total": 0, "percent": 0, "items": []}
        page = min(max(0, int(value.get("page", 0))), max(0, (len(board["items"]) - 1) // 5))
        percent = board["percent"]
        bar = "█" * (percent // 10) + "░" * (10 - percent // 10)
        text = (f"🏆 Коллекция достижений\n\nПолучено {board['earned']} из {board['total']}\n"
                f"{bar} {percent}%\n\n")
        for item in board["items"][page * 5:page * 5 + 5]:
            if item["hidden"] and not item["unlocked"]:
                text += "🔒 ???\nПодсказка: " + _short(item["description"], 180) + "\n\n"
            else:
                text += ("✅ " if item["unlocked"] else "🔒 ") + item["icon"] + " " + item["name"] + "\n"
                text += _short(item.get("condition") or item["description"], 250) + "\n"
                if item["unlocked"]:
                    text += "Открыто: " + _short(item["unlocked_at"], 10) + "\n\n"
                else:
                    text += f"Прогресс: {item.get('progress', 0)} / {item.get('target', 0)}\n\n"
        if not board["items"]:
            text += "Здесь пока пусто. Продолжай работать со своей настоящей базой."
        rows: list[list[tuple[Any, ...]]] = [
            [("✅ Полученные", "ui_achievements", {"view": "earned"}), ("🔒 Скрытые", "ui_achievements", {"view": "hidden"})],
            [("📊 Прогресс", "ui_achievements", {"view": "progress"}), ("Вся коллекция", "ui_achievements", {"view": "all"})],
        ]
        navigation = []
        if page:
            navigation.append(("← Назад", "ui_achievements", {"view": view, "page": page - 1}))
        if (page + 1) * 5 < len(board["items"]):
            navigation.append(("Далее →", "ui_achievements", {"view": view, "page": page + 1}))
        if navigation:
            rows.append(navigation)
        rows.extend([[("🧩 Продолжить", "ui_discover")], [("🏠 Главное меню", "ui_home")]])
        await render(message, text, kb(owner, *rows), edit=edit)

    async def sources_screen(message, owner, offset=0, *, edit=True):
        await clear_dialog(owner)
        sources = await call(owner, "list_sources")
        offset = max(0, int(offset or 0))
        page = sources[offset:offset + 10]
        text = "📂 Загруженные источники\n\n"
        rows: list[list[tuple[Any, ...]]] = []
        for source in page:
            text += f"• {_short(source['label'], 120)} — контактов: {source['contacts']}\n"
            rows.append([("📄 " + _short(source["label"], 48), "ui_delete_source", source["id"])])
        if not sources:
            text += "Источников пока нет."
        else:
            text += "\nВыбери источник, чтобы проверить состав и удалить его данные."
        navigation = []
        if offset:
            navigation.append(("← Назад", "ui_sources", max(0, offset - 10)))
        if offset + 10 < len(sources):
            navigation.append(("Далее →", "ui_sources", offset + 10))
        if navigation:
            rows.append(navigation)
        rows.extend([[("📥 Загрузить ещё", "ui_import")],
                     [("🗑 Удалить все контакты", "ui_clear_contacts", None, "danger")],
                     [("← Настройки", "ui_settings")]])
        await render(message, text, kb(owner, *rows), edit=edit)

    async def deletion_screen(message, owner, source_id=None, *, edit=True):
        await clear_dialog(owner)
        preview = await call(owner, "deletion_preview", source_id)
        if source_id is None:
            text = ("🗑 Удалить все контакты?\n\n"
                    f"Контактов: {preview['deleted_contacts']}\nИсточников: {preview['sources']}\n"
                    "Будут удалены контакты, их заметки, теги и загруженные файлы. "
                    "Профиль и настройки сохранятся. Это действие нельзя отменить.")
            action, label = "ui_clear_contacts_ok", "Да, удалить все контакты"
        else:
            text = (f"🗑 Удалить источник «{_short(preview['label'], 160)}»?\n\n"
                    f"Затронуто контактов: {preview['contacts']}\n"
                    f"Будут удалены целиком: {preview['deleted_contacts']}\n"
                    f"Останутся со сведениями из других источников: {preview['preserved_contacts']}\n\n"
                    "Исходные файлы и сведения этого источника будут удалены. "
                    "Связанные отмены объединения станут недоступны. Это действие нельзя отменить.")
            action, label = "ui_delete_source_ok", "Удалить этот источник"
        payload = {"source_id": source_id, "revision": preview["revision"]}
        await render(message, text, kb(owner, [(label, action, payload, "danger")],
            [("Отмена", "cancel")]), edit=edit)

    async def tags_screen(message, owner, entity_id, offset=0, *, edit=True):
        await clear_dialog(owner)
        card = await call(owner, "card", entity_id)
        if not card:
            raise ValueError("missing contact")
        notes = await engage(owner, "tag_notes", card["id"]) or []
        entries = [("Из файла: " + _short(tag, 200), None) for tag in card.get("source_tags", [])]
        entries += [("Твои теги (группа): " + "; ".join(note["tags"]), note) for note in notes]
        # Paginate by both text budget and entry count, so seventh and later tags
        # remain reachable even when one manual group contains twenty long labels.
        pages: list[list[tuple[str, Any]]] = [[]]
        page_size = 0
        for entry in entries:
            if pages[-1] and (len(pages[-1]) >= 8 or page_size + len(entry[0]) > 3000):
                pages.append([])
                page_size = 0
            pages[-1].append(entry)
            page_size += len(entry[0])
        offset = min(max(0, int(offset or 0)), len(pages) - 1)
        text = ("🏷 Теги · " + _short(card["name"], 150) + f"\nСтраница {offset + 1} из {len(pages)}\n\n"
                + ("\n\n".join(item[0] for item in pages[offset]) or "Тегов пока нет.") + "\n\n"
                "Свои теги можно добавлять и убирать группами. Теги из файлов сохраняются.")
        rows: list[list[tuple[Any, ...]]] = [[("➕ Добавить свои теги", "ui_add_tags", card["id"])]]
        for _, note in pages[offset]:
            if note:
                rows.append([("Убрать группу: " + _short(", ".join(note["tags"]), 34), "ui_remove_tags", note["id"])])
        navigation = []
        if offset:
            navigation.append(("← Назад", "ui_tags", {"entity_id": card["id"], "offset": offset - 1}))
        if offset + 1 < len(pages):
            navigation.append(("Далее →", "ui_tags", {"entity_id": card["id"], "offset": offset + 1}))
        if navigation:
            rows.append(navigation)
        rows.extend([[("← Карточка", "card", card["id"])], [("🏠 Главное меню", "ui_home")]])
        await render(message, text, kb(owner, *rows), edit=edit)

    frequency_names = {"daily": "Каждый день", "three_per_week": "3 раза в неделю", "weekly": "Раз в неделю"}

    async def notification_screen(message, owner, *, edit=False):
        await clear_dialog(owner)
        prefs = await engage(owner, "notification_settings")
        if not prefs:
            await render(message, "Напоминания сейчас недоступны.", back(owner, "ui_settings"), edit=edit)
            return
        status = "включены ✅" if prefs["enabled"] else "выключены"
        if prefs.get("blocked"):
            status = "остановлены: бот заблокирован"
        if prefs.get("paused_until"):
            status += "\nПауза до: " + _short(prefs["paused_until"], 25)
        text = ("🔔 Знакомства и напоминания\n\nСтатус: " + status + "\nЧастота: " +
                frequency_names.get(prefs.get("frequency"), "не выбрана") + "\nВремя: " +
                (prefs.get("time") or "не выбрано") + "\nЧасовой пояс: " + (prefs.get("timezone") or "не выбран"))
        rows = [[("📅 Изменить частоту", "ui_frequency", "edit")],
                [("🕒 Изменить время", "ui_time", {"edit": True})],
                [("🌍 Изменить часовой пояс", "ui_zone", {"edit": True})]]
        if prefs["enabled"]:
            rows += [[("⏸ Пауза на неделю", "ui_pause")], [("🔕 Отключить", "ui_off")]]
        else:
            rows.insert(0, [("✅ Настроить и включить", "ui_frequency", "setup", "success")])
        rows += [[("🛠 Первичная настройка", "ui_setup")], [("← Назад", "ui_settings"), ("🏠 Главное меню", "ui_home")]]
        await render(message, text, kb(owner, *rows), edit=edit)

    async def frequency_screen(message, owner, mode="setup", *, edit=False):
        await set_dialog(owner, "notification_draft", {"edit": mode == "edit"})
        await render(message, "⏰ Как часто присылать знакомства?", kb(owner,
            [("☀️ Каждый день", "ui_frequency_pick", {"frequency": "daily", "edit": mode == "edit"})],
            [("📅 3 раза в неделю", "ui_frequency_pick", {"frequency": "three_per_week", "edit": mode == "edit"})],
            [("🌿 Раз в неделю", "ui_frequency_pick", {"frequency": "weekly", "edit": mode == "edit"})],
            [("🚫 Не присылать", "ui_off")], [("← Назад", "ui_notifications")]), edit=edit)

    async def time_screen(message, owner, data=None, *, edit=False):
        data = data or {}
        await set_dialog(owner, "notification_draft", data)
        await render(message, "🕒 В какое время? Ночные вопросы не отправляются.", kb(owner,
            [("🌅 Утром · 09:00", "ui_time_pick", {**data, "time": "09:00"})],
            [("☀️ Днём · 14:00", "ui_time_pick", {**data, "time": "14:00"})],
            [("🌙 Вечером · 19:00", "ui_time_pick", {**data, "time": "19:00"})],
            [("✍️ Выбрать время", "ui_custom_time", data)], [("← Назад", "ui_notifications")]), edit=edit)

    async def zone_screen(message, owner, data=None, *, edit=False):
        data = data or {}
        await set_dialog(owner, "notification_draft", data)
        await render(message, "🌍 Подтверди свой часовой пояс. По телефонам контактов я его не определяю.",
            kb(owner, [("Москва · Europe/Moscow", "ui_zone_pick", {**data, "timezone": "Europe/Moscow"})],
                [("Берлин · Europe/Berlin", "ui_zone_pick", {**data, "timezone": "Europe/Berlin"})],
                [("Алматы · Asia/Almaty", "ui_zone_pick", {**data, "timezone": "Asia/Almaty"})],
                [("UTC", "ui_zone_pick", {**data, "timezone": "UTC"})],
                [("✍️ Другой часовой пояс", "ui_custom_zone", data)], [("← Назад", "ui_notifications")]), edit=edit)

    async def notification_preview(message, owner, data, *, edit=False):
        prefs = await engage(owner, "notification_settings") or {}
        complete = {**prefs, **data}
        if not complete.get("frequency"):
            return await frequency_screen(message, owner, edit=edit)
        if not complete.get("time"):
            return await time_screen(message, owner, data, edit=edit)
        if not complete.get("timezone"):
            return await zone_screen(message, owner, data, edit=edit)
        await set_dialog(owner, "notification_draft", data)
        payload = {key: complete[key] for key in ("frequency", "time", "timezone")}
        await set_dialog(owner, "notification_draft", payload)
        await render(message, "🔔 Включить напоминания?\n\n" + frequency_names[complete["frequency"]] +
            " в " + complete["time"] + "\nЧасовой пояс: " + complete["timezone"] +
            "\nНе больше одного вопроса в выбранный день. Можно отключить в любой момент.",
            kb(owner, [("✅ Включить", "ui_notification_confirm", payload, "success")],
                [("Не сейчас", "ui_home")]), edit=edit)

    async def discover_screen(message, owner, *, edit=False):
        await clear_dialog(owner)
        await render(message, "🧩 Вспомнить знакомых\n\nОдин человек — один короткий вопрос. "
            "Можно пропустить или закончить в любой момент. Напоминания сами не включаются.",
            kb(owner, [("🧩 Одно знакомство", "ui_begin", 1, "primary")],
                [("🎮 Разобрать 5 контактов", "ui_begin", 5)], [("🏠 Главное меню", "ui_home")]), edit=edit)

    async def show_question(message, owner, session_id=None, entity_id=None, *, edit=False):
        task = await engage(owner, "next_question", session_id=session_id, entity_id=entity_id)
        if not task:
            if session_id:
                summary = await engage(owner, "session_summary", session_id)
                if summary and summary.get("shown"):
                    return await finish_session(message, owner, summary, edit=edit)
            await clear_dialog(owner)
            return await render(message, "Сейчас нет подходящих карточек для уточнения.",
                kb(owner, [("📥 Добавить контакты", "ui_import")], [("👥 Моя база", "ui_base")],
                    [("🏠 Главное меню", "ui_home")]), edit=edit)
        await set_dialog(owner, "clarify", {"task_id": task["id"], "entity_id": task["entity_id"],
                                           "session_id": task.get("session_id")})
        text, markup = await build_notification(engagement, owner, task)
        await render(message, text, markup, edit=edit)

    async def finish_session(message, owner, summary, *, edit=False):
        await clear_dialog(owner)
        await activity_render(message, owner, f"🎉 Сессия завершена!\n\nУточнено людей: {summary.get('answered', 0)}\n"
            f"Пропущено: {summary.get('skipped', 0)}\nТеперь по дополненным карточкам проще искать знакомых.",
            kb(owner, [("🔎 Попробовать поиск", "ui_search")], [("🎮 Ещё 5", "ui_begin", 5)],
                [("🏠 Главное меню", "ui_home")]), edit=edit)

    async def saved(message, owner, result, *, edit=False):
        await clear_dialog(owner)
        if not result:
            return await render(message, "Карточка уже изменилась. Открой её заново.", back(owner), edit=edit)
        summary = result.get("session") or {}
        if summary.get("finished") and summary.get("limit", 1) > 1:
            return await finish_session(message, owner, summary, edit=edit)
        rows: list[list[tuple[Any, ...]]] = []
        if result.get("id") and result.get("status") not in {"UNKNOWN", "SKIPPED", "SNOOZED", "NEVER_ASK"}:
            rows.append([("↩️ Отменить", "ui_undo_answer", result["id"])])
        if result.get("entity_id"):
            rows.append([("👤 Карточка", "card", result["entity_id"])])
        rows.append([("🧩 Следующий", "ui_next", summary["id"])]) if summary.get("id") and not summary.get("finished") else rows.append([("🧩 Следующий", "ui_begin", 1)])
        rows.append([("🏠 Главное меню", "ui_home")])
        texts = {"UNKNOWN": "Хорошо, этот вопрос не буду повторять скоро.", "SKIPPED": "Пропущено. Можно вернуться позже.",
                 "SNOOZED": "Отложено. Пока не буду предлагать этого человека.",
                 "NEVER_ASK": "Больше не буду предлагать этого человека."}
        text = texts.get(result.get("status"), "✅ Добавлено к карточке. Исходные сведения сохранены.")
        if result.get("duplicate"):
            text = "Этот ответ уже сохранён. Повторной записи нет."
        await activity_render(message, owner, text, kb(owner, *rows), edit=edit)

    async def results(message: Message, owner: int, query: str, offset: int = 0, *, edit=False):
        if engagement and settings.llm_enabled:
            profile = await engage(owner, "profile")
            await call(owner, "set_llm", bool(profile.get("llm_enabled")))
        notice = None
        if hasattr(service, "search_with_notice"):
            result = await call(owner, "search_with_notice", query, offset=offset, limit=PAGE_SIZE + 1)
            rows, notice = result["results"], result["notice"]
        else:
            rows = await call(owner, "search", query, offset=offset, limit=PAGE_SIZE + 1)
        if not rows:
            await render(message,
                ((notice + "\n\n") if notice else "") + "Подходящий контакт не найден. Попробуйте имя, телефон, организацию или слово из переписки.",
                kb(owner, [("🔎 Новый запрос", "ui_search")], [("📥 Добавить контакты", "ui_import")],
                    [("🏠 Главное меню", "ui_home")]),
            )
            return
        text = ((notice + "\n\n") if notice else "") + "🔎 Подходящие контакты"
        await engage(owner, "record_search_contacts", [card["id"] for card in rows[:PAGE_SIZE]])
        card_rows = []
        for index, card in enumerate(rows[:PAGE_SIZE], offset + 1):
            text += f"\n\n{index}. " + format_card(card, brief=True)[:600]
            card_rows.append([InlineKeyboardButton(text=f"👤 Открыть №{index}", callback_data=token(owner, "card", card["id"]))])
        navigation = []
        if offset:
            navigation.append(
                InlineKeyboardButton(
                    text="← Назад", callback_data=token(owner, "page", (query, max(0, offset - PAGE_SIZE)))
                )
            )
        if len(rows) > PAGE_SIZE:
            navigation.append(
                InlineKeyboardButton(
                    text="Далее →", callback_data=token(owner, "page", (query, offset + PAGE_SIZE))
                )
            )
        if navigation:
            card_rows.append(navigation)
        card_rows.extend(kb(owner, [("🔎 Уточнить поиск", "ui_search")], [("🏠 Главное меню", "ui_home")]).inline_keyboard)
        await activity_render(message, owner, text, buttons(*card_rows), edit=edit)

    async def run_search(message: Message, query: str):
        query = query.strip()
        if not query or len(query) > 500:
            await message.answer("Для поиска напишите запрос до 500 символов.")
            return
        try:
            await clear_dialog(_owner_id(message))
            await results(message, _owner_id(message), query)
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the untrusted UI boundary
            await fail(message, exc)

    @router.message(Command("start"))
    async def start(message: Message):
        owner = _owner_id(message)
        user = message.from_user
        profile = await engage(owner, "register", display_name=user.full_name if user else "",
            username=(user.username or "") if user else "", language=(user.language_code or "ru") if user else "ru")
        if profile and not profile.get("onboarding_complete"):
            await setup_screen(message, owner)
            return
        existing = (await call(owner, "stats")).get("entities", 0) if engagement else 0
        if profile and (not profile.get("is_new") or existing):
            await main_menu(message, owner)
            return
        await render(message, "👋 Привет! Я Parley — твоя память о людях.\n\n"
            "📂 Соберу контакты из телефона, Excel и Telegram.\n"
            "🔎 Найду нужного человека: «Кто у меня из фондов?»\n"
            "🧩 Помогу вспомнить, где познакомились и о чём говорили. Уточнения необязательны.\n\n"
            "🔒 Твоя база доступна только тебе.\nНачнём?",
            kb(owner, [("📥 Загрузить контакты", "ui_import", None, "primary")],
                [("🔎 Как работает поиск?", "ui_tutorial", 1)], [("🧩 Что я умею?", "ui_tutorial", 0)]))

    @router.message(Command("menu", "settings", "discover", "help"))
    async def navigation_command(message: Message, command: CommandObject):
        owner = _owner_id(message)
        action = {"menu": "ui_home", "settings": "ui_settings", "discover": "ui_discover", "help": "ui_help"}[command.command]
        try:
            await ui_callback(message, owner, action, None, edit=False)
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the UI boundary
            await fail(message, exc)

    @router.message(Command("import"))
    async def import_prompt(message: Message):
        await import_screen(message, _owner_id(message))

    @router.message(Command("search"))
    async def search_command(message: Message, command: CommandObject):
        if not command.args or not command.args.strip():
            await search_prompt(message, _owner_id(message))
            return
        await run_search(message, command.args)

    @router.message(Command("region"))
    async def region(message: Message):
        owner = _owner_id(message)
        pieces = (message.text or "").split(maxsplit=1)
        code = pieces[1].strip().upper() if len(pieces) == 2 else ""
        if code == "AUTO":
            regions[owner] = None
            await engage(owner, "update_profile", default_region=None)
            await message.answer(
                "Для следующих импортов номера без международного кода останутся неоднозначными."
            )
        elif code in phonenumbers.SUPPORTED_REGIONS:
            regions[owner] = code
            await engage(owner, "update_profile", default_region=code)
            await message.answer(
                f"Страна для номеров без кода в следующих импортах: {code}. Это страна нумерации, а не место проживания."
            )
        else:
            current = regions.get(owner, settings.default_region) or "не задана"
            await message.answer(
                f"Текущая страна: {current}. Укажите двухбуквенный код, например /region RU, /region US, /region KZ, или /region auto."
            )

    @router.message(Command("llm_on", "llm_off"))
    async def llm_preference(message: Message):
        enabled = (message.text or "").split()[0].split("@")[0] == "/llm_on"
        if enabled and not settings.llm_enabled:
            await message.answer("Внешний AI не настроен. Локальный поиск работает без него.")
            return
        try:
            await call(_owner_id(message), "set_llm", enabled)
            await engage(_owner_id(message), "update_profile", llm_enabled=enabled)
            await message.answer(
                ("Локальный AI-разбор включён. Только текст запроса передаётся настроенной локальной модели; облачный fallback отключён. /llm_off выключает разбор."
                 if settings.llm_provider in {"ollama", "local_compatible"} else
                 "Внешний разбор включён: провайдеру отправляется только текст вашего поискового запроса. Контакты и переписки ему не отправляются. /llm_off выключает передачу запросов.")
                if enabled
                else "Внешний разбор выключен. Поиск работает локально.",
                parse_mode=None,
            )
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the untrusted UI boundary
            await fail(message, exc)

    @router.message(Command("stats"))
    async def statistics(message: Message):
        try:
            await base_screen(message, _owner_id(message))
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the untrusted UI boundary
            await fail(message, exc)

    @router.message(Command("export"))
    async def export(message: Message):
        try:
            data = await call(_owner_id(message), "export_json")
            await message.answer_document(
                BufferedInputFile(data, filename="my_contacts.json"),
                caption="Ваши контакты, исходные записи и источники.",
                parse_mode=None,
            )
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the untrusted UI boundary
            await fail(message, exc)

    @router.message(Command("delete_my_data"))
    async def request_delete(message: Message):
        owner = _owner_id(message)
        await message.answer(
            "Удалить все ваши контакты, сообщения и импортированные источники? Это действие нельзя отменить.",
            parse_mode=None,
            reply_markup=buttons(
                [
                    InlineKeyboardButton(
                        text="Удалить мои данные", callback_data=token(owner, "delete", True)
                    ),
                    InlineKeyboardButton(text="Отмена", callback_data=token(owner, "cancel", True)),
                ]
            ),
        )

    @router.message(Command("cancel"))
    async def cancel(message: Message):
        owner = _owner_id(message)
        if hasattr(service, "db"):
            await files(owner, "cancel_pending")
        await clear_dialog(owner)
        await engage(owner, "invalidate_callbacks")
        for key, entry in list(tokens.items()):
            if entry[0] == owner:
                tokens.pop(key, None)
        await message.answer("Ожидающие подтверждения и кнопки отменены. Отправьте новый запрос.")

    @router.message(Command("duplicates"))
    async def duplicates(message: Message):
        await duplicate_screen(message, _owner_id(message))

    async def duplicate_screen(message, owner, *, edit=False):
        try:
            candidates = await call(owner, "duplicates")
            if not candidates:
                await render(message, "Возможных дублей на проверке нет.", back(owner, "ui_base"), edit=edit)
                return
            candidate = candidates[0]
            left = await call(owner, "card", candidate["left_id"])
            right = await call(owner, "card", candidate["right_id"])
            if not left or not right:
                await render(message, "Эта пара уже изменилась.", back(owner, "ui_base"), edit=edit)
                return
            await render(message, "🔀 Это один человек?\n\n" + format_card(left, brief=True)[:1150] +
                "\n\n" + format_card(right, brief=True)[:1150] + "\n\n" + _short(candidate.get("reason"), 200),
                kb(owner, [("Объединить", "merge", (candidate["left_id"], candidate["right_id"]), "success"),
                           ("Оставить отдельно", "separate", candidate["id"])],
                    [("Первая карточка", "card", candidate["left_id"]), ("Вторая карточка", "card", candidate["right_id"])],
                    [("← Назад", "ui_base"), ("🏠 Главное меню", "ui_home")]), edit=edit)
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the untrusted UI boundary
            await fail(message, exc)

    @router.message(F.document)
    async def upload(message: Message, bot: Bot):
        owner = _owner_id(message)
        document = message.document
        if document is None:
            return
        filename = document.file_name or "upload"
        # Filenames are metadata only; no path supplied by Telegram is opened.
        filename = PurePath(filename.replace("\\", "/")).name
        supported = {".vcf", ".vcard", ".csv", ".xlsx", ".json", ".html", ".htm", ".zip"}
        if PurePath(filename).suffix.lower() not in supported:
            detected = {"text/vcard": ".vcf", "text/x-vcard": ".vcf", "text/directory": ".vcf",
                        "application/json": ".json", "text/html": ".html", "application/zip": ".zip"}.get(document.mime_type or "")
            if detected:
                filename += detected
            else:
                await render(message, "Отправьте файл VCF, CSV, XLSX, JSON, HTML или ZIP из Telegram Desktop.", back(owner, "ui_import"))
                return
        local_bot_api = bool(getattr(bot.session.api, "is_local", False))
        download_limit = settings.max_upload_bytes if local_bot_api else min(settings.max_upload_bytes, 20_000_000)
        if document.file_size and document.file_size > download_limit:
            await render(message, f"Файл слишком большой. Лимит загрузки: {download_limit // 1_000_000} МБ. "
                "Для стандартного Bot API скачивание ограничено 20 МБ. Отправь отдельный чат или экспорт частями.", back(owner, "ui_import"))
            return
        buffer = BoundedBuffer(download_limit)
        status_message = None
        pending: list[Any] = []
        try:
            await clear_dialog(owner)
            received = ("📥 Получил телефонную книгу!\nОбрабатываю контакты…" if filename.lower().endswith(".vcf")
                        else f"📥 Получен файл {_short(filename, 150)}. Проверяю данные…")
            status_message = await render(message, received)
            await bot.download(document, destination=buffer)
            data = buffer.getvalue()
            if not data:
                await message.answer("Файл пустой. Отправьте экспорт с контактами.")
                return
            import inspect

            profile = await engage(owner, "profile") or {}
            kwargs: dict[str, Any] = {"default_region": profile.get("default_region", regions.get(owner, settings.default_region))}
            loop = asyncio.get_running_loop()
            last_edit = [0.0]
            progress_lock = asyncio.Lock()

            async def update_progress(processed, total):
                async with progress_lock:
                    await render(status_message, f"⏳ Обработано {int(processed)} из {int(total)} записей", edit=True)

            def progress_callback(processed, total):
                stamp = time.monotonic()
                if processed < total and stamp - last_edit[0] < 1:
                    return
                last_edit[0] = stamp
                pending.append(asyncio.run_coroutine_threadsafe(update_progress(processed, total), loop))

            if "progress_callback" in inspect.signature(service.import_file).parameters:
                kwargs["progress_callback"] = progress_callback
            report = await call(
                owner,
                "import_file",
                filename,
                data,
                **kwargs,
            )
            for future in pending:
                await asyncio.wrap_future(future)
            if report.get("repeated"):
                await render(status_message, "Этот файл уже импортирован. Новых дублей не создано.",
                    kb(owner, [("🔎 Найти человека", "ui_search")],
                       [("🤖 Анализировать файл с ИИ", "ui_file_ai", {"batch_id": report["batch_id"]})],
                       [("📂 Что найдено?", "ui_file_summary", report["batch_id"])], [("🏠 Главное меню", "ui_home")]), edit=True)
                return
            errors = report.get("errors", [])
            error_count = len(errors) if isinstance(errors, (list, dict)) else errors
            await activity_render(status_message, owner,
                ("✅ Телефонная книга добавлена\n" if filename.lower().endswith(".vcf") else "✅ Импорт завершён.\n")
                + f"👥 Найдено: {report.get('found', report.get('processed', 0))}\n"
                f"Обработано: {report.get('processed', 0)}\n✨ Новых контактов: {report.get('created', 0)}\n"
                f"🔗 Объединено совпадений: {report.get('matched', 0)}\nНа проверке: {report.get('review', 0)}\n"
                f"⚠️ Не удалось обработать: {error_count or 0}\n"
                f"✈️ Сообщений в файле: {report.get('messages', 0)}\n"
                f"Сохранено без привязки к человеку: {report.get('raw_only', 0)}\n"
                "Напоминания включаются только с твоего согласия.",
                kb(owner, [("🔎 Найти человека", "ui_search", None, "primary")],
                    [("🧩 Уточнить первый контакт", "ui_begin", 1)], [("👥 Посмотреть базу", "ui_base")],
                    [("🏠 Обработать локально", "ui_file_local", {"batch_id": report["batch_id"]})],
                    [("🤖 Анализировать файл с ИИ", "ui_file_ai", {"batch_id": report["batch_id"]})],
                    [("📂 Что найдено?", "ui_file_summary", report["batch_id"])],
                    [("✅ Настроить напоминания", "ui_frequency", "setup")], [("🏠 Главное меню", "ui_home")]), edit=True,
            )
        except UploadTooLarge:
            await render(message, f"Файл слишком большой. Лимит: {settings.max_upload_bytes // 1_000_000} МБ. Попробуй разбить экспорт на части.", back(owner, "ui_import"))
        except _ImportFailure as exc:
            await render(status_message or message, str(exc), kb(owner,
                [("📥 Попробовать другой файл", "ui_import")], [("🏠 Главное меню", "ui_home")]), edit=bool(status_message))
        except ValueError:
            is_json = filename.lower().endswith(".json")
            text = ("Не удалось распознать структуру этого JSON. Я умею импортировать экспорт контактов и переписок Telegram. Можно посмотреть пример файла."
                    if is_json else "Не удалось прочитать файл. Проверь, что в нём есть контакты, или попробуй другой формат.")
            await render(status_message or message, text, kb(owner,
                [("📄 Посмотреть пример", "ui_example", "json" if is_json else "csv")],
                [("📥 Попробовать другой файл", "ui_import")], [("🏠 Главное меню", "ui_home")]), edit=bool(status_message))
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the untrusted UI boundary
            await fail(message, exc)
        finally:
            buffer.close()

    async def ui_import_actions(message, owner, action, value, *, edit=True):
        if action == "ui_telegram_import":
            await clear_dialog(owner)
            await render(message, "✈️ Импорт переписок Telegram\n\n"
                "История чатов поможет восстановить информацию о знакомых.\n"
                "📄 JSON отдельного чата\n📦 ZIP-архив экспорта\n📂 JSON полного экспорта\n🌐 HTML-переписка\n\n"
                "В Telegram Desktop открой чат → Экспорт истории чата → JSON. "
                "Для всей базы: Настройки → Продвинутые настройки → Экспорт данных.\n"
                "Отправь файл сюда. Обычный импорт выполняется локально; AI требует отдельного согласия.",
                kb(owner, [("📥 Отправить файл", "ui_import")],
                   [("❓ Подробная инструкция", "ui_import_help", "telegram")], [("← Назад", "ui_import")]), edit=edit)
        elif action == "ui_import_help":
            if value == "table":
                await render(message, "📊 Контакты из Excel / CSV\n\nОтправь файл XLSX или CSV сюда. "
                    "Первая строка — названия колонок: имя, телефон, email, организация, заметки, теги. "
                    "Исходные значения сохранятся. Облачный AI без отдельного согласия не вызывается.",
                    kb(owner, [("📄 Скачать пример CSV", "ui_example", "csv")], [("← Назад", "ui_import")]), edit=edit)
                return True
            text = ("📱 Выгрузка контактов\n\nAndroid: открой «Контакты», найди «Экспорт» или «Сохранить в файл» и выбери VCF.\n"
                    "iPhone: экспортируй vCard из списка контактов или iCloud «Контакты». Названия пунктов могут отличаться.\n\nОтправь файл сюда."
                    if value == "phone" else
                    "✈️ Выгрузка из Telegram\n\nВ Telegram Desktop открой настройки → Продвинутые настройки → Экспорт данных. "
                    "Выбери контакты и нужные переписки, формат JSON.\nДля отдельного чата используй его меню → Экспорт истории чата → JSON.\n"
                    "Отправь JSON сюда. Большой экспорт можно разделить на отдельные чаты.")
            await render(message, text, back(owner, "ui_import"), edit=edit)
        elif action == "ui_example":
            content = (b'{"contacts":{"list":[{"first_name":"Synthetic","last_name":"Person","phone_number":"+12025550100"}]}}'
                       if value == "json" else
                       "name,phone,email,organization,notes\nПример контакта,+12025550100,person@example.com,Пример организации,Познакомились на форуме\n".encode("utf-8-sig"))
            await message.answer_document(BufferedInputFile(content, filename="contacts_example." + ("json" if value == "json" else "csv")),
                caption="Вымышленный пример. Замени строки своими контактами и отправь файл сюда.", parse_mode=None)
        else:
            return await ui_file_actions(message, owner, action, value, edit=edit)
        return True

    async def ui_file_actions(message, owner, action, value, *, edit=True):
        rows: list[list[tuple[Any, ...]]]
        if action == "ui_file_jobs":
            offset = max(0, int(value or 0))
            page = await files(owner, "list_jobs", offset)
            rows = []
            for item in page["jobs"]:
                rows.append([(_short(item["filename"], 34) + " · " + item["status"], "ui_file_open", item["id"])])
            if offset:
                rows.append([("← Предыдущие", "ui_file_jobs", max(0, offset - 10))])
            if page["has_more"]:
                rows.append([("Следующие →", "ui_file_jobs", offset + 10)])
            rows.extend([[("📥 Импорт", "ui_import")], [("🏠 Главное меню", "ui_home")]])
            await render(message, "🧠 Твои задания AI\n\nВыбери задание, чтобы посмотреть результат или повторить очистку внешних файлов. "
                "Незавершённые отправки автоматически не повторяются." if page["jobs"] else "Заданий AI пока нет. Обычный импорт не вызывает AI.",
                kb(owner, *rows), edit=edit)
        elif action == "ui_file_open":
            job = await files(owner, "get", value)
            if job["status"] == "DRAFT":
                await file_consent_screen(message, owner, job, edit=edit)
            else:
                await file_result_screen(message, owner, value, edit=edit)
        elif action == "ui_file_summary":
            report = await call(owner, "import_summary", value)
            stats = report["stats"] or {}
            text = (f"📂 Что найдено · {_short(report['filename'], 150)}\n\n"
                    f"Записей: {stats.get('found', stats.get('processed', 0))}\nНовых контактов: {stats.get('created', 0)}\n"
                    f"Сообщений: {stats.get('messages', 0)}\nНовых сообщений: {stats.get('stored_messages', 0)}\n"
                    f"Без подтверждённого автора: {stats.get('raw_only', 0)}\nОшибок: {stats.get('errors', 0)}\n")
            for warning in stats.get("warnings", [])[:4]:
                text += "\n⚠️ " + _short(warning.get("message") if isinstance(warning, dict) else warning, 300)
            await render(message, text, kb(owner, [("🤖 AI-анализ", "ui_file_ai", {"batch_id": value})],
                [("🔎 Найти человека", "ui_search")], [("🏠 Главное меню", "ui_home")]), edit=edit)
        elif action == "ui_file_ai":
            if not service.interpreter.manager.configured:
                await render(message, "AI-провайдер не настроен. Обычный импорт уже выполнен локально, поиск доступен.",
                    kb(owner, [("🔎 Поиск", "ui_search")], [("🏠 Главное меню", "ui_home")]), edit=edit)
                return True
            job = await files(owner, "prepare", **value)
            await file_consent_screen(message, owner, job, edit=edit)
        elif action == "ui_file_local":
            if isinstance(value, str):
                job = await files(owner, "get", value)
                await files(owner, "cancel", value)
                context = file_context(job)
            else:
                context = {"batch_id": value["batch_id"]}
            rows = [[("🔎 Продолжить без ИИ", "ui_search")]]
            for name, provider in service.interpreter.manager.providers.items():
                if provider.config.is_local:
                    rows.append([("🏠 " + _short(name, 35), "ui_file_ai", {**context, "provider_name": name, "mode": "extract"})])
            rows.append([("🏠 Главное меню", "ui_home")])
            await render(message, "🏠 Файл обработан стандартными локальными парсерами. Облачный AI не вызывается. "
                "Если настроена локальная модель, можно отдельно выбрать её ниже.", kb(owner, *rows), edit=edit)
        elif action == "ui_file_preview":
            job = await files(owner, "get", value)
            text = await files(owner, "preview", value)
            await message.answer_document(BufferedInputFile(text.encode("utf-8"), filename="parley_selected.txt"),
                caption="Точное выбранное содержимое для AI, без медиа и других источников. Отправка модели требует отдельного согласия.", parse_mode=None)
            await file_consent_screen(message, owner, job, edit=edit)
        elif action == "ui_file_providers":
            job = await files(owner, "get", value)
            rows = []
            for name, provider in service.interpreter.manager.providers.items():
                rows.append([((_short(name, 40) + (" · локально" if provider.config.is_local else " · облако")),
                    "ui_file_reconfigure", {"job_id": value, "changes": {"provider_name": name, "mode": "extract"}})])
            rows.append([("← Назад", "ui_file_show", value)])
            await render(message, "Выбери получателя данных. Новый выбор потребует нового согласия.", kb(owner, *rows), edit=edit)
        elif action == "ui_file_mode":
            job = await files(owner, "get", value)
            await render(message, "Способ передачи выбранного содержимого\n\n"
                "Текст: извлечённые записи небольшими частями.\nФайл: только выбранный текст в selection.txt через Files API, "
                "затем запрос удаления загруженного объекта. Полный архив и медиа не передаются. "
                "Удаление объекта не гарантирует немедленного удаления всех журналов у провайдера.",
                kb(owner, [("Текстовыми блоками", "ui_file_reconfigure", {"job_id": value, "changes": {"mode": "extract"}})],
                    [("Файлом selection.txt", "ui_file_reconfigure", {"job_id": value, "changes": {"mode": "direct"}})],
                    [("← Назад", "ui_file_show", value)]), edit=edit)
        elif action == "ui_file_scope":
            job_id = value["job_id"] if isinstance(value, dict) else value
            page = max(0, int(value.get("page", 0))) if isinstance(value, dict) else 0
            job = await files(owner, "get", job_id)
            rows = [
                [("Все чаты файла", "ui_file_select_chat", {"job_id": job_id, "chat_id": None})],
                [("📅 Выбрать даты", "ui_file_dates", job_id)],
            ]
            chats = job.get("available_chats", [])
            for chat in chats[page * 20:page * 20 + 20]:
                label = _short(chat.get("name") or chat.get("id"), 45) + " [" + _short(chat["id"], 20) + "]"
                rows.append([(label, "ui_file_select_chat", {"job_id": job_id, "chat_id": str(chat["id"])})])
            if page:
                rows.append([("← Предыдущие чаты", "ui_file_scope", {"job_id": job_id, "page": page - 1})])
            if (page + 1) * 20 < len(chats):
                rows.append([("Следующие чаты →", "ui_file_scope", {"job_id": job_id, "page": page + 1})])
            rows.append([("← Назад", "ui_file_show", job_id)])
            await render(message, "Выбери чат или диапазон дат. Изменённый объём потребует нового подтверждения.", kb(owner, *rows), edit=edit)
        elif action == "ui_file_dates":
            await set_dialog(owner, "file_dates", {"job_id": value})
            await render(message, "Напиши начальную и конечную даты: YYYY-MM-DD YYYY-MM-DD. "
                "Например: 2026-01-01 2026-10-27. Для снятия фильтра напиши «все». Отмена: /cancel.",
                ForceReply(selective=True))
        elif action in {"ui_file_reconfigure", "ui_file_select_chat"}:
            old = await files(owner, "get", value["job_id"])
            context = file_context(old)
            if action == "ui_file_select_chat":
                selection = dict(context["selection"])
                selection["chat_id"] = value["chat_id"]
                context["selection"] = selection
            else:
                context.update(value["changes"])
            await files(owner, "cancel", old["id"])
            job = await files(owner, "prepare", **context)
            await file_consent_screen(message, owner, job, edit=edit)
        elif action == "ui_file_show":
            await file_consent_screen(message, owner, await files(owner, "get", value), edit=edit)
        elif action == "ui_file_result":
            await file_result_screen(message, owner, value["job_id"], value.get("page", 0), edit=edit)
        elif action == "ui_file_bind":
            await set_dialog(owner, "file_bind", value)
            await render(message, "К какому твоему контакту относится эта цитата? Напиши имя для локального поиска. "
                "Карточки не будут отправлены AI. Отмена: /cancel.", ForceReply(selective=True))
        elif action == "ui_file_bind_pick":
            await files(owner, "bind_fact", value["job_id"], value["index"], value["entity_id"])
            await clear_dialog(owner)
            await file_result_screen(message, owner, value["job_id"], edit=edit)
        elif action == "ui_file_cancel":
            job = await files(owner, "cancel", value)
            await files(owner, "cleanup", value)
            await clear_dialog(owner)
            sent = job.get("sent_count", 0) or job.get("external_files")
            text = "Анализ отменён. Импортированные контакты сохранены."
            if sent:
                text += " Ранее переданные данные невозможно отозвать. Для файлов запрошено удаление объектов; политика провайдера продолжает применяться."
            await render(message, text, kb(owner, [("🔎 Поиск", "ui_search")], [("🏠 Главное меню", "ui_home")]), edit=edit)
        elif action == "ui_file_cleanup":
            job = await files(owner, "cleanup", value)
            pending = sum(item.get("status") != "deleted" for item in job.get("external_files", []))
            await render(message, (f"Внешних файлов с неподтверждённым удалением: {pending}. "
                "Это техническая очистка, содержимое повторно не отправляется. Политика провайдера продолжает применяться."),
                kb(owner, [("🧹 Повторить очистку", "ui_file_cleanup", value)], [("🏠 Главное меню", "ui_home")]), edit=edit)
        else:
            return False
        return True

    async def ui_settings_actions(message, owner, action, value, *, edit=True):
        if action == "ui_setup_done":
            await engage(owner, "update_profile", onboarding_complete=True)
            await main_menu(message, owner, edit=edit)
        elif action == "ui_setup_game":
            await engage(owner, "update_profile", gamification_enabled=bool(value))
            await setup_screen(message, owner, edit=edit)
        elif action == "ui_setup_ai":
            profile = await engage(owner, "profile") or {}
            local = settings.llm_provider in {"ollama", "local_compatible"}
            text = ("🔎 Запросы к локальному AI\n\n" if local else "🔎 Передача запросов стороннему AI\n\n")
            text += ("Только текст твоего поиска будет отправляться настроенной локальной модели. Облачного резерва нет."
                     if local else "После разрешения внешний провайдер получает текст каждого поискового запроса. "
                     "Контакты, история и файлы вместе с запросом не отправляются. Условия хранения зависят от провайдера, вызовы могут оплачиваться.")
            text += "\n\nЭто не разрешение на AI-анализ загруженных файлов."
            await render(message, text, kb(owner,
                [("Выключить" if profile.get("llm_enabled") else "Разрешить AI-поиск", "ui_setup_ai_toggle", not bool(profile.get("llm_enabled")))],
                [("← Первичная настройка", "ui_setup")]), edit=edit)
        elif action == "ui_setup_ai_toggle":
            if value and not (settings.llm_enabled and service.interpreter.manager.configured):
                await render(message, "AI-провайдер не настроен. Обычный поиск работает без него.",
                    back(owner, "ui_setup"), edit=edit)
            else:
                await call(owner, "set_llm", bool(value))
                await setup_screen(message, owner, edit=edit)
        elif action == "ui_setup_reminders":
            await notification_screen(message, owner, edit=edit)
        elif action == "ui_setup_region":
            await render(message, "🌍 Номера без международного кода\n\nВыбери страну только если она известна. "
                "Она применяется к следующим импортам, старые наблюдения не переписываются.",
                kb(owner, [("Не определять", "ui_setup_region_pick", None)],
                    [("Россия", "ui_setup_region_pick", "RU"), ("Казахстан", "ui_setup_region_pick", "KZ")],
                    [("США", "ui_setup_region_pick", "US"), ("Канада", "ui_setup_region_pick", "CA")],
                    [("← Первичная настройка", "ui_setup")]), edit=edit)
        elif action == "ui_setup_region_pick":
            regions[owner] = value
            await engage(owner, "update_profile", default_region=value)
            await setup_screen(message, owner, edit=edit)
        elif action == "ui_setup_files":
            await render(message, "🔒 AI-анализ файлов\n\nАвтоматическая передача файлов выключена. "
                "Каждое разрешение относится только к конкретному файлу, выбранному провайдеру и объёму. "
                "Это правило нельзя отключить общим переключателем. Обычный импорт выполняется локальными парсерами.",
                back(owner, "ui_setup"), edit=edit)
        elif action == "ui_profile":
            profile = await engage(owner, "profile") or {}
            stats = await call(owner, "stats")
            username = "@" + profile["username"] if profile.get("username") else profile.get("display_name", "—")
            await render(message, f"👤 Мой профиль\n\nTelegram: {username}\nКонтактов: {stats.get('entities', stats.get('people', 0))}\n"
                f"Дата регистрации: {_short(profile.get('registered_at'), 10)}",
                kb(owner, [("📤 Экспорт данных", "ui_export")], [("🔔 Уведомления", "ui_notifications")],
                    [("🗑 Удалить мою базу", "ui_delete", None, "danger")], [("← Назад", "ui_settings")]), edit=edit)
        elif action == "ui_game":
            profile = await engage(owner, "profile") or {}
            enabled = profile.get("gamification_enabled", True)
            await render(message, "🎮 Геймификация\n\n" + ("Достижения включены. Прогресс считается по реально дополненным людям."
                if enabled else "Достижения выключены. Уточнения и поиск доступны как обычно."),
                kb(owner, [("Выключить достижения" if enabled else "Включить достижения", "ui_game_toggle", not enabled)],
                    [("🏆 Мои достижения", "ui_achievements")],
                    [("← Назад", "ui_settings")]), edit=edit)
        elif action == "ui_game_toggle":
            await engage(owner, "update_profile", gamification_enabled=bool(value))
            await settings_screen(message, owner, edit=edit)
        elif action == "ui_data":
            await render(message, "🛡 Мои данные\n\nКонтакты и заметки доступны только тебе. Можно скачать копию или удалить свою базу.",
                kb(owner, [("📤 Экспорт данных", "ui_export")], [("📂 Управление источниками", "ui_sources")],
                    [("🗑 Удалить все контакты", "ui_clear_contacts", None, "danger")],
                    [("🗑 Удалить все данные и настройки", "ui_delete", None, "danger")],
                    [("← Назад", "ui_settings")]), edit=edit)
        elif action == "ui_export":
            data = await call(owner, "export_json")
            await message.answer_document(BufferedInputFile(data, filename="my_contacts.json"),
                caption="Твои контакты, заметки, исходные записи и настройки.", parse_mode=None)
        elif action == "ui_delete":
            await render(message, "🗑 Удалить мою базу?\n\nБудут удалены все твои контакты, заметки, сообщения, файлы, прогресс и настройки. Это действие нельзя отменить.",
                kb(owner, [("Удалить мои данные", "delete", True, "danger")], [("Отмена", "cancel")]), edit=edit)
        elif action == "ui_region":
            await render(message, "🌍 Номера без международного кода\n\nВыбери страну только если она известна. Для международной книги оставь «Не определять».",
                kb(owner, [("Не определять", "ui_region_pick", None)],
                    [("Россия", "ui_region_pick", "RU"), ("Казахстан", "ui_region_pick", "KZ")],
                    [("США", "ui_region_pick", "US"), ("Канада", "ui_region_pick", "CA")],
                    [("Другая страна", "ui_custom_region")], [("← Назад", "ui_settings")]), edit=edit)
        elif action == "ui_region_pick":
            regions[owner] = value
            await engage(owner, "update_profile", default_region=value)
            await render(message, "Страна для следующих файлов сохранена.", back(owner, "ui_import"), edit=edit)
        elif action == "ui_custom_region":
            await set_dialog(owner, action)
            await render(message, "Напиши двухбуквенный код страны, например DE или GB.", ForceReply(selective=True))
        elif action == "ui_llm":
            profile = await engage(owner, "profile") or {}
            enabled = profile.get("llm_enabled", False)
            local_ai = settings.llm_provider in {"ollama", "local_compatible"}
            await render(message, ("🏠 Локальный AI-разбор поиска\n\n" if local_ai else "🔎 Внешний разбор поиска\n\n") +
                ("Включён." if enabled else "Выключен.") +
                ("\nТолько текст запроса получает настроенная локальная модель. Облачный fallback отключён."
                 if local_ai else "\nПосле включения провайдер получает только текст запроса. Контакты и переписки не отправляются."),
                kb(owner, [("Выключить" if enabled else "Разрешить", "ui_llm_toggle", not enabled)],
                    [("← Назад", "ui_settings")]), edit=edit)
        elif action == "ui_llm_toggle":
            if value and not settings.llm_enabled:
                await render(message, "Внешний разбор не настроен. Обычный поиск работает без него.", back(owner, "ui_settings"), edit=edit)
            else:
                await call(owner, "set_llm", bool(value))
                await engage(owner, "update_profile", llm_enabled=bool(value))
                await settings_screen(message, owner, edit=edit)
        elif action == "ui_duplicates":
            await duplicate_screen(message, owner, edit=edit)
        else:
            return await ui_import_actions(message, owner, action, value, edit=edit)
        return True

    async def ui_notification_actions(message, owner, action, value, *, edit=True):
        if action == "ui_frequency":
            await frequency_screen(message, owner, value or "setup", edit=edit)
        elif action == "ui_frequency_pick":
            if value.get("edit"):
                await engage(owner, "configure_notifications", frequency=value["frequency"])
                await notification_screen(message, owner, edit=edit)
            else:
                await time_screen(message, owner, {"frequency": value["frequency"]}, edit=edit)
        elif action == "ui_time":
            await time_screen(message, owner, value, edit=edit)
        elif action == "ui_time_pick":
            if value.get("edit"):
                await engage(owner, "configure_notifications", time=value["time"])
                await notification_screen(message, owner, edit=edit)
            else:
                await zone_screen(message, owner, value, edit=edit)
        elif action == "ui_zone":
            await zone_screen(message, owner, value, edit=edit)
        elif action == "ui_zone_pick":
            if value.get("edit"):
                await engage(owner, "configure_notifications", timezone=value["timezone"])
                await notification_screen(message, owner, edit=edit)
            else:
                await notification_preview(message, owner, value, edit=edit)
        elif action in {"ui_custom_time", "ui_custom_zone"}:
            await set_dialog(owner, action, value or {})
            text = "Напиши время от 08:00 до 21:00, например 19:30." if action == "ui_custom_time" else "Напиши часовой пояс, например Europe/Moscow или Asia/Almaty."
            await render(message, text, ForceReply(selective=True))
        elif action == "ui_notification_confirm":
            draft = await engage(owner, "get_dialog") or {}
            if draft.get("mode") != "notification_draft" or draft.get("data") != value:
                await render(message, "Настройки уже изменились. Проверь их заново.", back(owner, "ui_notifications"), edit=edit)
                return True
            await engage(owner, "configure_notifications", **value, enabled=True, confirm=True)
            await notification_screen(message, owner, edit=edit)
        elif action == "ui_off":
            await engage(owner, "disable_notifications")
            await notification_screen(message, owner, edit=edit)
        elif action == "ui_pause":
            await engage(owner, "pause_notifications", days=7)
            await notification_screen(message, owner, edit=edit)
        else:
            return await ui_settings_actions(message, owner, action, value, edit=edit)
        return True

    async def ui_contact_actions(message, owner, action, value, *, edit=True):
        if action == "ui_begin":
            session = await engage(owner, "start_session", limit=int(value or 1))
            await show_question(message, owner, session_id=(session or {}).get("id"), edit=edit)
        elif action == "ui_next":
            await show_question(message, owner, session_id=value, edit=edit)
        elif action == "ui_clarify":
            await show_question(message, owner, entity_id=value, edit=edit)
        elif action == "write_answer":
            task = await engage(owner, "task", value)
            if not task or task.get("status") != "PENDING":
                await render(message, "Этот вопрос уже закрыт. Открой новую карточку.", back(owner), edit=edit)
            else:
                await set_dialog(owner, "clarify", {"task_id": value})
                await render(message, "✍️ Расскажи, что помнишь об этом человеке, одним сообщением.",
                    ForceReply(selective=True, input_field_placeholder="Где познакомились, чем занимается…"))
        elif action in {"answer_category", "task_status"}:
            result = (await engage(owner, "answer", value["task_id"], category=value["category"])) if action == "answer_category" else (
                await engage(owner, "set_task_status", value["task_id"], value["status"]))
            await saved(message, owner, result, edit=edit)
        elif action == "ui_undo_answer":
            result = await engage(owner, "undo_answer", value)
            await clear_dialog(owner)
            await render(message, "↩️ Добавление отменено. Прежние сведения сохранены.",
                kb(owner, [("👤 Карточка", "card", result["entity_id"])], [("🏠 Главное меню", "ui_home")]), edit=edit)
        elif action == "ui_notes":
            await clear_dialog(owner)
            card = await call(owner, "card", value)
            if not card:
                raise ValueError("missing contact")
            notes = await engage(owner, "notes", card["id"]) or []
            rows: list[list[tuple[Any, ...]]] = [[("✍️ Добавить заметку", "ui_add_note", card["id"], "primary")]]
            if settings.llm_enabled:
                rows.append([("✨ Разобрать новую заметку AI", "ui_ai_note", card["id"])])
            text = "📝 Заметки · " + _short(card["name"], 150)
            for note in [item for item in notes if item.get("status") == "ACTIVE"][:6]:
                text += "\n\n" + _short(note["text"], 380)
                rows.append([("✏️ Изменить заметку", "ui_edit_note", note["id"])])
            if len(rows) == 1:
                text += "\n\nТы пока не добавлял заметок."
            rows += [[("← Карточка", "card", card["id"])], [("🏠 Главное меню", "ui_home")]]
            await render(message, text, kb(owner, *rows), edit=edit)
        elif action == "ui_ai_note":
            await render(message, "✨ Разбор новой заметки\n\nПосле согласия следующий введённый текст будет отправлен настроенному AI-провайдеру. "
                "Существующие контакты и переписки не отправляются. Результат сначала покажу для проверки.",
                kb(owner, [("Разрешить для одной новой заметки", "ui_ai_note_consent", value)],
                    [("← Заметки", "ui_notes", value)]), edit=edit)
        elif action == "ui_ai_note_consent":
            if not settings.llm_enabled:
                raise ValueError("AI не настроен")
            await set_dialog(owner, "ai_note", {"entity_id": value})
            await render(message, "Напиши новую заметку до 3000 символов. Только этот текст получит AI.",
                ForceReply(selective=True))
        elif action == "ui_ai_confirm":
            draft = await engage(owner, "get_dialog") or {}
            if draft.get("mode") != "ai_preview" or draft.get("data", {}).get("preview_id") != value:
                await render(message, "Предложение уже закрыто. Открой заметки заново.", back(owner), edit=edit)
            else:
                result = await engage(owner, "confirm_ai_note", draft["data"])
                await clear_dialog(owner)
                await saved(message, owner, result, edit=edit)
        elif action in {"ui_add_note", "ui_edit_note"}:
            await set_dialog(owner, action, {"id": value})
            await render(message, "✍️ Напиши заметку одним сообщением. Исходные данные сохранятся.",
                ForceReply(selective=True, input_field_placeholder="Заметка о человеке"))
        elif action == "ui_allow_contact":
            await engage(owner, "allow_contact", value)
            await render(message, "Этого человека снова можно предлагать для уточнения. Общие напоминания остаются в выбранном тобой режиме.",
                kb(owner, [("👤 Карточка", "card", value)], [("🏠 Главное меню", "ui_home")]), edit=edit)
        elif action == "ui_card_sources":
            card = await call(owner, "card", value)
            if not card:
                raise ValueError("missing contact")
            await render(message, "📂 Источники\n\n" + "\n".join(card.get("sources") or ["Источник не указан"]),
                kb(owner, [("📂 Управление источниками", "ui_sources")],
                   [("← Карточка", "card", card["id"])], [("🏠 Главное меню", "ui_home")]), edit=edit)
        elif action == "ui_sources":
            await sources_screen(message, owner, value or 0, edit=edit)
        elif action == "ui_clear_contacts":
            await deletion_screen(message, owner, edit=edit)
        elif action == "ui_delete_source":
            await deletion_screen(message, owner, value, edit=edit)
        elif action == "ui_tags":
            entity_id = value.get("entity_id") if isinstance(value, dict) else value
            offset = value.get("offset", 0) if isinstance(value, dict) else 0
            await tags_screen(message, owner, entity_id, offset, edit=edit)
        elif action == "ui_add_tags":
            card = await call(owner, "card", value)
            if not card:
                raise ValueError("missing contact")
            await set_dialog(owner, "tags", {"entity_id": card["id"]})
            await render(message, "🏷 Напиши свои теги через точку с запятой или с новой строки. "
                "Например: Работа; Знакомые с форума. До 20 тегов по 80 символов. "
                "Они сохранятся локально; теги из файлов останутся.",
                ForceReply(selective=True, input_field_placeholder="Работа; Знакомые с форума"))
        elif action == "ui_remove_tags":
            result = await engage(owner, "remove_tags", value)
            await tags_screen(message, owner, result["entity_id"], edit=edit)
        else:
            return await ui_notification_actions(message, owner, action, value, edit=edit)
        return True

    async def ui_callback(message, owner, action, value, *, edit=True):
        screens = {"ui_home": main_menu, "ui_import": import_screen, "ui_search": search_prompt,
                   "ui_base": base_screen, "ui_settings": settings_screen,
                   "ui_setup": setup_screen,
                   "ui_discover": discover_screen, "ui_notifications": notification_screen}
        if action in screens:
            await screens[action](message, owner, edit=edit)
        elif action == "ui_achievements":
            await achievements_screen(message, owner, value, edit=edit)
        elif action == "ui_help":
            await render(message, "❓ Как пользоваться Parley\n\n1. Отправь файл с контактами.\n"
                "2. Напиши, кого найти.\n3. Открой карточку и добавь заметку, если хочешь.\n\n"
                "Все действия доступны через кнопки. Напоминания выключены, пока ты их явно не включишь.",
                kb(owner, [("📖 Короткое обучение", "ui_tutorial", 0)], [("📥 Загрузить контакты", "ui_import")],
                    [("🏠 Главное меню", "ui_home")]), edit=edit)
        elif action == "ui_tutorial":
            await set_dialog(owner, "tutorial", {"step": value})
            if value == 0:
                text = "📂 Шаг 1 из 3 — загрузка\n\nОтправь файл с контактами. Подойдут VCF, Excel, CSV и JSON-экспорт Telegram."
                rows = [[("📥 Загрузить", "ui_import")], [("Далее →", "ui_tutorial", 1)], [("Пропустить обучение", "ui_tutorial_done")]]
            elif value == 1:
                text = "🔎 Шаг 2 из 3 — поиск\n\n«Кто у меня из фондов?»\n«Найди Андрея из Москвы»\n«Кто занимается грантами?»"
                rows = [[("🔎 Попробовать поиск", "ui_search")], [("Далее →", "ui_tutorial", 2)], [("← Назад", "ui_tutorial", 0)]]
            else:
                text = "🧩 Шаг 3 из 3 — уточнение\n\nМожно вспомнить детали о знакомых. Плановые вопросы приходят только если ты разрешишь."
                rows = [[("🧩 Попробовать сейчас", "ui_begin", 1)], [("⏰ Настроить напоминания", "ui_frequency", "setup")],
                        [("Не сейчас", "ui_tutorial_done")], [("← Назад", "ui_tutorial", 1)]]
            await render(message, text, kb(owner, *rows), edit=edit)
        elif action == "ui_tutorial_done":
            await engage(owner, "update_profile", onboarding_complete=True)
            await main_menu(message, owner, edit=edit)
        else:
            return await ui_contact_actions(message, owner, action, value, edit=edit)
        return True

    @router.callback_query()
    async def callback(event: CallbackQuery):
        owner = event.from_user.id
        message = event.message
        if not isinstance(message, Message) or message.chat.type != "private" or message.chat.id != owner:
            await event.answer("Откройте личный чат с ботом.", show_alert=True)
            return
        entry = resolve(owner, event.data)
        if not entry:
            await event.answer("Кнопка недоступна или устарела. Отправьте новый запрос.", show_alert=True)
            return
        _, _, action, value = entry
        await event.answer()
        rows: list[list[tuple[Any, ...]]]
        try:
            if action == "ui_file_ai_allow":
                job = await files(owner, "approve", value["job_id"], confirmation_token=event.data)
                cancel_markup = kb(owner, [("❌ Отменить анализ", "ui_file_cancel", job["id"])])
                status = await render(message, "⏳ Анализирую только согласованные фрагменты. Можно отменить дальнейшую отправку.",
                    cancel_markup, edit=True)
                loop = asyncio.get_running_loop()
                updates: list[Any] = []

                def progress(processed, total):
                    updates.append(asyncio.run_coroutine_threadsafe(render(status,
                        f"⏳ AI: обработано частей {processed} из {total}",
                        cancel_markup, edit=True), loop))

                await files(owner, "run", job["id"], progress_callback=progress)
                for update in updates:
                    await asyncio.wrap_future(update)
                await file_result_screen(status, owner, job["id"], edit=True)
                return
            if action == "ui_file_ai_save":
                job = await files(owner, "confirm", value["job_id"], confirmation_token=event.data)
                count = job.get("saved_count", job.get("confirmed_count", job.get("saved", 0)))
                await activity_render(message, owner, f"✅ Подтверждённых сведений сохранено: {count}. Исходные наблюдения сохранены.",
                    kb(owner, [("🔎 Найти человека", "ui_search")], [("🏠 Главное меню", "ui_home")]), edit=True)
                return
            if action in {"ui_clear_contacts_ok", "ui_delete_source_ok"}:
                options = {"expected_revision": value["revision"], "confirmation_token": event.data}
                if action == "ui_clear_contacts_ok":
                    result = await call(owner, "clear_contacts", **options)
                else:
                    result = await call(owner, "delete_source", value["source_id"], **options)
                pending_cleanup = []
                for job_id in result.get("cleanup_jobs", []):
                    job = await files(owner, "cleanup", job_id)
                    if any(item.get("status") != "deleted" for item in job.get("external_files", [])):
                        pending_cleanup.append(job_id)
                for key, stored in list(tokens.items()):
                    if stored[0] == owner:
                        tokens.pop(key, None)
                text = (f"Удалено контактов: {result['deleted_contacts']}.\n"
                        f"Сохранено со сведениями других источников: {result['preserved_contacts']}.\n"
                        "Профиль и настройки сохранены.")
                rows = [[("🧹 Очистить внешние файлы", "ui_file_cleanup", job_id)] for job_id in pending_cleanup[:5]]
                if pending_cleanup:
                    text += "\nЛокальное удаление завершено; удаление некоторых внешних файлов пока не подтверждено."
                rows.extend([[("📂 Источники", "ui_sources")], [("📥 Загрузить контакты", "ui_import")], [("🏠 Главное меню", "ui_home")]])
                await render(message, text, kb(owner, *rows), edit=True)
                return
            if await ui_callback(message, owner, action, value):
                if action in {"answer_category", "task_status", "ui_undo_answer", "ui_notification_confirm", "ui_ai_confirm", "ui_ai_note_consent", "ui_remove_tags"}:
                    await consume(owner, event.data)
                return
            if action == "card":
                card = await call(owner, "card", value)
                if not card:
                    await message.answer("Контакт недоступен.")
                    return
                await clear_dialog(owner)
                card["manual_notes"] = await engage(owner, "notes", card["id"]) or []
                evidence_rows = kb(owner, [("✏️ Дополнить", "ui_clarify", card["id"], "primary")],
                    [("📝 Заметки", "ui_notes", card["id"]), ("📂 Источники", "ui_card_sources", card["id"])],
                    [("🏷 Теги", "ui_tags", card["id"])],
                    [("🔔 Разрешить вопросы об этом человеке", "ui_allow_contact", card["id"])]).inline_keyboard
                for fact in (card.get("facts") or [])[:4]:
                    if isinstance(fact, dict):
                        record_id = fact.get("source_record_id") or (fact.get("evidence") or {}).get(
                            "record_id"
                        )
                        if record_id:
                            evidence_rows.append(
                                [
                                    InlineKeyboardButton(
                                        text="Источник: "
                                        + _short(fact.get("kind") or fact.get("predicate") or "факт", 35),
                                        callback_data=token(owner, "evidence", record_id),
                                    )
                                ]
                            )
                evidence_rows.extend(back(owner, "ui_base").inline_keyboard)
                await render(message,
                    format_card(card),
                    buttons(*evidence_rows), edit=True,
                )
            elif action == "page":
                await results(message, owner, value[0], value[1], edit=True)
            elif action == "evidence":
                record = await call(owner, "evidence", value)
                if record:
                    import json

                    await message.answer(
                        "Исходная запись:\n" + json.dumps(record, ensure_ascii=False, default=str)[:3400],
                        parse_mode=None,
                    )
                else:
                    await message.answer("Источник недоступен.")
            elif action == "delete":
                if hasattr(service, "db"):
                    await files(owner, "cancel_pending")
                await call(owner, "delete_owner")
                regions.pop(owner, None)
                for key, stored in list(tokens.items()):
                    if stored[0] == owner:
                        tokens.pop(key, None)
                await message.answer("Все ваши данные удалены. Можно загрузить новую базу.",
                    reply_markup=kb(owner, [("📥 Загрузить контакты", "ui_import")], [("🏠 Главное меню", "ui_home")]))
            elif action == "cancel":
                await engage(owner, "invalidate_callbacks")
                await clear_dialog(owner)
                for key, stored in list(tokens.items()):
                    if stored[0] == owner and stored[2] in {"delete", "cancel"}:
                        tokens.pop(key, None)
                await message.answer("Удаление отменено.", reply_markup=back(owner, "ui_data"))
            elif action == "merge":
                merge_id = await call(owner, "merge", *value)
                await consume(owner, event.data)
                await activity_render(message, owner,
                    "Записи объединены. Источники сохранены.",
                    kb(owner, [("Отменить объединение", "undo", merge_id)],
                        [("Следующая пара", "ui_duplicates")], [("🏠 Главное меню", "ui_home")]),
                )
            elif action == "undo":
                await call(owner, "undo_merge", value)
                await consume(owner, event.data)
                await message.answer("Объединение отменено.", reply_markup=back(owner, "ui_duplicates"))
            elif action == "separate":
                await call(owner, "keep_separate", value)
                await consume(owner, event.data)
                await message.answer("Эти записи оставлены отдельно.", reply_markup=back(owner, "ui_duplicates"))
        except DataManagementError as exc:
            await render(message, DataManagementError.MESSAGES[exc.code], back(owner, "ui_sources"))
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the untrusted UI boundary
            from pcintel.file_analysis import FileAnalysisError
            from pcintel.llm import ProviderError

            if isinstance(exc, (FileAnalysisError, ProviderError)):
                if exc.code == "cleanup_pending":
                    await render(message, exc.MESSAGES[exc.code], kb(owner,
                        [("🧹 Повторить очистку и удаление", "delete", True, "danger")],
                        [("🧠 Задания AI", "ui_file_jobs")],
                        [("🗑 Только контакты", "ui_clear_contacts", None, "danger")],
                        [("← Мои данные", "ui_data")]))
                    return
                await render(message, exc.MESSAGES.get(exc.code, "Не удалось выполнить AI-анализ. Импорт сохранён."),
                    kb(owner, [("📥 Импорт", "ui_import")], [("🏠 Главное меню", "ui_home")]))
            else:
                await fail(message, exc)

    @router.message(F.text)
    async def search(message: Message):
        query = (message.text or "").strip()
        if query.startswith("/"):
            await render(message, "Такой команды нет. Все действия доступны в меню.",
                kb(_owner_id(message), [("🏠 Главное меню", "ui_home")]))
            return
        owner = _owner_id(message)
        try:
            current = await engage(owner, "get_dialog") if engagement else dialogs.get(owner, {})
            current = current or {}
            mode, data = current.get("mode"), current.get("data") or {}
            if mode == "file_dates":
                from datetime import date

                job = await files(owner, "get", data["job_id"])
                context = file_context(job)
                selection = dict(context["selection"])
                try:
                    if query.casefold() == "все":
                        selection.pop("start", None)
                        selection.pop("end", None)
                    else:
                        start, end = query.split()
                        if date.fromisoformat(start) > date.fromisoformat(end):
                            raise ValueError
                        selection.update(start=start, end=end)
                except ValueError:
                    await render(message, "Укажи две даты YYYY-MM-DD YYYY-MM-DD, начало не позже окончания, или «все».")
                    return
                await files(owner, "cancel", job["id"])
                context["selection"] = selection
                prepared = await files(owner, "prepare", **context)
                await clear_dialog(owner)
                await file_consent_screen(message, owner, prepared, edit=False)
                return
            if mode == "file_bind":
                from pcintel.query import SearchQuery

                cards = await call(owner, "search", SearchQuery(name=query[:200]), limit=5)
                rows = [[(_short(card["name"], 55), "ui_file_bind_pick",
                    {"job_id": data["job_id"], "index": data["index"], "entity_id": card["id"]})] for card in cards]
                rows.append([("← К предложениям", "ui_file_result", {"job_id": data["job_id"]})])
                await render(message, "Выбери контакт для этой цитаты." if cards else "Совпадений нет. Напиши другое имя или вернись к предложениям.", kb(owner, *rows))
                return
            if mode == "tags":
                try:
                    result = await engage(owner, "save_tags", data["entity_id"], query)
                except ValueError:
                    await render(message, "Не удалось сохранить теги. Напиши от 1 до 20 тегов, "
                        "каждый до 80 символов, общее сообщение до 2000 символов. Отмена: /cancel.")
                    return
                await clear_dialog(owner)
                await activity_render(message, owner, "🏷 Теги сохранены локально. Теги из файлов сохранены.",
                    kb(owner, [("🏷 Теги", "ui_tags", result["entity_id"])],
                       [("👤 Карточка", "card", result["entity_id"])], [("🏠 Главное меню", "ui_home")]))
                return
            if mode == "ai_note":
                if not query or len(query) > 3000:
                    await render(message, "Напиши новую заметку до 3000 символов.")
                    return
                from pcintel.llm import ProviderError
                request_id = await engage(owner, "claim_ai_note_dialog", data["entity_id"])
                if not request_id:
                    return
                try:
                    preview = await engage(owner, "preview_ai_note", data["entity_id"], query, consent=True)
                except ProviderError as error:
                    if not await engage(owner, "finish_ai_note_dialog", request_id):
                        return
                    await render(message, str(error) + "\nЗаметка не сохранена. Можно добавить её локально.",
                        kb(owner, [("✍️ Локальная заметка", "ui_add_note", data["entity_id"])],
                            [("← Заметки", "ui_notes", data["entity_id"])]))
                    return
                preview["preview_id"] = request_id
                if not await engage(owner, "finish_ai_note_dialog", request_id, preview):
                    return
                details = "\n".join(f"• {item['kind']}: {item['value']} ({item['confidence']:.0%})"
                    for item in preview["facts"] if item["value"] is not None)
                await render(message, "✨ Предложение AI. Проверь сведения перед сохранением.\n\n" +
                    (details or "Структурированных сведений нет; можно сохранить исходную заметку."),
                    kb(owner, [("Сохранить с исходным текстом", "ui_ai_confirm", preview["preview_id"])],
                        [("Отмена", "ui_notes", data["entity_id"])]))
            elif mode == "ai_processing":
                await render(message, "Проверяю одну заметку. Повторно отправлять её не нужно; можно вернуться в меню.", back(owner))
            elif mode == "ai_preview":
                await render(message, "Подтверди предложение кнопкой или открой меню.", back(owner))
            elif mode in {"clarify", "ui_add_note", "ui_edit_note"}:
                if not query or len(query) > 3000:
                    await render(message, "Напиши заметку до 3000 символов.")
                    return
                if mode == "clarify":
                    result = await engage(owner, "answer", data["task_id"], text=query)
                else:
                    method = "save_note" if mode == "ui_add_note" else "edit_answer"
                    result = await engage(owner, method, data["id"], query)
                await saved(message, owner, result)
            elif mode == "ui_custom_time":
                from datetime import datetime

                try:
                    parsed = datetime.strptime(query, "%H:%M").time()
                    valid = len(query) == 5 and datetime.strptime("08:00", "%H:%M").time() <= parsed <= datetime.strptime("21:00", "%H:%M").time()
                except ValueError:
                    valid = False
                if not valid:
                    await render(message, "Напиши время от 08:00 до 21:00 в формате ЧЧ:ММ, например 19:30.")
                    return
                if data.get("edit"):
                    await engage(owner, "configure_notifications", time=query)
                    await notification_screen(message, owner)
                else:
                    await zone_screen(message, owner, {**data, "time": query})
            elif mode == "ui_custom_zone":
                from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

                try:
                    ZoneInfo(query)
                except (ZoneInfoNotFoundError, ValueError):
                    await render(message, "Не узнал часовой пояс. Пример: Europe/Moscow или Asia/Almaty.")
                    return
                if data.get("edit"):
                    await engage(owner, "configure_notifications", timezone=query)
                    await notification_screen(message, owner)
                else:
                    await notification_preview(message, owner, {**data, "timezone": query})
            elif mode == "ui_custom_region":
                value = query.upper()
                if value not in phonenumbers.SUPPORTED_REGIONS:
                    await render(message, "Нужен двухбуквенный код страны, например DE или GB.")
                    return
                regions[owner] = value
                await engage(owner, "update_profile", default_region=value)
                await clear_dialog(owner)
                await render(message, "Страна сохранена.", back(owner, "ui_import"))
            elif mode == "notification_draft":
                await render(message, "Выбери вариант кнопкой или вернись в меню.", back(owner))
            else:
                await run_search(message, query)
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the UI boundary
            await fail(message, exc)

    return dispatcher
