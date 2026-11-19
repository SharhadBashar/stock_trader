import unittest
from unittest.mock import patch
from uuid import uuid4

from pydantic_ai import Agent
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

import settings
from core.common.messages.capture import CaptureMessages
from core.common.sse import ChatDoneEvent, ErrorEvent


class TranscriptServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Production agents construct SDK clients on import; a local FunctionModel
        # replaces the orchestrator before any run can call those clients.
        with patch.multiple(settings, OPENAI_API_KEY='test', ANTHROPIC_API_KEY='test', GEMINI_API_KEY='test'):
            from core import service
        self.service = service
        self.enterContext(patch('logfire.configure'))
        self.conversation_id = uuid4()
        self.load = self.enterContext(patch.object(service, '_load_history', return_value=[
            ModelRequest(parts=[UserPromptPart('previous question')]),
            ModelResponse(parts=[TextPart('previous answer')]),
        ]))
        self.promote = self.enterContext(patch.object(service, '_promote_turn'))
        self.write = self.enterContext(patch('core.common.messages.capture._write'))

    async def test_conversation_continues_history_and_promotes_before_done(self):
        async def model(messages, info):
            self.assertEqual(messages[0].parts[0].content, 'previous question')
            self.assertEqual(messages[-1].parts[0].content, 'follow up')
            yield 'next answer'

        agent = Agent(FunctionModel(stream_function=model), name='root', capabilities=[CaptureMessages()])
        with patch.object(self.service, 'orchestrator_agent', agent):
            async for event in self.service.stream('follow up', conversation_id=self.conversation_id):
                if isinstance(event, ChatDoneEvent):
                    prompt_id = self.write.call_args.args[0].user_message_id
                    self.promote.assert_called_once_with(self.conversation_id, prompt_id)
                    self.assertEqual(event.final_output, 'next answer')
                    break
            else:
                self.fail('Missing done event')
        self.load.assert_called_once_with(self.conversation_id)

    async def test_failed_capture_never_promotes_or_exposes_storage_error(self):
        async def model(messages, info):
            yield 'answer'

        self.write.side_effect = RuntimeError('private storage details')
        agent = Agent(FunctionModel(stream_function=model), name='root', capabilities=[CaptureMessages()])
        with patch.object(self.service, 'orchestrator_agent', agent), self.assertLogs(self.service.logger):
            events = [e async for e in self.service.stream('fail', conversation_id=self.conversation_id)]
        self.promote.assert_not_called()
        self.assertFalse(any(isinstance(e, ChatDoneEvent) for e in events))
        self.assertIsInstance(events[-1], ErrorEvent)
        self.assertNotIn('private storage details', events[-1].message)
