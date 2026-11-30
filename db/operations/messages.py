from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

from pydantic_ai.messages import ModelMessage
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from db.base_operations import BaseDBOperations
from db.models.agent_runs import AgentRun
from db.models.messages import Message


def _tool_call_order(payload: Any) -> dict[str, int]:
    parts = payload.get('parts') if isinstance(payload, dict) else None
    if not isinstance(parts, list):
        return {}
    order: dict[str, int] = {}
    for part in parts:
        if not isinstance(part, dict):
            continue
        tool_call_id = part.get('tool_call_id')
        if isinstance(tool_call_id, str) and tool_call_id not in order:
            order[tool_call_id] = len(order)
    return order


def _child_sort_key(order: dict[str, int]):
    def key(child: AgentRun):
        return (
            order.get(child.parent_tool_call_id, len(order)),
            child.created_at,
            str(child.id),
        )
    return key


def _message_row(row: Message) -> dict:
    return {
        'id': row.id,
        'conversation_id': row.conversation_id,
        'run_id': row.run_id,
        'position': row.position,
        'kind': row.kind,
        'payload': row.payload,
        'created_at': row.created_at,
    }


class MessagesDBOperations(BaseDBOperations[Message]):
    def __init__(self):
        super().__init__(Message)

    def start_root_run(
        self,
        db: Session,
        conversation_id: UUID,
        agent_name: str,
        first_message: ModelMessage,
        run_id: UUID | None = None,
        message_id: UUID | None = None,
    ) -> tuple[AgentRun, Message]:
        run_id = run_id or uuid4()
        message_id = message_id or uuid4()
        run = AgentRun(
            id = run_id,
            message_id = message_id,
            agent_name = agent_name,
            parent_tool_call_id = None,
            status = 'running',
        )
        row = Message.from_native(
            conversation_id,
            run_id,
            0,
            first_message,
            message_id = message_id,
        )
        db.add(run)
        db.add(row)
        db.commit()
        db.refresh(run)
        db.refresh(row)
        return run, row

    def append_messages(
        self,
        db: Session,
        conversation_id: UUID,
        run_id: UUID,
        new_messages: Sequence[ModelMessage],
    ) -> list[Message]:
        if not new_messages:
            return []

        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        if run is None:
            raise ValueError('agent run does not exist')

        max_position = (
            db.query(func.max(self.model.position))
            .filter(self.model.run_id == run_id)
            .scalar()
        )
        start_position = 0 if max_position is None else max_position + 1

        rows: list[Message] = []
        for position, message in enumerate(new_messages, start = start_position):
            row = Message.from_native(
                conversation_id,
                run_id,
                position,
                message,
            )
            db.add(row)
            rows.append(row)

        db.commit()
        for row in rows:
            db.refresh(row)
        return rows

    def get_history(self, db: Session, conversation_id: UUID) -> list[ModelMessage]:
        rows = (
            db.query(self.model)
            .join(AgentRun, self.model.run_id == AgentRun.id)
            .filter(
                self.model.conversation_id == conversation_id,
                AgentRun.parent_tool_call_id.is_(None),
                AgentRun.status == 'completed',
            )
            .order_by(AgentRun.created_at, self.model.position)
            .all()
        )
        return [row.to_native() for row in rows]

    def get_display(self, db: Session, conversation_id: UUID) -> list[dict]:
        messages = (
            db.query(self.model)
            .filter(self.model.conversation_id == conversation_id)
            .all()
        )
        if not messages:
            return []

        message_ids = [row.id for row in messages]
        run_ids = {row.run_id for row in messages}
        runs = (
            db.query(AgentRun)
            .filter(or_(
                AgentRun.id.in_(run_ids),
                AgentRun.message_id.in_(message_ids),
            ))
            .all()
        )

        messages_by_run: dict[UUID, list[Message]] = {}
        for row in messages:
            messages_by_run.setdefault(row.run_id, []).append(row)
        for rows in messages_by_run.values():
            rows.sort(key = lambda row: row.position)

        children_by_message: dict[UUID, list[AgentRun]] = {}
        for run in runs:
            if run.parent_tool_call_id is not None:
                children_by_message.setdefault(run.message_id, []).append(run)

        def run_node(run: AgentRun) -> dict:
            rows = messages_by_run.get(run.id, [])
            children: list[AgentRun] = []
            for row in rows:
                kids = list(children_by_message.get(row.id, []))
                kids.sort(key = _child_sort_key(_tool_call_order(row.payload)))
                children.extend(kids)
            return {
                'id': run.id,
                'message_id': run.message_id,
                'agent_name': run.agent_name,
                'parent_tool_call_id': run.parent_tool_call_id,
                'status': run.status,
                'created_at': run.created_at,
                'messages': [_message_row(row) for row in rows],
                'children': [run_node(child) for child in children],
            }

        roots = [run for run in runs if run.parent_tool_call_id is None]
        roots.sort(key = lambda run: (run.created_at, str(run.id)))
        return [run_node(run) for run in roots]


messages_ops = MessagesDBOperations()
