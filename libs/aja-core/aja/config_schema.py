import json
import os
from typing import Dict, List, Literal, Optional, Any
from pydantic import BaseModel, Field, field_validator, model_validator

class TerritoryConfig(BaseModel):
    path: str
    health_cmd: str
    auto_heal: bool = False

class ExecutionPolicy(BaseModel):
    max_timeout: float = Field(default=900.0, description="Maximum execution timeout in seconds (multi-turn LLM workers need headroom)")
    max_memory: str = Field(default="1024m", description="Maximum memory ceiling (e.g. '1024m', '2g')")
    max_cpus: float = Field(default=2.0, description="Maximum CPU ceiling (e.g. 2.0 for 2 cores)")
    allow_network_default: bool = Field(default=False, description="Default network access constraint")
    force_docker: bool = Field(default=False, description="Whether to require Docker execution to enforce hard constraints")

PermissionDecision = Literal["allow", "deny", "ask"]

class PermissionPolicyConfig(BaseModel):
    scopes: Dict[str, PermissionDecision] = Field(
        default_factory=lambda: {
            "shell.*": "allow",
            "shell.destructive": "ask",
            "shell.exec.dangerous": "ask",
            "python.*": "allow",
            "notify.*": "allow",
            "mobile.*": "allow",
            "mcp.*": "ask",
            # Web research tools (Phase 6): read-only GETs, allowed by default
            # so autonomous research missions run unattended.
            "web.read": "allow",
            "web.search": "allow",
            "browser.read": "allow",
            "browser.navigate": "ask",
            "browser.interact": "ask",
            "desktop.interact": "ask",
            "fs.read.global": "allow",
            "fs.write.global": "ask",
            "fs.read.sensitive": "ask",
            "fs.write.sensitive": "ask",
        }
    )
    ask_timeout_s: float = Field(default=60.0, ge=0.0)

class MCPServerConfig(BaseModel):
    server_id: str
    transport: Literal["stdio", "sse", "streamable_http"] = "stdio"
    enabled: bool = True
    command: Optional[str] = None
    args: List[str] = Field(default_factory=list)
    env: Dict[str, str] = Field(default_factory=dict)
    url: Optional[str] = None
    headers: Dict[str, str] = Field(default_factory=dict)
    max_token_budget: int = Field(default=4096, ge=1)
    timeout_s: float = Field(default=30.0, gt=0)
    permission_scope: Optional[str] = None

    @model_validator(mode="after")
    def validate_transport_fields(self) -> "MCPServerConfig":
        if not self.enabled:
            return self
        if self.transport == "stdio" and not (self.command or "").strip():
            raise ValueError(
                f"Enabled stdio MCP server '{self.server_id}' requires a non-empty 'command'."
            )
        if self.transport in ("sse", "streamable_http") and not (self.url or "").strip():
            raise ValueError(
                f"Enabled {self.transport} MCP server '{self.server_id}' requires a non-empty 'url'."
            )
        return self

class SwarmModels(BaseModel):
    planner: Optional[str] = Field(
        default=None,
        description="Legacy role key. Deprecated in favor of swarm_settings.active_model.",
    )
    worker: Optional[str] = Field(
        default=None,
        description="Legacy role key. Deprecated in favor of swarm_settings.active_model.",
    )
    critic: Optional[str] = Field(
        default=None,
        description="Deprecated in 2026 unified harness. Ignored at runtime in favor of deterministic test verifiers.",
    )
    vision: Optional[str] = None

class WorkspaceQuotas(BaseModel):
    """Hard boundaries for disk writes, subprocess calls, and execution time per mission/workspace."""
    max_cumulative_write_bytes: int = Field(
        default=50 * 1024 * 1024,
        ge=1,
        description="Total cumulative bytes allowed to be written to disk across all tool calls (default 50MB).",
    )
    max_single_file_write_bytes: int = Field(
        default=10 * 1024 * 1024,
        ge=1,
        description="Maximum size in bytes allowed for a single file write operation (default 10MB).",
    )
    max_subprocess_calls: int = Field(
        default=100,
        ge=0,
        description="Maximum number of command/subprocess executions allowed per mission (default 100).",
    )
    max_total_execution_seconds: float = Field(
        default=1800.0,
        gt=0.0,
        description="Maximum wall-clock execution time in seconds for the mission direct loop (default 30 mins).",
    )
    allow_out_of_bounds_paths: bool = Field(
        default=False,
        description="When False (default), tool file operations are strictly confined within the workspace root.",
    )


