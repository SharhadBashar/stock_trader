"""Store native Pydantic AI messages as ordered, independently addressable parts."""

import json
from collections import Counter
from dataclasses import dataclass
from itertools import groupby
from uuid import UUID, uuid5

from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ToolCallPart,
    ToolReturnPart,
)
from sqlalchemy import Text, cast, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased

from db.models.messages import Message, MessageGroup


@dataclass(frozen=True)
class RunScope:
    conversation_id: UUID
    user_message_id: UUID
    run_id: UUID
    agent_name: str
    parent_tool_call_message_id: UUID | None = None


def action_id(scope: RunScope, message_index: int, part_index: int) -> UUID:
    """Stable ID for an action such as a delegation. The human prompt has its reserved turn ID."""
    return uuid5(scope.run_id, f'part:{message_index}:{part_index}')


def save_messages(
    db: Session, scope: RunScope, messages: list[ModelMessage], *, start_index: int = 0,
) -> None:
    """Checkpoint the run's new messages in the caller's transaction (exclude inherited history)."""
    if not messages:
        return
    if scope.parent_tool_call_message_id is not None:
        parent = db.scalar(select(Message.id).where(
            Message.id == scope.parent_tool_call_message_id,
            Message.conversation_id == scope.conversation_id,
            Message.user_message_id == scope.user_message_id,
            Message.part_kind == 'tool-call',
        ))
        if parent is None:
            raise ValueError('Child run requires a persisted delegation in the same turn')

    groups = []
    actions = []
    found_prompt = False
    # Use the SDK serializer for both the envelope and parts. It handles binary
    # content, tool return provenance, signatures, and provider-specific fields.
    for index, envelope in enumerate(json.loads(ModelMessagesTypeAdapter.dump_json(messages)), start=start_index):
        parts = envelope.pop('parts')
        group_id = uuid5(scope.run_id, f'group:{index}')
        groups.append(dict(
            id=group_id, conversation_id=scope.conversation_id, user_message_id=scope.user_message_id,
            run_id=scope.run_id, agent_name=scope.agent_name,
            parent_tool_call_message_id=scope.parent_tool_call_message_id,
            message_index=index, message_kind=envelope['kind'], part_count=len(parts), envelope=envelope,
        ))
        for part_index, part in enumerate(parts):
            human = (index == 0 and not found_prompt and scope.parent_tool_call_message_id is None
                     and part['part_kind'] == 'user-prompt')
            if human:
                found_prompt = True
            actions.append(dict(
                id=scope.user_message_id if human else action_id(scope, index, part_index),
                conversation_id=scope.conversation_id, message_group_id=group_id,
                user_message_id=None if human else scope.user_message_id,
                part_index=part_index, part_kind=part['part_kind'], content=part,
            ))
    if start_index == 0 and scope.parent_tool_call_message_id is None and not found_prompt:
        raise ValueError('Root transcript is missing the human prompt')

    # Repeated checkpoints leave settled rows and their timestamps alone. Use
    # textual JSON comparison: object key order can affect rendered tool text.
    group_insert = insert(MessageGroup.__table__)
    incoming = group_insert.excluded
    db.execute(group_insert.on_conflict_do_update(
        index_elements=[MessageGroup.id],
        set_=dict(envelope=incoming.envelope, message_kind=incoming.message_kind,
                  part_count=incoming.part_count, updated_at=func.now()),
        where=(cast(MessageGroup.envelope, Text) != cast(incoming.envelope, Text))
              | (MessageGroup.part_count != incoming.part_count),
    ), groups)
    if actions:
        part_insert = insert(Message.__table__)
        incoming = part_insert.excluded
        db.execute(part_insert.on_conflict_do_update(
            index_elements=[Message.id],
            set_=dict(content=incoming.content, part_kind=incoming.part_kind, updated_at=func.now()),
            where=cast(Message.content, Text) != cast(incoming.content, Text),
        ), actions)
    # A refreshed partial message may have fewer parts than a previous snapshot.
    db.execute(delete(Message.__table__).where(
        Message.message_group_id == MessageGroup.id, MessageGroup.run_id == scope.run_id,
        Message.part_index >= MessageGroup.part_count,
    ))


def _root_groups(conversation_id: UUID):
    return (MessageGroup.conversation_id == conversation_id, MessageGroup.parent_tool_call_message_id.is_(None))


def _turn_rows(db: Session, conversation_id: UUID, user_message_id: UUID | None = None):
    prompt = aliased(Message)
    query = (select(MessageGroup, Message)
             .join(prompt, prompt.id == MessageGroup.user_message_id)
             .outerjoin(Message, Message.message_group_id == MessageGroup.id)
             .where(*_root_groups(conversation_id))
             .order_by(prompt.sequence, MessageGroup.message_index, Message.part_index)
             .execution_options(populate_existing=True))
    if user_message_id is None:
        query = query.where(prompt.include_in_history.is_(True), prompt.archived_at.is_(None))
    else:
        query = query.where(prompt.id == user_message_id)
    return db.execute(query)


def _complete_history(rows, *, require_included: bool) -> list[ModelMessage]:
    """A filtered group/part suppresses its entire turn, including sibling calls and results."""
    native = []
    for _, group_rows in groupby(rows, key=lambda row: row[0].id):
        entries = list(group_rows)
        group = entries[0][0]
        if group.archived_at is not None or (require_included and not group.include_in_history):
            return []
        parts = []
        for _, part in entries:
            if part is None:  # LEFT JOIN preserves zero-part native messages.
                continue
            if part.archived_at is not None or (require_included and not part.include_in_history):
                return []
            if part.part_index != len(parts):
                raise ValueError('Missing or out-of-order native message part')
            parts.append(part.content)
        if group.message_index != len(native) or len(parts) != group.part_count:
            raise ValueError('Incomplete native message group')
        native.append({**group.envelope, 'parts': parts})

    history = ModelMessagesTypeAdapter.validate_json(json.dumps(native))
    open_calls = Counter()
    for message in history:
        if message.state != 'complete' or (message.kind == 'response' and open_calls):
            return []
        for part in message.parts:
            if isinstance(part, ToolCallPart):
                open_calls[part.tool_call_id] += 1
            elif isinstance(part, ToolReturnPart) or (part.part_kind == 'retry-prompt' and part.tool_name):
                if not open_calls[part.tool_call_id]:
                    return []
                open_calls[part.tool_call_id] -= 1
                if not open_calls[part.tool_call_id]:
                    del open_calls[part.tool_call_id]
    return [] if open_calls else history


def promote_turn(db: Session, conversation_id: UUID, user_message_id: UUID) -> None:
    """Only the successfully completed orchestrator's transcript is next-turn history."""
    if not _complete_history(_turn_rows(db, conversation_id, user_message_id), require_included=False):
        return
    scope = (*_root_groups(conversation_id), MessageGroup.user_message_id == user_message_id)
    db.execute(update(Message).where(
        Message.message_group_id.in_(select(MessageGroup.id).where(*scope)),
        Message.include_in_history.is_(False),
    ).values(include_in_history=True))
    db.execute(update(MessageGroup).where(*scope, MessageGroup.include_in_history.is_(False))
               .values(include_in_history=True))


def load_history(db: Session, conversation_id: UUID) -> list[ModelMessage]:
    """Load eligible main-agent turns in prompt order, then native message/part order."""
    history = []
    for _, rows in groupby(_turn_rows(db, conversation_id), key=lambda row: row[0].user_message_id):
        history.extend(_complete_history(rows, require_included=True))
    return history
