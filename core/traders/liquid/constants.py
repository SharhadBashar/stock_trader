from pathlib import Path

LIQUID_COINVEST_MCP_URL = 'https://coinvest.liquid.trade/mcp'
TOKEN_CACHE_DIR = Path.home() / '.stock_trader' / 'mcp_tokens'
CALLBACK_PORT = 44554
# Registered redirect is http://localhost:44554/callback. 127.0.0.1 does not
# match, and on macOS localhost resolves to ::1 before 127.0.0.1.
CALLBACK_HOST = 'localhost'
