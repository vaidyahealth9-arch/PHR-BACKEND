"""add_hot_indexes_and_schema_updates

Revision ID: b7e4c1d9a201
Revises: ae9df6477eb3
Create Date: 2026-12-19 15:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7e4c1d9a201"
down_revision: Union[str, None] = "ae9df6477eb3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "postgresql":
        op.execute("ALTER TABLE share_links ALTER COLUMN record_id DROP NOT NULL")
        op.execute("ALTER TABLE share_links ADD COLUMN IF NOT EXISTS lims_order_id INTEGER")
        op.execute("ALTER TABLE share_links ADD COLUMN IF NOT EXISTS lims_owner_phone VARCHAR(32)")
        op.execute("ALTER TABLE uploaded_analytes ADD COLUMN IF NOT EXISTS test_name VARCHAR(160)")

        op.execute("CREATE INDEX IF NOT EXISTS ix_patients_contact_phone ON patients (contact_phone)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_phr_users_contact_email ON phr_users (contact_email)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_phr_users_contact_email_lower ON phr_users (lower(contact_email))")
        op.execute("CREATE INDEX IF NOT EXISTS ix_encounters_patient_id ON encounters (patient_id)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_service_requests_patient_id ON service_requests (patient_id)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_service_requests_order_date ON service_requests (order_date)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_observations_service_request_id ON observations (service_request_id)")
        op.execute("CREATE INDEX IF NOT EXISTS ix_uploaded_records_created_at ON uploaded_records (created_at)")
    else:
        # SQLite-friendly index creation
        for idx_name, table, col in [
            ("ix_patients_contact_phone", "patients", "contact_phone"),
            ("ix_phr_users_contact_email", "phr_users", "contact_email"),
            ("ix_encounters_patient_id", "encounters", "patient_id"),
            ("ix_service_requests_patient_id", "service_requests", "patient_id"),
            ("ix_service_requests_order_date", "service_requests", "order_date"),
            ("ix_observations_service_request_id", "observations", "service_request_id"),
            ("ix_uploaded_records_created_at", "uploaded_records", "created_at"),
        ]:
            op.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table} ({col})")


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    for idx_name, table in [
        ("ix_patients_contact_phone", "patients"),
        ("ix_phr_users_contact_email", "phr_users"),
        ("ix_encounters_patient_id", "encounters"),
        ("ix_service_requests_patient_id", "service_requests"),
        ("ix_service_requests_order_date", "service_requests"),
        ("ix_observations_service_request_id", "observations"),
        ("ix_uploaded_records_created_at", "uploaded_records"),
    ]:
        if dialect == "postgresql":
            op.execute(f"DROP INDEX IF EXISTS {idx_name}")
        else:
            op.execute(f"DROP INDEX IF EXISTS {idx_name}")
    if dialect == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_phr_users_contact_email_lower")
