'''
Save one chat turn into messages and agent_runs.

stream() creates a MessageSaver and calls handle() for the orchestrator.
persist_subagent_events is plugged into SubAgents, so Robinhood, Liquid,
and their nested agents write too, on the same turn.

Each agent gets its own agent_runs row. Messages are append-only.
'''

import asyncio
import json
import logging

from collections.abc import AsyncIterable, Sequence
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from pydantic_ai import AgentRunResultEvent, FunctionToolCallEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage, ToolCallPart
from pydantic_ai.tools import RunContext
from pydantic_ai_harness.sub_agents import DelegationFinishedEvent

from db.base import get_db_session
from db.operations.messages import messages_ops

logger = logging.getLogger(__name__)

# Nested agents look this up so we do not pass the saver as an argument.
_active: ContextVar['MessageSaver | None'] = ContextVar('message_saver', default = None)


def _delegate_args(part: ToolCallPart) -> tuple[str, str] | None:
    '''agent_name and task from a delegate_task call.'''
    args = part.args
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return None
    if not isinstance(args, dict):
        return None
    name, task = args.get('agent_name'), args.get('task')
    if isinstance(name, str) and isinstance(task, str):
        return name, task
    return None


class _AgentRun:
    '''Live state for one agent_runs row.'''

    def __init__(
        self,
        *,
        is_root: bool = False,
        run_id: UUID | None = None,
        tool_call_id: str | None = None,
        agent_name: str | None = None,
        task: str | None = None,
    ):
        self.is_root = is_root
        self.run_id = run_id
        self.saved = 0
        self.status = 'running'
        self.tool_call_id = tool_call_id
        self.agent_name = agent_name
        self.task = task
        self.pydantic_run_id: str | None = None
        self.last_response_id: UUID | None = None


class MessageSaver:
    def __init__(self, conversation_id: UUID, agent_name: str):
        self.conversation_id = conversation_id
        self.agent_name = agent_name
        self._lock = asyncio.Lock()
        self._root = _AgentRun(is_root = True)
        self._children: list[_AgentRun] = []
        self._token: Any = None

    def start(self) -> None:
        self._token = _active.set(self)

    def stop(self) -> None:
        if self._token is not None:
            _active.reset(self._token)
            self._token = None

    async def handle(
        self,
        event: AgentStreamEvent | AgentRunResultEvent,
        messages: Sequence[ModelMessage],
    ) -> None:
        '''Orchestrator event from stream().'''
        async with self._lock:
            self._on_event(self._root, event, messages)

    async def handle_child(self, ctx: RunContext[Any], event: AgentStreamEvent) -> None:
        async with self._lock:
            run = self._find_child(ctx)
            if run is None:
                return
            if isinstance(event, FunctionToolCallEvent):
                self._on_event(run, event, list(ctx.messages))
            elif isinstance(event, AgentRunResultEvent):
                self._on_event(run, event, list(event.result.new_messages()))
            elif isinstance(event, DelegationFinishedEvent):
                self._on_event(run, event, ())

    async def finish_child(self, ctx: RunContext[Any]) -> None:
        async with self._lock:
            run = self._find_child(ctx)
            if run is not None:
                self._save(run, list(ctx.messages), done = True, status = 'completed')

    async def abort(self, status: str) -> None:
        async with self._lock:
            for run in [self._root, *self._children]:
                self._set_status(run, status)

    def _on_event(
        self,
        run: _AgentRun,
        event: AgentStreamEvent | AgentRunResultEvent,
        messages: Sequence[ModelMessage],
    ) -> None:
        if isinstance(event, FunctionToolCallEvent):
            self._save(run, messages, done = False)
            self._open_child(run, event)
        elif isinstance(event, AgentRunResultEvent):
            status = 'completed' if run.is_root else None
            self._save(run, messages, done = True, status = status)
        elif isinstance(event, DelegationFinishedEvent):
            self._close_child(event)

    def _save(
        self,
        run: _AgentRun,
        messages: Sequence[ModelMessage],
        *,
        done: bool,
        status: str | None = None,
    ) -> None:
        new = list(messages[run.saved:])
        # A trailing request is the next model call still in flight. Wait for it.
        if not done and new and getattr(new[-1], 'kind', None) == 'request':
            new = new[:-1]
        if new:
            self._write(run, new)
        if status:
            self._set_status(run, status)

    def _write(self, run: _AgentRun, new: Sequence[ModelMessage]) -> None:
        with get_db_session() as db:
            if run.is_root and run.run_id is None:
                first, *rest = list(new)
                db_run, row = messages_ops.start_root_run(
                    db,
                    conversation_id = self.conversation_id,
                    agent_name = self.agent_name,
                    first_message = first,
                )
                run.run_id = db_run.id
                run.saved = 1
                self._note_response(run, [row])
                new = rest
            if not new or run.run_id is None:
                return
            rows = messages_ops.append_messages(
                db,
                self.conversation_id,
                run.run_id,
                new,
            )
            run.saved += len(new)
            self._note_response(run, rows)

    def _note_response(self, run: _AgentRun, rows: Sequence[Any]) -> None:
        for row in rows:
            if row.kind == 'response':
                run.last_response_id = row.id

    def _open_child(self, parent: _AgentRun, event: FunctionToolCallEvent) -> None:
        if event.part.tool_name != 'delegate_task':
            return
        args = _delegate_args(event.part)
        if args is None or parent.last_response_id is None:
            return
        name, task = args
        with get_db_session() as db:
            row = messages_ops.start_run(
                db,
                message_id = parent.last_response_id,
                agent_name = name,
                parent_tool_call_id = event.tool_call_id,
            )
        self._children.append(_AgentRun(
            run_id = row.id,
            tool_call_id = event.tool_call_id,
            agent_name = name,
            task = task,
        ))

    def _find_child(self, ctx: RunContext[Any]) -> _AgentRun | None:
        # Match this nested stream to the child row we opened on delegate_task.
        for child in self._children:
            if child.pydantic_run_id == ctx.run_id:
                return child
        name = ctx.agent.name if ctx.agent is not None else None
        prompt = ctx.prompt if isinstance(ctx.prompt, str) else None
        for child in self._children:
            if child.pydantic_run_id is not None:
                continue
            if name is not None and child.agent_name != name:
                continue
            if prompt is not None and child.task != prompt:
                continue
            child.pydantic_run_id = ctx.run_id
            return child
        return None

    def _close_child(self, event: DelegationFinishedEvent) -> None:
        if not event.tool_call_id:
            return
        status = {'ok': 'completed', 'cancelled': 'cancelled'}.get(event.outcome, 'failed')
        for child in self._children:
            if child.tool_call_id == event.tool_call_id:
                self._set_status(child, status)
                return

    def _set_status(self, run: _AgentRun, status: str) -> None:
        if run.run_id is None or run.status != 'running':
            return
        with get_db_session() as db:
            messages_ops.finish_run(db, run.run_id, status)
        run.status = status


async def persist_subagent_events(
    ctx: RunContext[Any],
    events: AsyncIterable[AgentStreamEvent],
) -> None:
    '''Save Robinhood / Liquid / nested agent messages on the same turn.'''
    saver = _active.get()
    async for event in events:
        if saver is None:
            continue
        try:
            await saver.handle_child(ctx, event)
        except Exception:
            logger.exception('Failed to persist sub-agent messages')
    if saver is not None:
        try:
            await saver.finish_child(ctx)
        except Exception:
            logger.exception('Failed to persist final sub-agent messages')
