"""Persist function-tool events observed in the orchestrator stream."""

import asyncio
from datetime import datetime

from pydantic_ai import FunctionToolCallEvent, FunctionToolResultEvent
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import RetryPromptPart, ToolReturnPart


class ToolEvents(AbstractCapability):
    def __init__(self, conversation_id, user_message_id):
        self.conversation_id = conversation_id
        self.prompt_id = user_message_id
        self.calls = {}

    def _insert(self, agent, msg_type, content, **fields):
        from db.base import get_db_session
        from db.operations.messages import messages_ops

        with get_db_session() as db:
            return messages_ops.create_message(
                db, self.conversation_id, msg_type, content, user_message_id=self.prompt_id,
                agent_name=agent, **fields,
            ).id

    async def _call(self, agent, part):
        from db.operations.messages import parse_tool_args

        args = parse_tool_args(part.args)
        delegate = args.get('agent_name') if part.tool_name == 'delegate_task' and isinstance(args, dict) else None
        self.calls[part.tool_call_id] = await asyncio.to_thread(
            self._insert, agent, 'tool_call', {'args': args}, call_id=part.tool_call_id,
            tool_name=part.tool_name, delegate_agent_name=delegate, status='running',
        )

    def _finish(self, agent, part, action):
        from db.base import get_db_session
        from db.models.messages import Message
        from db.operations.messages import messages_ops

        failed = isinstance(part, RetryPromptPart) or getattr(part, 'outcome', 'success') != 'success'
        status = 'error' if failed else 'completed'
        with get_db_session() as db:
            call = db.get(Message, action)
            call.status = status
            call.updated_at = datetime.now()
            messages_ops.create_message(
                db, self.conversation_id, 'tool_result', {'error' if failed else 'result': part.content},
                user_message_id=self.prompt_id, parent_message_id=action,
                agent_name=agent, tool_name=call.tool_name, call_id=part.tool_call_id, status=status,
            )

    async def wrap_run_event_stream(self, ctx, *, stream):
        async for event in stream:
            if isinstance(event, FunctionToolCallEvent):
                await self._call(ctx.agent.name, event.part)
            elif isinstance(event, FunctionToolResultEvent) and isinstance(event.part, (ToolReturnPart, RetryPromptPart)):
                action = self.calls.pop(event.tool_call_id)
                await asyncio.to_thread(self._finish, ctx.agent.name, event.part, action)
            yield event
