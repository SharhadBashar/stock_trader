from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID, uuid4

from pydantic_ai.messages import ModelMessage
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from db.base_operations import BaseDBOperations
from db.models.agent_runs import AgentRun
from db.models.messages import Message
from db.operations.agent_runs import agent_runs_ops, tool_call_ids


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

    def start_run(
        self,
        db: Session,
        message_id: UUID,
        agent_name: str,
        parent_tool_call_id: str | None = None,
        run_id: UUID | None = None,
    ) -> AgentRun:
        return agent_runs_ops.start_run(
            db,
            message_id = message_id,
            agent_name = agent_name,
            parent_tool_call_id = parent_tool_call_id,
            run_id = run_id,
        )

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

    def finish_run(self, db: Session, run_id: UUID, status: str) -> AgentRun:
        return agent_runs_ops.finish_run(db, run_id, status)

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

    def get_run_messages(self, db: Session, run_id: UUID) -> list[Message]:
        return (
            db.query(self.model)
            .filter(self.model.run_id == run_id)
            .order_by(self.model.position)
            .all()
        )

    def get_children(self, db: Session, message_id: UUID) -> list[AgentRun]:
        return agent_runs_ops.get_children(db, message_id)

    def get_trace(
        self,
        db: Session,
        conversation_id: UUID,
    ) -> list[tuple[AgentRun, list[Message]]]:
        message_rows = (
            db.query(self.model)
            .filter(self.model.conversation_id == conversation_id)
            .order_by(self.model.created_at, self.model.position)
            .all()
        )
        messages_by_run: dict[UUID, list[Message]] = defaultdict(list)
        message_ids: list[UUID] = []
        run_ids: set[UUID] = set()
        for row in message_rows:
            messages_by_run[row.run_id].append(row)
            message_ids.append(row.id)
            run_ids.add(row.run_id)

        if not run_ids and not message_ids:
            return []

        run_filters = []
        if run_ids:
            run_filters.append(AgentRun.id.in_(run_ids))
        if message_ids:
            run_filters.append(AgentRun.message_id.in_(message_ids))
        runs = db.query(AgentRun).filter(or_(*run_filters)).all()
        if not runs:
            return []

        children_by_message_id: dict[UUID, list[AgentRun]] = defaultdict(list)
        for run in runs:
            children_by_message_id[run.message_id].append(run)

        roots = [run for run in runs if run.parent_tool_call_id is None]
        roots.sort(key = lambda run: run.created_at)

        visited: set[UUID] = set()
        result: list[tuple[AgentRun, list[Message]]] = []

        def visit(run: AgentRun) -> None:
            if run.id in visited:
                return
            visited.add(run.id)
            msgs = sorted(messages_by_run.get(run.id, []), key = lambda row: row.position)
            result.append((run, msgs))
            for msg in msgs:
                children = children_by_message_id.get(msg.id, [])
                order = {
                    tool_call_id: index
                    for index, tool_call_id in enumerate(tool_call_ids(msg.payload))
                }
                children = sorted(
                    children,
                    key = lambda child: order.get(child.parent_tool_call_id, len(order)),
                )
                for child in children:
                    visit(child)

        for root in roots:
            visit(root)
        for run in runs:
            if run.id not in visited:
                visit(run)
        return result


messages_ops = MessagesDBOperations()
