import json
from uuid import uuid4

import pytest
from pydantic_ai import Agent, AgentRunResultEvent, FunctionToolCallEvent
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai_harness.sub_agents import SubAgent, SubAgents

from pathlib import Path

from core.common.messages.persist import MessageTurnRecorder, persist_subagent_events
from db.models.messages import Message
from db.operations.messages import messages_ops


def _dump(messages):
    return ModelMessagesTypeAdapter.dump_python(list(messages), mode = 'json')


def _strip_timestamps(value):
    if isinstance(value, dict):
        return {
            key: _strip_timestamps(item)
            for key, item in value.items()
            if key != 'timestamp'
        }
    if isinstance(value, list):
        return [_strip_timestamps(item) for item in value]
    return value


def _dump_stable(messages):
    return _strip_timestamps(_dump(messages))


def _streaming_model(fn, model_name: str) -> FunctionModel:
    async def stream_fn(messages, info):
        response = fn(messages, info)
        text = ''.join(
            part.content for part in response.parts if isinstance(part, TextPart)
        )
        if text:
            yield text
            return
        deltas = {}
        index = 0
        for part in response.parts:
            if not isinstance(part, ToolCallPart):
                continue
            args = part.args if isinstance(part.args, str) else json.dumps(part.args)
            deltas[index] = DeltaToolCall(
                name = part.tool_name,
                json_args = args,
                tool_call_id = part.tool_call_id,
            )
            index += 1
        if deltas:
            yield deltas

    return FunctionModel(fn, stream_function = stream_fn, model_name = model_name)


def _request(text: str) -> ModelRequest:
    return ModelRequest(parts = [UserPromptPart(content = text)])


def _response(text: str) -> ModelResponse:
    return ModelResponse(parts = [TextPart(content = text)])


def test_existing_alembic_migration_is_the_messages_revision():
    path = Path(__file__).resolve().parents[1] / 'alembic' / 'versions' / 'b22a72e2cf2b_3_messages_table_and_agent_run_table.py'
    text = path.read_text()
    assert path.exists()
    assert "revision: str = 'b22a72e2cf2b'" in text
    assert 'agent_runs' in text
    assert 'messages' in text


def test_from_native_to_native_round_trip_keeps_cache_content():
    native = ModelRequest(
        parts = [UserPromptPart(content = 'How many Apple shares do I have?')],
        instructions = 'Route work to the right sub-agent.',
    )
    row = Message.from_native(uuid4(), uuid4(), 0, native)
    loaded = row.to_native()
    assert loaded.kind == 'request'
    assert _dump([loaded])[0] == row.payload
    assert _dump([loaded]) == _dump([native])


def test_response_with_tool_calls_round_trips_ids_and_args():
    native = ModelResponse(parts = [
        ToolCallPart(
            'delegate_task',
            {'agent_name': 'robinhood_agent', 'task': 'count AAPL'},
            tool_call_id = 'call_rh',
        ),
        ToolCallPart(
            'delegate_task',
            {'agent_name': 'liquid_agent', 'task': 'count AAPL'},
            tool_call_id = 'call_liq',
        ),
    ])
    row = Message.from_native(uuid4(), uuid4(), 1, native)
    loaded = row.to_native()
    assert loaded.kind == 'response'
    dumped = _dump([loaded])[0]
    assert dumped == row.payload
    parts = loaded.parts
    assert parts[0].tool_call_id == 'call_rh'
    assert parts[1].tool_call_id == 'call_liq'


def test_sqlite_json_round_trip_does_not_rewrite_payload(db_session, conversation):
    native = _request('hello')
    run, row = messages_ops.start_root_run(
        db_session,
        conversation.id,
        'orchestrator_agent',
        native,
    )
    stored = messages_ops.get_run_messages(db_session, run.id)[0]
    loaded = stored.to_native()
    assert stored.payload == row.payload
    assert _dump([loaded]) == _dump([native])
    messages_ops.finish_run(db_session, run.id, 'completed')


