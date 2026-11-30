import asyncio
import json
import threading
import webbrowser

from fastmcp import Client
from fastmcp.client.auth import OAuth
from fastmcp.client.auth.oauth import ClientNotFoundError
from key_value.aio.stores.disk import DiskStore

from core.traders.liquid.constants import (
    CALLBACK_HOST,
    CALLBACK_PORT,
    LIQUID_COINVEST_MCP_URL,
    TOKEN_CACHE_DIR,
)

# Settings login and an agent tool connection both bind this port.
_callback_lock = threading.Lock()


def _is_unknown_oauth_client(status_code: int, body: str) -> bool:
    '''Liquid returns this JSON for a client id it no longer recognizes.'''
    if status_code == 400:
        return True
    text = body.lstrip()
    if not text.startswith('{'):
        return False
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return False
    error = payload.get('error') if isinstance(payload, dict) else None
    if isinstance(error, dict):
        code = str(error.get('code') or '')
        message = str(error.get('message') or '')
        return code == 'OAUTH_CLIENT_NOT_FOUND' or 'unknown client' in message.lower()
    if isinstance(error, str):
        return error in {'invalid_client', 'unauthorized_client'}
    return False


class _LiquidOAuth(OAuth):
    async def redirect_handler(self, authorization_url: str) -> None:
        # coinvest.liquid.trade/oauth/authorize redirects to the real
        # authorization server. The stale-client error is on that second hop.
        async with self.httpx_client_factory() as client:
            response = await client.get(authorization_url, follow_redirects = True)

        if _is_unknown_oauth_client(response.status_code, response.text):
            raise ClientNotFoundError(
                'OAuth client not found - cached credentials may be stale'
            )

        if response.status_code not in (200, 302, 303, 307, 308):
            raise RuntimeError(
                f'Unexpected authorization response: {response.status_code}'
            )

        webbrowser.open(authorization_url)

    async def callback_handler(self):
        await asyncio.to_thread(_callback_lock.acquire)
        try:
            return await super().callback_handler()
        finally:
            _callback_lock.release()


def liquid_oauth():
    return _LiquidOAuth(
        mcp_url = LIQUID_COINVEST_MCP_URL,
        client_name = 'liquid_coinvest',
        token_storage = DiskStore(directory = TOKEN_CACHE_DIR),
        callback_port = CALLBACK_PORT,
        callback_host = CALLBACK_HOST,
    )


def liquid_client():
    # Liquid closes the connection on `server/discover`. The default `auto`
    # mode probes that method first, and the SDK records the drop as
    # JSON-RPC -32000 before falling back to the handshake.
    return Client(LIQUID_COINVEST_MCP_URL, auth = liquid_oauth(), mode = 'legacy')


async def is_liquid_authenticated() -> bool:
    '''Return True if cached Liquid OAuth tokens exist.'''
    tokens = await liquid_oauth().token_storage_adapter.get_tokens()
    return tokens is not None and bool(tokens.access_token or tokens.refresh_token)


async def authenticate_liquid() -> None:
    '''Connect the Liquid MCP client to trigger OAuth and cache tokens.'''
    async with liquid_client():
        pass


def authenticate_liquid_sync() -> None:
    try:
        asyncio.run(authenticate_liquid())
    except Exception:
        raise
    except BaseException as exc:
        raise RuntimeError(f'Liquid authentication failed: {exc}') from exc
