import sys
import types
import asyncio
import json
from pathlib import Path
import pytest
from pydantic import ValidationError


# Create a lightweight fake `mcp.server.fastmcp` so importing mcp_cortex doesn't fail
class _DummySessionManager:
    def run(self):
        # async context manager that does nothing
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _ctx():
            yield

        return _ctx()


class DummyFastMCP:
    def __init__(self, name, stateless_http=True):
        self.name = name
        self.stateless_http = stateless_http
        self.session_manager = _DummySessionManager()

    def streamable_http_app(self):
        # return a very small ASGI callable
        async def app(scope, receive, send):
            if scope.get("type") == "lifespan":
                return
            # simple 404 response for any HTTP request
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b"Not Found"})

        return app


@pytest.fixture(autouse=True)
def inject_dummy_mcp(monkeypatch, tmp_path, request):
    # Ensure backups are disabled to avoid creating system paths on import
    monkeypatch.setenv("ENABLE_BACKUP", "false")

    # Inject package structure: mcp, mcp.server, mcp.server.fastmcp
    mcp_mod = types.ModuleType("mcp")
    server_mod = types.ModuleType("mcp.server")
    fastmcp_mod = types.ModuleType("mcp.server.fastmcp")
    fastmcp_mod.FastMCP = DummyFastMCP

    sys.modules["mcp"] = mcp_mod
    sys.modules["mcp.server"] = server_mod
    sys.modules["mcp.server.fastmcp"] = fastmcp_mod

    yield

    # cleanup
    for name in ("mcp.server.fastmcp", "mcp.server", "mcp"):
        sys.modules.pop(name, None)


@pytest.mark.asyncio
async def test_validate_promql_expr_basic():
    # import after dummy injection
    import mcp_cortex as mc

    # valid expression
    res = await mc.validate_promql_expr("rate(http_requests_total[5m])")
    assert res["valid"] is True
    assert res["issues"] == []

    # empty expression
    res = await mc.validate_promql_expr("")
    assert res["valid"] is False
    assert "Expression cannot be empty" in res["issues"]

    # unbalanced parentheses
    res = await mc.validate_promql_expr("sum(metric( by (job)")
    assert any("Unbalanced parentheses" in i for i in res["issues"]) or any("Unbalanced braces" in i for i in res["issues"]) or not res["valid"]


def test_alerting_rule_duration_validator_accept_and_reject(monkeypatch):
    # import after dummy injection
    monkeypatch.setenv("ENABLE_BACKUP", "false")
    import importlib

    # ensure fresh import
    mc = importlib.import_module("mcp_cortex")

    # valid duration
    a = mc.AlertingRule(
        alert="TestAlert",
        expr="up == 0",
        for_duration="5m",
        severity=mc.Severity.WARNING,
    )
    assert a.for_duration == "5m"

    # invalid duration should raise pydantic.ValidationError
    with pytest.raises(ValidationError):
        mc.AlertingRule(
            alert="BadAlert",
            expr="up == 0",
            for_duration="five minutes",
            severity=mc.Severity.WARNING,
        )


def test_local_rule_backup(tmp_path):
    import importlib
    mc = importlib.import_module("mcp_cortex")

    # use a temp directory
    backup_dir = tmp_path / "backups"
    lr = mc.LocalRuleBackup(backup_path=str(backup_dir))

    sample = {"groups": [{"name": "g1", "rules": []}]}
    lr.backup_namespace("testns", sample)

    restored = lr.restore_namespace("testns")
    assert restored == sample

    backups = lr.list_backups()
    assert "testns" in backups


def test_get_ruler_url_variants():
    import importlib
    mc = importlib.import_module("mcp_cortex")

    c = mc.CortexClient("http://example.com")
    assert c._get_ruler_url() == "http://example.com/prometheus/config/v1/rules"
    assert c._get_ruler_url("ns") == "http://example.com/prometheus/config/v1/rules/ns"
    assert c._get_ruler_url("ns", "group") == "http://example.com/prometheus/config/v1/rules/ns/group"

