"""Tests for the Benchling ELN/LIMS tools exposed over MCP.

Covers the agent↔ELN edge the way `test_instrument_dispatch.py` covers the
agent↔instrument edge:

  * manifest surface — the three tools exist, are local-only, and are kept off
    every cloud surface
  * PULL happy path — samples → BioMate workflow inputs, notebook entry → text
  * PUSH happy path — the two-step guardrail (dry run writes nothing) and the
    field mapping that actually reaches Benchling
  * fail-closed — missing tenant/credentials names the env var to set and never
    returns a silent empty result or an invented sample
  * honest failures — "Benchling unreachable" / "Benchling said no" are distinct
    codes from "the search matched nothing"
  * gating — the local-only allowlist policy, and the host check that Benchling
    tools legitimately bypass (they take no caller-supplied host)

Every Benchling call is served by a loopback mock HTTP server. No live tenant is
contacted and no real credential appears anywhere in this file.
"""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from mcp import biomate_mcp_server as srv
from mcp import tools_manifest as tm

BENCHLING_TOOLS = {"benchling_pull_samples", "benchling_pull_entry", "benchling_push_results"}
FAKE_KEY = "sk_not_a_real_key"  # never a live credential — the mock accepts anything

SAMPLES = {
    "samples": [
        {
            "id": "smp-001",
            "name": "BM-104",
            "fields": {
                "smiles": {"value": "CC(=O)Oc1ccccc1C(=O)O"},
                "batch_number": {"value": "B7"},
                "concentration_mM": {"value": 10},
                "plate_barcode": {"value": "PLT-204"},
                "well_position": {"value": "A1"},
            },
        }
    ]
}

ENTRY = {
    "id": "etr-001",
    "name": "ADMET_Study_June",
    "createdAt": "2026-06-01T10:00:00Z",
    "folderId": "fld-9",
    "webURL": "https://example.invalid/etr-001",
    "days": [{"notes": [{"type": "text", "text": "Screened BM-104 for hERG."}]}],
}

ENTRIES = {"entries": [ENTRY]}


class _State:
    """Per-test switch for the mock tenant's behaviour."""

    status = 200          # forced HTTP status for every route (200 = normal)
    last_post: dict = {}  # last assay-result body the tenant received


class _Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, payload) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _forced(self) -> bool:
        if _State.status != 200:
            self._send(_State.status, {"error": {"message": "forced by test"}})
            return True
        return False

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
        if self._forced():
            return
        path, _, query = self.path.partition("?")
        empty = "q=nomatch" in query
        if path == "/api/v2/samples":
            return self._send(200, {"samples": [] if empty else SAMPLES["samples"]})
        if path == "/api/v2/entries":
            return self._send(200, {"entries": [] if empty else ENTRIES["entries"]})
        if path.startswith("/api/v2/entries/"):
            return self._send(200, ENTRY)
        self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        if self._forced():
            return
        if "/api/v2/assay-results" in self.path:
            _State.last_post = json.loads(raw or b"{}")
            # Echo the rows back the way Benchling does, so the test can assert
            # what actually reached the tenant.
            return self._send(200, {"assayResults": _State.last_post.get("assayResults", [])})
        self._send(404, {"error": "not found"})

    def log_message(self, *_):
        pass


_server = HTTPServer(("127.0.0.1", 0), _Handler)
MOCK_URL = f"http://127.0.0.1:{_server.server_address[1]}"
threading.Thread(target=_server.serve_forever, daemon=True).start()