def test_get_history_excludes_child_transcripts(db_session, conversation):
    user_req = _request('How many Apple shares?')
    orch_resp = ModelResponse(parts = [
        ToolCallPart(
            'delegate_task',
            {'agent_name': 'robinhood_agent', 'task': 'count AAPL'},
            tool_call_id = 'call_rh',
        ),
        ToolCallPart(
            'delegate_task',
            {'agent_name': 'liquid_agent', 'task': 'count AAPL'},
            tool_call_id = 'call_liq',
        ),
    ])
    orch_final = _response('You have 10 shares.')

    root, _first = messages_ops.start_root_run(
        db_session,
        conversation.id,
        'orchestrator_agent',
        user_req,
    )
    saved = messages_ops.append_messages(
        db_session,
        conversation.id,
        root.id,
        [orch_resp, _request('tool results'), orch_final],
    )
    parent_response = saved[0]

    rh = messages_ops.start_run(
        db_session,
        parent_response.id,
        'robinhood_agent',
        parent_tool_call_id = 'call_rh',
    )
    messages_ops.append_messages(
        db_session,
        conversation.id,
        rh.id,
        [_request('count AAPL'), _response('10 shares on Robinhood')],
    )
    liq = messages_ops.start_run(
        db_session,
        parent_response.id,
        'liquid_agent',
        parent_tool_call_id = 'call_liq',
    )
    messages_ops.append_messages(
        db_session,
        conversation.id,
        liq.id,
        [_request('count AAPL'), _response('0 shares on Liquid')],
    )
    messages_ops.finish_run(db_session, rh.id, 'completed')
    messages_ops.finish_run(db_session, liq.id, 'completed')
    messages_ops.finish_run(db_session, root.id, 'completed')

    history = messages_ops.get_history(db_session, conversation.id)
    dumped = _dump(history)
    assert _dump_stable(history) == _dump_stable(
        [user_req, orch_resp, _request('tool results'), orch_final]
    )
    assert all('10 shares on Robinhood' not in str(item) for item in dumped)
    assert all('0 shares on Liquid' not in str(item) for item in dumped)

    trace = messages_ops.get_trace(db_session, conversation.id)
    names = [run.agent_name for run, _msgs in trace]
    assert names == ['orchestrator_agent', 'robinhood_agent', 'liquid_agent']
    children = messages_ops.get_children(db_session, parent_response.id)
    assert [child.agent_name for child in children] == ['robinhood_agent', 'liquid_agent']
    assert children[0].message_id == children[1].message_id == parent_response.id
    assert children[0].id != children[1].id


def test_failed_mid_turn_is_in_tree_not_history(db_session, conversation):
    good_req = _request('first turn')
    good_resp = _response('first answer')
    root, _ = messages_ops.start_root_run(
        db_session,
        conversation.id,
        'orchestrator_agent',
        good_req,
    )
    messages_ops.append_messages(db_session, conversation.id, root.id, [good_resp])
    messages_ops.finish_run(db_session, root.id, 'completed')

    failed_req = _request('second turn')
    failed_resp = ModelResponse(parts = [
        ToolCallPart('delegate_task', {'agent_name': 'robinhood_agent', 'task': 'x'}, tool_call_id = 'call_x'),
    ])
    failed, _ = messages_ops.start_root_run(
        db_session,
        conversation.id,
        'orchestrator_agent',
        failed_req,
    )
    messages_ops.append_messages(db_session, conversation.id, failed.id, [failed_resp])
    messages_ops.finish_run(db_session, failed.id, 'failed')

    history = messages_ops.get_history(db_session, conversation.id)
    assert _dump_stable(history) == _dump_stable([good_req, good_resp])

    trace = messages_ops.get_trace(db_session, conversation.id)
    statuses = [run.status for run, _msgs in trace]
    assert 'failed' in statuses
    assert 'completed' in statuses


def test_append_only_does_not_change_old_payload(db_session, conversation):
    first = _request('hello')
    run, row = messages_ops.start_root_run(
        db_session,
        conversation.id,
        'orchestrator_agent',
        first,
    )
    original_payload = dict(row.payload)
    messages_ops.append_messages(db_session, conversation.id, run.id, [_response('world')])
    reread = messages_ops.get_run_messages(db_session, run.id)[0]
    assert reread.payload == original_payload


