import asyncio
import json
import unittest
from collections import defaultdict
from unittest.mock import patch
from uuid import uuid4

from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, ToolCallPart,
    ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai_harness.subagents import SubAgent, SubAgents

from core.common.messages.capture import CaptureMessages, capture_turn
from db.operations.messages import action_id


class TranscriptCaptureTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.messages = defaultdict(dict)

        def write(scope, messages, start):
            parts = json.loads(ModelMessagesTypeAdapter.dump_json(messages))
            for index, envelope in enumerate(parts, start):
                self.messages[scope][index] = envelope

        self.enterContext(patch('core.common.messages.capture._write', write))

    async def test_parallel_workers_and_nested_delegation(self):
        # The barrier ensures both workers actually overlap.
        ready = asyncio.Event()
        running = 0

        async def leaf_model(messages, info):
            nonlocal running
            running += 1
            if running == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), 5)
            return ModelResponse(parts=[TextPart('leaf result')])

        async def worker_model(messages, info):
            if isinstance(messages[-1].parts[0], ToolReturnPart):
                return ModelResponse(parts=[TextPart('worker result')])
            return ModelResponse(parts=[ToolCallPart(
                'delegate_task', {'agent_name': 'leaf', 'task': 'nested task'}, 'inner-call',
            )])

        async def root_model(messages, info):
            if isinstance(messages[-1].parts[0], ToolReturnPart):
                yield 'root result'
            else:
                yield {
                    i: DeltaToolCall(
                        name='delegate_task', tool_call_id=f'worker-{i}',
                        json_args=json.dumps({'agent_name': 'worker', 'task': f'task {i}'}),
                    ) for i in range(2)
                }

        def delegate(child):
            return SubAgents([SubAgent(child)], shared_capabilities=[CaptureMessages()])

        leaf = Agent(FunctionModel(leaf_model), name='leaf', description='leaf agent')
        worker = Agent(FunctionModel(worker_model), name='worker', description='worker agent',
                       capabilities=[delegate(leaf)])
        root = Agent(FunctionModel(stream_function=root_model), name='root',
                     capabilities=[CaptureMessages(), delegate(worker)])
        history = [ModelRequest(parts=[UserPromptPart('old')]), ModelResponse(parts=[TextPart('past')])]
        conversation, prompt = uuid4(), uuid4()
        with capture_turn(conversation, prompt):
            async with root.run_stream_events('human', message_history=history) as events:
                async for _ in events:
                    pass

        roots = [s for s in self.messages if s.agent_name == 'root']
        workers = [s for s in self.messages if s.agent_name == 'worker']
        leaves = [s for s in self.messages if s.agent_name == 'leaf']
        self.assertEqual((len(roots), len(workers), len(leaves)), (1, 2, 2))
        self.assertEqual({s.user_message_id for s in self.messages}, {prompt})
        self.assertEqual(len({s.run_id for s in self.messages}), 5)
        root_scope = roots[0]
        self.assertEqual(len(self.messages[root_scope]), 4)
        self.assertEqual(self.messages[root_scope][0]['parts'][0]['content'], 'human')
        self.assertIsNone(root_scope.parent_tool_call_message_id)
        for scope in workers:
            task = self.messages[scope][0]['parts'][0]['content']
            part_index = ['task 0', 'task 1'].index(task)
            self.assertEqual(scope.parent_tool_call_message_id, action_id(root_scope, 1, part_index))
        self.assertEqual({s.parent_tool_call_message_id for s in leaves},
                         {action_id(worker, 1, 0) for worker in workers})

    async def test_cancelled_stream_keeps_interrupted_native_response(self):
        waiting = asyncio.Event()

        async def model(messages, info):
            yield 'partial'
            waiting.set()
            await asyncio.Future()

        agent = Agent(FunctionModel(stream_function=model), name='cancel', capabilities=[CaptureMessages()])

        async def run():
            with capture_turn(uuid4(), uuid4()):
                async with agent.run_stream_events('cancel me') as events:
                    async for _ in events:
                        pass

        task = asyncio.create_task(run())
        await asyncio.wait_for(waiting.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        (messages,) = self.messages.values()
        self.assertEqual(messages[0]['parts'][0]['content'], 'cancel me')
        self.assertEqual(messages[1]['parts'][0]['content'], 'partial')
        self.assertEqual(messages[1]['state'], 'interrupted')
