from pydantic_ai import Agent
from pydantic_ai_harness.subagents import SubAgents, SubAgent

from core.traders.robinhood.sub_agents import (
    equity_agent,
    market_data_agent,
    options_agent,
    profile_agent,
    scanner_agent,
    search_agent,
    watchlist_agent,
)
from core.common.messages.tool_events import RecordingChildAgent
from core.common.pydantic_ai.models import gpt_5_6_terra
from core.agents.robinhood.prompt import PROMPT

sub_agents = [
    SubAgent(RecordingChildAgent(profile_agent)),
    SubAgent(RecordingChildAgent(search_agent)),
    SubAgent(RecordingChildAgent(equity_agent)),
    SubAgent(RecordingChildAgent(watchlist_agent)),
    SubAgent(RecordingChildAgent(market_data_agent)),
    SubAgent(RecordingChildAgent(options_agent)),
    SubAgent(RecordingChildAgent(scanner_agent)),
]

robinhood_agent = Agent(
    gpt_5_6_terra,
    name = 'robinhood_agent',
    description = 'An agent that can look up stock info as well as buy and sell equities and stocks on Robinhood',
    instructions = PROMPT,
    capabilities = [
        SubAgents(
            sub_agents
        )
    ],
    output_type = str,
)