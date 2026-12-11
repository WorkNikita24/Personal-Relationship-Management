"""Force owner isolation in PostgreSQL, including the table owner role."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = (
    "owners",
    "sources",
    "import_batches",
    "source_records",
    "entities",
    "identities",
    "facts",
    "source_bindings",
    "interactions",
    "merge_candidates",
    "merge_history",
)


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in TABLES:
        column = "id" if table == "owners" else "owner_id"
        expression = f"{column} = NULLIF(current_setting('app.owner_id', true), '')::bigint"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY owner_isolation ON {table} USING ({expression}) WITH CHECK ({expression})")
    op.execute("CREATE INDEX ix_entities_fts ON entities USING GIN(to_tsvector('simple', search_text))")


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP INDEX ix_entities_fts")
    for table in TABLES:
        op.execute(f"DROP POLICY owner_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