class VerificationConfig(BaseModel):
    """Configuration for Autonomous Verification Ladder and Self-Correction (Phase 4)."""
    max_verification_retries: int = Field(
        default=3,
        ge=1,
        description="Maximum self-correction attempts allowed per task or mission before escalation.",
    )
    tier1_syntax_enabled: bool = Field(
        default=True,
        description="Enable Tier 1 syntax, AST, and hygiene checks (Python, JSON, TOML, YAML).",
    )
    tier2_tests_enabled: bool = Field(
        default=True,
        description="Enable Tier 2 targeted test execution.",
    )
    tier3_git_diff_enabled: bool = Field(
        default=True,
        description="Enable Tier 3 git diff and workspace sanity checks.",
    )
    test_runner_timeout_seconds: float = Field(
        default=60.0,
        gt=0.0,
        description="Hard timeout in seconds for targeted test execution.",
    )
    auto_discover_tests: bool = Field(
        default=True,
        description="Attempt to dynamically find candidate test files based on modified source files.",
    )
    flaky_retry_limit: int = Field(
        default=3,
        ge=1,
        description="Maximum retries for suspected flaky or environmental test failures before warning bypass.",
    )
    tier1_max_files_scan: int = Field(
        default=150,
        ge=1,
        description="Maximum number of files to scan when scoped files are unspecified.",
    )
    destructive_wipeout_threshold: int = Field(
        default=500,
        ge=10,
        description="Maximum line deletions before flagging potentially destructive workspace wipeouts.",
    )


class SwarmSettings(BaseModel):
    offline_mode: bool = True
    max_agents: int = Field(default=5, ge=1, le=100)
    check_interval: int = Field(default=30, ge=1)
    models: SwarmModels = Field(default_factory=SwarmModels)
    quotas: WorkspaceQuotas = Field(
        default_factory=WorkspaceQuotas,
        description="Workspace resource boundaries and sandboxing constraints.",
    )
    verification: VerificationConfig = Field(
        default_factory=VerificationConfig,
        description="Configuration for autonomous verification ladder and self-correction.",
    )
    active_model: Optional[str] = Field(
        default=None,
        description="Primary canonical model for the unified autonomous harness (e.g. 'provider:model').",
    )
    vision_model: Optional[str] = None
    operating_mode: str = "hybrid"
    direct_execution: bool = True
    allow_out_of_bounds_paths: bool = False
    sandbox_mode: Literal["local", "docker"] = "local"
    auto_proceed_local: bool = False
    neutral_prompts: bool = Field(
        default=False,
        description="Swap the AJA persona system prompt for a neutral operator variant (evals/benchmarks).",
    )
    embedding_backend: str = Field(
        default="auto",
        description=(
            "Embedding backend: 'auto' | 'sentence_transformers' | 'onnx' | 'llama_cpp' | 'mock'. "
            "'auto' prefers the ONNX runtime (fastembed, vector-compatible MiniLM "
            "weights) when installed, else sentence-transformers. Overridable via "
            "the AJA_EMBEDDING_BACKEND env var; AJA_MOCK_EMBEDDINGS=1 forces mock."
        ),
    )
    embedding_model: str = Field(
        default="all-MiniLM-L6-v2",
        description=(
            "Embedding model: 'all-MiniLM-L6-v2' (default), 'bge-small-en-v1.5', or 'bge-m3' (1024-dim). "
            "Changing the model changes vector dimensionality and requires reindexing: "
            "run 'aja reindex-embeddings' after switching."
        ),
    )
    context_limit_tokens: Optional[int] = Field(
        default=None,
        ge=1024,
        description=(
            "Explicit context-window size in tokens for the active worker model. "
            "When set, this overrides the built-in model-limit table in context_window.py. "
            "Useful for custom or fine-tuned models whose real context window is not "
            "in the default lookup table."
        ),
    )
    fallback_chain: List[str] = Field(
        default_factory=list,
        description=(
            "Ordered list of model identifiers for dynamic fallback (e.g. ['providerA:modelA', 'providerB:modelB']). "
            "Strictly model-agnostic; no hardcoded models."
        ),
    )

    @field_validator("operating_mode")
    @classmethod
    def validate_operating_mode(cls, v: str) -> str:
        v_clean = (v or "").lower().strip()
        mapping = {
            "offline": "local",
            "online": "cloud",
            "local": "local",
            "cloud": "cloud",
            "hybrid": "hybrid",
            "swarm": "swarm",
        }
        if v_clean not in mapping:
            raise ValueError(
                f"operating_mode must be one of {set(mapping.keys())}, got '{v}'"
            )
        return mapping[v_clean]


