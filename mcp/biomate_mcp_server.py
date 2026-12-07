#!/usr/bin/env python3
"""
BioMate MCP Server
==================
Exposes BioMate's scientific workflow capabilities as MCP (Model Context Protocol) tools,
enabling any MCP-compatible AI client (Claude Desktop, Cursor, etc.) to invoke BioMate
workflows, search databases, and retrieve results.

Transport: stdio (JSON-RPC 2.0, newline-delimited)

Usage:
    python -m biomate_mcp_server
    # or directly:
    python backend/lib/mcp/biomate_mcp_server.py

Configuration (environment variables):
    BIOMATE_API_URL     BioMate server URL (default: http://localhost:5000)
    BIOMATE_API_KEY     User API key for authentication
    BIOMATE_USER_EMAIL  User email (alternative to API key)

MCP tools exposed:
    search_workflow     Search BioMate workflow catalog by natural language query
    run_workflow        Execute a workflow with parameters on BioMate cloud
    get_run_status      Poll status of a running workflow execution
    get_run_results     Retrieve output files from a completed run
    query_database      Query a biological database (UniProt, PDB, NCBI Gene, etc.)
    analyze_file        Run lightweight data analysis on an S3 key or inline data
"""

import json
import sys
import os
import logging
import time
import threading
from typing import Any, Dict, Generator, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

# ──────────────────────────────────────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────────────────────────────────────

_DEFAULT_API_URL = "http://localhost:5000"
# Whether the operator explicitly pointed us at a backend. When False we fall
# back to localhost:5000, which on macOS collides with the AirPlay/Control-Center
# receiver (also on :5000) — that listener accepts the TCP connection but never
# answers /api/* , producing confusing "Read timed out" errors instead of a clean
# connection refusal. run_server() warns loudly in that case.
BIOMATE_API_URL_EXPLICIT = "BIOMATE_API_URL" in os.environ
BIOMATE_API_URL = os.environ.get("BIOMATE_API_URL", _DEFAULT_API_URL)
BIOMATE_API_KEY = os.environ.get("BIOMATE_API_KEY", "")
SERVER_NAME = "biomate"
SERVER_VERSION = "2.0.0"
PROTOCOL_VERSION = "2024-11-05"

# HTTP timeouts as (connect, read) tuples so a wrong/unreachable host fails fast
# on connect while genuinely slow endpoints get a generous read budget.
# The semantic workflow search/spec endpoints run vector retrieval + LLM param
# inference. After the backend added embedding-index warm-up at boot (PR #77)
# these settle at ~2-3s, ~8s worst-case under concurrent batches; the 30s read
# budget leaves ~4x headroom while still failing in bounded time.
HTTP_CONNECT_TIMEOUT = 5
SEARCH_TIMEOUT = (HTTP_CONNECT_TIMEOUT, 30)

# Injected into the MCP initialize response and FastMCP constructor.
# This text lands in the model's system prompt — be explicit about WHEN to use
# BioMate so it is chosen over generic tools when the topic is biological.
SERVER_INSTRUCTIONS = """
BioMate — cloud bioinformatics execution engine.

USE BIOMATE whenever the user's request involves any of the following domains or tasks:

DOMAINS (4,017 workflows across 36 domains):
  • Transcriptomics — RNA-seq, differential expression, splicing, gene fusion, single-cell RNA, spatial transcriptomics (nf-core/rnaseq, DESeq2, edgeR, Seurat, STARsolo, alevin)
  • Genomics — whole-genome sequencing, assembly, annotation, alignment, QC, decontamination
  • Variant calling — germline and somatic SNVs/indels/SVs, GATK HaplotypeCaller, DeepVariant, Strelka2, nf-core/sarek
  • Epigenomics — ATAC-seq, ChIP-seq, bisulfite/WGBS, Hi-C, chromatin accessibility
  • Single-cell — scRNA-seq, scATAC-seq, cell type annotation, trajectory, ambient RNA removal (CellBender, Seurat, Scanpy)
  • Proteomics — DIA/DDA mass spectrometry, label-free quantification, peptide identification (nf-core/diaproteomics, MaxQuant)
  • Drug discovery — ADMET prediction (hERG, CYP3A4, oral bioavailability, AMES toxicity), scaffold hopping, molecular docking, accelerated stability, PK/PD modeling
  • Pharmacology — dose–response, drug sensitivity, FAERS adverse events, PK non-compartmental analysis (PKNCA)
  • Metagenomics — taxonomic classification, binning, assembly, viral metagenomics (Kraken2, MetaSPAdes, CONCOCT)
  • Metabolomics — LC-MS/GC-MS feature detection, pathway analysis, MassBank (ASICS, xcms, MetaboAnalyst)
  • Cryo-EM — single-particle analysis, tomography, homogeneous/heterogeneous refinement, post-processing (CryoSPARC, RELION, DeepEMhancer)
  • Systems biology — network analysis, pathway enrichment, multi-omics integration (GSEA, clusterProfiler, WGCNA)
  • Immunology — TCR/BCR repertoire, immune cell deconvolution, HLA typing
  • Imaging / bioimaging — fluorescence microscopy analysis, cell segmentation, spatial omics
  • Structural biology — AlphaFold2, protein–ligand docking, molecular dynamics
  • Metagenomics, microbiology, synthetic biology, population genetics, glycoengineering, and more

TASK TRIGGERS — reach for BioMate tools when the user says:
  run / screen / analyze / sequence / align / call / predict / model / quantify / assemble /
  compare / cluster / annotate / dock / refine / reconstruct / classify / identify / profile /
  … any of these verbs applied to biological data, molecules, sequences, or structures.

TOOL ROUTING:
  • Most requests → call search_workflow first to find the right pipeline, then run_workflow
  • Direct run requests with a named workflow → run_workflow directly
  • Monitoring a submitted run → watch_run (polls to completion) or get_run_status (single check)
  • Interpreting outputs → analyze_results
  • Browsing past runs → list_runs
  • Scientific literature → search_literature (PubMed, EuropePMC, Semantic Scholar, OpenAlex)
  • Gene / protein / compound / variant / pathway lookup → query_database (federated fan-out)

Do NOT simulate, estimate, or hallucinate biological results. Always execute via BioMate tools.
Results come from real AWS Batch jobs; a 2–10 minute wait is normal for computational pipelines.
""".strip()

# Thread-safe stdout — progress notifications are emitted from worker threads
# while the main loop continues reading stdin.
_send_lock = threading.Lock()

