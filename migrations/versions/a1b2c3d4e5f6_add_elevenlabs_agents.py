"""Add ElevenLabs Agents tables and columns.

Additive only — no existing columns altered or dropped.
Rollback: ``alembic downgrade a1b2c3d4e5f6-1`` removes all changes cleanly.

Revision ID: a1b2c3d4e5f6
Revises: ff01f483aa4d
Create Date: 2026-12-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f6"
down_revision: str = "ff01f483aa4d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # New table: voice_agents
    # ------------------------------------------------------------------
    op.create_table(
        "voice_agents",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("org_id", sa.UUID(), sa.ForeignKey("orgs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False, server_default="elevenlabs"),
        sa.Column("external_agent_id", sa.String(128), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("script_id", sa.UUID(), sa.ForeignKey("scripts.id", ondelete="SET NULL"), nullable=True),
        sa.Column("voice_id", sa.String(128), nullable=True),
        sa.Column("language", sa.String(16), nullable=False, server_default="hi"),
        sa.Column("first_message", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("sync_status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now(), nullable=False),
    )
    op.create_index("ix_voice_agents_org_id", "voice_agents", ["org_id"])

    # ------------------------------------------------------------------
    # New nullable columns on orgs
    # ------------------------------------------------------------------
    # Per-org ElevenLabs API key (Fernet-encrypted, same pattern as openai_api_key_encrypted)
    op.add_column("orgs", sa.Column("elevenlabs_api_key_encrypted", sa.Text(), nullable=True))
    # Which voice pipeline this org uses ("openai_realtime" | "elevenlabs_agents")
    op.add_column("orgs", sa.Column("voice_agent_provider", sa.String(24), nullable=False, server_default="openai_realtime"))
    # Convenience shortcut to the org's default ElevenLabs agent_id (denormalised from voice_agents for fast lookups)
    op.add_column("orgs", sa.Column("elevenlabs_agent_id", sa.String(128), nullable=True))

    # ------------------------------------------------------------------
    # New nullable columns on conversations
    # ------------------------------------------------------------------
    op.add_column("conversations", sa.Column("voice_agent_provider", sa.String(24), nullable=True))
    op.add_column("conversations", sa.Column("external_conversation_id", sa.String(128), nullable=True))
    op.create_index(
        "ix_conversations_external_conversation_id",
        "conversations",
        ["external_conversation_id"],
        unique=True,
        postgresql_where=sa.text("external_conversation_id IS NOT NULL"),
    )

    # ------------------------------------------------------------------
    # New nullable columns on campaign_targets
    # ------------------------------------------------------------------
    op.add_column("campaign_targets", sa.Column("external_call_id", sa.String(128), nullable=True))


def downgrade() -> None:
    op.drop_column("campaign_targets", "external_call_id")
    op.drop_index("ix_conversations_external_conversation_id", table_name="conversations")
    op.drop_column("conversations", "external_conversation_id")
    op.drop_column("conversations", "voice_agent_provider")
    op.drop_column("orgs", "elevenlabs_agent_id")
    op.drop_column("orgs", "voice_agent_provider")
    op.drop_column("orgs", "elevenlabs_api_key_encrypted")
    op.drop_index("ix_voice_agents_org_id", table_name="voice_agents")
    op.drop_table("voice_agents")
