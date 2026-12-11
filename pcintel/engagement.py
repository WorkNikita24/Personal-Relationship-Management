"""Owner-scoped, persistent contact clarification and voluntary reminder state.

Only local, deliberately narrow extraction is used for notes. Imported observations
are never replaced; retracted manual observations remain in answer/source history.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import phonenumbers
from sqlalchemy import delete, select

from pcintel.achievements import LEGACY_ACHIEVEMENTS
from pcintel.db import (
    CallbackToken,
    ClarificationAnswer,
    ClarificationSession,
    ClarificationTask,
    Entity,
    Fact,
    ImportBatch,
    ReminderDelivery,
    ReminderPreference,
    SchedulerRegistration,
    SourceRecord,
    UserProfile,
    uid,
)
from pcintel.importers import parse_tags
from pcintel.normalization import normalize_text
from pcintel.service import ContactService

FREQUENCIES = {"daily", "three_per_week", "weekly"}
CATEGORY_LABELS = {
    "work": "Работа",
    "university": "Учёба",
    "event": "Мероприятие",
    "mutual": "Общие знакомые",
    "personal": "Личный контакт",
    "acquaintance": "Знакомый",
}
STATUS_DELAY = {"SKIPPED": 7, "UNKNOWN": 90, "SNOOZED": 7, "CANCELLED": 1}
ACHIEVEMENTS = LEGACY_ACHIEVEMENTS


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Требуется время с часовым поясом")
    return value.astimezone(UTC)


def _fields(row) -> dict[str, Any]:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


class EngagementService:
    def __init__(self, contacts: ContactService, clock: Callable[[], datetime] | None = None):
        self.contacts = contacts
        self.db = contacts.db
        self.clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        return _utc(self.clock())

    def _query(self, model, owner):
        return select(model).where(model.owner_id == owner)

    def _profile(self, session, owner):
        profile = session.scalar(self._query(UserProfile, owner))
        if profile is None:
            profile = UserProfile(owner_id=owner, registered_at=self._now().isoformat())
            session.add(profile)
        if session.scalar(self._query(ReminderPreference, owner)) is None:
            session.add(ReminderPreference(owner_id=owner, updated_at=self._now().isoformat()))
        session.flush()
        return profile

    def register(self, owner: int, display_name="", username="", language="ru") -> dict:
        with self.db.session(owner) as session:
            is_new = session.scalar(self._query(UserProfile, owner)) is None
            profile = self._profile(session, owner)
            profile.display_name = str(display_name)[:200]
            profile.username = str(username or "")[:100]
            profile.language = str(language or "ru")[:16]
            if profile.status == "BLOCKED":
                profile.status = "ACTIVE"
                preference = session.scalar(self._query(ReminderPreference, owner))
                preference.blocked = 0
            return {**_fields(profile), "is_new": is_new}

    def profile(self, owner: int) -> dict:
        with self.db.session(owner) as session:
            return _fields(self._profile(session, owner))

    def update_profile(self, owner: int, **changes) -> dict:
        allowed = {"timezone", "onboarding_complete", "default_region", "llm_enabled", "gamification_enabled"}
        if set(changes) - allowed:
            raise ValueError("Неизвестная настройка профиля")
        if changes.get("timezone") is not None:
            self._validate_timezone(changes["timezone"])
        if changes.get("default_region") and changes["default_region"] not in phonenumbers.SUPPORTED_REGIONS:
            raise ValueError("Неизвестная страна нумерации")
        if changes.get("llm_enabled"):
            config = self.contacts.settings
            if not (config.llm_enabled and self.contacts.interpreter.manager.configured):
                raise ValueError("Внешний поиск не настроен. Обычный поиск продолжает работать.")
        with self.db.session(owner) as session:
            profile = self._profile(session, owner)
            for key, value in changes.items():
                setattr(
                    profile,
                    key,
                    int(bool(value)) if key.endswith("enabled") or key == "onboarding_complete" else value,
                )
            return _fields(profile)

    def get_dialog(self, owner: int) -> dict:
        with self.db.session(owner) as session:
            value = self._profile(session, owner).dialog
            return {"mode": value.get("mode", ""), "data": value.get("data", {})}

    def set_dialog(self, owner: int, mode: str, data: dict | None = None):
        with self.db.session(owner) as session:
            self._profile(session, owner).dialog = {"mode": str(mode)[:40], "data": data or {}}

    def clear_dialog(self, owner: int):
        self.set_dialog(owner, "")

    def claim_ai_note_dialog(self, owner: int, entity_id: str) -> str | None:
        """Consume a one-note grant before external I/O, including concurrent replies."""
        with self.db.session(owner) as session:
            profile = self._profile(session, owner)
            dialog = profile.dialog or {}
            if dialog.get("mode") != "ai_note" or dialog.get("data", {}).get("entity_id") != entity_id:
                return None
            request_id = uid()
            profile.dialog = {"mode": "ai_processing", "data": {"request_id": request_id, "entity_id": entity_id}}
            return request_id

    def finish_ai_note_dialog(self, owner: int, request_id: str, preview: dict | None = None) -> bool:
        """A late result cannot resurrect a canceled or replaced consent dialog."""
        with self.db.session(owner) as session:
            profile = self._profile(session, owner)
            dialog = profile.dialog or {}
            if dialog.get("mode") != "ai_processing" or dialog.get("data", {}).get("request_id") != request_id:
                return False
            profile.dialog = {"mode": "ai_preview", "data": preview} if preview else {"mode": "", "data": {}}
            return True

    def create_callback(self, owner: int, action: str, payload: Any, ttl: int = 1800) -> str:
        if not re.fullmatch(r"[a-z_]{1,25}", action):
            raise ValueError("Некорректное действие")
        with self.db.session(owner) as session:
            moment = self._now()
            session.execute(
                delete(CallbackToken).where(
                    CallbackToken.owner_id == owner,
                    CallbackToken.expires_at < moment.isoformat(),
                )
            )
            # Retain at most 2,000 recent owner tokens, including across restarts.
            stale = list(
                session.scalars(
                    self._query(CallbackToken, owner).order_by(CallbackToken.expires_at.desc()).offset(1999)
                )
            )
            for row in stale:
                session.delete(row)
            row = CallbackToken(
                owner_id=owner,
                action=action,
                payload=payload,
                expires_at=(moment + timedelta(seconds=max(1, min(ttl, 86400)))).isoformat(),
            )
            session.add(row)
            session.flush()
            return f"{action}:{row.id}"

    def resolve_callback(self, owner: int, callback_data: str | None):
        action, _, key = (callback_data or "").partition(":")
        if len((callback_data or "").encode()) > 64:
            return None
        with self.db.session(owner) as session:
            row = session.scalar(self._query(CallbackToken, owner).where(CallbackToken.id == key))
            if not row or row.action != action or row.consumed or row.expires_at <= self._now().isoformat():
                return None
            return row.action, row.payload

    def consume_callback(self, owner: int, callback_data: str):
        action, _, key = callback_data.partition(":")
        with self.db.session(owner) as session:
            row = session.scalar(self._query(CallbackToken, owner).where(CallbackToken.id == key))
            if row is not None and row.action == action:
                row.consumed = 1

    def invalidate_callbacks(self, owner: int):
        with self.db.session(owner) as session:
            session.execute(delete(CallbackToken).where(CallbackToken.owner_id == owner))

    def start_session(self, owner: int, limit=1, theme: str | None = None) -> dict:
        with self.db.session(owner) as session:
            self._profile(session, owner)
            row = ClarificationSession(
                owner_id=owner,
                limit=max(1, min(5, int(limit))),
                theme=theme,
                created_at=self._now().isoformat(),
            )
            session.add(row)
            session.flush()
            return self._session_summary(session, owner, row.id)

    def _session_summary(self, session, owner, session_id):
        row = session.scalar(
            self._query(ClarificationSession, owner).where(ClarificationSession.id == session_id)
        )
        if row is None:
            raise ValueError("Сеанс не найден")
        tasks = list(
            session.scalars(
                self._query(ClarificationTask, owner).where(ClarificationTask.session_id == row.id)
            )
        )
        answered = sum(task.status == "ANSWERED" for task in tasks)
        skipped = sum(task.status not in {"PENDING", "ANSWERED"} for task in tasks)
        return {
            "id": row.id,
            "limit": row.limit,
            "shown": len(tasks),
            "answered": answered,
            "skipped": skipped,
            "finished": bool(
                row.closed or len(tasks) >= row.limit and not any(task.status == "PENDING" for task in tasks)
            ),
        }

    def session_summary(self, owner: int, session_id: str) -> dict:
        with self.db.session(owner) as session:
            return self._session_summary(session, owner, session_id)

    @staticmethod
    def _question(card: dict) -> tuple[str, str]:
        kinds = {fact["kind"] for fact in card["facts"]}
        if len(card["name"].split()) < 2 and "relationship_context" not in kinds:
            return "relationship_context", f"Кто такой {card['name']}?"
        if "meeting_context" not in kinds:
            return "meeting_context", "Помнишь, где вы познакомились?"
        if not card["organizations"]:
            return "organization", "Помнишь, в какой организации работает этот человек?"
        if "role" not in kinds:
            return "role", "Чем занимается этот человек?"
        return "notes", "Что полезно помнить об этом человеке?"

    @staticmethod
    def _options(kind: str) -> list[dict]:
        values = (
            ("work", "university", "acquaintance", "personal")
            if kind == "relationship_context"
            else ("university", "work", "event", "mutual")
            if kind == "meeting_context"
            else ()
        )
        return [{"value": value, "label": CATEGORY_LABELS[value]} for value in values]

    def _task(self, session, owner, task) -> dict:
        entity = self.contacts._entity(session, owner, task.entity_id)
        if entity is None:
            raise ValueError("Контакт больше недоступен")
        return {
            "id": task.id,
            "entity_id": entity.id,
            "card": self.contacts._cards(session, owner, [entity])[0],
            "question_kind": task.question_kind,
            "question": task.question,
            "options": self._options(task.question_kind),
            "status": task.status,
            "session_id": task.session_id,
            "session": self._session_summary(session, owner, task.session_id) if task.session_id else None,
        }

    def _next_question(self, session, owner, session_id=None, entity_id=None, automatic=False):
        moment = self._now()
        if session_id:
            summary = self._session_summary(session, owner, session_id)
            if summary["finished"]:
                return None
            pending = session.scalar(
                self._query(ClarificationTask, owner).where(
                    ClarificationTask.session_id == session_id, ClarificationTask.status == "PENDING"
                )
            )
            if pending:
                return self._task(session, owner, pending)
            if summary["shown"] >= summary["limit"]:
                return None
        if entity_id:
            entity = self.contacts._entity(session, owner, entity_id)
            if entity is None:
                raise ValueError("Контакт не найден")
            entities = [entity]
        else:
            entities = list(session.scalars(self._query(Entity, owner).where(Entity.redirect_id.is_(None))))
        tasks = list(session.scalars(self._query(ClarificationTask, owner)))
        prior: dict[str, list] = {}
        for task in tasks:
            canonical = self.contacts._entity(session, owner, task.entity_id)
            if canonical:
                prior.setdefault(canonical.id, []).append(task)
        choices = []
        for card in self.contacts._cards(session, owner, entities):
            history = prior.get(card["id"], [])
            if not entity_id:
                if card["category"] != "DIRECT" or not card["identities"]:
                    continue
                name = normalize_text(card["name"])
                if any(
                    term in name
                    for term in ("рассылка", "поддержка", "уведомления", "notification", "noreply")
                ):
                    continue
                if name in {"банк", "bank", "такси", "taxi", "bot", "бот", "доставка"}:
                    continue
                if any(task.status == "NEVER_ASK" for task in history):
                    continue
                if session_id and any(task.session_id == session_id for task in history):
                    continue
            kind, question = self._question(card)
            if not entity_id and any(
                task.question_kind == kind
                and (
                    task.status == "PENDING"
                    or task.next_retry_at
                    and task.next_retry_at > moment.isoformat()
                    or task.status == "ANSWERED"
                )
                for task in history
            ):
                continue
            kinds = {fact["kind"] for fact in card["facts"]}
            gaps = int(len(card["name"].split()) < 2) * 4 + int(not card["organizations"]) * 3
            gaps += int("meeting_context" not in kinds) * 3 + int("role" not in kinds)
            gaps += int(not ({"notes", "note"} & kinds)) * 2
            confidence = 2 * bool(card["phones"] or card["emails"])
            confidence += any(identity["kind"] == "telegram_id" for identity in card["identities"])
            interaction = min(2, len(card["interactions"]))
            choices.append(
                (
                    -(gaps + confidence + interaction),
                    normalize_text(card["name"]),
                    card["id"],
                    card,
                    kind,
                    question,
                )
            )
        if not choices:
            if session_id:
                session.scalar(
                    self._query(ClarificationSession, owner).where(ClarificationSession.id == session_id)
                ).closed = 1
            return None
        _, _, _, card, kind, question = min(choices)
        if not session_id:
            game = ClarificationSession(owner_id=owner, limit=1, created_at=moment.isoformat())
            session.add(game)
            session.flush()
            session_id = game.id
        task = ClarificationTask(
            owner_id=owner,
            session_id=session_id,
            entity_id=card["id"],
            question_kind=kind,
            question=question,
            automatic=int(automatic),
            created_at=moment.isoformat(),
        )
        session.add(task)
        session.flush()
        return self._task(session, owner, task)

    def next_question(self, owner: int, session_id=None, entity_id=None, automatic=False):
        with self.db.session(owner) as session:
            self._profile(session, owner)
            return self._next_question(session, owner, session_id, entity_id, automatic)

    def task(self, owner: int, task_id: str):
        with self.db.session(owner) as session:
            task = session.scalar(
                self._query(ClarificationTask, owner).where(ClarificationTask.id == task_id)
            )
            return self._task(session, owner, task) if task else None

    @staticmethod
    def _extract(text: str, question_kind=None, category=None):
        facts = [{"kind": "notes", "value": text, "confidence": 1.0, "method": "MANUAL"}]
        uncertain = bool(
            re.search(r"кажется|вроде|наверно|помоему|приблиз|где-то|возможно", text, re.IGNORECASE)
        )

        def add(kind, value, confidence=1.0, method="MANUAL"):
            if value and (kind, value) not in {(fact["kind"], fact["value"]) for fact in facts}:
                facts.append({"kind": kind, "value": value, "confidence": confidence, "method": method})

        if category:
            add(question_kind or "relationship_context", CATEGORY_LABELS[category])
        for label, kind in (
            ("организация", "organization"),
            ("город", "city"),
            ("должность", "role"),
            ("регион", "region"),
            ("сфера", "industry"),
            ("имя", "name"),
        ):
            match = re.search(rf"(?:^|[;\n])\s*{label}\s*:\s*([^;\n]+)", text, re.IGNORECASE)
            if match:
                add(
                    kind,
                    match.group(1).strip(),
                    0.6 if uncertain else 1.0,
                    "INFERRED" if uncertain else "MANUAL",
                )
        context = re.search(r"познакомил\w*[^.!?]{0,100}?\b(?:на|в)\s+([^.!?]+)", text, re.IGNORECASE)
        if context:
            add(
                "meeting_context",
                context.group(1).strip(),
                0.6 if uncertain else 1.0,
                "INFERRED" if uncertain else "MANUAL",
            )
        years = re.findall(r"\b(?:19|20)\d{2}\b", text)
        if years and re.search(r"познаком|встреч|форум|мероприяти", text, re.IGNORECASE):
            add(
                "meeting_period",
                "–".join(dict.fromkeys(years)),
                0.5 if uncertain else 0.9,
                "INFERRED" if uncertain else "MANUAL",
            )
        if re.search(r"\bфонд[а-яё]*\b", text, re.IGNORECASE) and not any(
            fact["kind"] == "organization" for fact in facts
        ):
            add("possible_affiliation", "Возможная связь с фондом", 0.5, "INFERRED")
        if re.search(r"грант", text, re.IGNORECASE):
            add("topic", "Гранты", 0.7 if uncertain else 1.0, "MANUAL")
        plain_field = (
            len(text) < 100
            and len(text.split()) <= 8
            and not re.search(r"[.!?;\n,:]|познаком|работа[елют]|говор|встрет|обсужд", text, re.IGNORECASE)
            and not re.fullmatch(
                r"(?:из\s+)?(?:фонд[а-яё]*|компани[а-яё]*|организаци[а-яё]*|университет[а-яё]*|банк[а-яё]*)",
                text.strip(), re.IGNORECASE,
            )
        )
        if question_kind in {"organization", "role"} and not category and not uncertain and plain_field:
            add(question_kind, text)
        return facts

    def _answer_result(self, session, owner, row, duplicate=False):
        entity = self.contacts._entity(session, owner, row.entity_id)
        task = (
            session.scalar(self._query(ClarificationTask, owner).where(ClarificationTask.id == row.task_id))
            if row.task_id
            else None
        )
        return {
            "id": row.id,
            "entity_id": entity.id if entity else row.entity_id,
            "task_id": row.task_id,
            "text": row.text,
            "status": row.status,
            "created_at": row.created_at,
            "duplicate": duplicate,
            "session": self._session_summary(session, owner, task.session_id)
            if task and task.session_id
            else None,
            "progress": self._progress(session, owner),
        }

    def _new_answer(
        self, session, owner, entity, text, task=None, category=None, supersedes=None, ai=None, tags=None,
    ):
        answer_id = uid()
        moment = self._now().isoformat()
        source = self.contacts._source(session, owner, "Ваши дополнения", "manual")
        payload = text.encode("utf-8")
        batch = ImportBatch(
            owner_id=owner,
            source_id=source.id,
            filename="manual-tags.txt" if tags is not None else "manual-note.txt",
            file_hash=hashlib.sha256(payload).hexdigest(),
            original_bytes=payload,
            status="DONE",
            stats={"processed": 1, "manual": True},
            created_at=moment,
        )
        session.add(batch)
        session.flush()
        record = SourceRecord(
            owner_id=owner,
            source_id=source.id,
            batch_id=batch.id,
            source_key=f"manual:{answer_id}",
            raw={
                "text": text,
                "category": category,
                "task_id": task.id if task else None,
                "actor_telegram_id": owner,
                "created_at": moment,
                "ai_suggestion_confirmed": ai,
                **({"manual_tags": list(tags)} if tags is not None else {}),
            },
        )
        session.add(record)
        session.flush()
        facts = []
        observations = (
            [{"kind": "tags", "value": tag, "confidence": 1.0, "method": "MANUAL"} for tag in tags]
            if tags is not None
            else self._extract(text, task.question_kind if task else None, category)
        )
        if ai and tags is None:
            mapping = {"person_name": "name", "event_context": "meeting_context",
                       "affiliation": "possible_affiliation", "year": "meeting_period"}
            for item in ai["facts"]:
                if item["value"] is not None:
                    observations.append({"kind": mapping.get(item["kind"], item["kind"]),
                        "value": item["value"], "confidence": min(item["confidence"], 0.8),
                        "method": "INFERRED", "ai_evidence": item["evidence"]})
        for item in observations:
            fact = Fact(
                id=uid(),
                owner_id=owner,
                entity_id=entity.id,
                record_id=record.id,
                kind=item["kind"],
                value=item["value"],
                confidence=item["confidence"],
                method=item["method"],
                discovered_at=moment,
                evidence={
                    "source": source.label,
                    "record_id": record.id,
                    "actor_telegram_id": owner,
                    "answer_id": answer_id,
                    "uncertain": item["confidence"] < 1.0,
                    **({"origin": "ai_suggestion_user_confirmed", "quote": item["ai_evidence"],
                        "provider": ai["provider"], "model": ai["model"]} if "ai_evidence" in item else {}),
                },
            )
            session.add(fact)
            facts.append(_fields(fact))
        row = ClarificationAnswer(
            id=answer_id,
            owner_id=owner,
            task_id=task.id if task else None,
            entity_id=entity.id,
            record_id=record.id,
            text=text,
            facts=facts,
            supersedes_id=supersedes,
            created_at=moment,
        )
        session.add(row)
        if task:
            task.status, task.answer_text, task.completed_at = "ANSWERED", text, moment
        entity.revision += 1
        session.flush()
        self.contacts._index(session, owner, entity)
        result = self._answer_result(session, owner, row)
        return {**result, "tags": list(tags)} if tags is not None else result

    @staticmethod
    def _valid_text(text):
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("Напиши заметку от 1 до 4000 символов")
        return text

    @staticmethod
    def _valid_tags(text: str) -> list[str]:
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ValueError("Напиши теги от 1 до 2000 символов, разделяя их точкой с запятой или новой строкой")
        tags: list[str] = []
        for part in parse_tags(text):
            tag = part.lstrip("#").strip()
            if not tag or len(tag) > 80:
                raise ValueError("Каждый тег должен содержать от 1 до 80 символов")
            if tag not in tags:
                tags.append(tag)
        if not tags or len(tags) > 20:
            raise ValueError("Добавь от 1 до 20 тегов за один раз")
        return tags

    def _answer_tags(self, session, owner, answer) -> list[str] | None:
        record = session.scalar(self._query(SourceRecord, owner).where(SourceRecord.id == answer.record_id))
        tags = record.raw.get("manual_tags") if record else None
        return tags if isinstance(tags, list) and all(isinstance(tag, str) for tag in tags) else None

    @staticmethod
    def _is_unknown(text: str) -> bool:
        return text.casefold().strip(" \t\r\n.!?…") in {
            "не помню", "не знаю", "без понятия", "не могу вспомнить",
        }

    def answer(self, owner: int, task_id: str, text="", category=None):
        if category and category not in CATEGORY_LABELS:
            raise ValueError("Неизвестный вариант ответа")
        text = self._valid_text(text or CATEGORY_LABELS.get(category, ""))
        with self.db.session(owner) as session:
            task = session.scalar(
                self._query(ClarificationTask, owner).where(ClarificationTask.id == task_id)
            )
            if task is None:
                raise ValueError("Вопрос не найден")
            existing = session.scalar(
                self._query(ClarificationAnswer, owner).where(
                    ClarificationAnswer.task_id == task.id, ClarificationAnswer.status == "ACTIVE"
                )
            )
            if existing:
                return self._answer_result(session, owner, existing, duplicate=True)
            if task.status == "UNKNOWN" and self._is_unknown(text):
                return {**self._task(session, owner, task), "text": task.answer_text,
                        "duplicate": True, "progress": self._progress(session, owner)}
            if task.status != "PENDING":
                raise ValueError("Этот вопрос уже завершён. Открой новую карточку.")
            entity = self.contacts._entity(session, owner, task.entity_id)
            if entity is None:
                raise ValueError("Контакт не найден")
            if not category and self._is_unknown(text):
                task.status, task.answer_text = "UNKNOWN", text
                task.completed_at = self._now().isoformat()
                task.next_retry_at = (self._now() + timedelta(days=90)).isoformat()
                session.flush()
                return {**self._task(session, owner, task), "text": text,
                        "duplicate": False, "progress": self._progress(session, owner)}
            return self._new_answer(session, owner, entity, text, task, category)

    def preview_ai_note(self, owner: int, entity_id: str, text: str, *, consent: bool = False):
        from pcintel.llm import ProviderError

        text = self._valid_text(text)
        if not consent:
            raise ProviderError("consent_required")
        # Check tenancy before I/O; no retrieved data is included in the request.
        if self.contacts.card(owner, entity_id) is None:
            raise ValueError("Контакт не найден")
        manager = self.contacts.interpreter.manager
        extracted = manager.extract_facts(text, consent=True)
        provider = manager.last_used_config
        if provider is None:
            raise ProviderError("invalid_response")
        return {"entity_id": entity_id, "text": text, "facts": extracted.model_dump()["facts"],
                "provider": provider.provider, "model": provider.model}

    def confirm_ai_note(self, owner: int, preview: dict):
        from pcintel.llm import ExtractedNote, ProviderError

        text = self._valid_text(preview["text"])
        extracted = ExtractedNote.model_validate({"facts": preview["facts"]})
        for fact in extracted.facts:
            if (not fact.evidence or fact.evidence not in text
                    or (fact.value is not None and fact.value.casefold() not in fact.evidence.casefold())):
                raise ProviderError("invalid_response")
        ai = {"provider": preview["provider"], "model": preview["model"],
              "facts": extracted.model_dump()["facts"]}
        return self.save_note(owner, preview["entity_id"], text, ai=ai)

    def save_note(self, owner: int, entity_id: str, text: str, *, ai=None):
        text = self._valid_text(text)
        with self.db.session(owner) as session:
            entity = self.contacts._entity(session, owner, entity_id)
            if entity is None:
                raise ValueError("Контакт не найден")
            # Retried Telegram messages with unchanged text do not award/create again.
            matches = session.scalars(
                self._query(ClarificationAnswer, owner).where(
                    ClarificationAnswer.text == text,
                    ClarificationAnswer.status == "ACTIVE",
                )
            )
            for existing in matches:
                if self._answer_tags(session, owner, existing) is not None:
                    continue
                canonical = self.contacts._entity(session, owner, existing.entity_id)
                if canonical and canonical.id == entity.id:
                    return self._answer_result(session, owner, existing, duplicate=True)
            return self._new_answer(session, owner, entity, text, ai=ai)

    def save_tags(self, owner: int, entity_id: str, text: str):
        """Store explicit local labels with the same durable edit/undo history as notes."""
        tags = self._valid_tags(text)
        with self.db.session(owner) as session:
            entity = self.contacts._entity(session, owner, entity_id)
            if entity is None:
                raise ValueError("Контакт не найден")
            matches = session.scalars(self._query(ClarificationAnswer, owner).where(
                ClarificationAnswer.text == text, ClarificationAnswer.status == "ACTIVE",
            ))
            for existing in matches:
                existing_tags = self._answer_tags(session, owner, existing)
                if existing_tags is None:
                    continue
                canonical = self.contacts._entity(session, owner, existing.entity_id)
                if canonical and canonical.id == entity.id:
                    return {**self._answer_result(session, owner, existing, duplicate=True), "tags": existing_tags}
            return self._new_answer(session, owner, entity, text, tags=tags)

    def tag_notes(self, owner: int, entity_id: str):
        """Return active manual groups only; imported labels have no removal group."""
        with self.db.session(owner) as session:
            entity = self.contacts._entity(session, owner, entity_id)
            if entity is None:
                return []
            groups = []
            for answer in session.scalars(self._query(ClarificationAnswer, owner).where(
                ClarificationAnswer.status == "ACTIVE",
            ).order_by(ClarificationAnswer.created_at.desc(), ClarificationAnswer.id)):
                canonical = self.contacts._entity(session, owner, answer.entity_id)
                if canonical is None or canonical.id != entity.id:
                    continue
                tags = self._answer_tags(session, owner, answer)
                if tags is not None:
                    groups.append({"id": answer.id, "entity_id": entity.id, "text": answer.text, "tags": tags})
            return groups

    def remove_tags(self, owner: int, answer_id: str):
        """Remove this explicit group; unlike edit undo, never restore its predecessor."""
        with self.db.session(owner) as session:
            row = session.scalar(self._query(ClarificationAnswer, owner).where(ClarificationAnswer.id == answer_id))
            if row is None or self._answer_tags(session, owner, row) is None:
                raise ValueError("Группа тегов не найдена")
            entity = self.contacts._entity(session, owner, row.entity_id)
            if entity is None:
                raise ValueError("Контакт не найден")
            if row.status == "REMOVED":
                return {"entity_id": entity.id, "removed": True, "progress": self._progress(session, owner)}
            if row.status != "ACTIVE":
                raise ValueError("Эта группа тегов уже изменена. Открой актуальную версию.")
            session.execute(delete(Fact).where(
                Fact.owner_id == owner, Fact.record_id == row.record_id,
                Fact.kind == "tags", Fact.method == "MANUAL",
            ))
            row.status = "REMOVED"
            entity.revision += 1
            session.flush()
            self.contacts._index(session, owner, entity)
            return {"entity_id": entity.id, "removed": True, "progress": self._progress(session, owner)}

    def notes(self, owner: int, entity_id: str):
        with self.db.session(owner) as session:
            entity = self.contacts._entity(session, owner, entity_id)
            if entity is None:
                return []
            rows = []
            for row in session.scalars(
                self._query(ClarificationAnswer, owner).order_by(ClarificationAnswer.created_at.desc())
            ):
                canonical = self.contacts._entity(session, owner, row.entity_id)
                if canonical and canonical.id == entity.id:
                    rows.append(
                        {
                            "id": row.id,
                            "entity_id": entity.id,
                            "text": row.text,
                            "status": row.status,
                            "created_at": row.created_at,
                        }
                    )
            return rows

    def _retract(self, session, owner, answer):
        # Only observations created by this specific manual answer may be retracted.
        session.execute(delete(Fact).where(Fact.owner_id == owner, Fact.record_id == answer.record_id))

    def edit_answer(self, owner: int, answer_id: str, text: str):
        text = self._valid_text(text)
        with self.db.session(owner) as session:
            row = session.scalar(
                self._query(ClarificationAnswer, owner).where(ClarificationAnswer.id == answer_id)
            )
            if row is None:
                raise ValueError("Заметка не найдена")
            if row.status != "ACTIVE":
                raise ValueError("Заметка уже изменена. Открой её актуальную версию.")
            tags = self._valid_tags(text) if self._answer_tags(session, owner, row) is not None else None
            if row.text == text:
                result = self._answer_result(session, owner, row, duplicate=True)
                return {**result, "tags": tags} if tags is not None else result
            entity = self.contacts._entity(session, owner, row.entity_id)
            self._retract(session, owner, row)
            row.status = "SUPERSEDED"
            task = (
                session.scalar(
                    self._query(ClarificationTask, owner).where(ClarificationTask.id == row.task_id)
                )
                if row.task_id
                else None
            )
            return self._new_answer(session, owner, entity, text, task, supersedes=row.id, tags=tags)

    def undo_answer(self, owner: int, answer_id: str):
        with self.db.session(owner) as session:
            row = session.scalar(
                self._query(ClarificationAnswer, owner).where(ClarificationAnswer.id == answer_id)
            )
            if row is None:
                raise ValueError("Заметка не найдена")
            entity = self.contacts._entity(session, owner, row.entity_id)
            if row.status == "UNDONE":
                return {"entity_id": entity.id, "undone": True, "progress": self._progress(session, owner)}
            if row.status != "ACTIVE":
                raise ValueError("Эта версия уже изменена. Открой актуальную заметку.")
            self._retract(session, owner, row)
            row.status = "UNDONE"
            if row.supersedes_id:
                previous = session.scalar(
                    self._query(ClarificationAnswer, owner).where(ClarificationAnswer.id == row.supersedes_id)
                )
                if previous and previous.status == "SUPERSEDED":
                    previous.status = "ACTIVE"
                    if previous.task_id:
                        task = session.scalar(self._query(ClarificationTask, owner).where(
                            ClarificationTask.id == previous.task_id
                        ))
                        task.answer_text = previous.text
                    for item in previous.facts:
                        session.add(Fact(**{**item, "entity_id": entity.id}))
            elif row.task_id:
                task = session.scalar(
                    self._query(ClarificationTask, owner).where(ClarificationTask.id == row.task_id)
                )
                task.status, task.completed_at = "CANCELLED", self._now().isoformat()
                task.next_retry_at = (self._now() + timedelta(days=1)).isoformat()
            entity.revision += 1
            session.flush()
            self.contacts._index(session, owner, entity)
            return {"entity_id": entity.id, "undone": True, "progress": self._progress(session, owner)}

    def set_task_status(self, owner: int, task_id: str, status: str):
        if status not in {*STATUS_DELAY, "NEVER_ASK"}:
            raise ValueError("Неизвестное действие")
        with self.db.session(owner) as session:
            task = session.scalar(
                self._query(ClarificationTask, owner).where(ClarificationTask.id == task_id)
            )
            if task is None:
                raise ValueError("Вопрос не найден")
            if task.status == "PENDING":
                task.status, task.completed_at = status, self._now().isoformat()
                task.next_retry_at = (
                    (self._now() + timedelta(days=STATUS_DELAY[status])).isoformat()
                    if status in STATUS_DELAY
                    else None
                )
                session.flush()
            return {**self._task(session, owner, task), "progress": self._progress(session, owner)}

    def allow_contact(self, owner: int, entity_id: str):
        with self.db.session(owner) as session:
            entity = self.contacts._entity(session, owner, entity_id)
            if entity is None:
                raise ValueError("Контакт не найден")
            for task in session.scalars(
                self._query(ClarificationTask, owner).where(ClarificationTask.status == "NEVER_ASK")
            ):
                canonical = self.contacts._entity(session, owner, task.entity_id)
                if canonical and canonical.id == entity.id:
                    task.status, task.next_retry_at = "CANCELLED", None

    def _progress(self, session, owner):
        entities = list(session.scalars(self._query(Entity, owner).where(Entity.redirect_id.is_(None))))
        enriched = set()
        for row in session.scalars(
            self._query(ClarificationAnswer, owner).where(ClarificationAnswer.status == "ACTIVE")
        ):
            canonical = self.contacts._entity(session, owner, row.entity_id)
            if canonical:
                enriched.add(canonical.id)
        organizations = {
            fact.entity_id
            for fact in session.scalars(
                self._query(Fact, owner).where(Fact.kind.in_(["organization", "organization_name", "org"]))
            )
        }
        profile = self._profile(session, owner)
        achievements = (
            [
                {"key": key, "name": name, "threshold": threshold}
                for threshold, key, name in ACHIEVEMENTS
                if len(enriched) >= threshold
            ]
            if profile.gamification_enabled
            else []
        )
        return {
            "contacts": len(entities),
            "enriched": len(enriched),
            "organizations": len(organizations),
            "searchable": len(entities),
            "points": len(enriched),
            "achievements": achievements,
            "game_enabled": bool(profile.gamification_enabled),
        }

    def progress(self, owner: int):
        with self.db.session(owner) as session:
            return self._progress(session, owner)

    @staticmethod
    def _validate_timezone(value: str):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
            raise ValueError(
                "Выбери часовой пояс из списка или укажи его название, например Europe/Moscow"
            ) from exc

    def _preference(self, session, owner):
        self._profile(session, owner)
        return session.scalar(self._query(ReminderPreference, owner))

    def notification_settings(self, owner: int):
        with self.db.session(owner) as session:
            row = self._preference(session, owner)
            result = _fields(row)
            result.update(enabled=bool(row.enabled), blocked=bool(row.blocked))
            return result

    def configure_notifications(
        self, owner: int, frequency=None, time=None, timezone=None, enabled=None, confirm=False
    ):
        if frequency is not None and frequency not in FREQUENCIES:
            raise ValueError("Выбери частоту из предложенных вариантов")
        if time is not None and (
            not re.fullmatch(r"\d{2}:\d{2}", str(time))
            or not "08:00" <= time <= "21:00"
            or int(time[3:]) >= 60
        ):
            raise ValueError("Выбери время с 08:00 до 21:00 в формате ЧЧ:ММ")
        if timezone is not None:
            self._validate_timezone(timezone)
        with self.db.session(owner) as session:
            row = self._preference(session, owner)
            profile = self._profile(session, owner)
            for field, value in (("frequency", frequency), ("time", time), ("timezone", timezone)):
                if value is not None:
                    setattr(row, field, value)
            if enabled is True:
                if not (row.frequency and row.time and row.timezone):
                    raise ValueError("Сначала выбери частоту, время и часовой пояс")
                if not row.enabled and not confirm:
                    raise ValueError("Подтверди настройки, чтобы включить напоминания")
                row.enabled, row.blocked, row.paused_until = 1, 0, None
                row.consent_at = self._now().isoformat()
                profile.timezone = row.timezone
                profile.status = "ACTIVE"
                if session.scalar(self._query(SchedulerRegistration, owner)) is None:
                    session.add(SchedulerRegistration(owner_id=owner))
            elif enabled is False:
                row.enabled, row.next_run_at = 0, None
                session.execute(delete(SchedulerRegistration).where(SchedulerRegistration.owner_id == owner))
            row.updated_at = self._now().isoformat()
            result = _fields(row)
            result.update(enabled=bool(row.enabled), blocked=bool(row.blocked))
            return result

    def pause_notifications(self, owner: int, days=7):
        with self.db.session(owner) as session:
            row = self._preference(session, owner)
            row.paused_until = (self._now() + timedelta(days=max(1, min(365, int(days))))).isoformat()
            row.updated_at = self._now().isoformat()
            return _fields(row)

    def disable_notifications(self, owner: int):
        return self.configure_notifications(owner, enabled=False)

    def update_schedule(self, owner: int, next_run_at: datetime | str | None):
        value = _utc(next_run_at).isoformat() if isinstance(next_run_at, datetime) else next_run_at
        with self.db.session(owner) as session:
            self._preference(session, owner).next_run_at = value

    def _expire_automatic_questions(self, session, owner, profile):
        cutoff = (self._now() - timedelta(hours=24)).isoformat()
        for task in session.scalars(self._query(ClarificationTask, owner).where(
            ClarificationTask.automatic == 1, ClarificationTask.status == "PENDING",
            ClarificationTask.created_at < cutoff,
        )):
            task.status, task.completed_at = "SNOOZED", self._now().isoformat()
            task.next_retry_at = (self._now() + timedelta(days=7)).isoformat()
            if (profile.dialog.get("mode") == "clarify"
                    and profile.dialog.get("data", {}).get("task_id") == task.id):
                profile.dialog = {}
        session.flush()

    def claim_reminder(self, owner: int, slot_key: str, next_run_at=None):
        if not isinstance(slot_key, str) or not 1 <= len(slot_key) <= 100:
            raise ValueError("Некорректный период напоминания")
        with self.db.session(owner) as session:
            preference = self._preference(session, owner)
            profile = self._profile(session, owner)
            self._expire_automatic_questions(session, owner, profile)
            if (
                not preference.enabled
                or preference.blocked
                or profile.status != "ACTIVE"
                or preference.paused_until
                and preference.paused_until > self._now().isoformat()
                or profile.dialog.get("mode")
            ):
                return None
            if session.scalar(
                self._query(ReminderDelivery, owner).where(ReminderDelivery.slot_key == slot_key)
            ):
                return None
            cooldown = (self._now() - timedelta(hours=20)).isoformat()
            if session.scalar(self._query(ReminderDelivery, owner).where(ReminderDelivery.created_at > cooldown)):
                return None
            if session.scalar(
                self._query(ClarificationTask, owner).where(
                    ClarificationTask.status == "PENDING", ClarificationTask.automatic == 1,
                )
            ):
                return None
            task = self._next_question(session, owner, automatic=True)
            if task is None:
                return None
            delivery = ReminderDelivery(
                owner_id=owner, task_id=task["id"], slot_key=slot_key, created_at=self._now().isoformat()
            )
            session.add(delivery)
            if next_run_at is not None:
                preference.next_run_at = (
                    _utc(next_run_at).isoformat() if isinstance(next_run_at, datetime) else next_run_at
                )
            session.flush()
            return {"delivery_id": delivery.id, "owner_id": owner, "task": task}

    def reminder_delivery_ready(self, owner: int, delivery_id: str, task_id: str) -> bool:
        """A deleted source/contact cannot authorize an unsent, already rendered question."""
        with self.db.session(owner) as session:
            delivery = session.scalar(self._query(ReminderDelivery, owner).where(ReminderDelivery.id == delivery_id))
            task = session.scalar(self._query(ClarificationTask, owner).where(ClarificationTask.id == task_id))
            return bool(delivery and delivery.status == "CLAIMED" and delivery.task_id == task_id
                        and task and task.status == "PENDING")

    def finish_reminder(self, owner: int, delivery_id: str, status: str, error_code=None):
        if status not in {"SENT", "FAILED", "UNKNOWN", "BLOCKED"}:
            raise ValueError("Некорректный статус отправки")
        with self.db.session(owner) as session:
            row = session.scalar(
                self._query(ReminderDelivery, owner).where(ReminderDelivery.id == delivery_id)
            )
            if row is None:
                raise ValueError("Отправка не найдена")
            if row.status != "CLAIMED":
                return _fields(row)
            row.status, row.completed_at = status, self._now().isoformat()
            row.error_code = str(error_code)[:40] if error_code else None
            if status == "BLOCKED":
                preference = self._preference(session, owner)
                preference.enabled, preference.blocked, preference.next_run_at = 0, 1, None
                self._profile(session, owner).status = "BLOCKED"
                session.execute(delete(SchedulerRegistration).where(SchedulerRegistration.owner_id == owner))
            if status in {"FAILED", "BLOCKED", "UNKNOWN"} and row.task_id:
                task = session.scalar(
                    self._query(ClarificationTask, owner).where(ClarificationTask.id == row.task_id)
                )
                if task and task.status == "PENDING":
                    task.status = "SNOOZED" if status == "UNKNOWN" else "CANCELLED"
                    task.next_retry_at = (self._now() + timedelta(days=7 if status == "UNKNOWN" else 1)).isoformat()
            return _fields(row)

    def activate_reminder_dialog(self, owner: int, task_id: str) -> bool:
        with self.db.session(owner) as session:
            profile = self._profile(session, owner)
            task = session.scalar(
                self._query(ClarificationTask, owner).where(ClarificationTask.id == task_id)
            )
            if profile.dialog.get("mode") or task is None or task.status != "PENDING":
                return False
            canonical = self.contacts._entity(session, owner, task.entity_id)
            profile.dialog = {
                "mode": "clarify",
                "data": {"task_id": task.id, "entity_id": canonical.id, "session_id": task.session_id},
            }
            return True

    def achievement_board(self, owner: int, view="all"):
        from pcintel.achievements import AchievementService

        return AchievementService(self).board(owner, view)

    def refresh_achievements(self, owner: int):
        from pcintel.achievements import AchievementService

        return AchievementService(self).refresh(owner)

    def record_search_contacts(self, owner: int, entity_ids):
        from pcintel.achievements import AchievementService

        return AchievementService(self).record_search(owner, entity_ids)

    def claim_achievement_notifications(self, owner: int):
        from pcintel.achievements import AchievementService

        return AchievementService(self).claim_notifications(owner)
