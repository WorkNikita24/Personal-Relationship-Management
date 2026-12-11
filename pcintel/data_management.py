"""Owner-scoped, explicitly confirmed deletion of contact data and source evidence."""

import hashlib
import json
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, ClassVar

from sqlalchemy import delete, select, update

from pcintel.db import (
    CallbackToken,
    ClarificationAnswer,
    ClarificationSession,
    ClarificationTask,
    Entity,
    Fact,
    FileAnalysisJob,
    Identity,
    ImportBatch,
    Interaction,
    MergeCandidate,
    MergeHistory,
    ReminderDelivery,
    SearchAchievementEvent,
    Source,
    SourceBinding,
    SourceRecord,
    UserProfile,
    now,
)

if TYPE_CHECKING:
    from pcintel.service import ContactService


class DataManagementError(ValueError):
    MESSAGES: ClassVar = {
        "source_missing": "Источник не найден. Откройте список источников заново.",
        "stale_preview": "Данные изменились после просмотра. Проверьте новый список и подтвердите удаление заново.",
        "confirmation_expired": "Подтверждение недействительно или истекло. Откройте удаление заново.",
    }

    def __init__(self, code: str):
        self.code = code if code in self.MESSAGES else "confirmation_expired"
        super().__init__(self.MESSAGES[self.code])


