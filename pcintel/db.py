import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.pool import StaticPool


def uid() -> str:
    return uuid4().hex


def now() -> str:
    return datetime.now(UTC).isoformat()


class Base(DeclarativeBase):
    pass


class Owner(Base):
    __tablename__ = "owners"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)


class Owned:
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    owner_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("owners.id"), index=True)


class Source(Owned, Base):
    __tablename__ = "sources"
    label: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(16))
    __table_args__ = (UniqueConstraint("owner_id", "id"), UniqueConstraint("owner_id", "label", "kind"))


class ImportBatch(Owned, Base):
    __tablename__ = "import_batches"
    source_id: Mapped[str] = mapped_column(String(32))
    filename: Mapped[str] = mapped_column(Text)
    file_hash: Mapped[str] = mapped_column(String(64))
    original_bytes: Mapped[bytes | None] = mapped_column(LargeBinary)
    status: Mapped[str] = mapped_column(String(20))
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    __table_args__ = (
        UniqueConstraint("owner_id", "id"),
        ForeignKeyConstraint(["owner_id", "source_id"], ["sources.owner_id", "sources.id"]),
    )


class SourceRecord(Owned, Base):
    __tablename__ = "source_records"
    source_id: Mapped[str] = mapped_column(String(32))
    batch_id: Mapped[str] = mapped_column(String(32))
    source_key: Mapped[str] = mapped_column(Text)
    raw: Mapped[dict] = mapped_column(JSON)
    __table_args__ = (
        UniqueConstraint("owner_id", "id"),
        UniqueConstraint("owner_id", "source_id", "source_key"),
        ForeignKeyConstraint(["owner_id", "source_id"], ["sources.owner_id", "sources.id"]),
        ForeignKeyConstraint(["owner_id", "batch_id"], ["import_batches.owner_id", "import_batches.id"]),
    )


class Entity(Owned, Base):
    __tablename__ = "entities"
    name: Mapped[str] = mapped_column(Text)
    entity_type: Mapped[str] = mapped_column(String(20), default="PERSON")
    category: Mapped[str] = mapped_column(String(20), default="DIRECT")
    redirect_id: Mapped[str | None] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer, default=0)
    search_text: Mapped[str] = mapped_column(Text, default="")
    __table_args__ = (
        UniqueConstraint("owner_id", "id"),
        ForeignKeyConstraint(["owner_id", "redirect_id"], ["entities.owner_id", "entities.id"]),
    )


def entity_record_constraints():
    return (
        UniqueConstraint("owner_id", "id"),
        ForeignKeyConstraint(["owner_id", "entity_id"], ["entities.owner_id", "entities.id"]),
        ForeignKeyConstraint(["owner_id", "record_id"], ["source_records.owner_id", "source_records.id"]),
    )


class Identity(Owned, Base):
    __tablename__ = "identities"
    entity_id: Mapped[str] = mapped_column(String(32), index=True)
    record_id: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(20), index=True)
    value: Mapped[str] = mapped_column(Text, index=True)
    raw: Mapped[str] = mapped_column(Text)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    __table_args__ = entity_record_constraints()


class Fact(Owned, Base):
    __tablename__ = "facts"
    entity_id: Mapped[str] = mapped_column(String(32), index=True)
    record_id: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(40), index=True)
    value: Mapped[str] = mapped_column(Text)
    evidence: Mapped[dict] = mapped_column(JSON)
    method: Mapped[str] = mapped_column(String(20), default="DIRECT")
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    discovered_at: Mapped[str] = mapped_column(String(40), default=now)
    __table_args__ = entity_record_constraints()


class SourceBinding(Owned, Base):
    __tablename__ = "source_bindings"
    source_id: Mapped[str] = mapped_column(String(32))
    source_key: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[str] = mapped_column(String(32), index=True)
    record_id: Mapped[str] = mapped_column(String(32))
    __table_args__ = entity_record_constraints() + (
        UniqueConstraint("owner_id", "source_id", "source_key"),
        ForeignKeyConstraint(["owner_id", "source_id"], ["sources.owner_id", "sources.id"]),
    )


class Interaction(Owned, Base):
    __tablename__ = "interactions"
    entity_id: Mapped[str] = mapped_column(String(32), index=True)
    record_id: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict] = mapped_column(JSON)
    __table_args__ = entity_record_constraints()


class MergeCandidate(Owned, Base):
    __tablename__ = "merge_candidates"
    left_id: Mapped[str] = mapped_column(String(32))
    right_id: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="PENDING")
    __table_args__ = (
        UniqueConstraint("owner_id", "id"),
        UniqueConstraint("owner_id", "left_id", "right_id"),
        ForeignKeyConstraint(["owner_id", "left_id"], ["entities.owner_id", "entities.id"]),
        ForeignKeyConstraint(["owner_id", "right_id"], ["entities.owner_id", "entities.id"]),
    )


