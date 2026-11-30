import asyncio
import json
import logging

from collections.abc import AsyncIterable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from uuid import UUID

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

from db.base import get_db_session
from db.operations.messages import messages_ops

logger = logging.getLogger(__name__)

DELEGATE_TOOL_NAME = 'delegate_task'

_recorder: ContextVar['MessageTurnRecorder | None'] = ContextVar(
    'message_turn_recorder',
    default = None,
)


def current_recorder() -> 'MessageTurnRecorder | None':
    return _recorder.get()


def _tool_args(part: ToolCallPart) -> dict[str, Any]:
    args = part.args
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            loaded = json.loads(args)
        except json.JSONDecodeError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def _unsaved(messages: Sequence[ModelMessage], saved: int, finished: bool) -> list[ModelMessage]:
    new = list(messages[saved:])
    if not finished and new and getattr(new[-1], 'kind', None) == 'request':
        return new[:-1]
    return new


def _status_from_outcome(outcome: str) -> str:
    if outcome == 'ok':
        return 'completed'
    if outcome == 'cancelled':
        return 'cancelled'
    return 'failed'


@dataclass
class _Run:
    run_id: UUID | None = None
    saved: int = 0
    started: bool = False
    is_root: bool = False
    status: str = 'running'
    tool_call_id: str | None = None
    agent_name: str | None = None
    task: str | None = None
    pydantic_run_id: str | None = None
    last_response_id: UUID | None = None


class MessageTurnRecorder:
    def __init__(self, conversation_id: UUID, agent_name: str):
        self.conversation_id = conversation_id
        self.agent_name = agent_name
        self._lock = asyncio.Lock()
        self._root = _Run(is_root = True)
        self._children: list[_Run] = []
        self._by_pydantic_run_id: dict[str, _Run] = {}
        self._token: Any = None

    def activate(self) -> None:
        self._token = _recorder.set(self)

    def deactivate(self) -> None:
        if self._token is not None:
            _recorder.reset(self._token)
            self._token = None

    async def on_root_event(
        self,
        event: AgentStreamEvent | AgentRunResultEvent,
        messages: Sequence[ModelMessage],
    ) -> None:
        async with self._lock:
            if isinstance(event, (FunctionToolCallEvent, AgentRunResultEvent)):
                finished = isinstance(event, AgentRunResultEvent)
                self._flush(
                    self._root,
                    messages,
                    finished = finished,
                    status = 'completed' if finished else None,
                )
            if isinstance(event, FunctionToolCallEvent):
                self._start_child(self._root, event)
            elif isinstance(event, DelegationFinishedEvent):
                self._mark_child(event)

    async def handle_child_event(self, ctx: RunContext[Any], event: AgentStreamEvent) -> None:
        async with self._lock:
            run = self._bind(ctx)
            if run is None:
                return
            if isinstance(event, FunctionToolCallEvent):
                self._flush(run, list(ctx.messages), finished = False)
                self._start_child(run, event)
            elif isinstance(event, AgentRunResultEvent):
                self._flush(run, list(event.result.new_messages()), finished = True)
            elif isinstance(event, DelegationFinishedEvent):
                self._mark_child(event)

    async def finish_child_context(self, ctx: RunContext[Any]) -> None:
        async with self._lock:
            run = self._bind(ctx)
            if run is None:
                return
            self._flush(run, list(ctx.messages), finished = True)
            if run.status == 'running':
                self._finish(run, 'completed')

    async def finish_open_runs(self, status: str) -> None:
        async with self._lock:
            for run in [self._root, *self._children]:
                if run.started and run.status == 'running':
                    self._finish(run, status)

    def _bind(self, ctx: RunContext[Any]) -> _Run | None:
        pydantic_run_id = ctx.run_id
        if pydantic_run_id and pydantic_run_id in self._by_pydantic_run_id:
            return self._by_pydantic_run_id[pydantic_run_id]
        agent_name = ctx.agent.name if ctx.agent is not None else None
        prompt = ctx.prompt if isinstance(ctx.prompt, str) else None
        for run in self._children:
            if run.pydantic_run_id is not None:
                continue
            if agent_name is not None and run.agent_name != agent_name:
                continue
            if prompt is not None and run.task != prompt:
                continue
            run.pydantic_run_id = pydantic_run_id
            if pydantic_run_id:
                self._by_pydantic_run_id[pydantic_run_id] = run
            return run
        return None

    def _start_child(self, parent: _Run, event: FunctionToolCallEvent) -> None:
        if event.part.tool_name != DELEGATE_TOOL_NAME:
            return
        args = _tool_args(event.part)
        agent_name = args.get('agent_name')
        task = args.get('task')
        if not isinstance(agent_name, str) or not isinstance(task, str):
            return
        if parent.last_response_id is None:
            logger.warning(
                'Cannot start child run %s; parent response is not saved yet',
                event.tool_call_id,
            )
            return
        with get_db_session() as db:
            row = messages_ops.start_run(
                db,
                message_id = parent.last_response_id,
                agent_name = agent_name,
                parent_tool_call_id = event.tool_call_id,
            )
        self._children.append(_Run(
            run_id = row.id,
            started = True,
            tool_call_id = event.tool_call_id,
            agent_name = agent_name,
            task = task,
        ))

    def _mark_child(self, event: DelegationFinishedEvent) -> None:
        if not event.tool_call_id:
            return
        status = _status_from_outcome(event.outcome)
        for run in self._children:
            if run.tool_call_id != event.tool_call_id:
                continue
            if run.status == 'running':
                self._finish(run, status)
            return

    def _flush(
        self,
        run: _Run,
        messages: Sequence[ModelMessage],
        *,
        finished: bool,
        status: str | None = None,
    ) -> None:
        to_save = _unsaved(messages, run.saved, finished)
        if to_save:
            self._write(run, to_save)
        if status is not None and run.started and run.status == 'running':
            self._finish(run, status)

    def _write(self, run: _Run, to_save: Sequence[ModelMessage]) -> None:
        with get_db_session() as db:
            if run.is_root and not run.started:
                first, *rest = list(to_save)
                db_run, first_row = messages_ops.start_root_run(
                    db,
                    conversation_id = self.conversation_id,
                    agent_name = self.agent_name,
                    first_message = first,
                )
                run.run_id = db_run.id
                run.started = True
                run.saved = 1
                self._remember_response(run, [first_row])
                if rest:
                    rows = messages_ops.append_messages(
                        db,
                        self.conversation_id,
                        run.run_id,
                        rest,
                    )
                    run.saved += len(rest)
                    self._remember_response(run, rows)
                return
            if not run.started or run.run_id is None:
                raise ValueError('child run must be started before messages are saved')
            rows = messages_ops.append_messages(
                db,
                self.conversation_id,
                run.run_id,
                to_save,
            )
            run.saved += len(to_save)
            self._remember_response(run, rows)

    def _remember_response(self, run: _Run, rows: Sequence[Any]) -> None:
        for row in rows:
            if row.kind == 'response':
                run.last_response_id = row.id

    def _finish(self, run: _Run, status: str) -> None:
        if not run.started or run.run_id is None:
            return
        with get_db_session() as db:
            messages_ops.finish_run(db, run.run_id, status)
        run.status = status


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
                logger.exception('Failed to persist sub-agent messages')
    if recorder is not None:
        try:
            await recorder.finish_child_context(ctx)
        except Exception:
            logger.exception('Failed to persist final sub-agent messages')
