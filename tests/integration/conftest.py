"""Shared PostgreSQL fixtures for integration tests."""

import asyncio
import os
import selectors
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from urllib.parse import urlparse

import pytest
from forgeflow.config import get_settings
from forgeflow.db.session import Database
from forgeflow.domain.seed.constants import DEMO_CLOCK
from forgeflow.domain.seed.generate import PlantSnapshot, generate_plant
from forgeflow.domain.seed.persist import persist_plant
from forgeflow.retrieval.ingestion import ingest_manuals
from forgeflow.security.persist import persist_demo_users
from sqlalchemy import text

SEED_NOW = DEMO_CLOCK
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_DESTRUCTIVE_FIXTURE_FLAG = "FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES"


def _windows_selector_loop() -> asyncio.AbstractEventLoop:
    """psycopg async mode rejects the Windows ProactorEventLoop."""
    return asyncio.SelectorEventLoop(selectors.SelectSelector())


def pytest_asyncio_loop_factories(
    config: pytest.Config,
    item: pytest.Item,
) -> dict[str, Callable[[], asyncio.AbstractEventLoop]]:
    """Keep integration tests on a loop psycopg can use. Production code is unchanged."""
    del config, item
    if sys.platform == "win32":
        return {"windows-selector": _windows_selector_loop}
    return {"default": asyncio.new_event_loop}


@pytest.fixture(scope="session")
def event_loop_policy() -> asyncio.AbstractEventLoopPolicy:
    """pytest-asyncio installs this policy for the whole test, including TestClient."""
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.get_event_loop_policy()


@pytest.fixture(autouse=True)
def windows_selector_policy() -> Iterator[None]:
    """Starlette's sync TestClient opens its own loop and ignores the pytest factory."""
    if sys.platform != "win32":
        yield
        return
    previous = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        yield
    finally:
        asyncio.set_event_loop_policy(previous)


async def postgres_reachable() -> bool:
    database = Database(get_settings())
    reachable = False
    try:
        await database.ping()
        reachable = True
    except Exception:
        reachable = False
    try:
        await database.dispose()
    except Exception:
        reachable = False
    return reachable


@pytest.fixture
async def require_postgres() -> AsyncIterator[None]:
    if not await postgres_reachable():
        pytest.skip("PostgreSQL is not reachable on DATABASE_URL")
    yield


def apply_migrations() -> None:
    scripts_dir = Path(sys.executable).parent
    alembic = scripts_dir / ("alembic.exe" if sys.platform == "win32" else "alembic")
    subprocess.run([str(alembic), "upgrade", "head"], check=True)


async def _refuse_unless_identity_matches(database: Database) -> None:
    """`seeded_plant` resets the database named by DATABASE_URL.

    Loopback and a matching live identity are required, and they are not enough.
    The process must set FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES=1. A remote host is
    refused even when that flag is set. The flag is not a product setting.
    """
    settings = get_settings()
    parsed = urlparse(settings.psycopg_database_url)
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise RuntimeError("Refusing destructive fixture: database host is not loopback")
    if os.environ.get(_DESTRUCTIVE_FIXTURE_FLAG) != "1":
        raise RuntimeError(
            "Refusing destructive fixture: FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES=1 is required"
        )
    expected_name = parsed.path.lstrip("/")
    expected_user = parsed.username or ""
    async with database.engine.connect() as connection:
        name = (await connection.execute(text("SELECT current_database()"))).scalar_one()
        user = (await connection.execute(text("SELECT current_user"))).scalar_one()
    if name != expected_name or user != expected_user:
        raise RuntimeError(
            "Refusing destructive fixture: connected database does not match DATABASE_URL"
        )


@pytest.fixture
async def seeded_plant(require_postgres: None) -> AsyncIterator[PlantSnapshot]:
    snapshot = generate_plant(now=SEED_NOW)
    database = Database(get_settings())
    try:
        await _refuse_unless_identity_matches(database)
        apply_migrations()
        async with database.session_factory() as session:
            await persist_plant(session, snapshot, reset=True)
            await ingest_manuals(session, reset=True)
            await persist_demo_users(session)
            await session.commit()
        yield snapshot
    finally:
        await database.dispose()