class MergeHistory(Owned, Base):
    __tablename__ = "merge_history"
    source_id: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str] = mapped_column(String(32))
    snapshot: Mapped[dict] = mapped_column(JSON)
    undone: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    __table_args__ = (
        UniqueConstraint("owner_id", "id"),
        ForeignKeyConstraint(["owner_id", "source_id"], ["entities.owner_id", "entities.id"]),
        ForeignKeyConstraint(["owner_id", "target_id"], ["entities.owner_id", "entities.id"]),
    )


class UserProfile(Owned, Base):
    __tablename__ = "user_profiles"
    display_name: Mapped[str] = mapped_column(Text, default="")
    username: Mapped[str] = mapped_column(Text, default="")
    language: Mapped[str] = mapped_column(String(16), default="ru")
    registered_at: Mapped[str] = mapped_column(String(40), default=now)
    timezone: Mapped[str | None] = mapped_column(String(80))
    onboarding_complete: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")
    default_region: Mapped[str | None] = mapped_column(String(2))
    llm_enabled: Mapped[int] = mapped_column(Integer, default=0)
    gamification_enabled: Mapped[int] = mapped_column(Integer, default=1)
    dialog: Mapped[dict] = mapped_column(JSON, default=dict)
    __table_args__ = (UniqueConstraint("owner_id", "id"), UniqueConstraint("owner_id"))


class ClarificationSession(Owned, Base):
    __tablename__ = "clarification_sessions"
    limit: Mapped[int] = mapped_column(Integer, default=1)
    theme: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    closed: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("owner_id", "id"),)


class ClarificationTask(Owned, Base):
    __tablename__ = "clarification_tasks"
    session_id: Mapped[str | None] = mapped_column(String(32))
    entity_id: Mapped[str] = mapped_column(String(32), index=True)
    question_kind: Mapped[str] = mapped_column(String(40))
    question: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="PENDING")
    answer_text: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    completed_at: Mapped[str | None] = mapped_column(String(40))
    next_retry_at: Mapped[str | None] = mapped_column(String(40))
    automatic: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (
        UniqueConstraint("owner_id", "id"),
        ForeignKeyConstraint(
            ["owner_id", "session_id"], ["clarification_sessions.owner_id", "clarification_sessions.id"]
        ),
        ForeignKeyConstraint(["owner_id", "entity_id"], ["entities.owner_id", "entities.id"]),
    )


class ClarificationAnswer(Owned, Base):
    __tablename__ = "clarification_answers"
    task_id: Mapped[str | None] = mapped_column(String(32))
    entity_id: Mapped[str] = mapped_column(String(32), index=True)
    record_id: Mapped[str] = mapped_column(String(32))
    supersedes_id: Mapped[str | None] = mapped_column(String(32))
    text: Mapped[str] = mapped_column(Text)
    facts: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    __table_args__ = (
        UniqueConstraint("owner_id", "id"),
        ForeignKeyConstraint(
            ["owner_id", "task_id"], ["clarification_tasks.owner_id", "clarification_tasks.id"]
        ),
        ForeignKeyConstraint(["owner_id", "entity_id"], ["entities.owner_id", "entities.id"]),
        ForeignKeyConstraint(["owner_id", "record_id"], ["source_records.owner_id", "source_records.id"]),
        ForeignKeyConstraint(
            ["owner_id", "supersedes_id"], ["clarification_answers.owner_id", "clarification_answers.id"]
        ),
    )


class CallbackToken(Owned, Base):
    __tablename__ = "callback_tokens"
    action: Mapped[str] = mapped_column(String(32))
    payload: Mapped[Any] = mapped_column(JSON)
    expires_at: Mapped[str] = mapped_column(String(40), index=True)
    consumed: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("owner_id", "id"),)


class ReminderPreference(Owned, Base):
    __tablename__ = "reminder_preferences"
    enabled: Mapped[int] = mapped_column(Integer, default=0)
    frequency: Mapped[str | None] = mapped_column(String(20))
    time: Mapped[str | None] = mapped_column(String(5))
    timezone: Mapped[str | None] = mapped_column(String(80))
    paused_until: Mapped[str | None] = mapped_column(String(40))
    blocked: Mapped[int] = mapped_column(Integer, default=0)
    consent_at: Mapped[str | None] = mapped_column(String(40))
    next_run_at: Mapped[str | None] = mapped_column(String(40))
    updated_at: Mapped[str] = mapped_column(String(40), default=now)
    __table_args__ = (UniqueConstraint("owner_id", "id"), UniqueConstraint("owner_id"))


