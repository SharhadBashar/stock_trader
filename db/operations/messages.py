from collections.abc import Sequence
from uuid import UUID, uuid4

from pydantic_ai.messages import ModelMessage
from sqlalchemy import func
from sqlalchemy.orm import Session

from db.base_operations import BaseDBOperations
from db.models.agent_runs import AgentRun
from db.models.messages import Message
from db.operations.agent_runs import agent_runs_ops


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


messages_ops = MessagesDBOperations()