def _closed_port_url() -> str:
    """A loopback URL nothing is listening on — a real connection refusal."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


@pytest.fixture(autouse=True)
def tenant(monkeypatch):
    """Point the dispatcher at the mock tenant; reset the forced-status switch."""
    _State.status = 200
    _State.last_post = {}
    monkeypatch.setenv("BENCHLING_API_URL", MOCK_URL)
    monkeypatch.setenv("BENCHLING_API_KEY", FAKE_KEY)
    monkeypatch.delenv("BENCHLING_CLIENT_ID", raising=False)
    monkeypatch.delenv("BENCHLING_CLIENT_SECRET", raising=False)
    return monkeypatch


# ── Manifest surface ──────────────────────────────────────────────────────────

def test_benchling_tools_are_in_the_manifest_and_local_only():
    for name in BENCHLING_TOOLS:
        tool = tm.get_tool(name)
        assert tool is not None, f"{name} missing from the manifest"
        assert tool.local_only, f"{name} must be local_only"
        assert tool.tier == "instrument"
        assert tool.title and tool.description


def test_benchling_tools_never_reach_a_cloud_surface():
    """The cloud has no per-user Benchling credentials, so it must not offer these."""
    mcp_names = {t["name"] for t in tm.to_mcp()}
    assert BENCHLING_TOOLS <= mcp_names
    for exporter in (tm.to_anthropic(), tm.to_openai()):
        names = {t.get("name") or t["function"]["name"] for t in exporter}
        assert not (BENCHLING_TOOLS & names)
    assert not (BENCHLING_TOOLS & set(tm.to_openapi()["paths"]))
    catalog = tm.to_skill_catalog()
    for name in BENCHLING_TOOLS:
        assert f"`{name}`" not in catalog


def test_push_requires_schema_and_rows_in_the_schema():
    schema = tm.get_tool("benchling_push_results").input_schema
    assert set(schema["required"]) == {"assay_schema_id", "rows"}
    assert schema["properties"]["confirm"]["default"] is False


def test_dispatch_rejects_an_unknown_benchling_tool():
    with pytest.raises(ValueError, match="Unknown Benchling tool"):
        srv.dispatch_benchling_tool("benchling_delete_everything", {})


# ── PULL: samples ─────────────────────────────────────────────────────────────

def test_pull_samples_maps_inventory_to_workflow_inputs():
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {"query": "BM-104"})
    assert not res.get("error")
    assert res["matched"] is True and res["count"] == 1
    compound = res["workflow_inputs"]["compounds"][0]
    assert compound["benchling_id"] == "smp-001"
    assert compound["smiles"] == "CC(=O)Oc1ccccc1C(=O)O"
    assert compound["plate_barcode"] == "PLT-204" and compound["well"] == "A1"
    assert "biomate_session" in res["message"]


def test_pull_samples_without_a_query_lists_the_inventory():
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {"limit": 5})
    assert res["matched"] is True and res["query"] is None


def test_no_matching_samples_is_not_an_error():
    """An empty inventory result must be clearly NOT a connectivity failure."""
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {"query": "nomatch"})
    assert "error" not in res
    assert res["matched"] is False and res["count"] == 0
    assert res["workflow_inputs"] == {"compounds": [], "count": 0}
    assert "NOT a connection or auth failure" in res["message"]


# ── PULL: notebook entry ──────────────────────────────────────────────────────

def test_pull_entry_by_id_returns_notebook_text():
    res = srv.dispatch_benchling_tool("benchling_pull_entry", {"entry_id": "etr-001"})
    assert res["mode"] == "entry" and res["matched"] is True
    assert res["entry_name"] == "ADMET_Study_June"
    assert "Screened BM-104" in res["notebook_text"]


def test_pull_entry_with_sample_schema_also_returns_inputs():
    res = srv.dispatch_benchling_tool(
        "benchling_pull_entry", {"entry_id": "etr-001", "sample_schema_id": "ts_small_mol"}
    )
    assert res["workflow_inputs"]["count"] == 1


def test_pull_entry_search_mode_returns_ids_to_choose_from():
    res = srv.dispatch_benchling_tool("benchling_pull_entry", {"query": "hERG"})
    assert res["mode"] == "search" and res["count"] == 1
    assert res["entries"][0]["entry_id"] == "etr-001"
    assert res["entries"][0]["name"] == "ADMET_Study_June"


def test_pull_entry_with_no_arguments_lists_recent_entries():
    res = srv.dispatch_benchling_tool("benchling_pull_entry", {})
    assert res["mode"] == "recent" and "most recent" in res["message"]


def test_entry_search_with_no_match_is_not_an_error():
    res = srv.dispatch_benchling_tool("benchling_pull_entry", {"query": "nomatch"})
    assert "error" not in res and res["matched"] is False
    assert "NOT a connection or auth failure" in res["message"]


# ── PUSH: the two-step guardrail ──────────────────────────────────────────────

PUSH_ARGS = {
    "assay_schema_id": "assaysch_admet",
    "rows": [{"composite_score": 0.81, "herg_ic50_um": 45.2}],
    "field_mapping": {"composite_score": "BioMate_Score", "herg_ic50_um": "hERG_IC50"},
    "entry_id": "etr-001",
}


def test_push_dry_run_writes_nothing_and_previews_the_mapped_fields():
    res = srv.dispatch_benchling_tool("benchling_push_results", dict(PUSH_ARGS))
    assert res["dry_run"] is True and res["written"] is False
    assert res["benchling_fields"] == ["BioMate_Score", "hERG_IC50"]
    assert res["rows_preview"][0]["BioMate_Score"] == 0.81
    assert "confirm=true" in res["message"]
    # The guardrail: the tenant received nothing at all.
    assert _State.last_post == {}


def test_push_with_confirm_writes_mapped_rows_linked_to_the_entry():
    res = srv.dispatch_benchling_tool(
        "benchling_push_results", dict(PUSH_ARGS, confirm=True)
    )
    assert res["dry_run"] is False and res["written"] is True
    assert res["created_count"] == 1
    sent = _State.last_post["assayResults"][0]
    assert sent["schemaId"] == "assaysch_admet"
    assert sent["entryId"] == "etr-001"
    # field_mapping was applied exactly once, on the way out.
    assert sent["fields"] == {
        "BioMate_Score": {"value": 0.81},
        "hERG_IC50": {"value": 45.2},
    }


def test_push_without_mapping_sends_the_biomate_column_names():
    res = srv.dispatch_benchling_tool(
        "benchling_push_results",
        {"assay_schema_id": "assaysch_admet", "rows": [{"ames": "negative"}], "confirm": True},
    )
    assert res["written"] is True
    assert _State.last_post["assayResults"][0]["fields"] == {"ames": {"value": "negative"}}
    assert "entryId" not in _State.last_post["assayResults"][0]


@pytest.mark.parametrize(
    "args, match",
    [
        ({"rows": [{"a": 1}]}, "assay_schema_id is required"),
        ({"assay_schema_id": "s", "rows": []}, "non-empty list"),
        ({"assay_schema_id": "s", "rows": "nope"}, "non-empty list"),
        ({"assay_schema_id": "s", "rows": ["nope"]}, "must be an object"),
        ({"assay_schema_id": "s", "rows": [{"a": 1}], "field_mapping": "nope"}, "field_mapping"),
    ],
)
def test_push_rejects_malformed_arguments_before_touching_benchling(args, match):
    with pytest.raises(ValueError, match=match):
        srv.dispatch_benchling_tool("benchling_push_results", args)
    assert _State.last_post == {}


# ── Fail closed: missing tenant / credentials ─────────────────────────────────

@pytest.mark.parametrize("tool", sorted(BENCHLING_TOOLS))
def test_missing_tenant_url_names_the_variable_for_every_tool(tenant, tool):
    tenant.delenv("BENCHLING_API_URL", raising=False)
    args = {"assay_schema_id": "s", "rows": [{"a": 1}]} if "push" in tool else {}
    res = srv.dispatch_benchling_tool(tool, args)
    assert res["code"] == "BENCHLING_NOT_CONFIGURED"
    assert "BENCHLING_API_URL is not set" in res["human_message"]
    # Fail closed: never a silent empty success.
    assert res["error"] is True
    assert res.get("matched") is not True and res.get("written") is not True


def test_missing_api_key_names_the_variable(tenant):
    tenant.delenv("BENCHLING_API_KEY", raising=False)
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {})
    assert res["code"] == "BENCHLING_NOT_CONFIGURED"
    assert "BENCHLING_API_KEY is not set" in res["human_message"]
    assert res["samples"] == [] and res["matched"] is False


def test_oauth_client_credentials_only_is_reported_honestly(tenant):
    """CLIENT_ID/SECRET are set but the bundled client cannot use them — say so."""
    tenant.delenv("BENCHLING_API_KEY", raising=False)
    tenant.setenv("BENCHLING_CLIENT_ID", "client-id-placeholder")
    tenant.setenv("BENCHLING_CLIENT_SECRET", "client-secret-placeholder")
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {})
    assert res["code"] == "BENCHLING_NOT_CONFIGURED"
    assert "client-credentials exchange" in res["human_message"]


@pytest.mark.parametrize("url", ["not-a-url", "ftp://x.benchling.com", "https://"])
def test_unusable_tenant_url_is_rejected_without_a_request(tenant, url):
    tenant.setenv("BENCHLING_API_URL", url)
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {})
    assert res["code"] == "BENCHLING_NOT_CONFIGURED"


def test_plaintext_remote_tenant_is_refused(tenant):
    """The API key travels on every request, so http:// off-box is refused."""
    tenant.setenv("BENCHLING_API_URL", "http://acme.benchling.com")
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {})
    assert res["code"] == "BENCHLING_NOT_CONFIGURED"
    assert "must use https" in res["human_message"]


