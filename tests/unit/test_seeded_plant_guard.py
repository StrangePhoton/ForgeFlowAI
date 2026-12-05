"""Destructive seed fixtures need an explicit opt-in plus a matching loopback database."""

import pytest
from forgeflow.config import get_settings
from tests.integration.conftest import _refuse_unless_identity_matches


class _Result:
    def __init__(self, value: str) -> None:
        self._value = value

    def scalar_one(self) -> str:
        return self._value


class _Connection:
    def __init__(self, name: str, user: str) -> None:
        self._name = name
        self._user = user
        self.executed = 0

    async def execute(self, _statement: object) -> _Result:
        self.executed += 1
        return _Result(self._name if self.executed == 1 else self._user)

    async def __aenter__(self) -> "_Connection":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Engine:
    def __init__(self, connection: _Connection) -> None:
        self._connection = connection
        self.connects = 0

    def connect(self) -> _Connection:
        self.connects += 1
        return self._connection


class _Database:
    def __init__(self, connection: _Connection) -> None:
        self.engine = _Engine(connection)


def _database(name: str = "forgeflow", user: str = "forgeflow") -> _Database:
    return _Database(_Connection(name, user))


@pytest.mark.asyncio
async def test_remote_database_host_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://forgeflow:forgeflow@db.example.com:5432/forgeflow",
    )
    monkeypatch.setenv("FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES", "1")
    get_settings.cache_clear()
    database = _database()
    with pytest.raises(RuntimeError, match="loopback"):
        await _refuse_unless_identity_matches(database)  # type: ignore[arg-type]
    assert database.engine.connects == 0


@pytest.mark.asyncio
async def test_missing_reset_authorization_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://forgeflow:forgeflow@localhost:5432/forgeflow",
    )
    monkeypatch.delenv("FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES", raising=False)
    get_settings.cache_clear()
    database = _database()
    with pytest.raises(RuntimeError, match="FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES"):
        await _refuse_unless_identity_matches(database)  # type: ignore[arg-type]
    assert database.engine.connects == 0


@pytest.mark.asyncio
async def test_incorrect_database_identity_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://forgeflow:forgeflow@127.0.0.1:5432/forgeflow",
    )
    monkeypatch.setenv("FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES", "1")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="does not match"):
        await _refuse_unless_identity_matches(_database("other", "forgeflow"))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_authorized_loopback_database_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://ff02:unused@127.0.0.1:5433/forgeflow_ff02",
    )
    monkeypatch.setenv("FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES", "1")
    get_settings.cache_clear()
    await _refuse_unless_identity_matches(_database("forgeflow_ff02", "ff02"))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_ci_loopback_database_matches_by_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://forgeflow:forgeflow@localhost:5432/forgeflow",
    )
    monkeypatch.setenv("FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES", "1")
    get_settings.cache_clear()
    await _refuse_unless_identity_matches(_database())  # type: ignore[arg-type]
