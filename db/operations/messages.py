from collections.abc import Sequence
from uuid import UUID

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from sqlalchemy.orm import Session

from db.base_operations import BaseDBOperations
from db.models.messages import Message


class MessagesDBOperations(BaseDBOperations[Message]):
    def __init__(self):
        super().__init__(Message)

    def save_messages(
        self,
        db: Session,
        conversation_id: UUID,
        agent_name: str,
        messages: Sequence[ModelMessage],
        start_sequence: int = 0,
        parent: RunContext | None = None,
    ) -> list[Message]:
        if not messages:
            return []

        parent_agent_name = None
        parent_run_id = None
        parent_run_step = None
        parent_tool_call_id = None
        if parent is not None:
            parent_agent_name = parent.agent.name if parent.agent is not None else None
            parent_run_id = parent.run_id
            parent_run_step = parent.run_step
            parent_tool_call_id = parent.tool_call_id

        dumped_messages = ModelMessagesTypeAdapter.dump_python(messages, mode = 'json')
        rows: list[Message] = []
        for sequence, (message, dumped) in enumerate(
            zip(messages, dumped_messages, strict = True),
            start = start_sequence,
        ):
            row = self.model(**{
                'conversation_id': conversation_id,
                'run_id': message.run_id,
                'agent_name': agent_name,
                'parent_agent_name': parent_agent_name,
                'parent_run_id': parent_run_id,
                'parent_run_step': parent_run_step,
                'parent_tool_call_id': parent_tool_call_id,
                'sequence': sequence,
                'kind': message.kind,
                'message': dumped,
            })
            db.add(row)
            rows.append(row)

        db.commit()
        for row in rows:
            db.refresh(row)
        return rows

    def get_agent_history(
        self,
        db: Session,
        conversation_id: UUID,
        agent_name: str,
    ) -> list[ModelMessage]:
        rows = (
            db.query(self.model)
            .filter(
                self.model.conversation_id == conversation_id,
                self.model.agent_name == agent_name,
            )
            .order_by(self.model.created_at, self.model.run_id, self.model.sequence)
            .all()
        )
        return ModelMessagesTypeAdapter.validate_python([row.message for row in rows])

    def get_trace(self, db: Session, conversation_id: UUID) -> list[Message]:
        return (
            db.query(self.model)
            .filter(self.model.conversation_id == conversation_id)
            .order_by(self.model.created_at, self.model.run_id, self.model.sequence)
            .all()
        )

    def get_children(self, db: Session, parent_tool_call_id: str) -> list[Message]:
        return (
            db.query(self.model)
            .filter(self.model.parent_tool_call_id == parent_tool_call_id)
            .order_by(self.model.created_at, self.model.run_id, self.model.sequence)
            .all()
        )


messages_ops = MessagesDBOperations()
