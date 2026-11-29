import uuid

from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    UUID,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

from db.base import Base


class Message(Base):
    '''
        Table to store complete Pydantic AI messages for an agent run
        Table Name: messages
        Each row is one ModelRequest or ModelResponse with all parts in order.
        Payload is ModelMessagesTypeAdapter.dump_python of that message in JSON mode.

        Columns:
            id: [UUID] - PK
            conversation_id: [UUID] - FK to conversations.id
            run_id: [UUID] - FK to agent_runs.id
            position: [Integer] - order within the run
            kind: [String] - request or response
            payload: [JSONB] - serialized ModelRequest or ModelResponse
            created_at: [DateTime]
    '''

    __tablename__ = 'messages'
    __table_args__ = (
        UniqueConstraint('run_id', 'position', name = 'uq_messages_run_id_position'),
        CheckConstraint(
            "kind IN ('request', 'response')",
            name = 'ck_messages_kind',
        ),
        Index('ix_messages_conversation_id_created_at', 'conversation_id', 'created_at'),
        Index('ix_messages_run_id', 'run_id'),
    )

    id = Column(UUID, primary_key = True, default = uuid.uuid4)
    conversation_id = Column(
        UUID,
        ForeignKey('conversations.id', ondelete = 'CASCADE'),
        nullable = False,
    )
    run_id = Column(
        UUID,
        ForeignKey(
            'agent_runs.id',
            ondelete = 'CASCADE',
            use_alter = True,
            name = 'fk_messages_run_id',
            deferrable = True,
            initially = 'DEFERRED',
        ),
        nullable = False,
    )
    position = Column(Integer, nullable = False)
    kind = Column(String, nullable = False)
    payload = Column(JSONB, nullable = False)
    created_at = Column(
        DateTime(timezone = True),
        nullable = False,
        server_default = func.now(),
    )

    @classmethod
    def from_native(
        cls,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        position: int,
        message: ModelMessage,
        message_id: uuid.UUID | None = None,
    ) -> 'Message':
        payload = ModelMessagesTypeAdapter.dump_python([message], mode = 'json')[0]
        data = {
            'conversation_id': conversation_id,
            'run_id': run_id,
            'position': position,
            'kind': message.kind,
            'payload': payload,
        }
        if message_id is not None:
            data['id'] = message_id
        return cls(**data)

    def to_native(self) -> ModelMessage:
        return ModelMessagesTypeAdapter.validate_python([self.payload])[0]