class ReminderDelivery(Owned, Base):
    __tablename__ = "reminder_deliveries"
    task_id: Mapped[str | None] = mapped_column(String(32))
    slot_key: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="CLAIMED")
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    completed_at: Mapped[str | None] = mapped_column(String(40))
    error_code: Mapped[str | None] = mapped_column(String(40))
    __table_args__ = (
        UniqueConstraint("owner_id", "id"),
        UniqueConstraint("owner_id", "slot_key"),
        ForeignKeyConstraint(
            ["owner_id", "task_id"], ["clarification_tasks.owner_id", "clarification_tasks.id"]
        ),
    )


class SchedulerRegistration(Owned, Base):
    """Routing metadata only; a worker may enumerate IDs, never user content."""

    __tablename__ = "scheduler_registrations"
    __table_args__ = (UniqueConstraint("owner_id", "id"), UniqueConstraint("owner_id"))


class FileAnalysisJob(Owned, Base):
    """One file/scope/provider consent; content remains in the original import."""

    __tablename__ = "file_analysis_jobs"
    batch_id: Mapped[str | None] = mapped_column(String(32))
    filename: Mapped[str] = mapped_column(Text)
    file_hash: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(200))
    config_fingerprint: Mapped[str] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    manifest: Mapped[dict] = mapped_column(JSON, default=dict)
    selection: Mapped[dict] = mapped_column(JSON, default=dict)
    mode: Mapped[str] = mapped_column(String(16), default="extract")
    status: Mapped[str] = mapped_column(String(20), default="DRAFT")
    item_count: Mapped[int] = mapped_column(Integer, default=0)
    char_count: Mapped[int] = mapped_column(Integer, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    results: Mapped[list] = mapped_column(JSON, default=list)
    external_files: Mapped[list] = mapped_column(JSON, default=list)
    consent_at: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    error_code: Mapped[str | None] = mapped_column(String(40))
    __table_args__ = (
        UniqueConstraint("owner_id", "id"),
        ForeignKeyConstraint(["owner_id", "batch_id"], ["import_batches.owner_id", "import_batches.id"]),
    )


OWNED_TABLES = [
    Source,
    ImportBatch,
    SourceRecord,
    Entity,
    Identity,
    Fact,
    SourceBinding,
    Interaction,
    MergeCandidate,
    MergeHistory,
    UserProfile,
    ClarificationSession,
    ClarificationTask,
    ClarificationAnswer,
    CallbackToken,
    ReminderPreference,
    ReminderDelivery,
    SchedulerRegistration,
    FileAnalysisJob,
]


class Database:
    def __init__(self, url: str):
        kwargs: dict[str, Any] = {}
        if url.startswith("sqlite"):
            if ":memory:" in url or url in ("sqlite://", "sqlite:///"):
                kwargs["poolclass"] = StaticPool
            else:
                filename = url.split("///", 1)[-1]
                Path(filename).parent.mkdir(parents=True, exist_ok=True)
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        self.engine = create_engine(url, **kwargs)
        self.lock = threading.RLock()
        if self.engine.dialect.name == "sqlite":

            @event.listens_for(self.engine, "connect")
            def enable_fk(connection, _):
                connection.execute("PRAGMA foreign_keys=ON")

    def create_schema(self):
        Base.metadata.create_all(self.engine)

    @contextmanager
    def session(self, owner_id: int):
        if not isinstance(owner_id, int) or not 0 < owner_id < 2**53:
            raise ValueError("Некорректный владелец")
        with self.lock, Session(self.engine) as session, session.begin():
            if self.engine.dialect.name == "postgresql":
                session.execute(
                    text("SELECT set_config('app.owner_id', :owner, true)"), {"owner": str(owner_id)}
                )
                session.execute(text("SELECT pg_advisory_xact_lock(:owner)"), {"owner": owner_id})
            if session.get(Owner, owner_id) is None:
                session.add(Owner(id=owner_id))
                session.flush()
            yield session


class UserAchievement(Owned, Base):
    """A lifetime award; contains no contact names, files or conversation text."""

    __tablename__ = "user_achievements"
    definition_id: Mapped[str] = mapped_column(String(64))
    unlocked_at: Mapped[str] = mapped_column(String(40), default=now)
    status: Mapped[str] = mapped_column(String(20), default="UNLOCKED")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    notification_claimed_at: Mapped[str | None] = mapped_column(String(40))
    __table_args__ = (
        UniqueConstraint("owner_id", "id"), UniqueConstraint("owner_id", "definition_id"),
    )


class SearchAchievementEvent(Owned, Base):
    """Actual user search result, once per entity; queries/content are not stored."""

    __tablename__ = "search_achievement_events"
    entity_id: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    __table_args__ = (
        UniqueConstraint("owner_id", "id"), UniqueConstraint("owner_id", "entity_id"),
        ForeignKeyConstraint(["owner_id", "entity_id"], ["entities.owner_id", "entities.id"]),
    )


OWNED_TABLES.extend((UserAchievement, SearchAchievementEvent))
