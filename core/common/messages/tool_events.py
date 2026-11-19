"""Persist function-tool events and propagate the invoking action to child agents."""

import asyncio
from contextvars import ContextVar
from datetime import datetime
from uuid import UUID

from pydantic_ai import FunctionToolCallEvent, FunctionToolResultEvent
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import RetryPromptPart, ToolReturnPart



# Each parallel delegate inherits its own calling action when its agent starts.
_parent: ContextVar[tuple[UUID, UUID, UUID, str] | None] = ContextVar('tool_event_parent', default=None)


class ChildToolEvents(AbstractCapability):
    async def for_run(self, ctx):
        parent = _parent.get()
        return ToolEvents(*parent) if parent else AbstractCapability()


class ToolEvents(AbstractCapability):
    def __init__(self, conversation_id, user_message_id, parent_id=None, parent_name=None):
        self.conversation_id = conversation_id
        self.prompt_id = user_message_id
        self.parent_id = parent_id
        self.parent_name = parent_name
        self.calls = {}
        self.lock = asyncio.Lock()

    def _insert(self, agent, msg_type, content, **fields):
        from db.base import get_db_session
        from db.operations.messages import messages_ops

        with get_db_session() as db:
            return messages_ops.create_message(
                db, self.conversation_id, msg_type, content, user_message_id=self.prompt_id,
                agent_name=agent, parent_agent_name=self.parent_name, **fields,
            ).id

    async def _call(self, agent, part):
        # The execution hook and stream observer can see the same call in either order.
        async with self.lock:
            if part.tool_call_id not in self.calls:
                from db.operations.messages import parse_tool_args

                args = parse_tool_args(part.args)
                delegate = args.get('agent_name') if part.tool_name == 'delegate_task' and isinstance(args, dict) else None
                self.calls[part.tool_call_id] = await asyncio.to_thread(
                    self._insert, agent, 'tool_call', {'args': args}, parent_message_id=self.parent_id,
                    call_id=part.tool_call_id, tool_name=part.tool_name, delegate_agent_name=delegate,
                    status='running',
                )
            return self.calls[part.tool_call_id]

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        if call.tool_name != 'delegate_task':
            return await handler(args)
        agent = ctx.agent.name
        action = await self._call(agent, call)
        token = _parent.set((self.conversation_id, self.prompt_id, action, agent))
        try:
            return await handler(args)
        finally:
            _parent.reset(token)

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
                user_message_id=self.prompt_id, parent_message_id=action, parent_agent_name=self.parent_name,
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
