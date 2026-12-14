import asyncio
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional
import httpx

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_shared_client: Optional[httpx.AsyncClient] = None
_shared_client_loop: Optional[asyncio.AbstractEventLoop] = None


def _build_client() -> httpx.AsyncClient:
    return _REAL_ASYNC_CLIENT(
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        timeout=httpx.Timeout(10.0, connect=5.0),
        follow_redirects=True,
    )


def get_http_client() -> httpx.AsyncClient:
    """Return a shared pooled httpx.AsyncClient bound to the current running event loop."""
    global _shared_client, _shared_client_loop

    try:
        current_loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if _shared_client is not None and (
        _shared_client.is_closed
        or (
            _shared_client_loop is not None
            and (current_loop is not _shared_client_loop or _shared_client_loop.is_closed())
        )
    ):
        _shared_client = None
        _shared_client_loop = None

    if _shared_client is None:
        _shared_client = _build_client()
        _shared_client_loop = current_loop

    return _shared_client


async def close_http_client() -> None:
    """Close the shared pooled httpx.AsyncClient on application shutdown."""
    global _shared_client, _shared_client_loop
    client = _shared_client
    _shared_client = None
    _shared_client_loop = None
    if client is not None and not client.is_closed:
        await client.aclose()


@asynccontextmanager
async def managed_http_client(
    timeout: float = 10.0,
    httpx_module: Any = None,
) -> AsyncIterator[Any]:
    """
    Yield the shared pooled httpx.AsyncClient in production, while seamlessly
    respecting unit tests that monkeypatch httpx.AsyncClient.
    """
    mod = httpx_module or httpx
    if mod.AsyncClient is not _REAL_ASYNC_CLIENT:
        async with mod.AsyncClient(timeout=timeout) as patched_client:
            yield patched_client
        return

    yield get_http_client()
