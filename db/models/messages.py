from uuid import uuid4

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, DateTime, FetchedValue, ForeignKey,
    ForeignKeyConstraint, Identity, Index, Integer, Text, UniqueConstraint, UUID,
    false, func, text,
)
from sqlalchemy.dialects.postgresql import JSON

from db.base import Base


class _MessageTimestamps:
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), server_onupdate=FetchedValue(),
        nullable=False,
    )
    archived_at = Column(DateTime(timezone=True), nullable=True)


class MessageGroup(_MessageTimestamps, Base):
    """One native ModelRequest or ModelResponse, including messages with zero parts."""

    __tablename__ = 'message_groups'
    __table_args__ = (
        UniqueConstraint('conversation_id', 'id', name='uq_message_groups_conversation_id'),
        UniqueConstraint('run_id', 'message_index', name='uq_message_groups_run_index'),
        ForeignKeyConstraint(
            ['conversation_id', 'user_message_id'], ['messages.conversation_id', 'messages.id'],
            name='fk_message_groups_turn', use_alter=True, deferrable=True, initially='DEFERRED',
        ),
        ForeignKeyConstraint(
            ['conversation_id', 'parent_tool_call_message_id'],
            ['messages.conversation_id', 'messages.id'],
            name='fk_message_groups_delegation', use_alter=True, deferrable=True, initially='DEFERRED',
        ),
        CheckConstraint("message_kind IN ('request', 'response')", name='ck_message_groups_kind'),
        CheckConstraint('message_index >= 0 AND part_count >= 0', name='ck_message_groups_positions'),
        CheckConstraint(
            "(envelope ->> 'kind') IS NOT DISTINCT FROM message_kind AND (envelope -> 'parts') IS NULL",
            name='ck_message_groups_envelope',
        ),
        Index('ix_message_groups_turn', 'user_message_id'),
        Index('ix_message_groups_delegation', 'parent_tool_call_message_id'),
        Index(
            'ix_message_groups_history', 'conversation_id', 'user_message_id', 'message_index',
            postgresql_where=text(
                'parent_tool_call_message_id IS NULL AND include_in_history AND archived_at IS NULL'
            ),
        ),
    )

    id = Column(UUID, primary_key=True, default=uuid4)
    conversation_id = Column(UUID, ForeignKey('conversations.id', ondelete='CASCADE'), nullable=False)
    user_message_id = Column(UUID, nullable=False)
    run_id = Column(UUID, nullable=False)
    agent_name = Column(Text, nullable=False)
    parent_tool_call_message_id = Column(UUID, nullable=True)
    message_kind = Column(Text, nullable=False)
    message_index = Column(Integer, nullable=False)
    part_count = Column(Integer, nullable=False)
    # PostgreSQL JSON retains the key order used when rendering tool arguments and outputs.
    envelope = Column(JSON, nullable=False)
    include_in_history = Column(Boolean, server_default=false(), nullable=False)


class Message(_MessageTimestamps, Base):
    """One SDK-serialized part in its original native message."""

    __tablename__ = 'messages'
    __table_args__ = (
        UniqueConstraint('conversation_id', 'id', name='uq_messages_conversation_id'),
        UniqueConstraint('message_group_id', 'part_index', name='uq_messages_group_index'),
        UniqueConstraint('sequence', name='uq_messages_sequence'),
        ForeignKeyConstraint(
            ['conversation_id', 'message_group_id'], ['message_groups.conversation_id', 'message_groups.id'],
            name='fk_messages_group', ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['conversation_id', 'user_message_id'], ['messages.conversation_id', 'messages.id'],
            name='fk_messages_turn', deferrable=True, initially='DEFERRED',
        ),
        CheckConstraint('part_index >= 0', name='ck_messages_part_index'),
        CheckConstraint(
            "(user_message_id IS NOT NULL OR part_kind = 'user-prompt') AND id IS DISTINCT FROM user_message_id",
            name='ck_messages_turn',
        ),
        CheckConstraint("(content ->> 'part_kind') IS NOT DISTINCT FROM part_kind", name='ck_messages_content'),
        Index('ix_messages_conversation_sequence', 'conversation_id', 'sequence'),
        Index('ix_messages_turn_sequence', 'user_message_id', 'sequence'),
    )

    id = Column(UUID, primary_key=True, default=uuid4)
    conversation_id = Column(UUID, ForeignKey('conversations.id', ondelete='CASCADE'), nullable=False)
    message_group_id = Column(UUID, nullable=False)
    user_message_id = Column(UUID, nullable=True)
    sequence = Column(BigInteger, Identity(always=True), nullable=False)
    part_index = Column(Integer, nullable=False)
    part_kind = Column(Text, nullable=False)
    content = Column(JSON, nullable=False)
    include_in_history = Column(Boolean, server_default=false(), nullable=False)
