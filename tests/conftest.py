from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def running_app(tmp_path: Path):
    @asynccontextmanager
    async def start() -> AsyncIterator[AsyncClient]:
        app = create_app(tmp_path, retry_seconds=0.01)
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            yield client

    return start


@pytest.fixture
async def client(running_app) -> AsyncIterator[AsyncClient]:
    async with running_app() as http:
        yield http
