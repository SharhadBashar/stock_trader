'''Write one chat turn to messages and agent_runs. Append-only.'''

import asyncio
import json
import logging

from collections.abc import AsyncIterable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic_ai import AgentRunResultEvent, FunctionToolCallEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from pydantic_ai.tools import RunContext

from db.base import get_db_session
from db.operations.messages import messages_ops

logger = logging.getLogger(__name__)

_active: ContextVar['MessageSaver | None'] = ContextVar('message_saver', default = None)


@dataclass
class _Run:
    is_root: bool = False
    run_id: UUID | None = None
    saved: int = 0
    status: str = 'running'
    last_response_id: UUID | None = None
    tool_call_id: str | None = None
    agent_name: str | None = None
    task: str | None = None
    ctx_id: str | None = None


class MessageSaver:
    def __init__(self, conversation_id: UUID, agent_name: str):
        self.conversation_id = conversation_id
        self.agent_name = agent_name
        self._lock = asyncio.Lock()
        self._root = _Run(is_root = True)
        self._children: list[_Run] = []
        self._token: Any = None

    def start(self) -> None:
        self._token = _active.set(self)

    def stop(self) -> None:
        if self._token is not None:
            _active.reset(self._token)
            self._token = None

    async def handle(self, event: AgentStreamEvent | AgentRunResultEvent, messages: Sequence[ModelMessage]) -> None:
        async with self._lock:
            done = isinstance(event, AgentRunResultEvent)
            self._write(self._root, messages, done = done, status = 'completed' if done else None)
            if isinstance(event, FunctionToolCallEvent):
                self._open_child(self._root, event)

    async def abort(self, status: str) -> None:
        async with self._lock:
            for run in [self._root, *self._children]:
                self._finish(run, status)

    async def _child_event(self, ctx: RunContext[Any], event: AgentStreamEvent) -> None:
        async with self._lock:
            run = self._child(ctx)
            if run is None:
                return
            if isinstance(event, FunctionToolCallEvent):
                self._write(run, list(ctx.messages), done = False)
                self._open_child(run, event)
            elif isinstance(event, AgentRunResultEvent):
                self._write(run, list(event.result.new_messages()), done = True)

    async def _child_done(self, ctx: RunContext[Any]) -> None:
        async with self._lock:
            run = self._child(ctx)
            if run is not None:
                self._write(run, list(ctx.messages), done = True, status = 'completed')

    def _write(
        self,
        run: _Run,
        messages: Sequence[ModelMessage],
        *,
        done: bool,
        status: str | None = None,
    ) -> None:
        new = list(messages[run.saved:])
        if not done and new and getattr(new[-1], 'kind', None) == 'request':
            new = new[:-1]
        if new:
            with get_db_session() as db:
                if run.is_root and run.run_id is None:
                    first, *rest = new
                    db_run, row = messages_ops.start_root_run(
                        db,
                        conversation_id = self.conversation_id,
                        agent_name = self.agent_name,
                        first_message = first,
                    )
                    run.run_id = db_run.id
                    run.saved = 1
                    if row.kind == 'response':
                        run.last_response_id = row.id
                    new = rest
                if new and run.run_id is not None:
                    rows = messages_ops.append_messages(
                        db,
                        self.conversation_id,
                        run.run_id,
                        new,
                    )
                    run.saved += len(new)
                    for row in rows:
                        if row.kind == 'response':
                            run.last_response_id = row.id
        if status:
            self._finish(run, status)

    def _open_child(self, parent: _Run, event: FunctionToolCallEvent) -> None:
        if event.part.tool_name != 'delegate_task' or parent.last_response_id is None:
            return
        args = event.part.args
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                return
        if not isinstance(args, dict):
            return
        name, task = args.get('agent_name'), args.get('task')
        if not isinstance(name, str) or not isinstance(task, str):
            return
        with get_db_session() as db:
            row = messages_ops.start_run(
                db,
                message_id = parent.last_response_id,
                agent_name = name,
                parent_tool_call_id = event.tool_call_id,
            )
        self._children.append(_Run(
            run_id = row.id,
            tool_call_id = event.tool_call_id,
            agent_name = name,
            task = task,
        ))

    def _child(self, ctx: RunContext[Any]) -> _Run | None:
        for run in self._children:
            if run.ctx_id == ctx.run_id:
                return run
        name = ctx.agent.name if ctx.agent is not None else None
        prompt = ctx.prompt if isinstance(ctx.prompt, str) else None
        for run in self._children:
            if run.ctx_id is not None:
                continue
            if name is not None and run.agent_name != name:
                continue
            if prompt is not None and run.task != prompt:
                continue
            run.ctx_id = ctx.run_id
            return run
        return None

    def _finish(self, run: _Run, status: str) -> None:
        if run.run_id is None or run.status != 'running':
            return
        with get_db_session() as db:
            messages_ops.finish_run(db, run.run_id, status)
        run.status = status


async def persist_subagent_events(ctx: RunContext[Any], events: AsyncIterable[AgentStreamEvent]) -> None:
    saver = _active.get()
    async for event in events:
        if saver is None:
            continue
        try:
            await saver._child_event(ctx, event)
        except Exception:
            logger.exception('Failed to persist sub-agent messages')
    if saver is not None:
        try:
            await saver._child_done(ctx)
        except Exception:
            logger.exception('Failed to persist final sub-agent messages')
