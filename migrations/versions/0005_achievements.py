"""Persistent owner-scoped achievement collection and distinct search events."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "user_achievements",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("owners.id"), nullable=False),
        sa.Column("definition_id", sa.String(64), nullable=False),
        sa.Column("unlocked_at", sa.String(40), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("notification_claimed_at", sa.String(40), nullable=True),
        sa.UniqueConstraint("owner_id", "id"), sa.UniqueConstraint("owner_id", "definition_id"),
    )
    op.create_index("ix_user_achievements_owner_id", "user_achievements", ["owner_id"])
    op.create_table(
        "search_achievement_events",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("owners.id"), nullable=False),
        sa.Column("entity_id", sa.String(32), nullable=False),
        sa.Column("created_at", sa.String(40), nullable=False),
        sa.UniqueConstraint("owner_id", "id"), sa.UniqueConstraint("owner_id", "entity_id"),
        sa.ForeignKeyConstraint(["owner_id", "entity_id"], ["entities.owner_id", "entities.id"]),
    )
    op.create_index("ix_search_achievement_events_owner_id", "search_achievement_events", ["owner_id"])
    op.create_index("ix_search_achievement_events_entity_id", "search_achievement_events", ["entity_id"])
    if op.get_bind().dialect.name == "postgresql":
        expression = "owner_id = NULLIF(current_setting('app.owner_id', true), '')::bigint"
        for table in ("user_achievements", "search_achievement_events"):
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY owner_isolation ON {table} USING ({expression}) WITH CHECK ({expression})")


def downgrade():
    op.drop_table("search_achievement_events")
    op.drop_table("user_achievements")
