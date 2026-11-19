"""Compare the provider request body before and after a PostgreSQL history round trip."""

import asyncio
from uuid import uuid4

import httpx
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient
from openai import AsyncOpenAI
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, SystemPromptPart, TextPart, ThinkingPart,
    ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.tools import ToolDefinition

from db.operations.messages import RunScope, load_history, promote_turn, save_messages
from tests.transcript_database import TranscriptDatabaseTest


class TranscriptWireTest(TranscriptDatabaseTest):
    def check_provider_request(self, provider_name, model_name):
        history = [
            ModelRequest(parts=[SystemPromptPart('Inspect each company.'), UserPromptPart('Compare two companies.')]),
            ModelResponse(
                model_name=model_name, provider_name=provider_name,
                parts=[
                    ThinkingPart('Compare the reports.', id='rs_reason', signature='opaque-signature',
                                 provider_name=provider_name),
                    ToolCallPart('quote', {'symbol': 'A', 'details': {'z': 1, 'a': 2}}, 'call_a'),
                    ToolCallPart('quote', '{"symbol":"B"}', 'call_b'),
                ],
            ),
            ModelRequest(parts=[
                ToolReturnPart('quote', {'symbol': 'B', 'values': {'z': 3, 'a': 4}}, 'call_b'),
                ToolReturnPart('quote', {'symbol': 'A', 'values': {'z': 5, 'a': 6}}, 'call_a'),
            ]),
            ModelResponse(parts=[TextPart('The two reports differ.')], model_name=model_name,
                          provider_name=provider_name),
        ]
        scope = RunScope(self.conversation_id, uuid4(), uuid4(), 'orchestrator')
        save_messages(self.db, scope, history)
        promote_turn(self.db, self.conversation_id, scope.user_message_id)
        self.db.flush()
        self.db.expire_all()
        loaded = load_history(self.db, self.conversation_id)
        self.assertEqual(len(loaded), len(history))

        async def capture_bodies():
            bodies = []
            transport_api = httpx
            # Newer Anthropic clients depend on httpx2 and require its transport.
            if provider_name == 'anthropic' and not issubclass(DefaultAsyncHttpxClient, httpx.AsyncClient):
                import httpx2
                transport_api = httpx2

            def record(request):
                bodies.append(request.content)
                # Exercise the SDK's normal request builder, stopping at the HTTP boundary.
                return transport_api.Response(400, json={'error': {'message': 'request recorded'}})

            async with transport_api.AsyncClient(transport=transport_api.MockTransport(record)) as client:
                if provider_name == 'openai':
                    provider = OpenAIProvider(openai_client=AsyncOpenAI(api_key='test', http_client=client))
                    model = OpenAIResponsesModel(model_name, provider=provider)
                    settings = {'openai_prompt_cache_retention': '24h'}
                else:
                    provider = AnthropicProvider(anthropic_client=AsyncAnthropic(api_key='test', http_client=client))
                    model = AnthropicModel(model_name, provider=provider)
                    settings = {'anthropic_cache': '1h'}
                parameters = ModelRequestParameters(function_tools=[ToolDefinition(
                    name='quote', description='Look up a quote.',
                    parameters_json_schema={'type': 'object', 'properties': {'symbol': {'type': 'string'}}},
                )])
                followup = ModelRequest(parts=[UserPromptPart('Explain the difference.')])
                for transcript in (history, loaded):
                    with self.assertRaises(ModelHTTPError):
                        await model.request([*transcript, followup], settings, parameters)
            return bodies

        original, replayed = asyncio.run(capture_bodies())
        for marker in (b'Inspect each company.', b'call_a', b'call_b', b'opaque-signature', b'Explain the difference.'):
            self.assertIn(marker, original)
        # Byte comparison also catches order changes in nested tool inputs converted to strings.
        self.assertEqual(replayed, original)

    def test_openai_responses_request_body(self):
        self.check_provider_request('openai', 'gpt-5')

    def test_anthropic_messages_request_body(self):
        self.check_provider_request('anthropic', 'claude-sonnet-4-5')
