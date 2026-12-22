"""The situation tests run the real Incident Commander against a real Postgres (checkpoints, locks, idempotency
keys) with fake ports: no cluster, no model, no network, and no waiting (the clock's sleep returns at once)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest

from agents.commander import Commander
from agents.ports import Ports
from tests.situations.ports import FakeTools, fake_ports

pytestmark = pytest.mark.anyio


@pytest.fixture
def open_commander(db: None, pg_url: str) -> Callable[[Ports], AbstractAsyncContextManager[Commander]]:
    """``async with open_commander(ports) as c``: a Commander on the test database."""
    return lambda ports: Commander.open(pg_url, ports)


@pytest.fixture
def tools() -> FakeTools:
    return FakeTools()


@pytest.fixture
def ports(tools: FakeTools) -> Ports:
    return fake_ports(tools)


@pytest.fixture
async def commander(open_commander: Any, ports: Ports) -> AsyncIterator[Commander]:
    async with open_commander(ports) as c:
        yield c
