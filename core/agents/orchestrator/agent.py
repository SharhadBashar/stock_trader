from pydantic_ai import Agent
from pydantic_ai_harness.subagents import SubAgent, SubAgents

from core.common.messages import persist_subagent_events
from core.common.pydantic_ai.models import gpt_5_6_terra, gpt_5_6_luna

from core.agents import liquid_agent, research_agent, robinhood_agent
from core.agents.orchestrator.prompt import PROMPT
from core.skills.research import ResearchSkill

sub_agents = [
    SubAgent(robinhood_agent),
    SubAgent(liquid_agent),
    SubAgent(research_agent),
]

orchestrator_agent = Agent(
    gpt_5_6_luna,
    name = 'orchestrator_agent',
    instructions = PROMPT,
    capabilities = [
        SubAgents(
            sub_agents,
            event_stream_handler = persist_subagent_events,
        ),
        ResearchSkill()
    ],
    output_type = str,
)
