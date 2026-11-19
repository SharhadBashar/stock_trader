"""Store native message envelopes and their ordered parts.

Revision ID: 373a710bf016
Revises: fdeae32eaf44
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSON


revision = '373a710bf016'
down_revision = 'fdeae32eaf44'
branch_labels = None
depends_on = None


def _timestamps():
    return [
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        'message_groups',
        sa.Column('id', sa.UUID(), primary_key=True),
        sa.Column('conversation_id', sa.UUID(), sa.ForeignKey('conversations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_message_id', sa.UUID(), nullable=False),
        sa.Column('run_id', sa.UUID(), nullable=False),
        sa.Column('agent_name', sa.Text(), nullable=False),
        sa.Column('parent_tool_call_message_id', sa.UUID(), nullable=True),
        sa.Column('message_kind', sa.Text(), nullable=False),
        sa.Column('message_index', sa.Integer(), nullable=False),
        sa.Column('part_count', sa.Integer(), nullable=False),
        sa.Column('envelope', JSON(), nullable=False),
        sa.Column('include_in_history', sa.Boolean(), server_default=sa.false(), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint('conversation_id', 'id', name='uq_message_groups_conversation_id'),
        sa.UniqueConstraint('run_id', 'message_index', name='uq_message_groups_run_index'),
        sa.CheckConstraint("message_kind IN ('request', 'response')", name='ck_message_groups_kind'),
        sa.CheckConstraint('message_index >= 0 AND part_count >= 0', name='ck_message_groups_positions'),
        sa.CheckConstraint(
            "(envelope ->> 'kind') IS NOT DISTINCT FROM message_kind AND (envelope -> 'parts') IS NULL",
            name='ck_message_groups_envelope',
        ),
    )
    op.create_table(
        'messages',
        sa.Column('id', sa.UUID(), primary_key=True),
        sa.Column('conversation_id', sa.UUID(), sa.ForeignKey('conversations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('message_group_id', sa.UUID(), nullable=False),
        sa.Column('user_message_id', sa.UUID(), nullable=True),
        sa.Column('sequence', sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column('part_index', sa.Integer(), nullable=False),
        sa.Column('part_kind', sa.Text(), nullable=False),
        sa.Column('content', JSON(), nullable=False),
        sa.Column('include_in_history', sa.Boolean(), server_default=sa.false(), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint('conversation_id', 'id', name='uq_messages_conversation_id'),
        sa.UniqueConstraint('message_group_id', 'part_index', name='uq_messages_group_index'),
        sa.UniqueConstraint('sequence', name='uq_messages_sequence'),
        sa.ForeignKeyConstraint(
            ['conversation_id', 'message_group_id'], ['message_groups.conversation_id', 'message_groups.id'],
            name='fk_messages_group', ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['conversation_id', 'user_message_id'], ['messages.conversation_id', 'messages.id'],
            name='fk_messages_turn', deferrable=True, initially='DEFERRED',
        ),
        sa.CheckConstraint('part_index >= 0', name='ck_messages_part_index'),
        sa.CheckConstraint(
            "(user_message_id IS NOT NULL OR part_kind = 'user-prompt') AND id IS DISTINCT FROM user_message_id",
            name='ck_messages_turn',
        ),
        sa.CheckConstraint("(content ->> 'part_kind') IS NOT DISTINCT FROM part_kind", name='ck_messages_content'),
    )
    # The turn's first group and its prompt part are created in the same transaction.
    for name, column in (
        ('fk_message_groups_turn', 'user_message_id'),
        ('fk_message_groups_delegation', 'parent_tool_call_message_id'),
    ):
        op.create_foreign_key(
            name, 'message_groups', 'messages', ['conversation_id', column], ['conversation_id', 'id'],
            deferrable=True, initially='DEFERRED',
        )
    op.create_index('ix_messages_conversation_sequence', 'messages', ['conversation_id', 'sequence'])
    op.create_index('ix_messages_turn_sequence', 'messages', ['user_message_id', 'sequence'])
    op.create_index('ix_message_groups_turn', 'message_groups', ['user_message_id'])
    op.create_index('ix_message_groups_delegation', 'message_groups', ['parent_tool_call_message_id'])
    op.create_index(
        'ix_message_groups_history', 'message_groups', ['conversation_id', 'user_message_id', 'message_index'],
        postgresql_where=sa.text(
            'parent_tool_call_message_id IS NULL AND include_in_history AND archived_at IS NULL'
        ),
    )
    op.execute("""
        CREATE FUNCTION set_conversation_message_updated_at() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.updated_at := statement_timestamp();
            RETURN NEW;
        END;
        $$
    """)
    for table in ('message_groups', 'messages'):
        op.execute(
            f'CREATE TRIGGER set_updated_at BEFORE UPDATE ON {table} '
            'FOR EACH ROW EXECUTE FUNCTION set_conversation_message_updated_at()'
        )


def downgrade() -> None:
    op.drop_constraint('fk_message_groups_delegation', 'message_groups', type_='foreignkey')
    op.drop_constraint('fk_message_groups_turn', 'message_groups', type_='foreignkey')
    op.drop_table('messages')
    op.drop_table('message_groups')
    op.execute('DROP FUNCTION set_conversation_message_updated_at()')
