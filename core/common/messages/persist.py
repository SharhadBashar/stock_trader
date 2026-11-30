import asyncio
import json
import logging

from collections.abc import AsyncIterable, Callable, Sequence
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from pydantic_ai import (
    AgentRunResultEvent,
    FunctionToolCallEvent,
)
from pydantic_ai.messages import (
    AgentStreamEvent,
    ModelMessage,
    ToolCallPart,
)
from pydantic_ai.tools import RunContext
from pydantic_ai_harness.sub_agents import DelegationFinishedEvent
from sqlalchemy.orm import Session

from db.base import get_db_session
from db.operations.agent_runs import tool_call_ids
from db.operations.messages import messages_ops

logger = logging.getLogger(__name__)

DELEGATE_TOOL_NAME = 'delegate_task'

SessionFactory = Callable[[], AbstractContextManager[Session]]

_recorder: ContextVar['MessageTurnRecorder | None'] = ContextVar(
    'message_turn_recorder',
    default = None,
)


def current_recorder() -> 'MessageTurnRecorder | None':
    return _recorder.get()


def _tool_args(part: ToolCallPart) -> dict[str, Any]:
    args = part.args
    if isinstance(args, str):
        try:
            loaded = json.loads(args)
        except json.JSONDecodeError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    if isinstance(args, dict):
        return args
    return {}


def _completed_messages(
    messages: Sequence[ModelMessage],
    saved: int,
    *,
    include_trailing_request: bool,
) -> list[ModelMessage]:
    new = list(messages[saved:])
    if not new:
        return []
    if include_trailing_request:
        return new
    last = new[-1]
    if getattr(last, 'kind', None) == 'request':
        return new[:-1]
    return new


@dataclass
class _ChildBinding:
    run_id: UUID
    tool_call_id: str
    agent_name: str
    task: str
    pydantic_run_id: str | None = None


@dataclass
class _RunState:
    run_id: UUID
    saved: int = 0
    is_root: bool = False
    started: bool = False
    status: str = 'running'


