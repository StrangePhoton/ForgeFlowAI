"""Shared pytest fixtures."""

import logging
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from forgeflow.api.app import create_app
from forgeflow.config import get_settings
from forgeflow.security.accounts import principal_for_role
from forgeflow.security.roles import Role
from forgeflow.security.tokens import issue_token


@pytest.fixture(autouse=True)
def test_environment(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    monkeypatch.setenv("FORGEFLOW_ENVIRONMENT", "test")
    monkeypatch.setenv("FORGEFLOW_LOG_JSON", "true")
    monkeypatch.setenv("FORGEFLOW_LOG_LEVEL", "INFO")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("FORGEFLOW_AS_OF", "2026-09-03T12:00:00+00:00")
    monkeypatch.setenv("CHECKPOINT_BACKEND", "memory")
    monkeypatch.setenv("FORGEFLOW_AUTH_SECRET", "test-auth-secret-value")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def auth_headers(role: Role = "engineer") -> dict[str, str]:
    token = issue_token(principal_for_role(role), get_settings())
    return {"Authorization": f"Bearer {token}"}


def _drop_closed_log_handlers() -> None:
    """Detach root handlers whose stream pytest capture has already closed.

    ``configure_logging`` binds whatever ``sys.stdout`` is current. A test that
    requests ``capsys`` makes that object an in-memory capture stream, and
    pytest closes it when the test ends. The next test then logs into the
    closed stream. Only handlers with a closed stream are removed.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        stream = getattr(handler, "stream", None)
        if stream is not None and getattr(stream, "closed", False):
            root.removeHandler(handler)


@pytest.fixture(autouse=True)
def release_closed_log_handlers() -> Generator[None, None, None]:
    _drop_closed_log_handlers()
    yield
    _drop_closed_log_handlers()


@pytest.fixture
def engineer_headers(test_environment: None) -> dict[str, str]:
    del test_environment
    return auth_headers("engineer")


@pytest.fixture
def manager_headers(test_environment: None) -> dict[str, str]:
    del test_environment
    return auth_headers("maintenance_manager")


@pytest.fixture
def admin_headers(test_environment: None) -> dict[str, str]:
    del test_environment
    return auth_headers("admin")


@pytest.fixture
def client(test_environment: None) -> Generator[TestClient, None, None]:
    application = create_app()
    with TestClient(application) as test_client:
        test_client.headers.update(auth_headers("engineer"))
        yield test_client


@pytest.fixture
def anonymous_client(test_environment: None) -> Generator[TestClient, None, None]:
    application = create_app()
    with TestClient(application) as test_client:
        yield test_client
