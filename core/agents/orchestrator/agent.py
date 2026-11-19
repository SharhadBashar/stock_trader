from pydantic_ai import Agent
from pydantic_ai_harness.subagents import SubAgent, SubAgents

from core.common.messages.capture import CaptureMessages
from core.common.pydantic_ai.models import gpt_5_6_terra

from core.agents import liquid_agent, research_agent, robinhood_agent
from core.agents.orchestrator.prompt import PROMPT

sub_agents = [
    SubAgent(robinhood_agent),
    SubAgent(liquid_agent),
    SubAgent(research_agent),
]

orchestrator_agent = Agent(
    gpt_5_6_terra,
    name = 'orchestrator_agent',
    instructions = PROMPT,
    capabilities = [
        CaptureMessages(),
        SubAgents(sub_agents, shared_capabilities=[CaptureMessages()]),
    ],
    output_type = str,
)
