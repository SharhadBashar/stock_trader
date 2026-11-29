from collections.abc import Sequence
from uuid import UUID

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelMessage
from sqlalchemy.orm import Session

from db.base_operations import BaseDBOperations
from db.models.agent_runs import AgentRun
from db.models.messages import Message
from db.operations.agent_runs import agent_runs_ops


class MessagesDBOperations(BaseDBOperations[Message]):
    def __init__(self):
        super().__init__(Message)

    def start_run(
        self,
        db: Session,
        conversation_id: UUID,
        agent_name: str,
        history_id: UUID | None = None,
        parent: RunContext | None = None,
        parent_message_id: UUID | None = None,
        launch_sequence: int | None = None,
        sibling_index: int = 0,
    ) -> AgentRun:
        return agent_runs_ops.start_run(
            db,
            conversation_id = conversation_id,
            agent_name = agent_name,
            history_id = history_id,
            parent = parent,
            parent_message_id = parent_message_id,
            launch_sequence = launch_sequence,
            sibling_index = sibling_index,
        )

    def allocate_launch_sequence(self, db: Session) -> int:
        return agent_runs_ops.allocate_launch_sequence(db)

    def append_messages(
        self,
        db: Session,
        run: AgentRun,
        messages: Sequence[ModelMessage],
        start_position: int = 0,
    ) -> list[Message]:
        if not messages:
            return []

        rows: list[Message] = []
        for position, message in enumerate(messages, start = start_position):
            row = Message.from_native(run.id, position, message)
            db.add(row)
            rows.append(row)

        db.commit()
        for row in rows:
            db.refresh(row)
        return rows

    def finish_run(self, db: Session, run: AgentRun, status: str) -> AgentRun:
        return agent_runs_ops.finish_run(db, run, status)

    def get_history(
        self,
        db: Session,
        conversation_id: UUID,
        history_id: UUID,
    ) -> list[ModelMessage]:
        rows = (
            db.query(self.model)
            .join(AgentRun, self.model.run_id == AgentRun.id)
            .filter(
                AgentRun.conversation_id == conversation_id,
                AgentRun.history_id == history_id,
                AgentRun.status == 'completed',
            )
            .order_by(AgentRun.launch_sequence, AgentRun.sibling_index, self.model.position)
            .all()
        )
        return [row.to_native() for row in rows]

    def get_trace(
        self,
        db: Session,
        conversation_id: UUID,
    ) -> list[tuple[AgentRun, list[Message]]]:
        runs = (
            db.query(AgentRun)
            .filter(AgentRun.conversation_id == conversation_id)
            .order_by(AgentRun.launch_sequence, AgentRun.sibling_index)
            .all()
        )
        if not runs:
            return []

        rows = (
            db.query(self.model)
            .filter(self.model.run_id.in_([run.id for run in runs]))
            .order_by(self.model.position)
            .all()
        )
        messages_by_run: dict[UUID, list[Message]] = {run.id: [] for run in runs}
        for row in rows:
            messages_by_run[row.run_id].append(row)
        return [(run, messages_by_run[run.id]) for run in runs]

    def get_children(
        self,
        db: Session,
        parent_message_id: UUID | None = None,
        parent_tool_call_id: str | None = None,
    ) -> list[AgentRun]:
        return agent_runs_ops.get_children(
            db,
            parent_message_id = parent_message_id,
            parent_tool_call_id = parent_tool_call_id,
        )


messages_ops = MessagesDBOperations()