class ContactDataManagement:
    def __init__(self, contacts: "ContactService"):
        self.contacts = contacts

    @staticmethod
    def _rows(session, model, owner):
        return list(session.scalars(select(model).where(model.owner_id == owner)))

    @staticmethod
    def _canonical(entities, key):
        seen = set()
        while key in entities and key not in seen:
            seen.add(key)
            destination = entities[key].redirect_id
            if destination is None:
                return key
            key = destination
        return key

    def _plan(self, session, owner, source_id=None):
        sources = self._rows(session, Source, owner)
        selected = [source for source in sources if source_id is None or source.id == source_id]
        if source_id is not None and not selected:
            raise DataManagementError("source_missing")
        source_ids = {source.id for source in selected}
        records = self._rows(session, SourceRecord, owner)
        selected_records = [record for record in records if record.source_id in source_ids]
        record_ids = {record.id for record in selected_records}
        all_batches = self._rows(session, ImportBatch, owner)
        batches = [batch for batch in all_batches if batch.source_id in source_ids]
        message_support: dict[str, list] = defaultdict(list)
        for batch in all_batches:
            if batch.source_id not in source_ids and batch.status == "DONE":
                for key in batch.stats.get("message_record_ids", []):
                    if isinstance(key, str):
                        message_support[key].append(batch)
        entities = {entity.id: entity for entity in self._rows(session, Entity, owner)}
        observations = {
            model: self._rows(session, model, owner)
            for model in (Identity, Fact, SourceBinding, Interaction, ClarificationAnswer)
        }
        touched, supported = set(), set()
        for rows in observations.values():
            for row in rows:
                canonical = self._canonical(entities, row.entity_id)
                selected_observation = row.record_id in record_ids or (
                    isinstance(row, SourceBinding) and row.source_id in source_ids)
                if selected_observation:
                    touched.add(canonical)
                if not selected_observation or row.record_id in message_support:
                    supported.add(canonical)
        if source_id is None:
            touched = {key for key, entity in entities.items() if entity.redirect_id is None}
        removed = touched - supported
        if source_id is None:
            removed = touched
        fingerprint = {
            "sources": sorted((source.id, source.label, source.kind) for source in selected),
            "records": sorted((record.id, record.source_key, record.batch_id) for record in selected_records),
            "batches": sorted((batch.id, batch.file_hash, batch.status) for batch in batches),
            "message_support": sorted((key, sorted(batch.id for batch in support))
                                      for key, support in message_support.items() if key in record_ids),
            "entities": sorted((key, entity.revision, entity.name, entity.category, entity.redirect_id or "")
                               for key, entity in entities.items()),
        }
        revision = hashlib.sha256(json.dumps(fingerprint, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return {
            "preview": {
                "scope": "all" if source_id is None else "source", "source_id": source_id,
                "label": "Все контакты" if source_id is None else selected[0].label,
                "contacts": len(touched), "deleted_contacts": len(removed),
                "preserved_contacts": len(touched - removed), "records": len(record_ids),
                "batches": len(batches), "sources": len(selected), "revision": revision,
            },
            "entities": entities, "source_ids": source_ids, "record_ids": record_ids,
            "records": records, "observations": observations, "touched": touched, "removed": removed,
            "message_support": message_support,
        }

    def list_sources(self, owner):
        with self.contacts.db.session(owner) as session:
            sources = self._rows(session, Source, owner)
            entities = {entity.id: entity for entity in self._rows(session, Entity, owner)}
            records = self._rows(session, SourceRecord, owner)
            record_sources = {record.id: record.source_id for record in records}
            all_batches = self._rows(session, ImportBatch, owner)
            batch_counts = Counter(batch.source_id for batch in all_batches)
            logical_records: dict[str, set[str]] = defaultdict(set)
            for key, source_id in record_sources.items():
                logical_records[source_id].add(key)
            for batch in all_batches:
                logical_records[batch.source_id].update(key for key in batch.stats.get("message_record_ids", [])
                                                       if isinstance(key, str) and key in record_sources)
            contacts_by_source: dict[str, set[str]] = defaultdict(set)
            for model in (Identity, Fact, SourceBinding, Interaction, ClarificationAnswer):
                for row in self._rows(session, model, owner):
                    source_id = row.source_id if isinstance(row, SourceBinding) else record_sources.get(row.record_id)
                    if source_id is not None:
                        contacts_by_source[source_id].add(self._canonical(entities, row.entity_id))
            result = []
            for source in sorted(sources, key=lambda item: (item.label.casefold(), item.id)):
                result.append({"id": source.id, "label": source.label, "kind": source.kind,
                               "contacts": len(contacts_by_source[source.id]), "records": len(logical_records[source.id]),
                               "batches": batch_counts[source.id]})
            return result

    def preview(self, owner, source_id=None):
        with self.contacts.db.session(owner) as session:
            return self._plan(session, owner, source_id)["preview"]

    def _confirmation(self, session, owner, source_id, expected_revision, confirmation_token):
        if confirmation_token is None:
            return
        action = "ui_clear_contacts_ok" if source_id is None else "ui_delete_source_ok"
        prefix, _, token_id = confirmation_token.partition(":")
        row = session.scalar(select(CallbackToken).where(CallbackToken.owner_id == owner, CallbackToken.id == token_id))
        if (not expected_revision or len(confirmation_token.encode()) > 64 or prefix != action or row is None
                or row.action != action or row.consumed or row.expires_at <= now()
                or not isinstance(row.payload, dict) or row.payload.get("source_id") != source_id
                or row.payload.get("revision") != expected_revision):
            raise DataManagementError("confirmation_expired")
        row.consumed = 1
        session.flush()

    def remove(self, owner, source_id=None, *, expected_revision=None, confirmation_token=None):
        with self.contacts.db.session(owner) as session:
            self._confirmation(session, owner, source_id, expected_revision, confirmation_token)
            try:
                plan = self._plan(session, owner, source_id)
            except DataManagementError:
                if expected_revision is not None or confirmation_token is not None:
                    raise
                return {"already_deleted": True, "deleted_contacts": 0, "preserved_contacts": 0,
                        "sources": 0, "records": 0, "batches": 0}
            if expected_revision is not None and expected_revision != plan["preview"]["revision"]:
                raise DataManagementError("stale_preview")
            cleanup_jobs = self._apply(session, owner, plan, clear_all=source_id is None)
            return {**plan["preview"], "already_deleted": False, "cleanup_jobs": cleanup_jobs}

    def _apply(self, session, owner, plan, *, clear_all):
        entities, touched, removed = plan["entities"], plan["touched"], plan["removed"]
        record_ids, source_ids = plan["record_ids"], plan["source_ids"]
        retained: dict[str, str] = {}
        for record in plan["records"]:
            support = plan["message_support"].get(record.id, [])
            if record.id in record_ids and support and record.source_key.startswith("telegram:chat:"):
                batch = min(support, key=lambda item: (item.original_bytes is None, item.created_at, item.id))
                record.source_id, record.batch_id = batch.source_id, batch.id
                retained[record.id] = batch.source_id
        if retained:
            # The immutable logical record stays singular and keeps its ID/raw.
            # Another retained export now supplies exactly the same message.
            labels = {source.id: source.label for source in self._rows(session, Source, owner)}
            for fact in plan["observations"][Fact]:
                if fact.record_id in retained:
                    fact.evidence = {**fact.evidence, "source": labels[retained[fact.record_id]]}
            record_ids = record_ids - retained.keys()
            session.flush()
        batch_ids = {row.id for row in self._rows(session, ImportBatch, owner) if row.source_id in source_ids}
        cleanup_jobs = []
        for job in self._rows(session, FileAnalysisJob, owner):
            refs = job.manifest.get("refs", [])
            affected = clear_all or job.batch_id in batch_ids or any(
                item.get("record_id") in record_ids for item in refs if isinstance(item, dict)
            )
            if affected:
                cleanup_jobs.append(job.id)
                claim = {key: job.manifest[key] for key in ("upload_claimed_at",) if key in job.manifest}
                job.status, job.results, job.manifest, job.selection = "CANCELED", [], claim, {}
                job.filename = "Удалённый источник"
                if job.batch_id in batch_ids:
                    job.batch_id = None
        session.flush()
        canonical = lambda key: self._canonical(entities, key)
        removed_entity_ids = {key for key in entities if canonical(key) in removed}

        # Snapshots contain names/row IDs. After deliberate source deletion they
        # must not remain as an undo path capable of recreating removed evidence.
        for history in self._rows(session, MergeHistory, owner):
            if clear_all or canonical(history.source_id) in touched or canonical(history.target_id) in touched:
                session.delete(history)
        if removed_entity_ids:
            session.execute(delete(SearchAchievementEvent).where(
                SearchAchievementEvent.owner_id == owner, SearchAchievementEvent.entity_id.in_(removed_entity_ids),
            ))
            session.execute(delete(MergeCandidate).where(
                MergeCandidate.owner_id == owner,
                (MergeCandidate.left_id.in_(removed_entity_ids)) | (MergeCandidate.right_id.in_(removed_entity_ids)),
            ))
        if clear_all:
            session.execute(delete(MergeCandidate).where(MergeCandidate.owner_id == owner))

        answers = plan["observations"][ClarificationAnswer]
        removed_answers = {answer.id for answer in answers
                           if answer.record_id in record_ids or answer.entity_id in removed_entity_ids}
        removed_tasks = {task.id for task in self._rows(session, ClarificationTask, owner)
                         if clear_all or task.entity_id in removed_entity_ids}
        if removed_answers:
            session.execute(update(ClarificationAnswer).where(
                ClarificationAnswer.owner_id == owner, ClarificationAnswer.supersedes_id.in_(removed_answers),
            ).values(supersedes_id=None))
            session.execute(delete(ClarificationAnswer).where(
                ClarificationAnswer.owner_id == owner, ClarificationAnswer.id.in_(removed_answers),
            ))
        answer_task_ids = {answer.task_id for answer in answers if answer.id in removed_answers and answer.task_id}
        for task in self._rows(session, ClarificationTask, owner):
            if canonical(task.entity_id) in touched:
                # Old questions may embed a deleted source's display name.
                task.question = "Уточнение контакта"
                if task.status == "PENDING":
                    task.status = "EXPIRED"
                if task.id in answer_task_ids:
                    task.answer_text = None
                    if task.status == "ANSWERED":
                        task.status = "EXPIRED"
        session.flush()
        if removed_tasks:
            # Retain delivery claims/cooldowns: clearing a contact must not make
            # an already sent/uncertain reminder eligible for a duplicate send.
            session.execute(update(ReminderDelivery).where(
                ReminderDelivery.owner_id == owner, ReminderDelivery.task_id.in_(removed_tasks),
            ).values(task_id=None))
            session.execute(update(ClarificationAnswer).where(
                ClarificationAnswer.owner_id == owner, ClarificationAnswer.task_id.in_(removed_tasks),
            ).values(task_id=None))
            session.execute(delete(ClarificationTask).where(
                ClarificationTask.owner_id == owner, ClarificationTask.id.in_(removed_tasks),
            ))
        if clear_all:
            session.execute(delete(ClarificationSession).where(ClarificationSession.owner_id == owner))

        session.execute(delete(SourceBinding).where(
            SourceBinding.owner_id == owner,
            (SourceBinding.record_id.in_(record_ids)) | (SourceBinding.source_id.in_(source_ids)),
        ))
        for model in (Interaction, Fact, Identity):
            session.execute(delete(model).where(model.owner_id == owner, model.record_id.in_(record_ids)))
        session.execute(delete(SourceRecord).where(SourceRecord.owner_id == owner, SourceRecord.id.in_(record_ids)))
        session.execute(delete(ImportBatch).where(ImportBatch.owner_id == owner, ImportBatch.source_id.in_(source_ids)))
        session.execute(delete(Source).where(Source.owner_id == owner, Source.id.in_(source_ids)))
        session.flush()
        if removed_entity_ids:
            session.execute(update(Entity).where(Entity.owner_id == owner, Entity.id.in_(removed_entity_ids)).values(redirect_id=None))
            session.execute(delete(Entity).where(Entity.owner_id == owner, Entity.id.in_(removed_entity_ids)))
        session.flush()

        for entity_id in touched - removed:
            entity = entities[entity_id]
            names = list(session.scalars(select(Fact.value).where(
                Fact.owner_id == owner, Fact.entity_id == entity_id, Fact.kind == "name",
                Fact.method.in_(("DIRECT", "MANUAL")),
            )))
            entity.name = max(names, key=lambda value: (len(value), value)) if names else "Без имени"
            remaining_records = {row.record_id for rows in plan["observations"].values() for row in rows
                                 if row.record_id not in record_ids and canonical(row.entity_id) == entity_id}
            group_only = []
            for record in plan["records"]:
                if record.id in remaining_records:
                    raw = record.raw
                    group_only.append(isinstance(raw, dict) and "chat" in raw and "message" in raw
                                      and raw["chat"].get("type") not in {"personal_chat", "private", "saved_messages"})
            entity.category = "DISCOVERED" if group_only and all(group_only) else "DIRECT"
            entity.revision += 1
            self.contacts._index(session, owner, entity)
            for redirect in entities.values():
                if redirect.redirect_id is not None and canonical(redirect.id) == entity_id:
                    redirect.name, redirect.category, redirect.search_text = entity.name, entity.category, ""
                    redirect.revision += 1
        # A late AI result or old pending callback must not restore cleared state.
        for profile in self._rows(session, UserProfile, owner):
            profile.dialog = {}
        session.execute(delete(CallbackToken).where(CallbackToken.owner_id == owner))
        return cleanup_jobs
