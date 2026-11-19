"""Record Pydantic AI history while preserving the identity of each delegation."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic_ai import RunContext
from pydantic_ai.capabilities import (
    AbstractCapability,
    ValidatedToolArgs,
    WrapRunHandler,
    WrapToolExecuteHandler,
)
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.run import AgentRunResult
from pydantic_ai.tools import ToolDefinition

if TYPE_CHECKING:
    from db.operations.messages import RunScope


_turn: ContextVar[tuple[UUID, UUID] | None] = ContextVar('message_turn', default=None)
_parent_call: ContextVar[UUID | None] = ContextVar('parent_tool_call', default=None)


@contextmanager
def capture_turn(conversation_id: UUID, user_message_id: UUID) -> Iterator[None]:
    turn = _turn.set((conversation_id, user_message_id))
    parent = _parent_call.set(None)
    try:
        yield
    finally:
        _parent_call.reset(parent)
        _turn.reset(turn)


def _write(scope: RunScope, messages: list[ModelMessage], start_index: int) -> None:
    from db.base import get_db_session
    from db.operations.messages import save_messages

    with get_db_session() as db, db.begin():
        save_messages(db, scope, messages, start_index=start_index)


class CaptureMessages(AbstractCapability):
    """Bind a separate recorder to each active invocation, including parallel workers."""

    async def for_run(self, ctx: RunContext) -> AbstractCapability:
        turn = _turn.get()
        if turn is None:
            return AbstractCapability()
        if ctx.run_id is None or ctx.agent is None or not ctx.agent.name:
            raise ValueError('Transcript capture requires a named agent and run ID')
        from db.operations.messages import RunScope

        return _RunCapture(RunScope(*turn, UUID(ctx.run_id), ctx.agent.name, _parent_call.get()))


class _RunCapture(AbstractCapability):
    def __init__(self, scope: RunScope):
        self.scope = scope
        self.history: list[ModelMessage] = []
        self.settled = 0
        self.lock = asyncio.Lock()

    def _new_messages(self) -> list[ModelMessage]:
        # Root history includes prior turns, and a resumed child may have prior runs.
        return [message for message in self.history if message.run_id == self.native_run_id]

    async def _checkpoint(self, messages: list[ModelMessage], *, final: bool = False) -> None:
        # Sibling tools may reach this boundary together. Commit the parent response
        # once, before any child can create an FK to one of its delegation parts.
        async with self.lock:
            start = 0 if final else self.settled
            if start >= len(messages):
                return
            task = asyncio.create_task(asyncio.to_thread(_write, self.scope, messages[start:], start))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # A database thread cannot be cancelled; finish its transaction before
                # the final interrupted transcript can write a newer state.
                await task
                raise
            self.settled = len(messages)

    async def wrap_run(self, ctx: RunContext, *, handler: WrapRunHandler) -> AgentRunResult[Any]:
        self.native_run_id = ctx.run_id
        try:
            result = await handler()
        except BaseException:
            # The graph adds partial messages to this live list during unwinding.
            await self._checkpoint(self._new_messages(), final=True)
            raise
        # Reconcile exact final envelopes and part order, including SDK annotations
        # added after an earlier checkpoint.
        await self._checkpoint(result.new_messages(), final=True)
        return result

    async def before_model_request(
        self, ctx: RunContext, request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        self.history = ctx.messages
        await self._checkpoint(self._new_messages())
        return request_context

    async def wrap_tool_execute(
        self, ctx: RunContext, *, call: ToolCallPart, tool_def: ToolDefinition,
        args: ValidatedToolArgs, handler: WrapToolExecuteHandler,
    ) -> Any:
        self.history = ctx.messages
        messages = self._new_messages()
        await self._checkpoint(messages)
        response = messages[-1]
        if not isinstance(response, ModelResponse):
            raise ValueError('Tool execution requires its original model response')
        from db.operations.messages import action_id

        for index, part in enumerate(response.parts):
            if isinstance(part, ToolCallPart) and part.tool_call_id == call.tool_call_id:
                parent = _parent_call.set(action_id(self.scope, len(messages) - 1, index))
                try:
                    return await handler(args)
                finally:
                    _parent_call.reset(parent)
        raise ValueError(f'Tool call {call.tool_call_id!r} is missing from the response')
