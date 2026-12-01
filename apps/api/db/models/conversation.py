from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from typing import Any

from sqlalchemy import JSON, DateTime, Float, ForeignKey, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from apps.api.db.base import Base


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey("orgs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    # The customer's single ChatThread (db/models/chat_thread.py) — set automatically
    # when the row is created, so every call and WhatsApp session of one lead hangs
    # off one thread.
    chat_thread_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("chat_threads.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Indexed: admin.py's list_conversations sorts on this for every page load.
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        index=True,
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Plivo's Call UUID for voice conversations — lets the recording-finished
    # webhook (which only reports CallUUID) find its way back to this row.
    plivo_call_uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Plivo hosts the audio file itself; we just store the URL + duration it
    # gives us in the recording callback (see channels/voice/webhook.py).
    recording_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    recording_duration_secs: Mapped[float | None] = mapped_column(Float, nullable=True)
    # ElevenLabs Agents calls: which engine ran the call and ElevenLabs'
    # conversation_id (dedup key for the post-call webhook). NULL for the
    # existing OpenAI Realtime pipeline.
    voice_agent_provider: Mapped[str | None] = mapped_column(String(24), nullable=True)
    external_conversation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # AI-generated summary of the transcript — generated on demand via
    # POST /admin/conversations/{id}/summarize (routers/admin.py), not
    # automatically, since not every conversation needs one.
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