# ── Honest failures: unreachable / refused vs. empty ──────────────────────────

def test_unreachable_tenant_is_distinct_from_an_empty_result(tenant):
    tenant.setenv("BENCHLING_API_URL", _closed_port_url())
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {"query": "BM-104"})
    assert res["code"] == "BENCHLING_UNREACHABLE"
    assert res["error"] is True and res["matched"] is False
    assert "not an empty result" in res["human_message"]
    assert res["samples"] == []


@pytest.mark.parametrize(
    "status, code",
    [
        (401, "BENCHLING_AUTH_FAILED"),
        (403, "BENCHLING_AUTH_FAILED"),
        (404, "BENCHLING_NOT_FOUND"),
        (429, "BENCHLING_RATE_LIMITED"),
        (400, "BENCHLING_API_ERROR"),
        (500, "BENCHLING_API_ERROR"),
    ],
)
def test_http_failures_get_their_own_codes(status, code):
    _State.status = status
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {"query": "BM-104"})
    assert res["code"] == code and res["error"] is True
    assert res["matched"] is False


def test_a_rejected_write_never_claims_success():
    _State.status = 400  # e.g. a field name that is not on the schema
    res = srv.dispatch_benchling_tool(
        "benchling_push_results", dict(PUSH_ARGS, confirm=True)
    )
    assert res["code"] == "BENCHLING_API_ERROR"
    assert res["written"] is False and res["created_count"] == 0
    assert "Nothing was committed" in res["human_message"]


