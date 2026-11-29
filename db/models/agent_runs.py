import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Sequence,
    String,
    UniqueConstraint,
    UUID,
    func,
    text,
)

from db.base import Base


agent_run_launch_sequence = Sequence(
    'agent_run_launch_sequence',
    metadata = Base.metadata,
)


class AgentRun(Base):
    '''
        Table to store one invocation of an agent
        Table Name: agent_runs
        Orchestrator reuses one history_id across user turns. Each fresh
        sub-agent invocation gets its own history_id. Parallel siblings
        launched in one batch share launch_sequence and differ by sibling_index.

        Columns:
            id: [UUID] - PK
            conversation_id: [UUID] - FK to conversations.id
            history_id: [UUID] - shared transcript id for this agent
            agent_name: [String] - agent that was invoked
            parent_run_id: [UUID] - FK to agent_runs.id, delegating run
            parent_message_id: [UUID] - FK to messages.id, response that requested this run
            parent_tool_call_id: [String] - tool call that spawned this run
            launch_sequence: [BigInteger] - from agent_run_launch_sequence
            sibling_index: [Integer] - dispatch order within a batch
            status: [String] - running, completed, failed, or cancelled
            created_at: [DateTime]
    '''

    __tablename__ = 'agent_runs'
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'cancelled')",
            name = 'ck_agent_runs_status',
        ),
        CheckConstraint(
            '(parent_run_id IS NULL) = (parent_message_id IS NULL) AND (parent_run_id IS NULL) = (parent_tool_call_id IS NULL)',
            name = 'ck_agent_runs_parent',
        ),
        UniqueConstraint(
            'conversation_id',
            'launch_sequence',
            'sibling_index',
            name = 'uq_agent_runs_conversation_id_launch_sequence_sibling_index',
        ),
        Index(
            'uq_agent_runs_conversation_id_history_id_running',
            'conversation_id',
            'history_id',
            unique = True,
            postgresql_where = text("status = 'running'"),
        ),
        Index(
            'ix_agent_runs_parent_run_id_parent_message_id_parent_tool_call_id',
            'parent_run_id',
            'parent_message_id',
            'parent_tool_call_id',
        ),
        Index(
            'ix_agent_runs_conversation_id_history_id_launch_sequence',
            'conversation_id',
            'history_id',
            'launch_sequence',
        ),
    )

    id = Column(UUID, primary_key = True, default = uuid.uuid4)
    conversation_id = Column(
        UUID,
        ForeignKey('conversations.id', ondelete = 'CASCADE'),
        nullable = False,
    )
    history_id = Column(UUID, nullable = False)
    agent_name = Column(String, nullable = False)
    parent_run_id = Column(
        UUID,
        ForeignKey('agent_runs.id'),
        nullable = True,
    )
    parent_message_id = Column(
        UUID,
        ForeignKey(
            'messages.id',
            use_alter = True,
            name = 'fk_agent_runs_parent_message_id',
        ),
        nullable = True,
    )
    parent_tool_call_id = Column(String, nullable = True)
    launch_sequence = Column(BigInteger, nullable = False)
    sibling_index = Column(Integer, nullable = False, default = 0, server_default = text('0'))
    status = Column(String, nullable = False, default = 'running', server_default = text("'running'"))
    created_at = Column(
        DateTime(timezone = True),
        nullable = False,
        server_default = func.now(),
    )