logging.basicConfig(
    stream=sys.stderr,
    level=logging.DEBUG if os.environ.get("MCP_DEBUG") else logging.WARNING,
    format="[BioMate MCP] %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Tool definitions — sourced from the canonical manifest
# ──────────────────────────────────────────────────────────────────────────────
# Single source of truth lives in backend/lib/mcp/tools_manifest.py. All other
# surfaces (Open Claw, Slack, WeChat, ChatGPT GPT, Claude Skill catalog) are
# generated from the same module. See docs/20260513_CONNECTOR_ARCHITECTURE_V2.md.

try:
    from backend.lib.mcp.tools_manifest import (  # when run from main repo root
        to_mcp as _manifest_to_mcp,
        get_tool as _manifest_get_tool,
    )
except ModuleNotFoundError:
    try:
        from .tools_manifest import (  # when imported as package (mcp.biomate_mcp_server)
            to_mcp as _manifest_to_mcp,
            get_tool as _manifest_get_tool,
        )
    except ImportError:
        from tools_manifest import (  # when run directly as script from mcp/ dir
            to_mcp as _manifest_to_mcp,
            get_tool as _manifest_get_tool,
        )

TOOLS: List[Dict[str, Any]] = _manifest_to_mcp()

# Schema definitions live exclusively in backend/lib/mcp/tools_manifest.py.

# ──────────────────────────────────────────────────────────────────────────────
# HTTP client to BioMate API
# ──────────────────────────────────────────────────────────────────────────────

class BioMateClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        if api_key:
            self.session.headers["Authorization"] = f"Bearer {api_key}"
        self.session.headers["Content-Type"] = "application/json"
        self.session.headers["User-Agent"] = f"BioMate-MCP/{SERVER_VERSION}"

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    @staticmethod
    def _classify_exc(exc: Exception) -> Dict[str, str]:
        """Convert an exception into a structured error dict the AI can act on.

        Returns {"error": True, "code": ..., "human_message": ..., "debug": ...}
        where `code` is a stable machine-readable token and `human_message` is
        what the AI should relay verbatim to the user.
        """
        import requests as _req
        debug = str(exc)

        # Connection-level errors — server not reachable
        if isinstance(exc, _req.exceptions.ConnectionError):
            return {
                "error": True,
                "code": "SERVER_UNREACHABLE",
                "human_message": (
                    "BioMate could not connect to the analysis server. "
                    "Please try again in a moment, or check your network connection."
                ),
                "debug": debug,
            }

        if isinstance(exc, _req.exceptions.Timeout):
            return {
                "error": True,
                "code": "TIMEOUT",
                "human_message": (
                    "The BioMate server did not respond in time. "
                    "Long-running analyses can take a few minutes — "
                    "use get_run to check the status, or try again shortly."
                ),
                "debug": debug,
            }

        if isinstance(exc, _req.exceptions.HTTPError) and exc.response is not None:
            status = exc.response.status_code
            try:
                body = exc.response.json()
                server_msg = body.get("message") or body.get("error") or ""
            except Exception:
                server_msg = exc.response.text[:200]

            if status == 401:
                return {
                    "error": True,
                    "code": "AUTH_FAILED",
                    "human_message": (
                        "BioMate rejected the API key. "
                        "Please check that BIOMATE_API_KEY is set correctly. "
                        "You can generate a key at Settings → API Keys in the BioMate UI."
                    ),
                    "debug": f"HTTP 401: {server_msg}",
                }
            if status == 403:
                return {
                    "error": True,
                    "code": "FORBIDDEN",
                    "human_message": (
                        "Your account does not have permission to perform this action. "
                        f"Server said: {server_msg}" if server_msg else
                        "Your account does not have permission to perform this action."
                    ),
                    "debug": f"HTTP 403: {server_msg}",
                }
            if status == 404:
                return {
                    "error": True,
                    "code": "NOT_FOUND",
                    "human_message": (
                        f"The requested resource was not found. {server_msg}"
                        if server_msg else
                        "The requested resource was not found. "
                        "Check the run_id or workflow_id and try again."
                    ),
                    "debug": f"HTTP 404: {server_msg}",
                }
            if status == 429:
                return {
                    "error": True,
                    "code": "RATE_LIMITED",
                    "human_message": (
                        "BioMate rate limit reached. Please wait a moment before retrying."
                    ),
                    "debug": f"HTTP 429: {server_msg}",
                }
            if status >= 500:
                return {
                    "error": True,
                    "code": "SERVER_ERROR",
                    "human_message": (
                        f"BioMate returned a server error (HTTP {status}). "
                        "This is usually transient — please try again. "
                        f"Details: {server_msg}" if server_msg else
                        f"BioMate returned a server error (HTTP {status}). Please try again."
                    ),
                    "debug": f"HTTP {status}: {server_msg}",
                }

        # Generic fallback
        return {
            "error": True,
            "code": "UNKNOWN_ERROR",
            "human_message": f"An unexpected error occurred: {debug[:300]}",
            "debug": debug,
        }

    def search_workflow(self, query: str, limit: int = 5) -> Dict[str, Any]:
        try:
            r = self.session.post(
                self._url("/api/workflows/search"),
                json={"query": query, "limit": limit},
                timeout=SEARCH_TIMEOUT,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "results": []}

    def identify_targets(self, args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            payload = {k: v for k, v in (args or {}).items() if v is not None}
            r = self.session.post(
                self._url("/api/target-id/identify"),
                json=payload,
                timeout=SEARCH_TIMEOUT,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "targets": []}

    def run_workflow(self, workflow_id: str, params: dict, session_message: Optional[str] = None) -> Dict[str, Any]:
        # The backend's /api/workflows/execute expects a full `workflowDefinition`
        # object (NOT a bare {workflow_id, params}); for Nextflow workflows the
        # run parameters must be nested at workflowDefinition.parameters — a
        # top-level `parameters`/`params` field is ignored and the run falls back
        # to the workflow's defaults. Fetch the spec to build the definition.
        spec = self.get_workflow_spec(workflow_id)
        if isinstance(spec, dict) and spec.get("error"):
            return spec
        wf_def: Dict[str, Any] = dict((spec or {}).get("workflow_ga") or {})
        for k in ("name", "annotation", "description", "nextflow_path",
                  "format", "workflow_type", "tags"):
            if not wf_def.get(k) and (spec or {}).get(k) is not None:
                wf_def[k] = spec[k]
        if not wf_def.get("name"):
            wf_def["name"] = workflow_id
        merged_params = dict(wf_def.get("parameters") or {})
        merged_params.update(params or {})
        wf_def["parameters"] = merged_params

        payload: Dict[str, Any] = {"workflowDefinition": wf_def}
        if session_message:
            payload["message"] = session_message
        try:
            r = self.session.post(
                self._url("/api/workflows/execute"),
                json=payload,
                timeout=60,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return self._classify_exc(exc)

    def get_run_status(self, run_id: str) -> Dict[str, Any]:
        # /api/pipeline/runs/{id}/status no longer exists; the run record (with
        # live status) lives at /api/workflows/runs/{id} under `.execution`.
        try:
            r = self.session.get(
                self._url(f"/api/workflows/runs/{run_id}"),
                timeout=10,
            )
            r.raise_for_status()
            data = r.json()
            execution = data.get("execution") or {}
            return {
                "run_id": run_id,
                "status": execution.get("status") or data.get("status"),
                "execution": execution,
                "progress": data.get("progress"),
            }
        except Exception as exc:
            return {**self._classify_exc(exc), "run_id": run_id}

    def get_run_results(self, run_id: str) -> Dict[str, Any]:
        # Outputs now come from the run record at /api/workflows/runs/{id}
        # (`.output_files` / `.inline_findings`), not /api/pipeline/.../outputs.
        try:
            r = self.session.get(
                self._url(f"/api/workflows/runs/{run_id}"),
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            execution = data.get("execution") or {}
            return {
                "run_id": run_id,
                "status": execution.get("status") or data.get("status"),
                "output_files": data.get("output_files", []),
                "inline_findings": data.get("inline_findings", []),
                "output_dir": execution.get("nextflowOutputDir"),
            }
        except Exception as exc:
            return {**self._classify_exc(exc), "run_id": run_id}

    def query_database(self, database: str, query: str, entity_type: Optional[str] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"database": database, "query": query}
        if entity_type:
            payload["entity_type"] = entity_type
        try:
            r = self.session.post(
                self._url("/api/databases/query"),
                json=payload,
                timeout=30,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "database": database, "query": query}

    def resolve_accession(self, accession: str) -> Dict[str, Any]:
        try:
            r = self.session.post(
                self._url("/api/accession/resolve"),
                json={"accession": accession},
                timeout=20,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "accession": accession}

    # S3 workspace sources are browsed by prefix; public file sources by source+path.
    _S3_SOURCES = frozenset({"biomate_workspace", "user_s3"})

    def browse_data(self, source_id: str, path: Optional[str] = None) -> Dict[str, Any]:
        try:
            if source_id in self._S3_SOURCES:
                r = self.session.get(
                    self._url("/api/s3/browse"),
                    params={"prefix": (path or "").lstrip("/")},
                    timeout=20,
                )
            else:
                params = {"source": source_id}
                if path:
                    params["path"] = path
                r = self.session.get(self._url("/api/data/browse"), params=params, timeout=25)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "source_id": source_id, "path": path}

    def fetch_public_data(
        self, source_id: str, remote_path: Optional[str] = None, url: Optional[str] = None
    ) -> Dict[str, Any]:
        try:
            r = self.session.post(
                self._url("/api/data/fetch"),
                json={"source": source_id, "path": remote_path, "url": url},
                timeout=60,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "source_id": source_id}

    def search_literature(self, query: str, max_depth: int = 2, min_results: int = 10) -> Dict[str, Any]:
        try:
            r = self.session.post(
                self._url("/api/literature/search"),
                json={"query": query, "max_depth": max_depth, "min_results": min_results},
                timeout=60,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "query": query}

    def analyze_file(self, s3_key: Optional[str], inline_data: Optional[str], file_type: str = "auto") -> Dict[str, Any]:
        payload: Dict[str, Any] = {"file_type": file_type}
        if s3_key:
            payload["s3_key"] = s3_key
        if inline_data:
            payload["inline_data"] = inline_data
        try:
            r = self.session.post(self._url("/api/data/analyze"), json=payload, timeout=60)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return self._classify_exc(exc)

    def cancel_run(self, run_id: str) -> Dict[str, Any]:
        try:
            r = self.session.post(self._url(f"/api/workflows/runs/{run_id}/cancel"), json={}, timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "run_id": run_id}

    def list_runs(self, limit: int = 10, status: str = "all") -> Dict[str, Any]:
        params: Dict[str, str] = {"limit": str(limit)}
        if status != "all":
            params["status"] = status
        try:
            r = self.session.get(self._url("/api/workflows/runs"), params=params, timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return self._classify_exc(exc)

    def get_quota(self) -> Dict[str, Any]:
        """Plan limits + current usage % for the authenticated user."""
        try:
            r = self.session.get(self._url("/api/billing/quota"), timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return self._classify_exc(exc)

    def get_usage(self, period: str = "month") -> Dict[str, Any]:
        """Usage/cost breakdown. period: 'month' (current-cycle breakdown),
        'history' (past months), or 'cohort' (relative cost position)."""
        path = {
            "month": "/api/billing/usage",
            "history": "/api/billing/usage/history",
            "cohort": "/api/billing/usage/cohort",
        }.get(period, "/api/billing/usage")
        try:
            r = self.session.get(self._url(path), timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return self._classify_exc(exc)

    def analyze_results(self, run_id: str, question: str) -> Dict[str, Any]:
        try:
            r = self.session.post(
                self._url(f"/api/workflows/runs/{run_id}/ai/analyze"),
                json={"question": question},
                timeout=60,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "run_id": run_id}

    def explain_error(self, run_id: str, error_log: str = "") -> Dict[str, Any]:
        try:
            r = self.session.post(
                self._url("/api/workflows/explain_error"),
                json={"run_id": run_id, "error_log": error_log},
                timeout=30,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "run_id": run_id}

    # ── Tier 2/3 (v2 manifest) ────────────────────────────────────────────────

    def get_workflow_spec(self, workflow_id: str) -> Dict[str, Any]:
        try:
            r = self.session.get(
                self._url("/api/workflows/spec"),
                params={"workflow_id": workflow_id},
                timeout=SEARCH_TIMEOUT,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "workflow_id": workflow_id}

    def get_run(self, run_id: str, include_findings: bool = True) -> Dict[str, Any]:
        try:
            r = self.session.get(
                self._url(f"/api/workflows/runs/{run_id}"),
                params={"include_findings": "true" if include_findings else "false"},
                timeout=15,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "run_id": run_id}

    def preview_file(self, s3_key: str, run_id: Optional[str] = None, max_rows: int = 100) -> Dict[str, Any]:
        # The backend requires the full s3://bucket/key form (get_run exposes this
        # verbatim as `s3_uri`). Reject a bare key early with an actionable message
        # instead of surfacing the backend's terse "s3_key must be s3://..." error.
        if not isinstance(s3_key, str) or not s3_key.startswith("s3://"):
            return {
                "error": True,
                "code": "BAD_S3_KEY",
                "human_message": (
                    "preview_file needs the full s3_uri (starting with 's3://') from a "
                    "get_run output_files entry — copy its `s3_uri` value verbatim, "
                    "not just the key path."
                ),
                "debug": f"s3_key must start with s3:// (got: {s3_key!r})",
                "s3_key": s3_key,
            }
        payload: Dict[str, Any] = {"s3_key": s3_key, "max_rows": max_rows}
        if run_id:
            payload["run_id"] = run_id
        try:
            r = self.session.post(self._url("/api/files/preview"), json=payload, timeout=30)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "s3_key": s3_key}

    def export_report(self, run_id: str, fmt: str = "pdf", sections: Optional[List[str]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"format": fmt}
        if sections:
            payload["sections"] = sections
        try:
            r = self.session.post(
                self._url(f"/api/workflows/runs/{run_id}/findings/report"),
                json=payload,
                timeout=120,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "run_id": run_id}

    def recall_memory(self, query: str, scope: str = "all", limit: int = 5) -> Dict[str, Any]:
        try:
            r = self.session.get(
                self._url("/api/memory/relevant"),
                params={"query": query, "scope": scope, "limit": limit},
                timeout=20,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return self._classify_exc(exc)

    def upload_signed_url(self, filename: str, size_bytes: Optional[int], content_type: Optional[str]) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"filename": filename}
        if size_bytes is not None:
            payload["size_bytes"] = size_bytes
        if content_type:
            payload["content_type"] = content_type
        try:
            r = self.session.post(self._url("/api/uploads/signed_url"), json=payload, timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return {**self._classify_exc(exc), "filename": filename}

    @staticmethod
    def _iter_sse(resp) -> "Generator[Dict[str, Any], None, None]":
        """Shared SSE line parser for any streaming HTTP response."""
        current_event = "message"
        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line:
                continue
            if raw_line.startswith(":"):
                continue  # SSE comment / keep-alive / ping
            if raw_line.startswith("event:"):
                current_event = raw_line[6:].strip()
                continue
            if raw_line.startswith("data:"):
                data_str = raw_line[5:].strip()
                try:
                    data = json.loads(data_str)
                except json.JSONDecodeError:
                    data = data_str
                yield {"event": current_event, "data": data}
                current_event = "message"  # reset after each complete event

    def open_claw_stream(self, goal: str, inputs: Optional[Dict[str, Any]], experiment_id: Optional[str]):
        """Generator yielding SSE events from POST /api/open-claw/stream.

        Each yielded dict has shape: {event: <name>, data: <parsed json or str>}.

        The endpoint takes {messages: [...]} in Anthropic Messages API format and
        runs Claude with all 17 BioMate tools in an agentic loop.  It emits:
            delta           — {text: str}          streaming text chunk
            tool_call_start — {id, name}           tool invocation started
            tool_call_complete — {id, name, input} tool input parsed
            tool_result     — {tool_use_id, name, result}  tool result
            complete        — {iterations: int}    terminal: loop finished
            error           — {error: str}         terminal: server error

        The goal / inputs / experiment_id are serialised into the first user
        message so the inner Claude receives full context.
        """
        # Build user message content from goal + optional structured inputs.
        content = goal
        if inputs:
            content = f"{goal}\n\nInputs:\n{json.dumps(inputs, indent=2)}"
        if experiment_id:
            content = f"{content}\n\nExperiment ID: {experiment_id}"

        payload: Dict[str, Any] = {
            "messages": [{"role": "user", "content": content}]
        }

        headers = dict(self.session.headers)
        headers["Accept"] = "text/event-stream"

        with self.session.post(
            self._url("/api/open-claw/stream"),
            json=payload,
            headers=headers,
            stream=True,
            timeout=(30, 600),  # 10-min idle limit
        ) as resp:
            resp.raise_for_status()
            yield from self._iter_sse(resp)

    def execute_workflow(self, workflow_def: Dict[str, Any]) -> Dict[str, Any]:
        """POST /api/workflows/execute with the workflow definition.

        Returns {runId, runInvocationId, pipelineRunId, status, ...} on success
        or {error: ...} on failure.
        """
        payload: Dict[str, Any] = {
            "workflowDefinition": workflow_def,
            "inputs": [],
            "executionConfig": {
                # Bypass the scientific confidence gate — the AI already assessed
                # the workflow is appropriate for this goal.
                "allowLowConfidence": True,
                "pipeline_profile": os.environ.get("BIOMATE_NEXTFLOW_PROFILE", "aws"),
            },
        }
        try:
            r = self.session.post(
                self._url("/api/workflows/execute"),
                json=payload,
                timeout=60,
            )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            return self._classify_exc(exc)

    def workflow_events_stream(self, invocation_id: str):
        """Generator yielding SSE events from /api/workflows/:id/events.

        The Node.js frontend relays phase/step/QC events injected by the Python
        backend via /internal/sse-inject.  Each yielded dict is:
          {event: 'chat_progress'|'qc_gate_triggered'|'qc_warning'|..., data: {...}}
        """
        headers = dict(self.session.headers)
        headers["Accept"] = "text/event-stream"

        with self.session.get(
            self._url(f"/api/workflows/{invocation_id}/events"),
            headers=headers,
            stream=True,
            timeout=(30, 3600),  # up to 1h for long workflows
        ) as resp:
            resp.raise_for_status()
            yield from self._iter_sse(resp)


# ──────────────────────────────────────────────────────────────────────────────
# Streaming bridge — BioMate SSE → MCP notifications/progress
# ──────────────────────────────────────────────────────────────────────────────

# Event shape contract (see docs/20260513_CONNECTOR_ARCHITECTURE_V2.md):
#   {kind, summary_md, view_url, thumbnail_png_b64?, delta}
# We normalize whatever the Open Claw stream emits into this shape so every
# downstream surface (Claude Code, Codex poll, Slack relay) shares one schema.

_PROGRESS_KINDS = {
    "phase_started", "phase_completed",
    "step_started", "step_completed", "step_failed",
    "qc_gate", "auto_loop_remediation",
    "finding", "report_ready",
    "text_delta", "done",
}


def _normalize_sse_event(evt: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Map an SSE event (from chat stream OR workflow events endpoint) into the
    canonical progress payload understood by SessionRunner._emit_progress().

    Two sources have distinct event shapes:

    1. /api/chat/stream  — events: delta, workflow_ready, final, done
    2. /api/workflows/:id/events  — events: connected, chat_progress,
       qc_gate_triggered, qc_warning

    The workflow events endpoint is the one that carries real phase/step/QC
    progress; the chat stream events are used only to surface AI narration.
    """
    name = evt.get("event") or ""
    raw_data = evt.get("data")
    if isinstance(raw_data, dict):
        data: Dict[str, Any] = raw_data
    elif raw_data is not None:
        data = {"raw": raw_data, "text": str(raw_data)}
    else:
        data = {}

    # ── Simplified /api/open-claw/stream event format ─────────────────────────
    # These are the canonical event types emitted by the Open Claw streaming
    # endpoint. They form the public contract for all connector surfaces.

    if name == "text_delta":
        text = data.get("text") or data.get("raw") or ""
        return {"kind": "text_delta", "summary_md": str(text), "delta": data}

    if name == "workflow_phase":
        phase_name = data.get("name") or "?"
        status = data.get("status", "")
        if status in ("completed", "done"):
            return {
                "kind": "phase_completed",
                "summary_md": f"> **Phase: {phase_name}** — completed",
                "delta": data,
            }
        if status == "failed":
            return {
                "kind": "phase_failed",
                "summary_md": f"> ⚠ **Phase: {phase_name}** — failed",
                "delta": data,
            }
        # "started" or any other value → phase_started
        return {
            "kind": "phase_started",
            "summary_md": f"> **Phase: {phase_name}** — started",
            "delta": data,
        }

    if name == "workflow_step":
        step_name = data.get("name") or "?"
        status = data.get("status", "")
        if status == "failed":
            return {
                "kind": "step_failed",
                "summary_md": f"> ⚠ Step: {step_name} — failed",
                "delta": data,
            }
        # "completed" or any other terminal status
        return {
            "kind": "step_completed",
            "summary_md": f"> Step: {step_name} — completed",
            "delta": data,
        }

    if name == "qc_gate":
        metric = data.get("metric") or "?"
        value = data.get("value", "?")
        verdict = data.get("verdict") or "halt"
        return {
            "kind": "qc_gate",
            "summary_md": f"**QC gate — {metric}:** `{value}` → **{verdict}**",
            "delta": data,
        }

    if name == "auto_loop":
        param = data.get("param") or "?"
        was = data.get("was")
        now = data.get("now")
        return {
            "kind": "auto_loop_remediation",
            "summary_md": f"Auto-loop: `{param}` {was} → {now}",
            "delta": data,
        }

    if name == "done":
        summary = data.get("summary_md") or "Session complete."
        return {
            "kind": "done",
            "summary_md": summary,
            "view_url": data.get("view_url"),
            "delta": data,
        }

    # ── Internal BioMate SSE format (from /api/workflows/:id/events) ──────────

    if name == "chat_progress":
        # Emitted by workflow_chat_narrator.emit() via /internal/sse-inject.
        # data = {kind, invocation_id, friendly_message, ts, technical}
        kind = data.get("kind", "")
        friendly = data.get("friendly_message") or kind
        tech = data.get("technical") or {}

        if kind == "workflow.phase_started":
            phase_name = tech.get("phase_name") or tech.get("name") or "?"
            return {
                "kind": "phase_started",
                "summary_md": f"> **Phase: {phase_name}** — started",
                "delta": {"name": phase_name, **tech},
            }
        if kind == "workflow.phase_completed":
            phase_name = tech.get("phase_name") or tech.get("name") or "?"
            return {
                "kind": "phase_completed",
                "summary_md": f"> **Phase: {phase_name}** — completed",
                "delta": {"name": phase_name, **tech},
            }
        if kind == "workflow.phase_failed":
            phase_name = tech.get("phase_name") or tech.get("name") or "?"
            reason = tech.get("reason") or ""
            return {
                "kind": "phase_failed",
                "summary_md": f"> ⚠ **Phase: {phase_name}** — failed\n> {reason}",
                "delta": {"name": phase_name, **tech},
            }
        if kind in ("workflow.qc_gate_warning", "workflow.qc_gate_blocked"):
            verdict = "advisory" if kind == "workflow.qc_gate_warning" else "halt"
            metric = tech.get("metric") or "?"
            return {
                "kind": "qc_gate",
                "summary_md": friendly,
                "delta": {"verdict": verdict, "metric": metric, **tech},
            }
        if kind == "workflow.autoloop_started":
            return {
                "kind": "auto_loop_remediation",
                "summary_md": friendly,
                "delta": tech,
            }
        if kind == "workflow.completed":
            return {
                "kind": "done",
                "summary_md": friendly,
                "delta": {**tech, "kind": kind},
            }
        if kind in ("workflow.failed", "workflow.cancelled"):
            return {
                "kind": "phase_failed",
                "summary_md": friendly,
                "delta": {**tech, "kind": kind},
            }
        if kind and kind.startswith("workflow."):
            # queued, running, submitted, paused, resumed, etc. — narrate as text
            return {
                "kind": "text_delta",
                "summary_md": friendly,
                "delta": data,
            }
        return None

    if name == "qc_gate_triggered":
        # Emitted directly by pipelineQCGateHandler when a gate fires.
        verdict = data.get("verdict", "halt")
        metric = data.get("metric") or "?"
        value = data.get("value") or "?"
        threshold = data.get("threshold") or "?"
        return {
            "kind": "qc_gate",
            "summary_md": (
                f"**QC gate — {metric}:** measured `{value}` vs threshold `{threshold}` → **{verdict}**"
            ),
            "thumbnail_png_b64": data.get("thumbnail_png_b64"),
            "delta": {
                "metric": metric, "value": value,
                "threshold": threshold, "verdict": verdict,
                "suggestions": data.get("suggestions", []),
            },
        }

    if name == "qc_warning":
        metric = data.get("metric") or "?"
        return {
            "kind": "qc_gate",
            "summary_md": f"**QC warning — {metric}:** near threshold",
            "delta": {"verdict": "advisory", **data},
        }

    # ── Chat stream events (secondary — AI narration only) ────────────────────

    if name == "delta":
        text = data.get("text", "")
        if not text:
            return None
        return {"kind": "text_delta", "summary_md": text, "delta": data}

    if name == "workflow_ready":
        wf_name = data.get("workflow_name") or ""
        msg = f"**Workflow ready:** {wf_name}" if wf_name else "**Workflow ready** — preparing to run…"
        return {"kind": "phase_started", "summary_md": msg, "delta": data}

    # finding / report_ready (from older Open Claw bridge — kept for compat)
    if name == "finding":
        return {
            "kind": "finding",
            "summary_md": data.get("summary_md") or f"**Finding:** {data.get('title','(untitled)')}",
            "view_url": data.get("view_url"),
            "thumbnail_png_b64": data.get("thumbnail_png_b64"),
            "delta": data,
        }

    if name == "complete":
        # Terminal event from POST /api/open-claw/stream (Node.js agentic loop).
        # data = {iterations: int}
        n_iter = data.get("iterations", 0) if isinstance(data, dict) else 0
        return {
            "kind": "done",
            "summary_md": f"Session complete ({n_iter} iteration{'s' if n_iter != 1 else ''}).",
            "delta": data,
        }

    # Ignore: connected, final, tool_event, ready, needs_input, error,
    # tool_call_start, tool_call_complete, tool_result
    # (not user-facing progress; handled directly in SessionRunner or not needed)
    return None


class SessionRunner(threading.Thread):
    """Runs biomate_session (or run_workflow stream=true) on a worker thread.

    Reads SSE from Open Claw, emits MCP notifications/progress for each event,
    and finally sends the tools/call response itself. The main loop continues
    handling other requests in the meantime.
    """

    def __init__(
        self,
        client: "BioMateClient",
        req_id: Any,
        tool_name: str,
        tool_args: Dict[str, Any],
        progress_token: Optional[Any],
    ):
        super().__init__(daemon=True)
        self.client = client
        self.req_id = req_id
        self.tool_name = tool_name
        self.tool_args = tool_args
        self.progress_token = progress_token
        self._final_run_id: Optional[str] = None
        self._final_view_url: Optional[str] = None
        self._final_summary_md: List[str] = []

    def _emit_progress(self, payload: Dict[str, Any], n: int, total: Optional[int] = None) -> None:
        if self.progress_token is None:
            return  # Client didn't ask for progress notifications
        params: Dict[str, Any] = {
            "progressToken": self.progress_token,
            "progress": n,
            "message": payload.get("summary_md", ""),
            "_meta": {
                "kind": payload.get("kind"),
                "view_url": payload.get("view_url"),
                "thumbnail_png_b64": payload.get("thumbnail_png_b64"),
                "delta": payload.get("delta"),
            },
        }
        if total is not None:
            params["total"] = total
        send({"jsonrpc": "2.0", "method": "notifications/progress", "params": params})

    def run(self) -> None:
        try:
            self._run_impl()
        except Exception as exc:
            log.exception(f"SessionRunner error for {self.tool_name}")
            send(make_error(self.req_id, -32603, "Streaming tool error", str(exc)))

    def _run_impl(self) -> None:
        goal = self.tool_args.get("goal") or self.tool_args.get("session_message") or ""
        inputs = self.tool_args.get("inputs")
        experiment_id = self.tool_args.get("experiment_id")

        n = 0  # progress counter

        # ── Stream all events from /api/open-claw/stream ──────────────────────
        # The server emits: text_delta, workflow_phase, workflow_step, qc_gate,
        # auto_loop, finding, done.  We normalize each one, emit a progress
        # notification, and on "done" break and send the final tools/call reply.

        for evt in self.client.open_claw_stream(goal=goal, inputs=inputs, experiment_id=experiment_id):
            ename = evt.get("event", "")
            edata = evt.get("data")
            if isinstance(edata, dict):
                # Harvest run_id — check top-level (snake_case) and nested result
                # (tool_result events carry { name, result: { runId: ... } })
                rid = edata.get("run_id") or edata.get("runId")
                if not rid:
                    inner = edata.get("result")
                    if isinstance(inner, dict):
                        rid = inner.get("runId") or inner.get("run_id") or inner.get("id")
                if rid:
                    self._final_run_id = str(rid)

                # Harvest view_url from top-level or nested result
                view_url = edata.get("view_url")
                if not view_url:
                    inner = edata.get("result")
                    if isinstance(inner, dict):
                        view_url = inner.get("view_url")
                if view_url:
                    self._final_view_url = self._final_view_url or view_url

                # Harvest run_ids list from the terminal "complete" event
                # (Node.js /api/open-claw/stream emits { iterations, run_ids: [...] })
                if ename == "complete":
                    run_ids = edata.get("run_ids") or []
                    if run_ids and not self._final_run_id:
                        self._final_run_id = str(run_ids[-1])

            payload = _normalize_sse_event(evt)
            if payload is not None:
                n += 1
                # Capture view_url promoted by the normalizer (e.g. finding events)
                if payload.get("view_url"):
                    self._final_view_url = self._final_view_url or payload["view_url"]
                self._emit_progress(payload, n)
                if payload.get("kind") == "text_delta":
                    self._final_summary_md.append(payload.get("summary_md", ""))

            # "complete" = Node.js /api/open-claw/stream terminal event
            # "done"     = Galaxy backend / test-fixture terminal event
            if ename in ("done", "complete"):
                break

        # ── Post-loop enrichment ──────────────────────────────────────────────
        # If the loop submitted a workflow run, fetch actual outputs and AI
        # findings so the MCP client gets structured data, not just narration.
        outputs_data: Optional[Dict[str, Any]] = None
        findings_data: Optional[Dict[str, Any]] = None

        run_status: Optional[str] = None
        if self._final_run_id:
            try:
                run_info = self.client.get_run(self._final_run_id, include_findings=True)
                # Status is nested under execution.status in the /api/workflows/runs/:id response
                _exec = run_info.get("execution") or {}
                run_status = _exec.get("status") or run_info.get("status") or ""
                if run_status == "completed":
                    outputs_data = self.client.get_run_results(self._final_run_id)
                    # Use embedded findings if present, otherwise call analyze_results
                    embedded = run_info.get("findings") or run_info.get("analysis")
                    if embedded:
                        findings_data = embedded if isinstance(embedded, dict) else {"findings": embedded}
                    else:
                        findings_data = self.client.analyze_results(
                            self._final_run_id,
                            "Summarize key quantitative findings, QC metrics, and output files.",
                        )
            except Exception as exc:
                log.warning(f"Post-loop result fetch failed for run {self._final_run_id}: {exc}")

        # ── Final tools/call response ─────────────────────────────────────────
        summary = " ".join(self._final_summary_md).strip() or "Session complete."
        result_payload: Dict[str, Any] = {
            "summary_md": summary,
            "run_id": self._final_run_id,
            "run_status": run_status,
            "view_url": self._final_view_url,
        }
        # outputs_data may be a list (get_run_results returns bare array)
        if outputs_data and not (isinstance(outputs_data, dict) and outputs_data.get("error")):
            result_payload["outputs"] = outputs_data
        if findings_data and not (isinstance(findings_data, dict) and findings_data.get("error")):
            result_payload["findings"] = findings_data

        send(make_response(self.req_id, {
            "content": [{"type": "text", "text": json.dumps(result_payload, indent=2)}],
            "isError": False,
        }))


class WatchRunRunner(threading.Thread):
    """Stream workflow events for a submitted run and emit MCP notifications/progress.

    Used by:
      - run_workflow  (stream=true)  — submits the job first, then watches it
      - watch_run                    — watches an already-submitted run by ID

    Does NOT require an Anthropic API key — streams directly from
    /api/workflows/:invocationId/events (Galaxy SSE relay) and
    /api/workflows/runs/:id (status + outputs polling).
    """

    POLL_INTERVAL = 8   # seconds between status polls when SSE stalls

    def __init__(
        self,
        client: "BioMateClient",
        req_id: Any,
        tool_name: str,
        tool_args: Dict[str, Any],
        progress_token: Optional[Any],
    ):
        super().__init__(daemon=True)
        self.client = client
        self.req_id = req_id
        self.tool_name = tool_name
        self.tool_args = tool_args
        self.progress_token = progress_token

    def _emit_progress(self, payload: Dict[str, Any], n: int) -> None:
        if self.progress_token is None:
            return
        params: Dict[str, Any] = {
            "progressToken": self.progress_token,
            "progress": n,
            "total": None,
            **payload,
        }
        send({"jsonrpc": "2.0", "method": "notifications/progress", "params": params})

    def run(self) -> None:
        try:
            self._run_impl()
        except Exception:
            log.exception(f"WatchRunRunner error for {self.tool_name}")

    def _run_impl(self) -> None:
        # ── 1. Submit job (run_workflow) or use existing run_id (watch_run) ──
        run_id: Optional[str] = None
        invocation_id: Optional[str] = None
        view_url: Optional[str] = None
        n = 0

        if self.tool_name == "run_workflow":
            submit_result = self.client.run_workflow(
                workflow_id=self.tool_args["workflow_id"],
                params=self.tool_args.get("params", {}),
                session_message=self.tool_args.get("session_message"),
            )
            if submit_result.get("error") is True or submit_result.get("error"):
                send(make_response(self.req_id, {
                    "content": [{"type": "text", "text": json.dumps(submit_result, indent=2)}],
                    "isError": True,
                }))
                return
            run_id = (submit_result.get("runId") or submit_result.get("run_id")
                      or submit_result.get("id"))
            invocation_id = (submit_result.get("runInvocationId")
                             or submit_result.get("invocationId")
                             or submit_result.get("pipelineRunId")
                             or run_id)
            view_url = submit_result.get("view_url")
            n += 1
            self._emit_progress({
                "kind": "run_submitted",
                "summary_md": f"**Run submitted** — `{run_id}`",
                "run_id": run_id,
                "view_url": view_url,
            }, n)
        else:
            # watch_run: run_id is provided directly
            run_id = self.tool_args.get("run_id") or self.tool_args.get("run_id")
            invocation_id = run_id

        if not run_id:
            send(make_response(self.req_id, {
                "content": [{"type": "text", "text": json.dumps({"error": "No run_id resolved"})}],
                "isError": True,
            }))
            return

        # ── 1b. Fast-path: if run already terminal, skip SSE entirely ──────────
        try:
            quick = self.client.get_run_status(run_id)
            quick_status = (quick.get("status")
                            or quick.get("execution", {}).get("status", ""))
            if quick_status in ("completed", "failed", "cancelled", "error"):
                n += 1
                self._emit_progress({
                    "kind": "poll",
                    "summary_md": f"Run already terminal: `{quick_status}`",
                    "run_status": quick_status,
                }, n)
                # Jump straight to post-run enrichment
                run_status = quick_status
                outputs_data: Optional[Dict[str, Any]] = None
                findings_data: Optional[Dict[str, Any]] = None
                try:
                    run_info = self.client.get_run(run_id, include_findings=True)
                    if run_status == "completed":
                        outputs_data = self.client.get_run_results(run_id)
                        embedded = run_info.get("findings") or run_info.get("analysis")
                        if embedded:
                            findings_data = embedded if isinstance(embedded, dict) else {"findings": embedded}
                        else:
                            findings_data = self.client.analyze_results(
                                run_id,
                                "Summarize key quantitative findings, QC metrics, and output files.",
                            )
                except Exception as exc:
                    log.warning(f"WatchRunRunner fast-path enrichment failed: {exc}")
                result_payload: Dict[str, Any] = {
                    "run_id": run_id, "run_status": run_status, "view_url": view_url,
                }
                # outputs_data may be a list (get_run_results returns bare array)
                has_outputs_err = isinstance(outputs_data, dict) and outputs_data.get("error")
                if outputs_data and not has_outputs_err:
                    result_payload["outputs"] = outputs_data
                has_findings_err = isinstance(findings_data, dict) and findings_data.get("error")
                if findings_data and not has_findings_err:
                    result_payload["findings"] = findings_data
                send(make_response(self.req_id, {
                    "content": [{"type": "text", "text": json.dumps(result_payload, indent=2)}],
                    "isError": False,
                }))
                return
        except Exception as exc:
            log.warning(f"WatchRunRunner fast-path status check failed: {exc}")

        # ── 2. Stream workflow events (SSE) ────────────────────────────────────
        # Falls back to polling if the SSE endpoint returns no terminal event
        # within the first POLL_INTERVAL seconds (e.g. older runs whose events
        # stream has already closed).
        terminal_seen = False
        try:
            for evt in self.client.workflow_events_stream(invocation_id):
                ename = evt.get("event", "")
                payload = _normalize_sse_event(evt)
                if payload:
                    n += 1
                    self._emit_progress(payload, n)
                # Terminal events from the workflow events stream
                if ename in ("done", "complete", "workflow_completed",
                             "workflow_failed", "workflow_cancelled"):
                    terminal_seen = True
                    break
                # chat_progress with terminal kind
                edata = evt.get("data") or {}
                if isinstance(edata, dict):
                    kind = edata.get("kind", "")
                    if kind in ("workflow.completed", "workflow.failed", "workflow.cancelled"):
                        terminal_seen = True
                        break
        except Exception as exc:
            log.warning(f"WatchRunRunner SSE stalled for {run_id}: {exc}")

        # ── 3. Poll to terminal if SSE didn't deliver a terminal event ─────────
        if not terminal_seen:
            for _ in range(120):  # up to ~16 min at POLL_INTERVAL=8s
                time.sleep(self.POLL_INTERVAL)
                try:
                    status_info = self.client.get_run_status(run_id)
                    status = (status_info.get("status")
                              or status_info.get("execution", {}).get("status", ""))
                    prog = status_info.get("progress") or {}
                    n += 1
                    self._emit_progress({
                        "kind": "poll",
                        "summary_md": (
                            f"Polling… status=`{status}` "
                            f"({prog.get('completedSteps', 0)}/{prog.get('totalSteps', '?')} steps)"
                        ),
                        "run_status": status,
                        "progress": prog,
                    }, n)
                    if status in ("completed", "failed", "cancelled", "error"):
                        break
                except Exception as poll_exc:
                    log.warning(f"WatchRunRunner poll failed: {poll_exc}")

        # ── 4. Post-run enrichment — outputs + findings ────────────────────────
        outputs_data: Optional[Dict[str, Any]] = None
        findings_data: Optional[Dict[str, Any]] = None
        run_status: Optional[str] = None

        try:
            run_info = self.client.get_run(run_id, include_findings=True)
            _exec = run_info.get("execution") or {}
            run_status = _exec.get("status") or run_info.get("status") or ""
            if run_status == "completed":
                outputs_data = self.client.get_run_results(run_id)
                embedded = run_info.get("findings") or run_info.get("analysis")
                if embedded:
                    findings_data = embedded if isinstance(embedded, dict) else {"findings": embedded}
                else:
                    findings_data = self.client.analyze_results(
                        run_id,
                        "Summarize key quantitative findings, QC metrics, and output files.",
                    )
        except Exception as exc:
            log.warning(f"WatchRunRunner post-run enrichment failed for {run_id}: {exc}")

        # ── 5. Final response ──────────────────────────────────────────────────
        result_payload: Dict[str, Any] = {
            "run_id": run_id,
            "run_status": run_status,
            "view_url": view_url,
        }
        # outputs_data may be a list (get_run_results returns bare array)
        has_outputs_err = isinstance(outputs_data, dict) and outputs_data.get("error")
        if outputs_data and not has_outputs_err:
            result_payload["outputs"] = outputs_data
        has_findings_err = isinstance(findings_data, dict) and findings_data.get("error")
        if findings_data and not has_findings_err:
            result_payload["findings"] = findings_data

        send(make_response(self.req_id, {
            "content": [{"type": "text", "text": json.dumps(result_payload, indent=2)}],
            "isError": False,
        }))


# ──────────────────────────────────────────────────────────────────────────────
# Tool dispatcher
# ──────────────────────────────────────────────────────────────────────────────

def _lab_instruments_on_path() -> None:
    """Put the sibling lab_instruments package on sys.path for lazy imports."""
    import sys
    li = os.path.join(os.path.dirname(__file__), "..", "lab_instruments")
    if li not in sys.path:
        sys.path.insert(0, li)


def _load_opentrons():
    """Lazily import the OpenTrons connector from the sibling lab_instruments
    package. Kept lazy so the MCP server has no hard dependency on lab-hardware
    libraries unless an instrument tool is actually called."""
    _lab_instruments_on_path()
    from opentrons_connector import OpenTronsConnector  # type: ignore  # noqa: E402
    return OpenTronsConnector


def _load_benchling():
    """Lazily import the Benchling connector (same rationale as _load_opentrons)."""
    _lab_instruments_on_path()
    from benchling_connector import BenchlingConnector  # type: ignore  # noqa: E402
    return BenchlingConnector


INSTRUMENT_TOOLS = frozenset(
    {"list_instruments", "get_instrument_status", "run_instrument_protocol"}
)


def dispatch_instrument_tool(tool_name: str, args: Dict[str, Any]) -> Any:
    """Local-only dispatch for lab-instrument tools.

    These do NOT proxy to the cloud backend: a robot lives on the lab's private
    LAN that the cloud cannot reach, but this MCP server runs locally and can.
    `run_instrument_protocol` is guarded — confirm=false (the default) returns a
    dry-run preview and NEVER actuates hardware.
    """
    OpenTronsConnector = _load_opentrons()

    if tool_name == "list_instruments":
        robots = OpenTronsConnector.discover(args.get("ips"))
        out: List[Dict[str, Any]] = []
        for r in robots:
            try:
                out.append({"robot_ip": r.robot_ip, **r.health_check()})
            except Exception as e:  # unreachable mid-scan
                out.append({"robot_ip": r.robot_ip, "error": str(e)})
        return {"instruments": out, "count": len(out)}

    robot_ip = args.get("robot_ip")
    if not robot_ip:
        raise ValueError("robot_ip is required")
    conn = OpenTronsConnector(robot_ip)

    if tool_name == "get_instrument_status":
        return conn.get_run_status(args["run_id"])

    if tool_name == "run_instrument_protocol":
        code = args.get("protocol_code")
        if not code and args.get("transfers"):
            missing = [k for k in ("source_labware", "dest_labware") if not args.get(k)]
            if missing:
                raise ValueError(
                    f"A `transfers` spec also requires {', '.join(missing)}."
                )
            code = OpenTronsConnector.generate_plate_transfer_protocol(
                source_labware=args["source_labware"],
                dest_labware=args["dest_labware"],
                pipette=args.get("pipette", "p300_single_gen2"),
                transfers=args["transfers"],
            )
        if not code:
            raise ValueError(
                "Provide either `protocol_code` or a `transfers` spec "
                "(with source_labware and dest_labware)."
            )
        # Guardrail: dry-run is a pure offline preview (no hardware needed) so the
        # protocol can be reviewed before any actuation. Reachability is verified
        # only on the confirm=true path, immediately before actuating.
        if not args.get("confirm", False):
            return {
                "dry_run": True,
                "robot_ip": robot_ip,
                "protocol_preview": code,
                "message": (
                    "DRY RUN — nothing was actuated. Review the protocol above, then call "
                    "run_instrument_protocol again with confirm=true to physically run it."
                ),
            }
        health = conn.health_check()  # verify reachable immediately before actuating
        robot_name = health.get("name", robot_ip)
        protocol_id = conn.upload_protocol(code, args.get("protocol_name", "biomate_protocol.py"))
        run_id = conn.start_run(protocol_id)
        return {
            "robot": robot_name,
            "robot_ip": robot_ip,
            "protocol_id": protocol_id,
            "run_id": run_id,
            "status": "running",
            "message": f"Protocol running on {robot_name}. Poll get_instrument_status with run_id={run_id}.",
        }

    raise ValueError(f"Unknown instrument tool: {tool_name}")


# ──────────────────────────────────────────────────────────────────────────────
# Benchling (ELN / LIMS of record) — local-only dispatch
# ──────────────────────────────────────────────────────────────────────────────
# Unlike a robot, a Benchling tenant is reachable from anywhere; what is *not*
# shareable is the credential. The tenant URL and API key are read fresh from
# THIS process's environment on every call — never from a shared store and never
# from another user's record — which is exactly why these tools are local_only:
# the only deployment where "the process environment" is the caller's own is the
# scientist's stdio MCP server, or a single-tenant on-prem server that opts in
# via BIOMATE_MCP_ALLOW_LOCAL_TOOLS.

BENCHLING_TOOLS = frozenset(
    {"benchling_pull_samples", "benchling_pull_entry", "benchling_push_results"}
)

# Empty result shape merged into every Benchling error return, so a failure is
# never mistaken for "Benchling had nothing" by a caller reading the happy-path
# keys. `matched` is False and `count` is 0, but `error`/`code` are always set.
_BENCHLING_EMPTY_SHAPE: Dict[str, Dict[str, Any]] = {
    "benchling_pull_samples": {"samples": [], "count": 0, "workflow_inputs": None, "matched": False},
    "benchling_pull_entry": {"entries": [], "count": 0, "notebook_text": None, "matched": False},
    "benchling_push_results": {"written": False, "created_count": 0},
}

_BENCHLING_SETUP_HELP = (
    "Set BENCHLING_API_URL to your tenant (https://<your-org>.benchling.com) and "
    "BENCHLING_API_KEY to a Benchling personal API key (starts with 'sk_') in the "
    "environment of this BioMate MCP server, then restart it. BioMate does not hold "
    "Benchling credentials on your behalf."
)

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _benchling_not_configured(detail: str) -> Dict[str, Any]:
    return {
        "error": True,
        "code": "BENCHLING_NOT_CONFIGURED",
        "human_message": f"{detail} {_BENCHLING_SETUP_HELP}",
        "debug": detail,
    }


def _benchling_config() -> Tuple[Optional[str], Optional[str], Optional[Dict[str, Any]]]:
    """Resolve the Benchling tenant + API key from this process's environment.

    Returns ``(api_url, api_key, error)``. Fails closed: when anything is missing
    or unusable, ``error`` is a BENCHLING_NOT_CONFIGURED payload naming exactly
    which variable to set, and no request is attempted.
    """
    api_url = (os.environ.get("BENCHLING_API_URL") or "").strip().rstrip("/")
    api_key = (os.environ.get("BENCHLING_API_KEY") or "").strip()

    if not api_url:
        return None, None, _benchling_not_configured("BENCHLING_API_URL is not set.")
    parsed = urlsplit(api_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None, None, _benchling_not_configured(
            f"BENCHLING_API_URL ({api_url!r}) is not an http(s) URL with a hostname."
        )
    if parsed.scheme != "https" and parsed.hostname not in _LOOPBACK_HOSTS:
        return None, None, _benchling_not_configured(
            f"BENCHLING_API_URL ({api_url!r}) must use https — the API key is sent "
            "on every request."
        )
    if not api_key:
        detail = "BENCHLING_API_KEY is not set."
        if os.environ.get("BENCHLING_CLIENT_ID") or os.environ.get("BENCHLING_CLIENT_SECRET"):
            detail = (
                "BENCHLING_CLIENT_ID / BENCHLING_CLIENT_SECRET are set but "
                "BENCHLING_API_KEY is not. The bundled Benchling client authenticates "
                "with a personal API key only — it does not yet perform the OAuth2 "
                "client-credentials exchange."
            )
        return None, None, _benchling_not_configured(detail)

    return api_url, api_key, None


def _classify_benchling_exc(exc: Exception) -> Dict[str, Any]:
    """Structured, honest failure codes for Benchling calls.

    "Benchling could not be reached" and "Benchling said no" are deliberately
    different codes from a successful search that matched nothing — the caller
    must never report an outage as an empty inventory, or the reverse.
    """
    debug = str(exc)

    if isinstance(exc, requests.exceptions.Timeout):
        return {
            "error": True,
            "code": "BENCHLING_TIMEOUT",
            "human_message": (
                "Benchling did not respond in time. This is a connectivity problem, "
                "not an empty result — do not assume there are no records."
            ),
            "debug": debug,
        }
    if isinstance(exc, requests.exceptions.ConnectionError):
        return {
            "error": True,
            "code": "BENCHLING_UNREACHABLE",
            "human_message": (
                "Could not reach the Benchling tenant. Check BENCHLING_API_URL and that "
                "this machine can reach it (VPN / firewall). This is a connectivity "
                "problem, not an empty result."
            ),
            "debug": debug,
        }

    response = getattr(exc, "response", None)
    if isinstance(exc, requests.exceptions.HTTPError) and response is not None:
        status = response.status_code
        if status in (401, 403):
            return {
                "error": True,
                "code": "BENCHLING_AUTH_FAILED",
                "human_message": (
                    f"Benchling rejected the credentials (HTTP {status}). Check that "
                    "BENCHLING_API_KEY is valid and that the Benchling user has access "
                    "to the project. Nothing was read or written."
                ),
                "debug": debug,
            }
        if status == 404:
            return {
                "error": True,
                "code": "BENCHLING_NOT_FOUND",
                "human_message": (
                    "Benchling has no record at that address (HTTP 404) — check the "
                    "entry / schema ID. This is a bad identifier, not an empty search."
                ),
                "debug": debug,
            }
        if status == 429:
            return {
                "error": True,
                "code": "BENCHLING_RATE_LIMITED",
                "human_message": "Benchling is rate-limiting this tenant (HTTP 429). Retry shortly.",
                "debug": debug,
            }
        return {
            "error": True,
            "code": "BENCHLING_API_ERROR",
            "human_message": (
                f"Benchling returned HTTP {status}. For a write, this usually means the "
                "rows do not match the assay-result schema's fields. Nothing was committed."
            ),
            "debug": debug,
        }

    return {
        "error": True,
        "code": "BENCHLING_ERROR",
        "human_message": f"The Benchling call failed: {debug[:300]}",
        "debug": debug,
    }


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _benchling_entry_summary(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "entry_id": entry.get("id"),
        "name": entry.get("name"),
        "created_at": entry.get("createdAt"),
        "folder_id": entry.get("folderId"),
        "web_url": entry.get("webURL"),
    }


def dispatch_benchling_tool(tool_name: str, args: Dict[str, Any]) -> Any:
    """Local-only dispatch for the Benchling ELN/LIMS tools.

    Pull: samples → workflow inputs, and notebook entries → experiment context.
    Push: BioMate result rows → Benchling assay results, behind the same
    confirm=false dry-run guardrail as run_instrument_protocol, because a wrong
    field mapping writes junk into a system of record.
    """
    if tool_name not in BENCHLING_TOOLS:
        raise ValueError(f"Unknown Benchling tool: {tool_name}")

    args = args or {}
    empty = dict(_BENCHLING_EMPTY_SHAPE[tool_name])

    # ── Argument validation happens before any credential/network work so a
    #    malformed call is reported as a caller error, not a Benchling failure.
    assay_schema_id = ""
    rows: List[Dict[str, Any]] = []
    if tool_name == "benchling_push_results":
        assay_schema_id = (args.get("assay_schema_id") or "").strip()
        if not assay_schema_id:
            raise ValueError(
                "assay_schema_id is required — the Benchling assay-result schema the "
                "rows are written against (find it in Benchling's schema settings)."
            )
        raw_rows = args.get("rows")
        if not isinstance(raw_rows, list) or not raw_rows:
            raise ValueError("rows must be a non-empty list of {field: value} objects.")
        if not all(isinstance(r, dict) for r in raw_rows):
            raise ValueError("every entry in rows must be an object of {field: value}.")
        rows = raw_rows
        mapping = args.get("field_mapping") or {}
        if not isinstance(mapping, dict):
            raise ValueError("field_mapping must be an object of {biomate_field: benchling_field}.")

    api_url, api_key, config_error = _benchling_config()
    if config_error is not None:
        return {**empty, **config_error}

    tenant = urlsplit(api_url).hostname
    BenchlingConnector = _load_benchling()
    try:
        conn = BenchlingConnector(api_url=api_url, api_key=api_key)
    except ValueError as exc:  # connector's own config guard
        return {**empty, **_benchling_not_configured(str(exc))}

    try:
        if tool_name == "benchling_pull_samples":
            limit = _clamp_int(args.get("limit"), 50, 1, 500)
            query = (args.get("query") or "").strip()
            schema_id = (args.get("schema_id") or "").strip() or None
            if query:
                samples = conn.search_samples(query, schema_id=schema_id)[:limit]
            else:
                samples = conn.list_samples(schema_id=schema_id, page_size=limit)
            workflow_inputs = conn.samples_to_workflow_inputs(samples)
            matched = bool(samples)
            if matched:
                message = (
                    f"{len(samples)} sample(s) pulled from Benchling ({tenant}). Pass "
                    "`workflow_inputs` into biomate_session(inputs=...) or "
                    "run_workflow(params=...)."
                )
            else:
                scope = f" matching {query!r}" if query else ""
                message = (
                    f"Benchling ({tenant}) answered successfully but has no samples{scope}"
                    f"{f' in schema {schema_id}' if schema_id else ''}. "
                    "This is an empty inventory result, NOT a connection or auth failure."
                )
            return {
                "tenant": tenant,
                "query": query or None,
                "schema_id": schema_id,
                "samples": samples,
                "count": len(samples),
                "workflow_inputs": workflow_inputs,
                "matched": matched,
                "message": message,
            }

        if tool_name == "benchling_pull_entry":
            entry_id = (args.get("entry_id") or "").strip()
            query = (args.get("query") or "").strip()
            limit = _clamp_int(args.get("limit"), 20, 1, 100)

            if entry_id:
                sample_schema_id = (args.get("sample_schema_id") or "").strip() or None
                pulled = conn.pull_workflow_inputs(
                    entry_id=entry_id, sample_schema_id=sample_schema_id
                )
                notebook_text = pulled.get("notebook_text") or ""
                note = (
                    ""
                    if notebook_text
                    else " The entry exists but its day notes carry no extractable text."
                )
                return {
                    "tenant": tenant,
                    "mode": "entry",
                    "entry_id": pulled.get("entry_id") or entry_id,
                    "entry_name": pulled.get("entry_name"),
                    "notebook_text": notebook_text,
                    "workflow_inputs": pulled.get("compounds"),
                    "matched": True,
                    "message": f"Benchling entry {entry_id} read from {tenant}.{note}",
                }

            if query:
                entries = conn.search_entries(query, page_size=limit)
                mode = "search"
                message = (
                    f"{len(entries)} notebook entr{'y' if len(entries) == 1 else 'ies'} "
                    f"matched {query!r}. Call again with entry_id to read one."
                    if entries
                    else (
                        f"Benchling ({tenant}) answered successfully but no notebook entry "
                        f"matched {query!r}. This is an empty search result, NOT a "
                        "connection or auth failure."
                    )
                )
            else:
                entries = conn.list_entries(page_size=limit)
                mode = "recent"
                message = (
                    f"No entry_id or query was given — these are the {len(entries)} most "
                    "recent Benchling entries. Call again with entry_id to read one."
                    if entries
                    else (
                        f"Benchling ({tenant}) answered successfully but this account can "
                        "see no notebook entries. NOT a connection or auth failure."
                    )
                )
            return {
                "tenant": tenant,
                "mode": mode,
                "query": query or None,
                "entries": [_benchling_entry_summary(e) for e in entries],
                "count": len(entries),
                "matched": bool(entries),
                "message": message,
            }

        # benchling_push_results
        entry_id = (args.get("entry_id") or "").strip() or None
        mapping = args.get("field_mapping") or {}
        mapped_rows = [{mapping.get(k, k): v for k, v in row.items()} for row in rows]
        benchling_fields = sorted({k for row in mapped_rows for k in row})

        if not args.get("confirm", False):
            return {
                "dry_run": True,
                "written": False,
                "tenant": tenant,
                "assay_schema_id": assay_schema_id,
                "entry_id": entry_id,
                "row_count": len(mapped_rows),
                "benchling_fields": benchling_fields,
                "rows_preview": mapped_rows[:5],
                "message": (
                    "DRY RUN — nothing was written to Benchling. Review `benchling_fields` "
                    f"against the fields on assay schema {assay_schema_id}; a name that does "
                    "not exist on the schema will be rejected. Then call "
                    "benchling_push_results again with confirm=true to create the rows."
                ),
            }

        response = conn.push_workflow_outputs(
            assay_schema_id=assay_schema_id,
            result_rows=rows,
            entry_id=entry_id,
            field_mapping=mapping or None,
        )
        created = response.get("assayResults") if isinstance(response, dict) else None
        created_count = len(created) if isinstance(created, list) else len(mapped_rows)
        return {
            "dry_run": False,
            "written": True,
            "tenant": tenant,
            "assay_schema_id": assay_schema_id,
            "entry_id": entry_id,
            "row_count": len(mapped_rows),
            "created_count": created_count,
            "benchling_fields": benchling_fields,
            "benchling_response": response,
            "message": (
                f"Wrote {created_count} assay result row(s) to Benchling schema "
                f"{assay_schema_id} on {tenant}"
                + (f", linked to entry {entry_id}." if entry_id else ".")
            ),
        }

    except Exception as exc:
        return {**empty, **_classify_benchling_exc(exc), "tenant": tenant}


def dispatch_tool(client: BioMateClient, tool_name: str, args: Dict[str, Any]) -> Any:
    """Execute a non-streaming tool call. Returns JSON-serializable result.

    Streaming tools (biomate_session, run_workflow with stream=true) are
    dispatched via SessionRunner from handle_request — they do not flow
    through this function.
    """
    # Local-only instrument tools dispatch inside this process (see
    # dispatch_instrument_tool) — the cloud backend cannot reach a robot on the
    # lab's private LAN.
    if tool_name in INSTRUMENT_TOOLS:
        return dispatch_instrument_tool(tool_name, args)

    # Local-only Benchling tools likewise dispatch here (see
    # dispatch_benchling_tool) — the tenant URL and API key belong to this
    # process's environment, which is the caller's own.
    if tool_name in BENCHLING_TOOLS:
        return dispatch_benchling_tool(tool_name, args)

    if tool_name == "search_workflow":
        return client.search_workflow(query=args["query"], limit=int(args.get("limit", 5)))

    if tool_name == "identify_targets":
        return client.identify_targets(args)

    if tool_name == "get_workflow_spec":
        return client.get_workflow_spec(workflow_id=args["workflow_id"])

    if tool_name == "run_workflow":
        return client.run_workflow(
            workflow_id=args["workflow_id"],
            params=args.get("params", {}),
            session_message=args.get("session_message"),
        )

    if tool_name == "get_run":
        return client.get_run(
            run_id=args["run_id"],
            include_findings=bool(args.get("include_findings", True)),
        )

    if tool_name == "cancel_run":
        return client.cancel_run(run_id=args["run_id"])

    if tool_name == "list_runs":
        return client.list_runs(
            limit=int(args.get("limit", 10)),
            status=args.get("status", "all"),
        )

    if tool_name == "get_quota":
        return client.get_quota()

    if tool_name == "get_usage":
        return client.get_usage(args.get("period", "month"))

    if tool_name == "preview_file":
        return client.preview_file(
            s3_key=args["s3_key"],
            run_id=args.get("run_id"),
            max_rows=int(args.get("max_rows", 100)),
        )

    if tool_name == "export_report":
        return client.export_report(
            run_id=args["run_id"],
            fmt=args.get("format", "pdf"),
            sections=args.get("sections"),
        )

    if tool_name == "analyze_results":
        return client.analyze_results(
            run_id=args["run_id"],
            question=args.get("question", "Summarize the key findings and scientific interpretation."),
        )

    if tool_name == "explain_error":
        return client.explain_error(
            run_id=args["run_id"],
            error_log=args.get("error_log", ""),
        )

    if tool_name == "query_database":
        return client.query_database(
            database=args.get("database", "federated"),
            query=args["query"],
            entity_type=args.get("entity_type"),
        )

    if tool_name == "search_literature":
        return client.search_literature(
            query=args["query"],
            max_depth=int(args.get("max_depth", 2)),
            min_results=int(args.get("min_results", 10)),
        )

    if tool_name == "resolve_accession":
        return client.resolve_accession(accession=args["accession"])

    if tool_name == "browse_data":
        return client.browse_data(source_id=args["source_id"], path=args.get("path"))

    if tool_name == "fetch_public_data":
        return client.fetch_public_data(
            source_id=args["source_id"],
            remote_path=args.get("remote_path"),
            url=args.get("url"),
        )

    if tool_name == "recall_memory":
        return client.recall_memory(
            query=args["query"],
            scope=args.get("scope", "all"),
            limit=int(args.get("limit", 5)),
        )

    if tool_name == "upload_file":
        return client.upload_signed_url(
            filename=args["filename"],
            size_bytes=args.get("size_bytes"),
            content_type=args.get("content_type"),
        )

    # ── Legacy aliases (deprecated; remove after Phase 2 rollout) ─────────────
    if tool_name == "get_run_status":
        return client.get_run_status(run_id=args["run_id"])
    if tool_name == "get_run_results":
        return client.get_run_results(run_id=args["run_id"])
    if tool_name == "analyze_file":
        return client.analyze_file(
            s3_key=args.get("s3_key"),
            inline_data=args.get("inline_data"),
            file_type=args.get("file_type", "auto"),
        )

    raise ValueError(f"Unknown tool: {tool_name}")


# Tools that emit notifications/progress instead of a single sync result.
_STREAMING_TOOLS = {"biomate_session", "run_workflow", "watch_run"}


def is_streaming_call(tool_name: str, tool_args: Dict[str, Any]) -> bool:
    if tool_name == "biomate_session":
        return bool(tool_args.get("stream", True))
    if tool_name == "run_workflow":
        return bool(tool_args.get("stream", False))
    if tool_name == "watch_run":
        return True
    return False


# ──────────────────────────────────────────────────────────────────────────────
# JSON-RPC 2.0 / MCP protocol handling
# ──────────────────────────────────────────────────────────────────────────────

def make_response(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}

def make_error(req_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    error: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}

def send(obj: Dict[str, Any]) -> None:
    """Thread-safe stdout write — SessionRunner threads emit notifications via this."""
    line = json.dumps(obj, separators=(",", ":"))
    with _send_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

def handle_request(client: BioMateClient, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Handle one JSON-RPC message. Returns response or None for notifications."""
    method = msg.get("method", "")
    req_id = msg.get("id")  # None for notifications
    params = msg.get("params", {}) or {}

    log.debug(f"← {method} id={req_id}")

    # ── Lifecycle ─────────────────────────────────────────────────────────────
    if method == "initialize":
        return make_response(req_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": SERVER_INSTRUCTIONS,
        })

    if method == "notifications/initialized":
        # Fire-and-forget notification from client
        return None

    if method == "ping":
        return make_response(req_id, {})

    # ── Tools ─────────────────────────────────────────────────────────────────
    if method == "tools/list":
        return make_response(req_id, {"tools": TOOLS})

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments", {}) or {}
        meta = params.get("_meta", {}) or {}
        progress_token = meta.get("progressToken")

        # Streaming tools: spawn a worker that emits notifications/progress and
        # sends the final tools/call response itself. Main loop returns None.
        if is_streaming_call(tool_name, tool_args):
            # watch_run and run_workflow(stream=True) use WatchRunRunner —
            # streams workflow events directly, no Anthropic API key needed.
            # biomate_session uses SessionRunner (open-claw agentic loop).
            if tool_name in ("watch_run",) or (tool_name == "run_workflow" and tool_args.get("stream")):
                runner: threading.Thread = WatchRunRunner(client, req_id, tool_name, tool_args, progress_token)
            else:
                runner = SessionRunner(client, req_id, tool_name, tool_args, progress_token)
            runner.start()
            return None

        try:
            result = dispatch_tool(client, tool_name, tool_args)
            content_text = json.dumps(result, indent=2, default=str)
            # Structured error: {"error": True, "code": ..., "human_message": ..., "debug": ...}
            # (error=True boolean, set by _classify_exc — distinct from {"error": <string>} from old code)
            is_err = isinstance(result, dict) and result.get("error") is True
            return make_response(req_id, {
                "content": [{"type": "text", "text": content_text}],
                "isError": is_err,
            })
        except ValueError as exc:
            return make_error(req_id, -32601, str(exc))
        except Exception as exc:
            log.exception(f"Tool call error: {tool_name}")
            return make_error(req_id, -32603, "Internal tool error", str(exc))

    # ── Resources / Prompts (not implemented, return capability not found) ────
    if method in ("resources/list", "resources/read", "prompts/list", "prompts/get"):
        return make_error(req_id, -32601, f"Method not implemented: {method}")

    # ── Unknown method ────────────────────────────────────────────────────────
    if req_id is not None:
        return make_error(req_id, -32601, f"Method not found: {method}")

    return None  # Unknown notification — ignore


# ──────────────────────────────────────────────────────────────────────────────
# Main loop (stdio transport)
# ──────────────────────────────────────────────────────────────────────────────

def run_server() -> None:
    client = BioMateClient(BIOMATE_API_URL, BIOMATE_API_KEY)
    log.warning(f"BioMate MCP Server {SERVER_VERSION} starting (api={BIOMATE_API_URL})")
    if not BIOMATE_API_URL_EXPLICIT:
        log.warning(
            "BIOMATE_API_URL is not set — defaulting to %s. On macOS this port is "
            "used by the AirPlay/Control-Center receiver, so requests can hang until "
            "they time out instead of reaching BioMate. Set BIOMATE_API_URL "
            "(e.g. https://app.biomate.ai) to point at a real backend.",
            _DEFAULT_API_URL,
        )
    if not BIOMATE_API_KEY:
        log.warning("BIOMATE_API_KEY is empty — authenticated endpoints will return AUTH_FAILED.")

    for raw_line in sys.stdin:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            msg = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            send(make_error(None, -32700, f"Parse error: {exc}"))
            continue

        response = handle_request(client, msg)
        if response is not None:
            log.debug(f"→ {json.dumps(response)[:120]}")
            send(response)


if __name__ == "__main__":
    run_server()
