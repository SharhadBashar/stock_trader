from pydantic_ai.mcp import MCPToolset

from core.traders.robinhood.auth import robinhood_client
from core.traders.robinhood.tool_mappings import ROBINHOOD_TOOLS, RobinhoodToolType


def robinhood_tools():
    return MCPToolset(robinhood_client(), id = 'robinhood_trading')


def robinhood_toolset(tool_type: RobinhoodToolType | None = None) -> MCPToolset:
    tools = set(ROBINHOOD_TOOLS[tool_type]) if tool_type is not None else set(ROBINHOOD_TOOLS.values())
    return robinhood_tools().filtered(
        lambda _, tool: tool.name in tools
    )
