"""Add the org's ElevenLabs phone number mapping.

Additive only: two nullable columns on orgs.
Rollback: ``alembic downgrade 7ec324727c4e-1``.

Revision ID: 7ec324727c4e
Revises: 1349d9e6ca0d
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "7ec324727c4e"
down_revision: str = "1349d9e6ca0d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ElevenLabs' own ID for a number imported into its workspace (not the E.164 number).
    op.add_column("orgs", sa.Column("elevenlabs_phone_number_id", sa.String(64), nullable=True))
    # How that number reaches ElevenLabs: "twilio" | "sip_trunk".
    op.add_column("orgs", sa.Column("elevenlabs_telephony", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("orgs", "elevenlabs_telephony")
    op.drop_column("orgs", "elevenlabs_phone_number_id")