def test_failure_payloads_do_not_echo_the_api_key():
    _State.status = 401
    res = srv.dispatch_benchling_tool("benchling_pull_samples", {})
    assert FAKE_KEY not in json.dumps(res)


# ── Gating: local-only policy and the host allowlist ──────────────────────────

def test_remote_endpoint_policy_covers_the_benchling_tools(tenant):
    """Imported lazily — remote_mcp sanitizes sys.path for the MCP SDK on import."""
    local_tools = pytest.importorskip("remote_mcp.local_tools")
    assert BENCHLING_TOOLS <= local_tools.local_only_tool_names()
    # Off unless an on-prem deployment opts in; on, when it does.
    tenant.delenv("BIOMATE_MCP_ALLOW_LOCAL_TOOLS", raising=False)
    assert not local_tools.local_tools_allowed()
    tenant.setenv("BIOMATE_MCP_ALLOW_LOCAL_TOOLS", "1")
    assert local_tools.local_tools_allowed()
    # The host-check bypass is exactly the Benchling set, derived from the
    # manifest — an instrument tool can never land in it.
    assert local_tools.hostless_local_tool_names() == BENCHLING_TOOLS


def test_benchling_calls_need_no_host_allowlist_entry():
    local_tools = pytest.importorskip("remote_mcp.local_tools")
    # No BIOMATE_MCP_INSTRUMENT_HOSTS is set, yet these pass: they contact only
    # the tenant this process is configured for, never a caller-named host.
    for name in sorted(BENCHLING_TOOLS):
        local_tools.check_instrument_call(name, {"robot_ip": "169.254.169.254"})
    # An instrument tool with that same argument is still rejected.
    with pytest.raises(ValueError, match="instrument host"):
        local_tools.check_instrument_call(
            "run_instrument_protocol", {"robot_ip": "169.254.169.254"}
        )


def test_every_benchling_tool_has_an_oauth_scope():
    server_mod = pytest.importorskip("remote_mcp.server")
    for name in BENCHLING_TOOLS:
        assert server_mod._TOOL_SCOPES[name] == "instruments:control"