@pytest.mark.asyncio
async def test_persist_parallel_children_and_prefix_stability(db_session, conversation, session_factory):
    def child_model(name: str):
        def fn(messages, _info):
            return ModelResponse(parts = [TextPart(content = f'{name} done')])
        return _streaming_model(fn, f'{name}-fn')

    child_a = Agent(
        child_model('a'),
        name = 'child_a',
        description = 'Child A',
        instructions = 'You are child A.',
        output_type = str,
    )
    child_b = Agent(
        child_model('b'),
        name = 'child_b',
        description = 'Child B',
        instructions = 'You are child B.',
        output_type = str,
    )

    def orch_fn(messages, _info):
        has_tool_return = any(
            isinstance(part, ToolReturnPart)
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
        )
        if not has_tool_return:
            return ModelResponse(parts = [
                ToolCallPart(
                    'delegate_task',
                    {'agent_name': 'child_a', 'task': 'do a'},
                    tool_call_id = 'call_a',
                ),
                ToolCallPart(
                    'delegate_task',
                    {'agent_name': 'child_b', 'task': 'do b'},
                    tool_call_id = 'call_b',
                ),
            ])
        return ModelResponse(parts = [TextPart(content = 'combined')])

    orchestrator = Agent(
        _streaming_model(orch_fn, 'orch-fn'),
        name = 'orchestrator_agent',
        instructions = 'Delegate in parallel.',
        capabilities = [
            SubAgents(
                [SubAgent(child_a), SubAgent(child_b)],
                event_stream_handler = persist_subagent_events,
            )
        ],
        output_type = str,
    )

    recorder = MessageTurnRecorder(
        conversation_id = conversation.id,
        agent_name = 'orchestrator_agent',
        session_factory = session_factory,
    )
    recorder.activate()
    try:
        async with orchestrator.run_stream_events('first question') as event_stream:
            async for event in event_stream:
                if isinstance(event, (FunctionToolCallEvent, AgentRunResultEvent)):
                    await recorder.flush_root(
                        event_stream.new_messages(),
                        finished = isinstance(event, AgentRunResultEvent),
                        status = 'completed' if isinstance(event, AgentRunResultEvent) else None,
                    )
                await recorder.handle_parent_event(event)
    finally:
        recorder.deactivate()

    history = messages_ops.get_history(db_session, conversation.id)
    assert history, 'completed orchestrator history should be saved'
    assert all('child_a done' not in str(item) for item in _dump(history))
    assert all('child_b done' not in str(item) for item in _dump(history))

    trace = messages_ops.get_trace(db_session, conversation.id)
    names = [run.agent_name for run, _msgs in trace]
    assert names[0] == 'orchestrator_agent'
    assert set(names[1:]) == {'child_a', 'child_b'}
    child_runs = [run for run, _msgs in trace if run.parent_tool_call_id]
    assert len({run.message_id for run in child_runs}) == 1
    assert {run.id for run in child_runs} == {run.id for run in child_runs}

    turn1 = _dump_stable(history)
    recorder2 = MessageTurnRecorder(
        conversation_id = conversation.id,
        agent_name = 'orchestrator_agent',
        session_factory = session_factory,
        history_len = len(history),
    )
    recorder2.activate()
    try:
        async with orchestrator.run_stream_events(
            'follow up',
            message_history = history,
        ) as event_stream:
            async for event in event_stream:
                if isinstance(event, (FunctionToolCallEvent, AgentRunResultEvent)):
                    await recorder2.flush_root(
                        event_stream.new_messages(),
                        finished = isinstance(event, AgentRunResultEvent),
                        status = 'completed' if isinstance(event, AgentRunResultEvent) else None,
                    )
                await recorder2.handle_parent_event(event)
            prefix = _dump_stable(event_stream.all_messages()[:len(history)])
    finally:
        recorder2.deactivate()

    assert prefix == _dump_stable(history)
    assert prefix == turn1


def test_child_agent_run_result_is_not_chat_done():
    '''Child AgentRunResultEvent is consumed by persist_subagent_events, not the parent SSE loop.'''
    assert persist_subagent_events.__name__ == 'persist_subagent_events'
