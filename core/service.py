import asyncio
import logging
import uuid

from collections.abc import AsyncGenerator
from contextlib import aclosing, nullcontext

from pydantic_ai import (
    AgentRunResultEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    RetryPromptPart,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolReturnPart,
)
from pydantic_ai import exceptions as pydantic_ai_exceptions
from pydantic_ai.messages import ModelMessage

from core.agents import conversation_agent
from core.agents.orchestrator.agent import orchestrator_agent
from core.agents.conversation.types import ConversationTitle
from core.common.messages.capture import capture_turn
from core.common.observability.pydantic_logfire.instrument_logfire import instrument_logfire, get_logfire
from core.common.observability.pydantic_logfire.utils import final_output_attributes
from core.common.sse import (
    ChatDoneEvent,
    ConversationCreatedEvent,
    ErrorEvent,
    TextChunkEvent,
    TextPartEndEvent,
    ThinkingEvent,
    TitleEvent,
    ToolEndEvent,
    ToolStartEvent,
)
from core.common.sse.fragments import SSEFragment

logger = logging.getLogger(__name__)


@instrument_logfire(project = 'conversation_title')
async def generate_conversation_title(query: str) -> ConversationTitle:
    logfire = get_logfire()
    with logfire.span('{query}', query = query):
        result = await conversation_agent.run(query)
        return result.output


async def stream_conversation(
    query: str,
    conversation_id: uuid.UUID,
    user_id: uuid.UUID,
    title: str,
) -> AsyncGenerator[SSEFragment]:
    yield ConversationCreatedEvent(
        conversation_id = conversation_id,
        user_id = user_id,
        title = title,
    )

    queue: asyncio.Queue[SSEFragment | None] = asyncio.Queue()

    async def produce_title() -> None:
        try:
            generated = await generate_conversation_title(query)
            generated_title = generated.title.strip()
            if generated_title:
                await queue.put(TitleEvent(
                    title = generated_title,
                    conversation_id = conversation_id,
                ))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('Failed to generate conversation title')
        finally:
            await queue.put(None)

    async def produce_stream() -> None:
        try:
            async with aclosing(stream(query, conversation_id=conversation_id)) as events:
                async for fragment in events:
                    await queue.put(fragment)
        except asyncio.CancelledError:
            raise
        finally:
            await queue.put(None)

    title_task = asyncio.create_task(produce_title())
    stream_task = asyncio.create_task(produce_stream())
    producers_left = 2

    try:
        while producers_left:
            item = await queue.get()
            if item is None:
                producers_left -= 1
                continue
            yield item
    except asyncio.CancelledError:
        title_task.cancel()
        stream_task.cancel()
        raise
    finally:
        for task in (title_task, stream_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(title_task, stream_task, return_exceptions = True)


def _load_history(conversation_id: uuid.UUID) -> list[ModelMessage]:
    from db.base import get_db_session
    from db.operations.messages import load_history

    with get_db_session() as db:
        return load_history(db, conversation_id)


def _promote_turn(conversation_id: uuid.UUID, prompt_id: uuid.UUID) -> None:
    from db.base import get_db_session
    from db.operations.messages import promote_turn

    with get_db_session() as db, db.begin():
        promote_turn(db, conversation_id, prompt_id)


@instrument_logfire(project = 'trader')
async def stream(query: str, *, conversation_id: uuid.UUID | None = None) -> AsyncGenerator[SSEFragment]:
    logfire = get_logfire()
    current_text_part_id: str | None = None
    collected_output = ''
    final_output: str | None = None
    prompt_id = uuid.uuid4()

    capture = capture_turn(conversation_id, prompt_id) if conversation_id is not None else nullcontext()
    with logfire.span('{query}', query = query):
        try:
            history = None
            if conversation_id is not None:
                history = await asyncio.to_thread(_load_history, conversation_id)

            async with orchestrator_agent.run_stream_events(
                query, message_history=history,
                conversation_id=str(conversation_id) if conversation_id is not None else None,
            ) as event_stream:
                # Pydantic starts its run task on the first iteration. It inherits the
                # capture context here without exposing it across SSE generator yields.
                events = aiter(event_stream)
                with capture:
                    event = await anext(events, None)
                while event is not None:
                    match event:
                        case PartStartEvent():
                            match event.part:
                                case TextPart(content = content):
                                    current_text_part_id = uuid.uuid4().hex
                                    collected_output += content
                                    yield TextChunkEvent(text = content, part_id = current_text_part_id)
                                case ThinkingPart(content = content):
                                    yield ThinkingEvent(thinking_content = content)

                        case PartDeltaEvent():
                            match event.delta:
                                case TextPartDelta(content_delta = delta):
                                    collected_output += delta
                                    yield TextChunkEvent(text = delta, part_id = current_text_part_id)
                                case ThinkingPartDelta(content_delta = delta):
                                    yield ThinkingEvent(thinking_content = delta)

                        case PartEndEvent():
                            match event.part:
                                case TextPart():
                                    if current_text_part_id is not None:
                                        yield TextPartEndEvent(part_id = current_text_part_id)
                                        current_text_part_id = None

                        case FunctionToolCallEvent():
                            yield ToolStartEvent(
                                tool_id = event.tool_call_id,
                                name = event.part.tool_name,
                                args = event.part.args,
                            )

                        case FunctionToolResultEvent():
                            match event.part:
                                case ToolReturnPart(outcome=outcome):
                                    status = 'success' if outcome == 'success' else 'error'
                                    yield ToolEndEvent(tool_id = event.tool_call_id, status = status)
                                case RetryPromptPart():
                                    yield ToolEndEvent(tool_id = event.tool_call_id, status = 'error')

                        case AgentRunResultEvent():
                            final_output = str(event.result.output) if event.result.output else collected_output
                    event = await anext(events, None)
            if final_output is None:
                raise RuntimeError('Agent stream ended without a result')
            if conversation_id is not None:
                await asyncio.to_thread(_promote_turn, conversation_id, prompt_id)
            logfire.info('Final Output', **final_output_attributes(query, final_output))
            yield ChatDoneEvent(final_output = final_output)

        except asyncio.CancelledError:
            logger.info('Client disconnected mid-stream')
            raise
        except pydantic_ai_exceptions.UsageLimitExceeded as e:
            logger.exception('LLM usage limit exceeded')
            yield ErrorEvent(error_type = 'usage_limit_exceeded', message = str(e))
        except Exception as exc:
            # Persistence exceptions may contain SQL, bound values, and transcript content.
            logger.error('Error in conversation stream (%s)', type(exc).__name__)
            yield ErrorEvent(message = 'The conversation could not be completed.')
