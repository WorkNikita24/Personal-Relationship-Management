"""One achievement registry, durable unlocks and owner-scoped real activity.

Definitions contain no user data. Metrics reuse existing sources, notes and merge
history. Only successful interactive search requires a new minimal event record.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from pcintel.db import (
    ClarificationAnswer,
    ClarificationSession,
    ClarificationTask,
    Entity,
    Fact,
    Identity,
    ImportBatch,
    Interaction,
    MergeHistory,
    SearchAchievementEvent,
    Source,
    SourceBinding,
    SourceRecord,
    UserAchievement,
)


@dataclass(frozen=True)
class AchievementDefinition:
    key: str
    name: str
    icon: str
    description: str
    metric: str
    target: int
    hidden: bool = False
    teaser: str = ""
    legacy_summary: bool = False


DEFINITIONS = (
    AchievementDefinition("first_step", "Первый шаг", "🥉", "Загрузи первую непустую базу контактов.", "successful_imports", 1),
    AchievementDefinition("contact_keeper", "Хранитель контактов", "📚", "Добавь 100 уникальных контактов в текущую базу.", "contacts", 100),
    AchievementDefinition("good_memory", "Хорошая память", "🧩", "Опиши своими заметками 10 разных знакомых; одни теги не считаются.", "described", 10),
    AchievementDefinition("encyclopedist", "Энциклопедист", "🧠", "Опиши своими заметками 100 разных знакомых.", "described", 100),
    AchievementDefinition("tracker", "Следопыт", "🔎", "Найди 10 разных контактов; повторные выдачи и объединённые дубли считаются один раз.", "found", 10),
    AchievementDefinition("archivist", "Архивариус", "🗂", "Импортируй три типа: VCF, CSV, Excel или Telegram. JSON, HTML и ZIP Telegram — один тип.", "source_types", 3),
    AchievementDefinition("match_master", "Мастер совпадений", "🔗", "Подтверди пять разных пар из очереди дублей с общим телефоном, email или Telegram ID; отменённые пары не считаются.", "confirmed_merges", 5),
    AchievementDefinition("five_session", "Пятёрочка", "🎮", "Заверши сеанс из пяти разных контактов с пятью сохранёнными ответами, без пропусков.", "five_sessions", 1),
    AchievementDefinition("world_citizen", "Гражданин мира", "🌍", "Добавь валидные телефонные номера из пяти стран или территорий нумерации; это не место жительства людей.", "numbering_regions", 5),
    # The three existing badge IDs remain part of this same registry. The old
    # progress API exposes their current-state projection for compatibility.
    AchievementDefinition("first", "Первые знакомства", "🌱", "Дополни пять разных карточек заметками или своими тегами.", "legacy_enriched", 5, legacy_summary=True),
    AchievementDefinition("memory", "Память о деталях", "🗒", "Дополни 25 разных карточек заметками или своими тегами.", "legacy_enriched", 25, legacy_summary=True),
    AchievementDefinition("keeper", "Хранитель связей", "🧭", "Дополни 100 разных карточек заметками или своими тегами.", "legacy_enriched", 100, legacy_summary=True),
    AchievementDefinition("first_annotation", "Первая история", "✍️", "Сохрани первую собственную заметку о знакомом.", "described", 1, True, "У каждого знакомства есть история."),
    AchievementDefinition("two_sources", "Две стороны знакомства", "🧵", "Собери сведения об одном человеке из двух разных источников.", "multi_source_people", 1, True, "Иногда две ниточки ведут к одному человеку."),
    AchievementDefinition("careful_editor", "Точность памяти", "✏️", "Исправь свою заметку и сохрани актуальную версию.", "edited_people", 1, True, "Детали иногда заслуживают второго взгляда."),
    AchievementDefinition("tag_curator", "Своя система", "🏷", "Добавь собственные теги трём разным людям.", "tagged_people", 3, True, "У хорошей коллекции появляется свой порядок."),
    AchievementDefinition("complete_identity", "Все нити связи", "🪢", "Собери у одного контакта валидный телефон, email и точный Telegram ID.", "complete_people", 1, True, "Разные способы связи помогают не потеряться."),
    AchievementDefinition("conversation_keeper", "Голос из прошлого", "💬", "Импортируй десять разных авторских сообщений с подтверждёнными ID отправителей.", "authored_messages", 10, True, "История общения хранит полезные подробности."),
    AchievementDefinition("old_friend", "Вернуться к знакомству", "🕰", "Добавь заметку о контакте не раньше чем через семь дней после его импорта.", "old_people_noted", 1, True, "Иногда полезно вернуться к старым знакомствам."),
    AchievementDefinition("out_of_shadows", "Из общего чата", "🪄", "Дополни заметкой участника общего чата, не выдавая его за личного знакомого.", "discovered_described", 1, True, "Некоторые люди появляются в твоей жизни неожиданно."),
)

LEGACY_ACHIEVEMENTS = tuple((item.target, item.key, item.name) for item in DEFINITIONS if item.legacy_summary)
PUBLIC_METRICS = {item.metric for item in DEFINITIONS if not item.hidden}


def _date(value):
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


class AchievementService:
    def __init__(self, engagement):
        self.engagement = engagement
        self.contacts = engagement.contacts
        self.db = engagement.db

    @staticmethod
    def _rows(session, model, owner):
        return list(session.scalars(select(model).where(model.owner_id == owner)))

    def _metrics(self, session, owner):
        entities = {row.id: row for row in self._rows(session, Entity, owner)}

        def canonical(key):
            seen = set()
            while key in entities and key not in seen:
                seen.add(key)
                row = entities[key]
                if row.redirect_id is None:
                    return row.id
                key = row.redirect_id
            return None

        people = {key for key, row in entities.items() if row.redirect_id is None and row.entity_type == "PERSON"}
        records = {row.id: row for row in self._rows(session, SourceRecord, owner)}
        sources = {row.id: row for row in self._rows(session, Source, owner)}
        batches = {row.id: row for row in self._rows(session, ImportBatch, owner)}
        source_roots = {key: key for key in sources}

        def source_root(key):
            while key in source_roots and source_roots[key] != key:
                key = source_roots[key]
            return key

        same_bytes: dict[str, str] = {}
        for batch in batches.values():
            other = same_bytes.setdefault(batch.file_hash, batch.source_id)
            source_roots[source_root(batch.source_id)] = source_root(other)
        identities = self._rows(session, Identity, owner)
        facts = self._rows(session, Fact, owner)
        interactions = self._rows(session, Interaction, owner)
        bindings = self._rows(session, SourceBinding, owner)
        answers = [row for row in self._rows(session, ClarificationAnswer, owner) if row.status == "ACTIVE"]
        enriched = {canonical(row.entity_id) for row in answers} & people
        notes = [row for row in answers if row.record_id in records and "manual_tags" not in records[row.record_id].raw
                 and row.text.strip()]
        described = {canonical(row.entity_id) for row in notes} & people
        linked_sources: dict[str, set[str]] = defaultdict(set)
        born: dict[str, datetime] = {}
        for row in [*identities, *facts, *interactions, *bindings]:
            key = canonical(row.entity_id)
            record = records.get(row.record_id)
            if key not in people or record is None:
                continue
            linked_sources[key].add(source_root(record.source_id))
            source, batch = sources.get(record.source_id), batches.get(record.batch_id)
            moment = _date(batch.created_at) if batch else None
            if source and source.kind != "manual" and moment and (key not in born or moment < born[key]):
                born[key] = moment
        successful = [row for row in batches.values() if row.status == "DONE" and row.source_id in sources
                      and sources[row.source_id].kind != "manual" and int(row.stats.get("processed", 0)) > 0]
        formats = {({"json": "telegram", "html": "telegram", "htm": "telegram", "zip": "telegram",
                     "vcard": "vcf"}.get(sources[row.source_id].kind, sources[row.source_id].kind)) for row in successful}
        regions = set()
        channels: dict[str, set[str]] = defaultdict(set)
        for row in identities:
            key = canonical(row.entity_id)
            if key not in people:
                continue
            if row.kind == "phone" and row.details.get("valid") and row.details.get("region"):
                regions.add(row.details["region"])
                channels[key].add("phone")
            elif row.kind in {"email", "telegram_id"}:
                channels[key].add(row.kind)
        edited = {canonical(row.entity_id) for row in notes if row.supersedes_id} & people
        tagged = {canonical(row.entity_id) for row in facts if row.kind == "tags" and row.method == "MANUAL"
                  and row.record_id in records and "manual_tags" in records[row.record_id].raw} & people
        old_noted = {canonical(row.entity_id) for row in notes if canonical(row.entity_id) in born
                     and (moment := _date(row.created_at)) is not None
                     and moment >= born[canonical(row.entity_id)] + timedelta(days=7)} & people
        messages = set()
        for row in interactions:
            data = row.data
            original = records.get(row.record_id)
            raw_message = original.raw.get("message", {}) if original else {}
            if (data.get("authored") is False or data.get("is_forwarded")
                    or any(raw_message.get(key) for key in ("forwarded_from", "forwarded_from_id", "forwarded", "saved_from"))
                    or data.get("type", "message") != "message" or not str(data.get("from_id", "")).startswith("user")
                    or not data.get("text") or not data.get("message_id")):
                continue
            messages.add((str(data.get("chat_id", "")), str(data["message_id"]), str(data["from_id"])))
        active_answer_tasks = {row.task_id for row in answers if row.task_id}
        tasks = self._rows(session, ClarificationTask, owner)
        completed_sessions = 0
        for game in self._rows(session, ClarificationSession, owner):
            answered = {canonical(task.entity_id) for task in tasks if task.session_id == game.id
                        and task.status == "ANSWERED" and task.id in active_answer_tasks} & people
            if game.limit == 5 and len(answered) == 5:
                completed_sessions += 1
        identity_by_id = {row.id: row for row in identities}
        merges = set()
        for history in self._rows(session, MergeHistory, owner):
            if history.undone or not history.snapshot.get("candidates"):
                continue
            moved_ids = set(history.snapshot.get("rows", {}).get("identities", []))
            left = {(row.kind, row.value) for key, row in identity_by_id.items() if key in moved_ids
                    and row.kind in {"phone", "email", "telegram_id"}}
            right = {(row.kind, row.value) for row in identities if row.id not in moved_ids
                     and canonical(row.entity_id) == canonical(history.target_id)
                     and row.kind in {"phone", "email", "telegram_id"}}
            if left & right:
                merges.add(tuple(sorted((history.source_id, history.target_id))))
        found = {canonical(row.entity_id) for row in self._rows(session, SearchAchievementEvent, owner)} & people
        return {
            "contacts": len(people), "legacy_enriched": len(enriched), "described": len(described),
            "successful_imports": len({row.file_hash for row in successful}), "source_types": len(formats),
            "numbering_regions": len(regions), "found": len(found), "confirmed_merges": len(merges),
            "five_sessions": completed_sessions, "multi_source_people": sum(len(value) >= 2 for value in linked_sources.values()),
            "edited_people": len(edited), "tagged_people": len(tagged),
            "complete_people": sum({"phone", "email", "telegram_id"} <= value for value in channels.values()),
            "authored_messages": len(messages), "old_people_noted": len(old_noted),
            "discovered_described": sum(entities[key].category == "DISCOVERED" for key in described),
        }

    @staticmethod
    def _item(definition, award, metrics):
        if definition.hidden and award is None:
            return {"key": definition.key, "name": "???", "icon": "❓", "description": definition.teaser,
                    "hidden": True, "unlocked": False, "unlocked_at": None}
        current = metrics[definition.metric]
        return {"key": definition.key, "name": definition.name, "icon": definition.icon,
                "description": definition.description, "condition": definition.description,
                "hidden": definition.hidden, "unlocked": award is not None,
                "unlocked_at": award.unlocked_at if award else None, "progress": min(current, definition.target),
                "target": definition.target, "percent": min(100, current * 100 // definition.target)}

    def _refresh(self, session, owner):
        metrics = self._metrics(session, owner)
        profile = self.engagement._profile(session, owner)
        awards = {row.definition_id: row for row in self._rows(session, UserAchievement, owner)}
        moment = self.engagement._now().isoformat()
        new = []
        for definition in DEFINITIONS:
            if definition.key not in awards and metrics[definition.metric] >= definition.target:
                row = UserAchievement(owner_id=owner, definition_id=definition.key, unlocked_at=moment,
                    status="UNLOCKED", progress=definition.target,
                    notification_claimed_at=None if profile.gamification_enabled else moment)
                session.add(row)
                awards[definition.key] = row
                new.append(self._item(definition, row, metrics))
        session.flush()
        return awards, metrics, new, bool(profile.gamification_enabled)

    def refresh(self, owner):
        with self.db.session(owner) as session:
            return self._refresh(session, owner)[2]

    def board(self, owner, view="all"):
        if view not in {"all", "earned", "hidden", "progress"}:
            raise ValueError("Неизвестный раздел достижений")
        with self.db.session(owner) as session:
            awards, metrics, _, enabled = self._refresh(session, owner)
            items = [self._item(definition, awards.get(definition.key), metrics) for definition in DEFINITIONS
                     if view == "all" or view == "earned" and definition.key in awards
                     or view == "hidden" and definition.hidden or view == "progress" and not definition.hidden]
            earned = sum(item.key in awards for item in DEFINITIONS)
            return {"earned": earned, "total": len(DEFINITIONS), "percent": earned * 100 // len(DEFINITIONS),
                    "items": items, "view": view, "game_enabled": enabled,
                    "metrics": {key: value for key, value in metrics.items() if key in PUBLIC_METRICS}}

    def record_search(self, owner, entity_ids):
        if isinstance(entity_ids, (str, bytes)):
            raise TypeError("Некорректный результат поиска")
        entity_ids = list(entity_ids)
        if len(entity_ids) > 100:
            raise ValueError("Слишком много результатов поиска")
        with self.db.session(owner) as session:
            known = {entity.id for row in self._rows(session, SearchAchievementEvent, owner)
                     if (entity := self.contacts._entity(session, owner, row.entity_id)) is not None}
            for entity_id in entity_ids:
                entity = self.contacts._entity(session, owner, entity_id)
                if entity is None:
                    raise ValueError("Контакт недоступен")
                if entity.id not in known:
                    session.add(SearchAchievementEvent(owner_id=owner, entity_id=entity.id))
                    known.add(entity.id)
            session.flush()
            return self._refresh(session, owner)[2]

    def claim_notifications(self, owner):
        with self.db.session(owner) as session:
            awards, metrics, _, enabled = self._refresh(session, owner)
            moment = self.engagement._now().isoformat()
            claimed = []
            for definition in DEFINITIONS:
                row = awards.get(definition.key)
                if row and row.notification_claimed_at is None:
                    row.notification_claimed_at = moment
                    if enabled:
                        claimed.append(self._item(definition, row, metrics))
            return claimed
