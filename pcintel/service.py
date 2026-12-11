"""Owner-scoped application rules. Parsers, metadata and matching are library dependencies."""

import base64
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

from rapidfuzz import fuzz
from rapidfuzz.distance import JaroWinkler
from sqlalchemy import delete, func, select, update

from pcintel.config import Settings
from pcintel.db import (
    CallbackToken,
    ClarificationAnswer,
    ClarificationSession,
    ClarificationTask,
    Database,
    Entity,
    Fact,
    FileAnalysisJob,
    Identity,
    ImportBatch,
    Interaction,
    MergeCandidate,
    MergeHistory,
    Owner,
    ReminderDelivery,
    ReminderPreference,
    SchedulerRegistration,
    SearchAchievementEvent,
    Source,
    SourceBinding,
    SourceRecord,
    UserAchievement,
    UserProfile,
    uid,
)
from pcintel.importers import parse_file
from pcintel.normalization import normalize_phone, normalize_text, phone_display
from pcintel.query import QueryInterpreter, SearchQuery, country_code, tokens


class ContactService:
    def __init__(self, db: Database, settings: Settings | None = None):
        self.db = db
        self.settings = settings or Settings()
        self.interpreter = QueryInterpreter(self.settings)
        self.llm_consent: set[int] = set()

    def set_llm(self, owner_id: int, enabled: bool):
        if enabled:
            if not (self.settings.llm_enabled and self.interpreter.manager.configured):
                raise ValueError("Внешний AI не настроен. Локальный поиск продолжает работать.")
            self.llm_consent.add(owner_id)
        else:
            self.llm_consent.discard(owner_id)
        with self.db.session(owner_id) as session:
            profile = session.scalar(self._query(UserProfile, owner_id))
            if profile is None:
                profile = UserProfile(owner_id=owner_id)
                session.add(profile)
            profile.llm_enabled = int(enabled)

    def _llm_opted_in(self, owner_id: int) -> bool:
        with self.db.session(owner_id) as session:
            profile = session.scalar(self._query(UserProfile, owner_id))
            return bool(profile and profile.llm_enabled)

    @staticmethod
    def _query(model, owner_id):
        return select(model).where(model.owner_id == owner_id)

    def _entity(self, session, owner_id, entity_id):
        seen = set()
        while entity_id and entity_id not in seen:
            seen.add(entity_id)
            row = session.scalar(self._query(Entity, owner_id).where(Entity.id == entity_id))
            if row is None or row.redirect_id is None:
                return row
            entity_id = row.redirect_id
        return None

    def import_file(
        self, owner_id: int, filename: str, data: bytes, default_region: str | None = None,
        *, progress_callback: Callable[[int, int], None] | None = None,
    ):
        if len(data) > self.settings.max_upload_bytes:
            raise ValueError("Файл превышает допустимый размер")
        label = PurePosixPath(filename.replace("\\", "/")).name[:200]
        if not label:
            raise ValueError("Не указано имя файла")
        kind = label.rsplit(".", 1)[-1].casefold()
        digest = hashlib.sha256(data).hexdigest()
        # Save failed batches as well. Parse first to avoid holding DB locks over untrusted I/O.
        try:
            records = parse_file(label, data)
        except ValueError as exc:
            with self.db.session(owner_id) as session:
                source = self._source(session, owner_id, label, kind)
                session.add(
                    ImportBatch(
                        owner_id=owner_id,
                        source_id=source.id,
                        filename=label,
                        file_hash=digest,
                        original_bytes=data,
                        status="FAILED",
                        stats={"errors": 1},
                        error=str(exc)[:500],
                    )
                )
            raise
        if progress_callback:
            progress_callback(0, len(records))
        with self.db.session(owner_id) as session:
            source = self._source(session, owner_id, label, kind)
            previous = session.scalar(
                self._query(ImportBatch, owner_id)
                .where(
                    ImportBatch.source_id == source.id,
                    ImportBatch.file_hash == digest,
                    ImportBatch.status == "DONE",
                )
                .limit(1)
            )
            stats: dict[str, Any] = {
                "batch_id": uid(),
                "processed": len(records),
                "created": 0,
                "matched": 0,
                "review": 0,
                "errors": int(getattr(records, "failed_count", 0)),
                "found": int(getattr(records, "total_count", len(records))),
                "warnings": list(getattr(records, "warnings", [])),
                "messages": sum(bool(record.interaction or record.raw.get("message")) for record in records),
                "stored_messages": 0,
                "raw_only": 0,
                "repeated": False,
                "skipped": 0,
            }
            batch = ImportBatch(
                id=stats["batch_id"],
                owner_id=owner_id,
                source_id=source.id,
                filename=label,
                file_hash=digest,
                original_bytes=None if previous else data,
                status="PROCESSING",
                stats={},
            )
            session.add(batch)
            session.flush()
            message_record_ids: set[str] = set()
            if previous is not None:
                stats.update(matched=len(records), repeated=True)
                message_record_ids.update(value for value in previous.stats.get("message_record_ids", [])
                                          if isinstance(value, str))
                if "message_record_ids" not in previous.stats:
                    # Backfill technical source support for a repeated file from
                    # before canonical Telegram records tracked every export.
                    for record in records:
                        if not record.source_key.startswith("telegram:chat:"):
                            continue
                        prior = session.scalar(self._query(SourceRecord, owner_id).where(
                            SourceRecord.source_key == self._record_version_key(record)))
                        if prior is not None:
                            message_record_ids.add(prior.id)
                            own = bool(record.interaction and str(record.interaction.get("from_id", "")) == "user" + str(owner_id))
                            if not getattr(record, "raw_only", False) and not own:
                                self._attach_message_source(session, owner_id, source, record, prior)
                if progress_callback:
                    progress_callback(len(records), len(records))
            else:
                for processed, record in enumerate(records, start=1):
                    own_message = bool(record.interaction and str(record.interaction.get("from_id", "")) == "user" + str(owner_id))
                    binding = session.scalar(
                        self._query(SourceBinding, owner_id).where(
                            SourceBinding.source_id == source.id,
                            SourceBinding.source_key == record.source_key,
                        )
                    )
                    version_key = self._record_version_key(record)
                    prior_raw = session.scalar(
                        self._query(SourceRecord, owner_id).where(
                            SourceRecord.source_key == version_key,
                            *((SourceRecord.source_id == source.id,) if not record.source_key.startswith("telegram:chat:") else ()),
                        )
                    )
                    if prior_raw is not None and (binding is not None or record.source_key.startswith("telegram:chat:")):
                        if record.source_key.startswith("telegram:chat:"):
                            message_record_ids.add(prior_raw.id)
                            if not getattr(record, "raw_only", False) and not own_message:
                                self._attach_message_source(session, owner_id, source, record, prior_raw, binding)
                        stats["matched"] += 1
                        if progress_callback:
                            progress_callback(processed, len(records))
                        continue
                    raw = SourceRecord(
                        owner_id=owner_id,
                        source_id=source.id,
                        batch_id=batch.id,
                        source_key=version_key,
                        raw=record.raw,
                    )
                    session.add(raw)
                    session.flush()
                    if record.source_key.startswith("telegram:chat:"):
                        message_record_ids.add(raw.id)
                    if record.interaction or record.raw.get("message"):
                        stats["stored_messages"] += 1
                    if getattr(record, "raw_only", False) or own_message:
                        stats["raw_only"] += 1
                        if progress_callback:
                            progress_callback(processed, len(records))
                        continue
                    ident = self._identities(record, default_region)
                    existing = self._matches(session, owner_id, ident)
                    if binding is not None:
                        bound = self._entity(session, owner_id, binding.entity_id)
                        if bound is not None and bound.id not in {item.id for item in existing}:
                            existing.append(bound)
                    safe = [
                        entity
                        for entity in existing
                        if not self._conflict(session, owner_id, entity, record, ident)
                    ]
                    # If multiple canonical people share an identifier, human review is mandatory.
                    if len(existing) == 1 and len(safe) == 1:
                        entity = safe[0]
                        stats["matched"] += 1
                        if len(record.name) > len(entity.name):
                            entity.name = record.name
                        if record.category == "DIRECT":
                            entity.category = "DIRECT"
                    else:
                        entity = Entity(
                            owner_id=owner_id, name=record.name or "Без имени", category=record.category
                        )
                        session.add(entity)
                        session.flush()
                        stats["created"] += 1
                        # Name similarity only creates a candidate; it never merges automatically.
                        if not existing and record.name:
                            for other in session.scalars(
                                self._query(Entity, owner_id).where(
                                    Entity.redirect_id.is_(None), Entity.id != entity.id
                                )
                            ):
                                new_words, old_words = tokens(record.name), tokens(other.name)
                                new_digits = {
                                    word for word in new_words if any(char.isdigit() for char in word)
                                }
                                old_digits = {
                                    word for word in old_words if any(char.isdigit() for char in word)
                                }
                                if (
                                    len(new_words) >= 2
                                    and len(old_words) >= 2
                                    and new_digits == old_digits
                                    and fuzz.token_sort_ratio(
                                        normalize_text(record.name), normalize_text(other.name)
                                    )
                                    >= 90
                                ):
                                    existing.append(other)
                        for other in existing:
                            left, right = sorted([entity.id, other.id])
                            if (
                                session.scalar(
                                    self._query(MergeCandidate, owner_id).where(
                                        MergeCandidate.left_id == left, MergeCandidate.right_id == right
                                    )
                                )
                                is None
                            ):
                                session.add(
                                    MergeCandidate(
                                        owner_id=owner_id,
                                        left_id=left,
                                        right_id=right,
                                        reason="Общий идентификатор или похожее имя; требуется проверка источников",
                                    )
                                )
                                stats["review"] += 1
                    if binding is None:
                        session.add(
                            SourceBinding(
                                owner_id=owner_id,
                                source_id=source.id,
                                source_key=record.source_key,
                                entity_id=entity.id,
                                record_id=raw.id,
                            )
                        )
                    else:
                        binding.entity_id = entity.id
                        binding.record_id = raw.id
                    for identity_kind, value, original, details in ident:
                        session.add(
                            Identity(
                                owner_id=owner_id,
                                entity_id=entity.id,
                                record_id=raw.id,
                                kind=identity_kind,
                                value=value,
                                raw=original,
                                details=details,
                            )
                        )
                    fact_values = dict(record.facts)
                    if record.name:
                        fact_values["name"] = [record.name]
                    for fact_kind, values in fact_values.items():
                        if isinstance(values, str):
                            values = [values]
                        for value in values:
                            if str(value).strip():
                                metadata = getattr(record, "fact_metadata", {}).get(fact_kind, {})
                                session.add(
                                    Fact(
                                        owner_id=owner_id,
                                        entity_id=entity.id,
                                        record_id=raw.id,
                                        kind=fact_kind,
                                        value=str(value),
                                        method=metadata.get("method", "DIRECT"),
                                        confidence=float(metadata.get("confidence", 1.0)),
                                        evidence={
                                            "record_id": raw.id,
                                            "source": label,
                                            "source_key": record.source_key,
                                            "field": fact_kind,
                                            **({"quote": metadata["quote"]} if metadata.get("quote") else {}),
                                        },
                                    )
                                )
                    for identity_kind, value, original, details in ident:
                        if identity_kind == "phone" and details.get("region"):
                            session.add(
                                Fact(
                                    owner_id=owner_id,
                                    entity_id=entity.id,
                                    record_id=raw.id,
                                    kind="phone_number_region",
                                    value=details["region"],
                                    method="DERIVED",
                                    confidence=1.0,
                                    evidence={
                                        "record_id": raw.id,
                                        "source": label,
                                        "phone": value,
                                        "method": "libphonenumber numbering metadata",
                                    },
                                )
                            )
                    if record.interaction:
                        session.add(
                            Interaction(
                                owner_id=owner_id,
                                entity_id=entity.id,
                                record_id=raw.id,
                                data=record.interaction,
                            )
                        )
                    entity.revision += 1
                    session.flush()
                    self._index(session, owner_id, entity)
                    if progress_callback:
                        progress_callback(processed, len(records))
            batch.status = "DONE"
            stats["message_record_ids"] = sorted(message_record_ids)
            batch.stats = dict(stats)
            return stats

    def _source(self, session, owner_id, label, kind):
        source = session.scalar(
            self._query(Source, owner_id).where(Source.label == label, Source.kind == kind)
        )
        if source is None:
            source = Source(owner_id=owner_id, label=label, kind=kind)
            session.add(source)
            session.flush()
        return source

    @staticmethod
    def _record_version_key(record):
        raw = ({key: record.raw[key] for key in ("chat", "message") if key in record.raw}
               if record.source_key.startswith("telegram:chat:") else record.raw)
        return record.source_key + ":v:" + hashlib.sha256(
            json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def _attach_message_source(self, session, owner_id, source, record, raw, binding=None):
        """Attach another export to an existing logical message without copying it."""
        if binding is None:
            binding = session.scalar(self._query(SourceBinding, owner_id).where(
                SourceBinding.source_id == source.id, SourceBinding.source_key == record.source_key))
        if binding is not None:
            entity = self._entity(session, owner_id, binding.entity_id)
            if entity is not None and binding.record_id != raw.id:
                binding.record_id = raw.id
                entity.revision += 1
            return
        entity_ids = list(session.scalars(self._query(Identity, owner_id).where(Identity.record_id == raw.id)
                                        .with_only_columns(Identity.entity_id)))
        entity_ids += list(session.scalars(self._query(SourceBinding, owner_id).where(SourceBinding.record_id == raw.id)
                                          .with_only_columns(SourceBinding.entity_id)))
        candidates = {entity.id: entity for key in entity_ids if (entity := self._entity(session, owner_id, key)) is not None}
        if len(candidates) == 1:
            entity = next(iter(candidates.values()))
            session.add(SourceBinding(owner_id=owner_id, source_id=source.id, source_key=record.source_key,
                                      entity_id=entity.id, record_id=raw.id))
            entity.revision += 1
            session.flush()

    def _identities(self, record, default_region):
        result = []
        for raw in record.phones:
            details = normalize_phone(raw, default_region, international_digits=record.phone_international_digits)
            result.append(
                ("phone" if details["valid"] else "phone_raw", details.get("e164") or raw, raw, details)
            )
        for raw in record.emails:
            if "@" in raw:
                result.append(("email", raw.strip().casefold(), raw, {}))
        for raw in record.telegram_ids:
            if str(raw).isdigit():
                result.append(("telegram_id", str(raw), str(raw), {}))
        for raw in record.usernames:
            result.append(("telegram_username", raw.lstrip("@").casefold(), raw, {}))
        return result

    def _matches(self, session, owner_id, ident):
        found = {}
        for kind, value, _, _ in ident:
            # Usernames are mutable, national/invalid numbers are ambiguous.
            if kind not in ("phone", "email", "telegram_id"):
                continue
            for match in session.scalars(
                self._query(Identity, owner_id).where(Identity.kind == kind, Identity.value == value)
            ):
                entity = self._entity(session, owner_id, match.entity_id)
                if entity is not None:
                    found[entity.id] = entity
        return list(found.values())

    def _conflict(self, session, owner_id, entity, record, ident):
        old = list(session.scalars(self._query(Identity, owner_id).where(Identity.entity_id == entity.id)))
        old_tg = {i.value for i in old if i.kind == "telegram_id"}
        new_tg = {value for kind, value, _, _ in ident if kind == "telegram_id"}
        if old_tg and new_tg and old_tg.isdisjoint(new_tg):
            return True
        if old_tg & new_tg:
            return False
        aliases = [entity.name] + list(
            session.scalars(
                select(Fact.value).where(
                    Fact.owner_id == owner_id, Fact.entity_id == entity.id, Fact.kind == "name"
                )
            )
        )
        # Shared office numbers must not merge people whose surnames disagree.
        new_words = tokens(record.name)

        def compatible(name):
            old_words = tokens(name)
            if not old_words or not new_words:
                return True
            shorter, longer = sorted([new_words, old_words], key=len)
            return all(
                any(
                    word == candidate
                    or (len(word) == 1 and candidate.startswith(word))
                    or (len(candidate) == 1 and word.startswith(candidate))
                    or (min(len(word), len(candidate)) >= 4 and fuzz.ratio(word, candidate) >= 80)
                    for candidate in longer
                )
                for word in shorter
            )

        if new_words:
            return not any(compatible(name) for name in aliases)
        return False

    def _index(self, session, owner_id, entity):
        values = list(
            session.scalars(select(Fact.value).where(Fact.owner_id == owner_id, Fact.entity_id == entity.id))
        )
        values += list(
            session.scalars(
                select(Identity.value).where(Identity.owner_id == owner_id, Identity.entity_id == entity.id)
            )
        )
        for interaction in session.scalars(
            self._query(Interaction, owner_id).where(Interaction.entity_id == entity.id)
        ):
            if interaction.data.get("authored", True):
                values.append(str(interaction.data.get("text", "")))
        entity.search_text = " ".join(tokens(" ".join(values)))

    def _cards(self, session, owner_id, entities):
        entities = list(entities)
        ids = [entity.id for entity in entities]
        if not ids:
            return []
        identities = defaultdict(list)
        facts = defaultdict(list)
        interactions = defaultdict(list)
        for row in session.scalars(self._query(Identity, owner_id).where(Identity.entity_id.in_(ids))):
            identities[row.entity_id].append(row)
        for row in session.scalars(self._query(Fact, owner_id).where(Fact.entity_id.in_(ids))):
            facts[row.entity_id].append(row)
        for row in session.scalars(self._query(Interaction, owner_id).where(Interaction.entity_id.in_(ids))):
            interactions[row.entity_id].append({**row.data, "record_id": row.record_id})
        source_labels = dict(
            session.execute(select(Source.id, Source.label).where(Source.owner_id == owner_id)).all()
        )
        sources = defaultdict(set)
        for row in session.scalars(
            self._query(SourceBinding, owner_id).where(SourceBinding.entity_id.in_(ids))
        ):
            sources[row.entity_id].add(source_labels[row.source_id])
        record_ids = {identity.record_id for values in identities.values() for identity in values}
        origin_records = {row.id: row for row in session.scalars(
            self._query(SourceRecord, owner_id).where(SourceRecord.id.in_(record_ids))
        )}
        for entity_id, values in identities.items():
            for identity in values:
                if identity.record_id in origin_records:
                    sources[entity_id].add(source_labels[origin_records[identity.record_id].source_id])
        for entity_id, values in facts.items():
            for fact in values:
                if fact.evidence.get("source"):
                    sources[entity_id].add(fact.evidence["source"])

        def displayed_phone(identity):
            raw, details = identity.raw, identity.details or {}
            origin = origin_records.get(identity.record_id)
            if origin and origin.source_key.startswith("telegram:contact:"):
                source_phone = origin.raw.get("phone_number") or origin.raw.get("phone")
                if isinstance(source_phone, (str, int)) and not isinstance(source_phone, bool):
                    raw = str(source_phone)
                    details = {**details, "international_digits": True}
            return phone_display(raw, details)

        phone_values = {identity.id: displayed_phone(identity) for values in identities.values()
                        for identity in values if identity.kind in ("phone", "phone_raw")}
        unverified = {key for key, value in phone_values.items() if not normalize_phone(value)["valid"]}
        return [
            {
                "id": e.id,
                "name": e.name,
                "entity_type": e.entity_type,
                "category": e.category,
                "phones": sorted({phone_values[i.id] for i in identities[e.id] if i.id in phone_values}),
                "unverified_phones": sorted({phone_values[i.id] for i in identities[e.id] if i.id in unverified}),
                "emails": sorted({i.value for i in identities[e.id] if i.kind == "email"}),
                "telegram_usernames": sorted({"@" + i.value.lstrip("@") for i in identities[e.id]
                    if i.kind == "telegram_username"}),
                "telegram_ids": sorted({i.value for i in identities[e.id] if i.kind == "telegram_id"}),
                "tags": sorted({f.value for f in facts[e.id] if f.kind == "tags"}),
                "source_tags": sorted({f.value for f in facts[e.id] if f.kind == "tags" and f.method != "MANUAL"}),
                "manual_tags": sorted({f.value for f in facts[e.id] if f.kind == "tags" and f.method == "MANUAL"}),
                "identities": [
                    {
                        "kind": i.kind,
                        "value": i.value,
                        "raw": i.raw,
                        "details": i.details,
                        "record_id": i.record_id,
                    }
                    for i in identities[e.id]
                ],
                "organizations": sorted(
                    {f.value for f in facts[e.id] if f.kind in ("organization", "organization_name", "org")}
                ),
                "facts": [
                    {
                        "kind": f.kind,
                        "value": f.value,
                        "evidence": f.evidence,
                        "confidence": f.confidence,
                        "method": f.method,
                        "source": f.evidence.get("source", ""),
                        "discovered_at": f.discovered_at,
                    }
                    for f in facts[e.id]
                ],
                "sources": sorted(sources[e.id]),
                "reasons": [],
                "interactions": interactions[e.id],
            }
            for e in entities
        ]

    def card(self, owner_id: int, entity_id: str):
        with self.db.session(owner_id) as session:
            entity = self._entity(session, owner_id, entity_id)
            return self._cards(session, owner_id, [entity])[0] if entity else None

    def evidence(self, owner_id: int, record_id: str):
        with self.db.session(owner_id) as session:
            record = session.scalar(self._query(SourceRecord, owner_id).where(SourceRecord.id == record_id))
            return {"id": record.id, "source_key": record.source_key, "raw": record.raw} if record else None

    def search_with_notice(self, owner_id: int, query: str, offset=0, limit=5):
        results = self.search(owner_id, query, offset=offset, limit=limit)
        return {"results": results, "notice": self.interpreter.last_error}

    def search(self, owner_id: int, query: str | SearchQuery, offset=0, limit=5):
        parsed = (
            query
            if isinstance(query, SearchQuery)
            else self.interpreter.interpret(query, consent=self._llm_opted_in(owner_id))
        )
        if not any(parsed.model_dump().values()):
            return []
        offset, limit = max(0, int(offset)), max(1, min(20, int(limit)))
        with self.db.session(owner_id) as session:
            statement = self._query(Entity, owner_id).where(Entity.redirect_id.is_(None))
            # PG FTS orders lexical candidates; library fuzzy scoring retains misspellings.
            if self.db.engine.dialect.name == "postgresql" and parsed.keywords:
                vector = func.to_tsvector("simple", Entity.search_text)
                tsquery = func.plainto_tsquery("simple", " ".join(tokens(" ".join(parsed.keywords))))
                statement = statement.order_by(func.ts_rank_cd(vector, tsquery).desc(), Entity.id)
            else:
                statement = statement.order_by(Entity.id)
            cards = self._cards(session, owner_id, session.scalars(statement))
            ranked = []
            for card in cards:
                match = self._score(card, parsed)
                if match is not None:
                    score, reasons = match
                    card["reasons"] = reasons
                    ranked.append((score, normalize_text(card["name"]), card["id"], card))
            ranked.sort(key=lambda item: (-item[0], item[1], item[2]))
            return [item[3] for item in ranked[offset : offset + limit]]

    def _score(self, card, query):
        by_kind = defaultdict(list)
        for fact in card["facts"]:
            by_kind[fact["kind"]].append(fact["value"])
        score, reasons = 0.0, []
        filters = {
            "name": query.name,
            "organization": query.organization_name,
            "role": query.role,
            "city": query.city,
            "region": query.region,
            "phone_number_region": query.phone_number_region,
        }
        filters.update(query.required_filters)
        for kind, value in filters.items():
            if not value:
                continue
            if kind == "has_phone":
                if bool(card["phones"]) != (value.casefold() == "true"):
                    return None
                reasons.append("Телефон указан в источнике")
                score += 5
                continue
            if kind not in {
                "name",
                "organization",
                "organization_name",
                "role",
                "city",
                "region",
                "phone_number_region",
                "country",
            }:
                return None
            candidates = by_kind[kind]
            if kind == "name":
                candidates = [card["name"]] + candidates
            if kind in ("organization", "organization_name"):
                candidates = card["organizations"]
            if kind == "country":
                matches = any(country_code(candidate) == country_code(value) for candidate in candidates)
            else:
                matches = any(self._term_match(value, candidate) for candidate in candidates)
            if not matches:
                return None
            score += 12
            reasons.append(f"{kind}: {value} (поле источника)")
        if query.entity_type and query.entity_type.upper() != card["entity_type"]:
            return None
        if query.country:
            explicit = by_kind["country"]
            numbering = by_kind["phone_number_region"]
            wanted = country_code(query.country)
            explicit_codes = [country_code(value) for value in explicit]
            if wanted not in explicit_codes + numbering:
                return None
            reasons.append(
                "Страна в источнике: " + query.country
                if wanted in explicit_codes
                else "Регион нумерации телефона: " + query.country + "; местонахождение человека неизвестно"
            )
            score += 10
        if query.organization_type:
            if any(self._term_match(query.organization_type, org) for org in card["organizations"]):
                score += 20
                reasons.append("Организация указана в источнике")
            elif any(self._term_match(query.organization_type, fact["value"]) for fact in card["facts"]):
                score += 4
                reasons.append("Упоминание в источнике; принадлежность к организации не подтверждена")
            elif any(
                self._term_match(query.organization_type, str(item.get("text", "")))
                for item in card["interactions"] if item.get("authored", True)
            ):
                score += 2
                reasons.append("Упоминание в сообщении; принадлежность к организации не подтверждена")
            else:
                return None
        for term in query.keywords + query.topics:
            digits = re.sub(r"\D", "", term)
            if len(digits) >= 7:
                phone_values = card["phones"] + [item["raw"] for item in card["identities"] if item["kind"] in ("phone", "phone_raw")]
                if not any(digits in re.sub(r"\D", "", phone) for phone in phone_values):
                    return None
                score += 40
                reasons.append("Совпадение телефона")
                continue
            if self._term_match(term, card["name"]) or any(
                self._term_match(term, name) for name in by_kind["name"]
            ):
                score += 18
                reasons.append("Совпадение имени: " + term)
            elif any(self._term_match(term, value) for value in card["organizations"]):
                score += 12
                reasons.append("Организация: " + term)
            elif any(self._term_match(term, fact["value"]) for fact in card["facts"]):
                score += 6
                reasons.append("Поле источника: " + term)
            elif any(self._term_match(term, str(item.get("text", ""))) for item in card["interactions"] if item.get("authored", True)):
                score += 4
                reasons.append("Текст сообщения автора: " + term)
            elif any(self._term_match(term.lstrip("@"), i["value"]) for i in card["identities"]):
                score += 10
                reasons.append("Идентификатор: " + term)
            else:
                return None
        for key, value in query.preferred_filters.items():
            if any(self._term_match(value, candidate) for candidate in by_kind[key]):
                score += 2
        if query.time_range:
            start = query.time_range.get("start", "")
            end = query.time_range.get("end", "9999")
            if not any(start <= str(item.get("date", "")) <= end for item in card["interactions"]):
                return None
        return score, reasons

    @staticmethod
    def _term_match(term, content):
        needles, haystack = tokens(str(term)), tokens(str(content))
        if not needles:
            return False
        return all(
            any(
                needle == word
                or (len(needle) == 1 and word.startswith(needle))
                or (
                    not any(char.isdigit() for char in needle + word)
                    and len(needle) >= 4
                    and len(word) >= 4
                    and (
                        fuzz.ratio(needle, word) >= 85
                        or JaroWinkler.normalized_similarity(needle, word) >= 0.92
                    )
                )
                for word in haystack
            )
            for needle in needles
        )

    def stats(self, owner_id: int):
        models: dict[str, Any] = {
            "entities": Entity,
            "records": SourceRecord,
            "facts": Fact,
            "batches": ImportBatch,
            "candidates": MergeCandidate,
            "interactions": Interaction,
            "sources": Source,
        }
        with self.db.session(owner_id) as session:
            result = {}
            for name, model in models.items():
                stmt = select(func.count()).select_from(model).where(model.owner_id == owner_id)
                if model is Entity:
                    stmt = stmt.where(Entity.redirect_id.is_(None))
                if model is MergeCandidate:
                    stmt = stmt.where(MergeCandidate.status == "PENDING")
                result[name] = session.scalar(stmt)
            return result

    def import_history(self, owner_id: int) -> list[dict]:
        """Small owner-scoped UI summary, excluding raw originals and export blobs."""
        with self.db.session(owner_id) as session:
            batches = session.scalars(
                self._query(ImportBatch, owner_id)
                .order_by(ImportBatch.created_at.desc(), ImportBatch.id.desc()).limit(20)
            )
            return [
                {"id": batch.id, "filename": batch.filename, "status": batch.status,
                 "stats": batch.stats, "created_at": batch.created_at}
                for batch in batches
            ]

    def import_summary(self, owner_id: int, batch_id: str):
        with self.db.session(owner_id) as session:
            batch = session.scalar(self._query(ImportBatch, owner_id).where(ImportBatch.id == batch_id))
            if batch is None:
                raise ValueError("Импорт недоступен")
            return {"id": batch.id, "filename": batch.filename, "status": batch.status, "stats": batch.stats}

    def export_json(self, owner_id: int) -> bytes:
        with self.db.session(owner_id) as session:
            cards = self._cards(
                session,
                owner_id,
                session.scalars(self._query(Entity, owner_id).where(Entity.redirect_id.is_(None))),
            )
            records = [
                {"id": row.id, "source_key": row.source_key, "raw": row.raw, "batch_id": row.batch_id}
                for row in session.scalars(self._query(SourceRecord, owner_id))
            ]
            batches = [
                {
                    "id": row.id,
                    "filename": row.filename,
                    "status": row.status,
                    "stats": row.stats,
                    "error": row.error,
                    "created_at": row.created_at,
                    "original_base64": base64.b64encode(row.original_bytes).decode("ascii")
                    if row.original_bytes
                    else None,
                }
                for row in session.scalars(self._query(ImportBatch, owner_id))
            ]
            return json.dumps(
                {
                    "schema_version": 2,
                    "owner_id": owner_id,
                    "entities": cards,
                    "source_records": records,
                    "batches": batches,
                    "engagement": {
                        model.__tablename__: [
                            {column.name: getattr(row, column.name) for column in model.__table__.columns}
                            for row in session.scalars(self._query(model, owner_id))
                        ]
                        for model in (UserProfile, ReminderPreference, ClarificationSession,
                                      ClarificationTask, ClarificationAnswer, ReminderDelivery, FileAnalysisJob,
                                      UserAchievement, SearchAchievementEvent)
                    },
                },
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")

    def duplicates(self, owner_id: int):
        with self.db.session(owner_id) as session:
            return [
                {"id": row.id, "left_id": row.left_id, "right_id": row.right_id, "reason": row.reason}
                for row in session.scalars(
                    self._query(MergeCandidate, owner_id).where(MergeCandidate.status == "PENDING").limit(20)
                )
            ]

    def keep_separate(self, owner_id: int, candidate_id: str):
        with self.db.session(owner_id) as session:
            row = session.scalar(
                self._query(MergeCandidate, owner_id).where(MergeCandidate.id == candidate_id)
            )
            if row is None:
                raise ValueError("Пара не найдена")
            row.status = "SEPARATE"

    def merge(self, owner_id: int, left_id: str, right_id: str):
        with self.db.session(owner_id) as session:
            target, source = (
                self._entity(session, owner_id, left_id),
                self._entity(session, owner_id, right_id),
            )
            if not target or not source or source.id == target.id:
                raise ValueError("Контакты не найдены или уже объединены")
            snapshot = {
                "source_name": source.name,
                "target_name": target.name,
                "source_category": source.category,
                "target_category": target.category,
                "rows": {},
                "redirects": [],
                "candidates": [],
            }
            for model in (Identity, Fact, SourceBinding, Interaction):
                rows = list(session.scalars(self._query(model, owner_id).where(model.entity_id == source.id)))
                snapshot["rows"][model.__tablename__] = [row.id for row in rows]
                for row in rows:
                    row.entity_id = target.id
            for redirect in session.scalars(
                self._query(Entity, owner_id).where(Entity.redirect_id == source.id)
            ):
                snapshot["redirects"].append(redirect.id)
                redirect.redirect_id = target.id
            source.redirect_id = target.id
            if len(source.name) > len(target.name):
                target.name = source.name
            if source.category == "DIRECT":
                target.category = "DIRECT"
            target.revision += 1
            snapshot["revision"] = target.revision
            for candidate in session.scalars(
                self._query(MergeCandidate, owner_id).where(
                    (MergeCandidate.left_id.in_([source.id, target.id]))
                    & (MergeCandidate.right_id.in_([source.id, target.id]))
                )
            ):
                snapshot["candidates"].append({"id": candidate.id, "status": candidate.status})
                candidate.status = "MERGED"
            history = MergeHistory(
                owner_id=owner_id, source_id=source.id, target_id=target.id, snapshot=snapshot
            )
            session.add(history)
            session.flush()
            self._index(session, owner_id, target)
            return history.id

    def undo_merge(self, owner_id: int, merge_id: str):
        with self.db.session(owner_id) as session:
            history = session.scalar(self._query(MergeHistory, owner_id).where(MergeHistory.id == merge_id))
            if not history or history.undone:
                raise ValueError("Объединение не найдено или уже отменено")
            source = session.scalar(self._query(Entity, owner_id).where(Entity.id == history.source_id))
            target = self._entity(session, owner_id, history.target_id)
            if (
                target is None
                or target.id != history.target_id
                or target.revision != history.snapshot["revision"]
            ):
                raise ValueError(
                    "После объединения контакт изменился. Автоматическая отмена требует ручной проверки источников."
                )
            for model in (Identity, Fact, SourceBinding, Interaction):
                ids = history.snapshot["rows"][model.__tablename__]
                if ids:
                    session.execute(
                        update(model)
                        .where(model.owner_id == owner_id, model.id.in_(ids))
                        .values(entity_id=source.id)
                    )
            for redirect_id in history.snapshot["redirects"]:
                session.execute(
                    update(Entity)
                    .where(Entity.owner_id == owner_id, Entity.id == redirect_id)
                    .values(redirect_id=source.id)
                )
            source.redirect_id = None
            source.name = history.snapshot["source_name"]
            target.name = history.snapshot["target_name"]
            source.category = history.snapshot["source_category"]
            target.category = history.snapshot["target_category"]
            source.revision += 1
            target.revision += 1
            history.undone = 1
            for candidate in history.snapshot.get("candidates", []):
                session.execute(
                    update(MergeCandidate)
                    .where(MergeCandidate.owner_id == owner_id, MergeCandidate.id == candidate["id"])
                    .values(status=candidate["status"])
                )
            session.flush()
            self._index(session, owner_id, source)
            self._index(session, owner_id, target)

    def list_sources(self, owner_id: int):
        from pcintel.data_management import ContactDataManagement

        return ContactDataManagement(self).list_sources(owner_id)

    def deletion_preview(self, owner_id: int, source_id: str | None = None):
        from pcintel.data_management import ContactDataManagement

        return ContactDataManagement(self).preview(owner_id, source_id)

    def delete_source(self, owner_id: int, source_id: str, *, expected_revision=None, confirmation_token=None):
        from pcintel.data_management import ContactDataManagement, DataManagementError

        if not isinstance(source_id, str) or not source_id:
            raise DataManagementError("source_missing")
        return ContactDataManagement(self).remove(
            owner_id, source_id, expected_revision=expected_revision, confirmation_token=confirmation_token,
        )

    def clear_contacts(self, owner_id: int, *, expected_revision=None, confirmation_token=None):
        from pcintel.data_management import ContactDataManagement

        return ContactDataManagement(self).remove(
            owner_id, expected_revision=expected_revision, confirmation_token=confirmation_token,
        )

    def delete_owner(self, owner_id: int):
        from pcintel.file_analysis import FileAnalysisError, cleanup_pending

        with self.db.session(owner_id) as session:
            jobs = session.scalars(select(FileAnalysisJob).where(FileAnalysisJob.owner_id == owner_id))
            if any(cleanup_pending(row) for row in jobs):
                raise FileAnalysisError("cleanup_pending")
            for model in (
                CallbackToken,
                FileAnalysisJob,
                SearchAchievementEvent,
                UserAchievement,
                ReminderDelivery,
                ClarificationAnswer,
                ClarificationTask,
                ClarificationSession,
                ReminderPreference,
                UserProfile,
                SchedulerRegistration,
                MergeHistory,
                MergeCandidate,
                Interaction,
                SourceBinding,
                Fact,
                Identity,
                SourceRecord,
                ImportBatch,
                Source,
                Entity,
            ):
                session.execute(delete(model).where(model.owner_id == owner_id))
            session.execute(delete(Owner).where(Owner.id == owner_id))
        self.llm_consent.discard(owner_id)
