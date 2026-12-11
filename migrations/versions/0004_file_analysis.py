"""Durable per-file AI consent and grounded result previews."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "file_analysis_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("owners.id"), nullable=False),
        sa.Column("batch_id", sa.String(32), nullable=True),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("file_hash", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("config_fingerprint", sa.String(64), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("selection", sa.JSON(), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False),
        sa.Column("char_count", sa.Integer(), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False),
        sa.Column("sent_count", sa.Integer(), nullable=False),
        sa.Column("processed", sa.Integer(), nullable=False),
        sa.Column("results", sa.JSON(), nullable=False),
        sa.Column("external_files", sa.JSON(), nullable=False),
        sa.Column("consent_at", sa.String(40), nullable=True),
        sa.Column("created_at", sa.String(40), nullable=False),
        sa.Column("error_code", sa.String(40), nullable=True),
        sa.UniqueConstraint("owner_id", "id"),
        sa.ForeignKeyConstraint(["owner_id", "batch_id"], ["import_batches.owner_id", "import_batches.id"]),
    )
    op.create_index("ix_file_analysis_jobs_owner_id", "file_analysis_jobs", ["owner_id"])
    if op.get_bind().dialect.name == "postgresql":
        expression = "owner_id = NULLIF(current_setting('app.owner_id', true), '')::bigint"
        op.execute("ALTER TABLE file_analysis_jobs ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE file_analysis_jobs FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY owner_isolation ON file_analysis_jobs USING ({expression}) WITH CHECK ({expression})")


def downgrade():
    op.drop_table("file_analysis_jobs")
