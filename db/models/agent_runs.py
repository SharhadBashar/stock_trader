import uuid

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    UUID,
    func,
    text,
)

from db.base import Base


class AgentRun(Base):
    '''
        Table to store one invocation of an agent
        Table Name: agent_runs
        message_id is the message that triggered this run: the user request
        in the orchestrator run, or the parent ModelResponse that contains
        the tool call for a sub-agent. Runs that share a message_id ran in
        parallel. Parent run is messages.run_id of this message_id.
        parent_tool_call_id is null only for the root orchestrator run.

        Columns:
            id: [UUID] - PK
            message_id: [UUID] - FK to messages.id, trigger message
            agent_name: [String] - agent that was invoked
            parent_tool_call_id: [String] - tool call that spawned this run
            status: [String] - running, completed, failed, or cancelled
            created_at: [DateTime]
    '''

    __tablename__ = 'agent_runs'
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'cancelled')",
            name = 'ck_agent_runs_status',
        ),
        Index('ix_agent_runs_message_id', 'message_id'),
    )

    id = Column(UUID, primary_key = True, default = uuid.uuid4)
    message_id = Column(
        UUID,
        ForeignKey(
            'messages.id',
            use_alter = True,
            name = 'fk_agent_runs_message_id',
            deferrable = True,
            initially = 'DEFERRED',
        ),
        nullable = False,
    )
    agent_name = Column(String, nullable = False)
    parent_tool_call_id = Column(String, nullable = True)
    status = Column(String, nullable = False, default = 'running', server_default = text("'running'"))
    created_at = Column(
        DateTime(timezone = True),
        nullable = False,
        server_default = func.now(),
    )
