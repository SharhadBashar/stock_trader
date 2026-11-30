import asyncio
import logging
import uuid

from collections.abc import AsyncGenerator

from pydantic_ai import (
    AgentRunResultEvent,
    CapabilityEvent,
    FinalResultEvent,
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
    ToolCallPart,
    ToolCallPartDelta,
    ToolReturnPart,
)
from pydantic_ai import exceptions as pydantic_ai_exceptions

from core.agents import conversation_agent
from core.agents.orchestrator.agent import orchestrator_agent
from core.agents.conversation.types import ConversationTitle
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
from db.base import get_db_session
from db.operations.messages import messages_ops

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
    *,
    is_new: bool = True,
) -> AsyncGenerator[SSEFragment]:
    if is_new:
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
            async for fragment in stream(
                query,
                conversation_id = conversation_id,
            ):
                await queue.put(fragment)
        except asyncio.CancelledError:
            raise
        finally:
            await queue.put(None)

    title_task = asyncio.create_task(produce_title()) if is_new else None
    stream_task = asyncio.create_task(produce_stream())
    producers_left = 2 if title_task is not None else 1

    try:
        while producers_left:
            item = await queue.get()
            if item is None:
                producers_left -= 1
                continue
            yield item
    except asyncio.CancelledError:
        if title_task is not None:
            title_task.cancel()
        stream_task.cancel()
        raise
    finally:
        tasks = [stream_task] if title_task is None else [title_task, stream_task]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions = True)


@instrument_logfire(project = 'trader')
async def stream(
    query: str,
    conversation_id: uuid.UUID | None = None,
) -> AsyncGenerator[SSEFragment]:
    logfire = get_logfire()
    current_text_part_id: str | None = None
    collected_output = ''
    saved = 0
    run_id: uuid.UUID | None = None

    def persist_messages(messages, *, finished = False, status = None) -> None:
        nonlocal saved, run_id
        if conversation_id is None:
            return
        new = list(messages[saved:])
        if not finished and new and getattr(new[-1], 'kind', None) == 'request':
            new = new[:-1]
        try:
            with get_db_session() as db:
                if new:
                    if run_id is None:
                        first, *rest = new
                        run, _row = messages_ops.start_root_run(
                            db,
                            conversation_id = conversation_id,
                            agent_name = orchestrator_agent.name or 'orchestrator_agent',
                            first_message = first,
                        )
                        run_id = run.id
                        saved = 1
                        if rest:
                            messages_ops.append_messages(
                                db,
                                conversation_id,
                                run_id,
                                rest,
                            )
                            saved += len(rest)
                    else:
                        messages_ops.append_messages(
                            db,
                            conversation_id,
                            run_id,
                            new,
                        )
                        saved += len(new)
                if status is not None and run_id is not None:
                    messages_ops.finish_run(db, run_id, status)
        except Exception:
            logger.exception('Failed to persist orchestrator messages')

    with logfire.span('{query}', query = query):
        try:
            async with orchestrator_agent.run_stream_events(query) as event_stream:
                async for event in event_stream:
                    if isinstance(event, (FunctionToolCallEvent, AgentRunResultEvent)):
                        persist_messages(
                            event_stream.new_messages(),
                            finished = isinstance(event, AgentRunResultEvent),
                            status = 'completed' if isinstance(event, AgentRunResultEvent) else None,
                        )

                    match event:
                        case PartStartEvent():
                            match event.part:
                                case TextPart(content = content):
                                    current_text_part_id = uuid.uuid4().hex
                                    collected_output += content
                                    yield TextChunkEvent(text = content, part_id = current_text_part_id)
                                case ThinkingPart(content = content):
                                    yield ThinkingEvent(thinking_content = content)
                                case ToolCallPart():
                                    logger.debug('Skipping tool call part start')
                                case _:
                                    raise TypeError(
                                        f'Unhandled PartStartEvent.part type: {type(event.part).__name__}'
                                    )

                        case PartDeltaEvent():
                            match event.delta:
                                case TextPartDelta(content_delta = delta):
                                    collected_output += delta
                                    yield TextChunkEvent(text = delta, part_id = current_text_part_id)
                                case ThinkingPartDelta(content_delta = delta):
                                    yield ThinkingEvent(thinking_content = delta)
                                case ToolCallPartDelta():
                                    logger.debug('Skipping tool call part delta')
                                case _:
                                    raise TypeError(
                                        f'Unhandled PartDeltaEvent.delta type: {type(event.delta).__name__}'
                                    )

                        case PartEndEvent():
                            match event.part:
                                case TextPart():
                                    if current_text_part_id is not None:
                                        yield TextPartEndEvent(part_id = current_text_part_id)
                                        current_text_part_id = None

                        case FinalResultEvent():
                            logger.debug('Skipping FinalResultEvent')

                        case FunctionToolCallEvent():
                            yield ToolStartEvent(
                                tool_id = event.tool_call_id,
                                name = event.part.tool_name,
                                args = event.part.args,
                            )

                        case FunctionToolResultEvent():
                            match event.part:
                                case ToolReturnPart():
                                    yield ToolEndEvent(tool_id = event.tool_call_id, status = 'success')
                                case RetryPromptPart():
                                    logger.warning(
                                        'Tool execution resulted in RetryPromptPart: %s',
                                        event.part,
                                    )
                                    yield ToolEndEvent(tool_id = event.tool_call_id, status = 'error')
                                case _:
                                    raise TypeError(
                                        f'Unhandled FunctionToolResultEvent.part type: {type(event.part).__name__}'
                                    )

                        case AgentRunResultEvent():
                            final_output = str(event.result.output) if event.result.output else collected_output
                            logfire.info(
                                'Final Output',
                                **final_output_attributes(query, final_output),
                            )
                            yield ChatDoneEvent(final_output = final_output)

                        case CapabilityEvent():
                            logger.debug('Skipping capability event %s', type(event).__name__)

                        case _:
                            raise TypeError(f'Unhandled event type: {type(event).__name__}')

        except asyncio.CancelledError:
            logger.info('Client disconnected mid-stream')
            persist_messages((), finished = True, status = 'cancelled')
            raise
        except pydantic_ai_exceptions.UsageLimitExceeded as e:
            logger.exception('LLM usage limit exceeded')
            persist_messages((), finished = True, status = 'failed')
            yield ErrorEvent(error_type = 'usage_limit_exceeded', message = str(e))
        except Exception as e:
            logger.exception('Error in stream')
            persist_messages((), finished = True, status = 'failed')
            yield ErrorEvent(message = str(e))
