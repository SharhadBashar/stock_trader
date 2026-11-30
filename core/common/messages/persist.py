'''Write messages and agent_runs for one chat turn.'''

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
from db.operations.agent_runs import agent_runs_ops
from db.operations.messages import messages_ops

logger = logging.getLogger(__name__)
_active: ContextVar['MessageSaver | None'] = ContextVar('message_saver', default = None)


@dataclass
class _Run:
    is_root: bool = False
    run_id: UUID | None = None
    saved: int = 0
    last_response_id: UUID | None = None
    agent_name: str | None = None
    ctx_id: str | None = None


def _agent_name(args: Any) -> str | None:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return None
    if isinstance(args, dict) and isinstance(args.get('agent_name'), str):
        return args['agent_name']
    return None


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

    async def handle(self, event: AgentStreamEvent | AgentRunResultEvent, messages: Sequence[ModelMessage]) -> None:
        async with self._lock:
            done = isinstance(event, AgentRunResultEvent)
            self._save(self._root, messages, done)
            if isinstance(event, FunctionToolCallEvent):
                self._spawn(self._root, event)
            if done:
                self._done(self._root, 'completed')

    async def abort(self, status: str) -> None:
        async with self._lock:
            self._done(self._root, status)
            for run in self._children:
                self._done(run, status)

    async def child_stream(self, ctx: RunContext[Any], events: AsyncIterable[AgentStreamEvent]) -> None:
        async for event in events:
            async with self._lock:
                run = self._bind(ctx)
                if run is None:
                    continue
                if isinstance(event, FunctionToolCallEvent):
                    self._save(run, list(ctx.messages), False)
                    self._spawn(run, event)
                elif isinstance(event, AgentRunResultEvent):
                    self._save(run, list(event.result.new_messages()), True)
        async with self._lock:
            run = self._bind(ctx)
            if run is not None:
                self._save(run, list(ctx.messages), True)
                self._done(run, 'completed')

    def _save(self, run: _Run, messages: Sequence[ModelMessage], done: bool) -> None:
        new = list(messages[run.saved:])
        if not done and new and getattr(new[-1], 'kind', None) == 'request':
            new = new[:-1]
        if not new:
            return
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

    def _spawn(self, parent: _Run, event: FunctionToolCallEvent) -> None:
        name = _agent_name(event.part.args)
        if event.part.tool_name != 'delegate_task' or parent.last_response_id is None or name is None:
            return
        with get_db_session() as db:
            row = agent_runs_ops.start_run(
                db,
                message_id = parent.last_response_id,
                agent_name = name,
                parent_tool_call_id = event.tool_call_id,
            )
        self._children.append(_Run(run_id = row.id, agent_name = name))

    def _bind(self, ctx: RunContext[Any]) -> _Run | None:
        for run in self._children:
            if run.ctx_id == ctx.run_id:
                return run
        name = ctx.agent.name if ctx.agent is not None else None
        for run in self._children:
            if run.ctx_id is None and (name is None or run.agent_name == name):
                run.ctx_id = ctx.run_id
                return run
        return None

    def _done(self, run: _Run, status: str) -> None:
        if run.run_id is None:
            return
        with get_db_session() as db:
            agent_runs_ops.finish_run(db, run.run_id, status)


async def persist_subagent_events(ctx: RunContext[Any], events: AsyncIterable[AgentStreamEvent]) -> None:
    saver = _active.get()
    if saver is None:
        async for _ in events:
            pass
        return
    try:
        await saver.child_stream(ctx, events)
    except Exception:
        logger.exception('Failed to persist sub-agent messages')