@dataclass
class MessageTurnRecorder:
    conversation_id: UUID
    agent_name: str
    session_factory: SessionFactory = field(default = get_db_session)
    history_len: int = 0
    root_run_id: UUID = field(default_factory = uuid4)
    _lock: asyncio.Lock = field(default_factory = asyncio.Lock)
    _root: _RunState = field(init = False)
    _runs: dict[UUID, _RunState] = field(default_factory = dict)
    _by_pydantic_run_id: dict[str, UUID] = field(default_factory = dict)
    _pending_children: list[_ChildBinding] = field(default_factory = list)
    _token: Any = field(default = None, init = False)

    def __post_init__(self) -> None:
        self._root = _RunState(run_id = self.root_run_id, is_root = True)

    def activate(self) -> None:
        self._token = _recorder.set(self)

    def deactivate(self) -> None:
        if self._token is not None:
            _recorder.reset(self._token)
            self._token = None

    async def flush_root(
        self,
        messages: Sequence[ModelMessage],
        *,
        finished: bool = False,
        status: str | None = None,
    ) -> None:
        native = list(messages[self.history_len:])
        await self._flush_run(self._root, native, finished = finished, status = status)

    async def handle_parent_event(self, event: AgentStreamEvent | AgentRunResultEvent) -> None:
        if isinstance(event, FunctionToolCallEvent):
            await self._maybe_start_child(self._root, event)
        elif isinstance(event, DelegationFinishedEvent):
            await self._finish_child(event)

    async def handle_child_event(self, ctx: RunContext[Any], event: AgentStreamEvent) -> None:
        run_state = await self._bind_child(ctx)
        if run_state is None:
            return
        if isinstance(event, FunctionToolCallEvent):
            await self._flush_run(run_state, list(ctx.messages), finished = False)
            await self._maybe_start_child(run_state, event)
        elif isinstance(event, AgentRunResultEvent):
            await self._flush_run(
                run_state,
                list(event.result.new_messages()),
                finished = True,
            )
        elif isinstance(event, DelegationFinishedEvent):
            await self._finish_child(event)

    async def finish_child_context(self, ctx: RunContext[Any]) -> None:
        run_state = await self._bind_child(ctx)
        if run_state is None:
            return
        await self._flush_run(run_state, list(ctx.messages), finished = True)

    async def finish_open_runs(self, status: str) -> None:
        async with self._lock:
            for run_state in list(self._runs.values()) + [self._root]:
                if run_state.started and run_state.status == 'running':
                    self._finish_run_locked(run_state, status)

    async def _bind_child(self, ctx: RunContext[Any]) -> _RunState | None:
        pydantic_run_id = ctx.run_id
        if pydantic_run_id and pydantic_run_id in self._by_pydantic_run_id:
            return self._runs[self._by_pydantic_run_id[pydantic_run_id]]

        agent_name = ctx.agent.name if ctx.agent is not None else None
        prompt = ctx.prompt if isinstance(ctx.prompt, str) else None
        async with self._lock:
            for pending in self._pending_children:
                if pending.pydantic_run_id is not None:
                    continue
                if agent_name is not None and pending.agent_name != agent_name:
                    continue
                if prompt is not None and pending.task != prompt:
                    continue
                pending.pydantic_run_id = pydantic_run_id
                if pydantic_run_id:
                    self._by_pydantic_run_id[pydantic_run_id] = pending.run_id
                return self._runs[pending.run_id]
        return None

    async def _maybe_start_child(self, parent_state: _RunState, event: FunctionToolCallEvent) -> None:
        if event.part.tool_name != DELEGATE_TOOL_NAME:
            return
        args = _tool_args(event.part)
        agent_name = args.get('agent_name')
        task = args.get('task')
        if not isinstance(agent_name, str) or not isinstance(task, str):
            return
        async with self._lock:
            parent_message_id = self._parent_response_id_locked(
                parent_state,
                event.tool_call_id,
            )
            if parent_message_id is None:
                logger.warning(
                    'Cannot start child run %s; parent response is not saved yet',
                    event.tool_call_id,
                )
                return
            with self.session_factory() as db:
                run = messages_ops.start_run(
                    db,
                    message_id = parent_message_id,
                    agent_name = agent_name,
                    parent_tool_call_id = event.tool_call_id,
                )
            child_state = _RunState(run_id = run.id, started = True)
            self._runs[run.id] = child_state
            self._pending_children.append(_ChildBinding(
                run_id = run.id,
                tool_call_id = event.tool_call_id,
                agent_name = agent_name,
                task = task,
            ))

    async def _finish_child(self, event: DelegationFinishedEvent) -> None:
        tool_call_id = event.tool_call_id
        if not tool_call_id:
            return
        if event.outcome == 'ok':
            status = 'completed'
        elif event.outcome == 'cancelled':
            status = 'cancelled'
        else:
            status = 'failed'
        async with self._lock:
            for pending in self._pending_children:
                if pending.tool_call_id != tool_call_id:
                    continue
                run_state = self._runs.get(pending.run_id)
                if run_state is not None and run_state.status == 'running':
                    self._finish_run_locked(run_state, status)
                return

    def _parent_response_id_locked(self, parent_state: _RunState, tool_call_id: str) -> UUID | None:
        with self.session_factory() as db:
            rows = messages_ops.get_run_messages(db, parent_state.run_id)
        for row in reversed(rows):
            if row.kind != 'response':
                continue
            if tool_call_id in tool_call_ids(row.payload):
                return row.id
        return None

    async def _flush_run(
        self,
        run_state: _RunState,
        messages: Sequence[ModelMessage],
        *,
        finished: bool,
        status: str | None = None,
    ) -> None:
        async with self._lock:
            to_save = _completed_messages(
                messages,
                run_state.saved,
                include_trailing_request = finished,
            )
            if to_save:
                self._save_locked(run_state, to_save)
            if status is not None and run_state.started and run_state.status == 'running':
                self._finish_run_locked(run_state, status)

    def _save_locked(self, run_state: _RunState, to_save: Sequence[ModelMessage]) -> None:
        with self.session_factory() as db:
            if run_state.is_root and not run_state.started:
                first, *rest = list(to_save)
                run, _row = messages_ops.start_root_run(
                    db,
                    conversation_id = self.conversation_id,
                    agent_name = self.agent_name,
                    first_message = first,
                    run_id = run_state.run_id,
                )
                run_state.run_id = run.id
                run_state.started = True
                run_state.saved = 1
                if rest:
                    messages_ops.append_messages(
                        db,
                        self.conversation_id,
                        run_state.run_id,
                        rest,
                    )
                    run_state.saved += len(rest)
                return
            if not run_state.started:
                raise ValueError('child run must be started before messages are saved')
            messages_ops.append_messages(
                db,
                self.conversation_id,
                run_state.run_id,
                to_save,
            )
            run_state.saved += len(to_save)

    def _finish_run_locked(self, run_state: _RunState, status: str) -> None:
        if not run_state.started:
            return
        with self.session_factory() as db:
            messages_ops.finish_run(db, run_state.run_id, status)
        run_state.status = status


async def persist_subagent_events(
    ctx: RunContext[Any],
    events: AsyncIterable[AgentStreamEvent],
) -> None:
    recorder = current_recorder()
    async for event in events:
        if recorder is not None:
            try:
                await recorder.handle_child_event(ctx, event)
            except Exception:
                logger.exception('Failed to persist sub-agent message history')
    if recorder is not None:
        try:
            await recorder.finish_child_context(ctx)
        except Exception:
            logger.exception('Failed to persist final sub-agent messages')
