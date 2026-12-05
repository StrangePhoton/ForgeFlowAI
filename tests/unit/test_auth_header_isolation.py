"""Authentication headers follow the active test settings, not collection."""

import ast
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from forgeflow.api.deps import get_industrial_service
from forgeflow.config import get_settings
from forgeflow.domain.seed.constants import DEMO_CLOCK
from forgeflow.domain.seed.generate import generate_plant
from forgeflow.services.snapshot import InMemoryIndustrialReader
from tests.conftest import auth_headers

_TESTS = Path(__file__).resolve().parents[1]


def _import_time_auth_header_lines(tree: ast.AST) -> list[int]:
    found: list[int] = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    self.visit(default)
            for decorator in node.decorator_list:
                self.visit(decorator)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.visit_FunctionDef(node)

        def visit_Call(self, node: ast.Call) -> None:
            func = node.func
            if isinstance(func, ast.Name) and func.id == "auth_headers":
                found.append(node.lineno)
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def test_no_test_module_signs_tokens_at_import() -> None:
    offenders: list[str] = []
    for path in sorted(_TESTS.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        lines = _import_time_auth_header_lines(tree)
        if lines:
            relative = path.relative_to(_TESTS.parent).as_posix()
            offenders.append(f"{relative}:{','.join(str(line) for line in lines)}")
    assert offenders == []


def test_headers_follow_the_active_test_secret(
    anonymous_client: TestClient,
    engineer_headers: dict[str, str],
    manager_headers: dict[str, str],
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = InMemoryIndustrialReader(generate_plant(now=DEMO_CLOCK))
    anonymous_client.app.dependency_overrides[get_industrial_service] = lambda: fake

    missing = anonymous_client.get("/api/v1/equipment")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthenticated"

    engineer = anonymous_client.get("/api/v1/auth/me", headers=engineer_headers)
    manager = anonymous_client.get("/api/v1/auth/me", headers=manager_headers)
    admin = anonymous_client.get("/api/v1/auth/me", headers=admin_headers)
    assert engineer.status_code == 200
    assert engineer.json()["role"] == "engineer"
    assert manager.status_code == 200
    assert manager.json()["role"] == "maintenance_manager"
    assert admin.status_code == 200
    assert admin.json()["role"] == "admin"

    started = anonymous_client.post(
        "/api/v1/investigations",
        headers=engineer_headers,
        json={"request": "Investigate overheating on CNC-042"},
    )
    assert started.status_code == 200
    investigation_id = started.json()["investigation_id"]
    denied = anonymous_client.post(
        f"/api/v1/approvals/{investigation_id}/approve",
        headers=engineer_headers,
        json={"decision": "approve"},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"
    assert started.json()["work_order"] is None

    monkeypatch.setenv("FORGEFLOW_AUTH_SECRET", "different-secret-value")
    get_settings.cache_clear()
    stale = auth_headers("engineer")
    monkeypatch.setenv("FORGEFLOW_AUTH_SECRET", "test-auth-secret-value")
    get_settings.cache_clear()
    rejected = anonymous_client.get("/api/v1/auth/me", headers=stale)
    assert rejected.status_code == 401
    assert rejected.json()["error"]["code"] == "unauthenticated"
    assert rejected.json()["error"]["message"] == "Invalid access token"

    refreshed = auth_headers("engineer")
    accepted = anonymous_client.get("/api/v1/auth/me", headers=refreshed)
    assert accepted.status_code == 200
    assert accepted.json()["role"] == "engineer"
