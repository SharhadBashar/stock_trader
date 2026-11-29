from uuid import UUID, uuid4

from pydantic_ai import RunContext
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.base_operations import BaseDBOperations
from db.models.agent_runs import AgentRun, agent_run_launch_sequence
from db.models.messages import Message


class AgentRunsDBOperations(BaseDBOperations[AgentRun]):
    def __init__(self):
        super().__init__(AgentRun)

    def allocate_launch_sequence(self, db: Session) -> int:
        return int(db.execute(select(agent_run_launch_sequence.next_value())).scalar_one())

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
        parent_run_id = None
        parent_tool_call_id = None
        if parent is None:
            parent_message_id = None
        else:
            parent_tool_call_id = parent.tool_call_id
            if parent_message_id is None or parent_tool_call_id is None:
                raise ValueError(
                    'parent runs require parent_message_id and parent.tool_call_id'
                )
            parent_message = db.query(Message).filter(Message.id == parent_message_id).first()
            if parent_message is None:
                raise ValueError('parent_message_id does not exist')
            parent_run_id = parent_message.run_id

        if history_id is None:
            history_id = uuid4()
        if launch_sequence is None:
            launch_sequence = self.allocate_launch_sequence(db)

        return self.create(db, {
            'conversation_id': conversation_id,
            'history_id': history_id,
            'agent_name': agent_name,
            'parent_run_id': parent_run_id,
            'parent_message_id': parent_message_id,
            'parent_tool_call_id': parent_tool_call_id,
            'launch_sequence': launch_sequence,
            'sibling_index': sibling_index,
            'status': 'running',
        })

    def finish_run(self, db: Session, run: AgentRun, status: str) -> AgentRun:
        updated = self.update(db, run.id, {'status': status})
        if updated is None:
            raise ValueError('agent run does not exist')
        return updated

    def get_children(
        self,
        db: Session,
        parent_message_id: UUID | None = None,
        parent_tool_call_id: str | None = None,
    ) -> list[AgentRun]:
        if parent_message_id is None and parent_tool_call_id is None:
            raise ValueError('parent_message_id or parent_tool_call_id is required')
        query = db.query(self.model)
        if parent_message_id is not None:
            query = query.filter(self.model.parent_message_id == parent_message_id)
        if parent_tool_call_id is not None:
            query = query.filter(self.model.parent_tool_call_id == parent_tool_call_id)
        return query.order_by(self.model.launch_sequence, self.model.sibling_index).all()


agent_runs_ops = AgentRunsDBOperations()
