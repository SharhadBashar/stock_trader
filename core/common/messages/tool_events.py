"""Persist function-tool events observed in the orchestrator stream."""

import asyncio
from contextvars import ContextVar
from datetime import datetime

from pydantic_ai import FunctionToolCallEvent, FunctionToolResultEvent
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.agent.wrapper import WrapperAgent
from pydantic_ai.messages import BaseToolCallPart, BaseToolReturnPart, RetryPromptPart, ToolReturnPart


_delegation: ContextVar[tuple | None] = ContextVar('delegation_message', default=None)


class RecordingChildAgent(WrapperAgent):
    async def run(self, *args, **kwargs):
        parent = _delegation.get()
        if parent is None:
            return await self.wrapped.run(*args, **kwargs)
        conversation_id, prompt_id, parent_id, parent_name = parent
        recorder = ToolEvents(conversation_id, prompt_id, parent_id, parent_name)
        # The execution hook only carries ancestry into nested delegations.
        # Child tool calls/results are persisted below from the completed transcript.
        kwargs['capabilities'] = [*(kwargs.get('capabilities') or []), DelegationLinks(recorder)]
        result = await self.wrapped.run(*args, **kwargs)
        await recorder.save_child_messages(self.name, result.new_messages())
        return result


class DelegationLinks(AbstractCapability):
    def __init__(self, recorder):
        self.recorder = recorder

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        return await self.recorder.wrap_tool_execute(
            ctx, call=call, tool_def=tool_def, args=args, handler=handler,
        )


class ToolEvents(AbstractCapability):
    def __init__(self, conversation_id, user_message_id, parent_id=None, parent_name=None):
        self.conversation_id = conversation_id
        self.prompt_id = user_message_id
        self.calls = {}
        self.parent_id = parent_id
        self.parent_name = parent_name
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
        from db.operations.messages import parse_tool_args

        async with self.lock:
            if part.tool_call_id in self.calls:
                return self.calls[part.tool_call_id]
            args = parse_tool_args(part.args)
            delegate = args.get('agent_name') if part.tool_name == 'delegate_task' and isinstance(args, dict) else None
            action = await asyncio.to_thread(
                self._insert, agent, 'tool_call', {'args': args}, call_id=part.tool_call_id,
                parent_message_id=self.parent_id, tool_name=part.tool_name,
                delegate_agent_name=delegate, status='running',
            )
            self.calls[part.tool_call_id] = action
            return action

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        if call.tool_name != 'delegate_task':
            return await handler(args)
        action = await self._call(ctx.agent.name, call)
        token = _delegation.set((self.conversation_id, self.prompt_id, action, ctx.agent.name))
        try:
            return await handler(args)
        finally:
            _delegation.reset(token)

    async def save_child_messages(self, agent, messages):
        for message in messages:
            for part in message.parts:
                if isinstance(part, BaseToolCallPart):
                    await self._call(agent, part)
                elif isinstance(part, (BaseToolReturnPart, RetryPromptPart)) and part.tool_call_id:
                    action = self.calls.pop(part.tool_call_id)
                    await asyncio.to_thread(self._finish, agent, part, action)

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
