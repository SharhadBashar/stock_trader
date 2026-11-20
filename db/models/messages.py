from datetime import datetime
import uuid

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    UUID,
)
from sqlalchemy.dialects.postgresql import JSONB

from db.base import Base


class Message(Base):
    '''
        Table to store Pydantic AI message history for multi-agent conversations
        Table Name: messages
        Each row is one ModelRequest or ModelResponse, serialized with
        ModelMessagesTypeAdapter.dump_python in JSON mode

        Columns:
            id: [UUID] - PK
            conversation_id: [UUID] - FK to conversations.id
            run_id: [String] - Pydantic AI run id (m.run_id)
            agent_name: [String] - agent that produced this message
            parent_agent_name: [String] - delegating agent's name (ctx.agent.name)
            parent_run_id: [String] - delegating agent's run id (ctx.run_id)
            parent_run_step: [Integer] - delegating agent's run step (ctx.run_step)
            parent_tool_call_id: [String] - tool call that spawned this run (ctx.tool_call_id)
            sequence: [Integer] - order within the run
            kind: [String] - request or response
            message: [JSONB] - serialized ModelRequest or ModelResponse
            created_at: [DateTime]
    '''

    __tablename__ = 'messages'
    __table_args__ = (
        UniqueConstraint('run_id', 'sequence'),
        Index('ix_messages_conversation_id_agent_name', 'conversation_id', 'agent_name'),
        Index('ix_messages_parent_run_id_parent_run_step', 'parent_run_id', 'parent_run_step'),
        Index('ix_messages_parent_tool_call_id', 'parent_tool_call_id'),
    )

    id = Column(UUID, primary_key = True, default = uuid.uuid4)
    conversation_id = Column(
        UUID,
        ForeignKey('conversations.id', ondelete = 'CASCADE'),
        nullable = False,
    )
    run_id = Column(String, nullable = False)
    agent_name = Column(String, nullable = False)
    parent_agent_name = Column(String, nullable = True)
    parent_run_id = Column(String, nullable = True)
    parent_run_step = Column(Integer, nullable = True)
    parent_tool_call_id = Column(String, nullable = True)
    sequence = Column(Integer, nullable = False)
    kind = Column(String, nullable = False)
    message = Column(JSONB, nullable = False)
    created_at = Column(DateTime, nullable = False, default = datetime.now)