def parse_model_chain(raw: Any) -> List[str]:
    """Parse a model chain from arbitrary operator input (list, JSON array string, comma/gt-separated).

    Returns a clean, deduplicated list preserving order.
    Strictly model-agnostic.
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                decoded = json.loads(text)
                items = decoded if isinstance(decoded, list) else [text]
            except Exception:
                sep = ">" if ">" in text else ","
                items = text.split(sep)
        else:
            sep = ">" if ">" in text else ","
            items = text.split(sep)
    else:
        return []

    chain: List[str] = []
    seen = set()
    for s in items:
        if isinstance(s, str):
            clean = s.strip()
            if clean and clean not in seen:
                seen.add(clean)
                chain.append(clean)
    return chain


def resolve_model_chain(
    caller_chain: Optional[Any] = None,
    model: Optional[str] = None,
    settings: Optional[SwarmSettings] = None,
    env: Optional[Dict[str, str]] = None,
) -> List[str]:
    """Resolve active model fallback chain using priority:
    1. Caller-provided chain parameter (if non-empty)
    2. Environment variables AJA_MODEL_CHAIN or AJA_FALLBACK_MODELS
    3. SwarmSettings.fallback_chain (from aja.json); if an active model is also
       specified (caller 'model', env AJA_ACTIVE_MODEL/AJA_MODEL, or
       settings.active_model), keep it first and preserve existing fallbacks
       deduplicated so it is never shadowed by a stale chain head
    4. Single active model (caller 'model', or env AJA_ACTIVE_MODEL/AJA_MODEL, or settings.active_model)
    """
    env_map = env if env is not None else os.environ

    # 1. Caller explicit chain
    if caller_chain:
        parsed = parse_model_chain(caller_chain)
        if parsed:
            return parsed

    # 2. Environment variables
    for var in ("AJA_MODEL_CHAIN", "AJA_FALLBACK_MODELS"):
        val = env_map.get(var)
        if val and val.strip():
            parsed = parse_model_chain(val)
            if parsed:
                return parsed

    # Active single-model override (caller > env > settings.active_model)
    active: Optional[str] = None
    for candidate in (
        model,
        env_map.get("AJA_ACTIVE_MODEL"),
        env_map.get("AJA_MODEL"),
        getattr(settings, "active_model", None) if settings else None,
    ):
        if candidate and str(candidate).strip():
            active = str(candidate).strip()
            break

    # 3. Settings fallback_chain
    if settings and getattr(settings, "fallback_chain", None):
        parsed = parse_model_chain(settings.fallback_chain)
        if parsed:
            if active:
                return [active, *[m for m in parsed if m != active]]
            return parsed

    # 4. Single active model fallback
    if active:
        return [active]

    # If no chain was requested or configured, fallback to [model] (e.g. [None])
    # for 100% backwards compatibility with callers omitting model/fallback_chain.
    if caller_chain is None and not (settings and getattr(settings, "fallback_chain", None)):
        return [model]

    return []

class GatewayAuthConfig(BaseModel):
    """Per-platform gateway authorization allowlists.

    These mirror (and are superseded by) the environment variables
    TELEGRAM_ALLOWED_USER_ID / DISCORD_ALLOWED_USER_IDS / SLACK_ALLOWED_USER_IDS.
    Comma-separated lists are supported for discord/slack; "*" = allow all.
    Fail-safe: when a platform bot token is configured without an allowlist,
    remote users are DENIED.
    """
    telegram_allowed_user_id: Optional[str] = Field(
        default=None, description="Env: TELEGRAM_ALLOWED_USER_ID. Single authorized Telegram user id ('*' allows all)."
    )
    discord_allowed_user_ids: Optional[str] = Field(
        default=None, description="Env: DISCORD_ALLOWED_USER_IDS. Comma-separated Discord user ids allowed to command AJA."
    )
    slack_allowed_user_ids: Optional[str] = Field(
        default=None, description="Env: SLACK_ALLOWED_USER_IDS. Comma-separated Slack member ids allowed to command AJA."
    )

class GoogleCalendarSettings(BaseModel):
    """Google Calendar integration settings (see aja.calendar and
    docs/operator/CALENDAR.md). OAuth tokens live in the OS keyring under
    service "AJA" / username "gcal" with an ACL-restricted .env fallback."""

    enabled: bool = Field(
        default=False,
        description="Master switch for calendar features; off by default.",
    )
    calendar_ids: List[str] = Field(
        default_factory=lambda: ["primary"],
        description="Calendar IDs to read from ('primary' is the user's main calendar).",
    )
    sync_interval_minutes: int = Field(
        default=60,
        ge=1,
        description="How often background graph syncs pull upcoming events.",
    )


class FileWatcherRule(BaseModel):
    path: str = Field(description="Directory to watch for file changes.")
    patterns: List[str] = Field(default_factory=lambda: ["*"], description="Glob patterns to match filenames.")
    goal: str = Field(description="Objective to fire on trigger; {changed_files} placeholder is replaced with changed paths.")
    recursive: bool = Field(default=True, description="Watch subdirectories recursively.")
    debounce_seconds: float = Field(default=2.0, ge=0.1, description="Seconds to wait after last event before firing.")
    enabled: bool = Field(default=True)


class FileWatcherSettings(BaseModel):
    rules: List[FileWatcherRule] = Field(default_factory=list)


class AJAConfig(BaseModel):
    project_name: str = "AJA"
    territories: List[TerritoryConfig] = Field(default_factory=list)
    swarm_settings: SwarmSettings = Field(default_factory=SwarmSettings)
    execution_policy: ExecutionPolicy = Field(default_factory=ExecutionPolicy)
    permission_policy: PermissionPolicyConfig = Field(default_factory=PermissionPolicyConfig)
    gateway_auth: GatewayAuthConfig = Field(default_factory=GatewayAuthConfig)
    mcp_servers: List[MCPServerConfig] = Field(default_factory=list)
    google_calendar: Optional[GoogleCalendarSettings] = None
    file_watchers: Optional[FileWatcherSettings] = None
