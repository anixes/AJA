"""
direct_loop.py - Library-grade single-agent tool-calling loop.
==============================================================

Extracted from ``SwarmEngine.execute_direct`` so the core ReAct-style loop
(prompt gateway -> parse tool calls / bash blocks -> execute -> observe ->
repeat until synthesis) is importable and runnable WITHOUT AJA's OS
machinery: no LanceDB, no journals, no ``DATA_DIR`` creation, no batons.

Import-time purity contract
---------------------------
This module imports ONLY the standard library at module scope. Every AJA
dependency is either injected by the caller or resolved lazily inside
``run_direct_loop``:

* context-window compression / truncation -> ``history_compressor`` /
  ``result_truncator`` injectables (lazy default imports
  ``aja.orchestration.context_window``, which reads config but never writes).
* trace-id acquisition -> ``trace_id_fn`` injectable (lazy default imports
  ``aja.observability.telemetry``, stdlib-pure).
* structured synthesis -> lazy import of ``aja.llm_structured``
  (stdlib-pure, no external effects).

With pure-fake gateway/registry/executor plus trivial injectables, running
this loop never imports ``aja.config`` and therefore never creates
``AJA_DATA_DIR``. Presentation (rich console / presenter) is optional and
silent when omitted; observability is exposed via :class:`DirectLoopHooks`.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import sys
from pathlib import Path
import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union
import uuid
import contextlib

logger = logging.getLogger(__name__)

__all__ = [
    "DirectLoopHooks",
    "ResourceAttribution",
    "run_direct_loop",
    "resolve_tool_profile",
]


def resolve_tool_profile(tool_profile: Optional[str] = None, interactive: bool = False) -> str:
    """Resolve the effective tool profile for an execution loop.
    
    Precedence:
    1. Explicit tool_profile argument
    2. AJA_TOOL_PROFILE environment variable
    3. 'chat' if interactive session
    4. 'code' for background / batch execution
    """
    if tool_profile is not None:
        return tool_profile
    env_profile = os.environ.get("AJA_TOOL_PROFILE")
    if env_profile:
        return env_profile
    return "chat" if interactive else "code"


@dataclass
class ResourceAttribution:
    """Record of resource consumption, operational metrics, and final status of a mission."""

    model: Optional[str] = None
    turns: int = 0
    total_execution_seconds: float = 0.0
    tool_calls_count: int = 0
    bytes_written: int = 0
    subprocess_calls: int = 0
    token_usage: Dict[str, int] = field(default_factory=dict)
    status: str = "completed"
    error_message: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model": self.model,
            "turns": self.turns,
            "total_execution_seconds": round(self.total_execution_seconds, 3),
            "tool_calls_count": self.tool_calls_count,
            "bytes_written": self.bytes_written,
            "subprocess_calls": self.subprocess_calls,
            "token_usage": dict(self.token_usage),
            "status": self.status,
            "error_message": self.error_message,
        }


@dataclass
class DirectLoopHooks:
    """Optional observability callbacks. All default to no-ops."""

    on_command: Optional[Callable[[str, Dict[str, Any]], Any]] = None
    """Called as ``on_command(command, result_dict)`` after each suggested shell command."""
    on_tool_result: Optional[Callable[[Any], Any]] = None
    """Called as ``on_tool_result(result_obj)`` for each dispatched native-tool result."""
    on_synthesis: Optional[Callable[[Any], Any]] = None
    """Called as ``on_synthesis(structured)`` when an ``output_contract`` synthesis succeeds."""
    on_model_fallback: Optional[Callable[[str, str, Any, int], Any]] = None
    """Called as ``on_model_fallback(from_model, to_model, error, attempt)`` when a fallback switch occurs."""
    on_chain_exhausted: Optional[Callable[[List[str], List[Any]], Any]] = None
    """Called as ``on_chain_exhausted(chain, errors)`` when all candidate models in the chain have failed."""
    on_resource_attribution: Optional[Callable[[ResourceAttribution], Any]] = None
    """Called as ``on_resource_attribution(attribution)`` upon loop termination."""
    on_quota_exceeded: Optional[Callable[[Exception, Dict[str, Any]], Any]] = None
    """Called as ``on_quota_exceeded(error, snapshot_data)`` when a resource quota or sandbox is breached."""
    on_thinking: Optional[Callable[[str, Optional[str]], Any]] = None
    """Called as ``on_thinking(text, title)`` when reasoning content or preliminary thoughts are produced."""
    on_step_start: Optional[Callable[[int, str], Any]] = None
    """Called as ``on_step_start(step_index, description)`` at the beginning of an agent turn."""
    on_delta: Optional[Callable[[str], Any]] = None
    """Called as ``on_delta(chunk)`` when prose tokens stream from the gateway."""


def _has_usable_stream_events(gateway: Any) -> bool:
    """Return True when ``gateway.chat_stream_events`` is callable and not an unconfigured mock attr."""
    stream_fn = getattr(gateway, "chat_stream_events", None)
    if not callable(stream_fn):
        return False
    # Ignore unconfigured unittest.mock placeholders (MagicMock/AsyncMock auto-attrs)
    # so legacy test doubles with only ``gateway.chat`` configured keep working.
    if hasattr(stream_fn, "_mock_return_value"):
        if getattr(stream_fn, "side_effect", None) is not None:
            return True
        rv = getattr(stream_fn, "_mock_return_value", None)
        return inspect.isasyncgen(rv) or (
            hasattr(rv, "__aiter__") and not hasattr(rv, "_mock_return_value")
        )
    return True


def _as_token_int(val: Any) -> Optional[int]:
    """Return ``val`` as an int if it is a non-boolean int or float."""
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(val)
    return None


def _accumulate_usage(target: Dict[str, int], raw_usage: Any) -> None:
    """Accumulate OpenAI- or Anthropic-style token usage into ``target``."""
    if not isinstance(raw_usage, dict):
        return
    prompt = _as_token_int(raw_usage.get("prompt_tokens"))
    if prompt is None:
        prompt = _as_token_int(raw_usage.get("input_tokens"))
    completion = _as_token_int(raw_usage.get("completion_tokens"))
    if completion is None:
        completion = _as_token_int(raw_usage.get("output_tokens"))
    total = _as_token_int(raw_usage.get("total_tokens"))
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    if prompt is not None:
        target["prompt_tokens"] = target.get("prompt_tokens", 0) + prompt
    if completion is not None:
        target["completion_tokens"] = target.get("completion_tokens", 0) + completion
    if total is not None:
        target["total_tokens"] = target.get("total_tokens", 0) + total


class _IncrementalThinkSplitter:
    """Incrementally split ``<think>...</think>`` blocks across chunk boundaries.

    Buffers only ambiguous tag prefixes so reasoning and prose tokens stream
    with minimal latency.
    """

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""
        self._has_prose = False
        self._skip_leading_ws = False

    def _emit_prose(self, text: str, out: List[Tuple[str, str]]) -> None:
        if not text:
            return
        if self._skip_leading_ws:
            stripped = text.lstrip()
            if not stripped:
                return
            text = stripped
            self._skip_leading_ws = False
        self._has_prose = True
        out.append(("text", text))

    @staticmethod
    def _prefix_overlap(text: str, tag: str) -> int:
        max_len = min(len(text), len(tag) - 1)
        for length in range(max_len, 0, -1):
            if text.endswith(tag[:length]):
                return length
        return 0

    def feed(self, chunk: str) -> List[Tuple[str, str]]:
        if not chunk:
            return []
        self._buf += chunk
        out: List[Tuple[str, str]] = []
        while self._buf:
            tag = self._CLOSE_TAG if self._in_think else self._OPEN_TAG
            idx = self._buf.find(tag)
            if idx != -1:
                before = self._buf[:idx]
                if before:
                    if self._in_think:
                        out.append(("thinking", before))
                    else:
                        self._emit_prose(before, out)
                self._buf = self._buf[idx + len(tag):]
                if self._in_think:
                    self._in_think = False
                    if not self._has_prose:
                        self._skip_leading_ws = True
                else:
                    self._in_think = True
                continue

            overlap = self._prefix_overlap(self._buf, tag)
            safe_len = len(self._buf) - overlap
            if safe_len > 0:
                safe = self._buf[:safe_len]
                self._buf = self._buf[safe_len:]
                if self._in_think:
                    out.append(("thinking", safe))
                else:
                    self._emit_prose(safe, out)
            break
        return out

    def flush(self) -> List[Tuple[str, str]]:
        if not self._buf:
            return []
        rem = self._buf
        self._buf = ""
        out: List[Tuple[str, str]] = []
        if self._in_think:
            out.append(("thinking", rem))
        else:
            self._emit_prose(rem, out)
        return out


def _default_history_compressor(history, model=None, provider=None):
    # CONFIG-READ only (token budgets); never writes. Lazy so pure-harness
    # runs can inject their own and skip the import entirely.
    from aja.orchestration.context_window import compress_history

    compress_history(history, model=model, provider=provider)


def _default_result_truncator(raw_output: str) -> str:
    from aja.orchestration.context_window import (
        MAX_TOOL_RESULT_CHARS,
        truncate_tool_result,
    )

    return truncate_tool_result(raw_output, MAX_TOOL_RESULT_CHARS)


def _default_trace_id_fn() -> str:
    from aja.observability.telemetry import get_trace_id

    return get_trace_id()


def _dispatch_hook(hooks: Any, hook_name: str, *args, **kwargs) -> Any:
    """Safely dispatch a hook callback without raising AttributeError on partial namespaces."""
    if not hooks:
        return None
    hook = getattr(hooks, hook_name, None)
    if callable(hook):
        try:
            return hook(*args, **kwargs)
        except Exception as e:
            logger.debug("%s hook failed: %s", hook_name, e)
    return None


def _extract_bash_commands(content: str) -> List[str]:
    """Extract bash and sh code blocks from Markdown content."""
    if not content:
        return []
    pattern = re.compile(r"```(?:bash|sh)\s*\n?(.*?)\s*```", re.DOTALL)
    commands = [m.group(1).strip() for m in pattern.finditer(content)]
    return [cmd for cmd in commands if cmd]


def _is_creation_objective(objective: str) -> bool:
    """
    Determine if the objective involves creating, generating, or saving files/artifacts.
    Pure read, review, audit, diff, search, or status tasks should bypass deliverable checks.
    """
    if not objective:
        return False
    obj_lower = objective.lower()

    creation_verbs = [
        "create", "generate", "write", "build", "save", "convert",
        "export", "train", "produce", "scaffold", "implement"
    ]
    return any(re.search(rf"\b{verb}\b", obj_lower) for verb in creation_verbs)


def _extract_claimed_deliverables(content: str) -> List[str]:
    """
    Extract file paths that the assistant explicitly claims to have created, saved, or converted.
    Only matches explicit creation context patterns (e.g. 'saved as: foo.py').
    Never matches arbitrary quoted or backticked files in conversational commentary or code reviews.
    """
    if not content:
        return []

    # Following creation context words: e.g. "saved as: D:\foo\bar.ipynb" or "saved as foo.py"
    # Bare relative paths exclude whitespace to prevent false matches on conversational English (e.g. "saved to the output folder as report.md").
    # Paths with spaces are supported when quoted, backticked, or absolute.
    creation_context_pattern = re.compile(
        r"(?:saved\s+(?:as|to)|created\s+(?:at|as|and\s+saved\s+as)|exported\s+to|written\s+to|converted\s+and\s+saved\s+as|(?:(?:at|to)\s+(?:the\s+)?)?following\s+location)"
        r"(?:"
        r"[\s\:\*]*[`\'\"]([^\`\'\"\r\n]+?\.(?:ipynb|py|csv|json|html|txt|md|png|jpg|jpeg|svg|pdf))[`\'\"]"
        r"|"
        r"[\s\:\*\`\'\"]+([A-Za-z]:\\[^\r\n\*`\'\"]+?\.(?:ipynb|py|csv|json|html|txt|md|png|jpg|jpeg|svg|pdf)|/[^\r\n\*`\'\"]+?\.(?:ipynb|py|csv|json|html|txt|md|png|jpg|jpeg|svg|pdf)|[\w\-\.\/\\]+?\.(?:ipynb|py|csv|json|html|txt|md|png|jpg|jpeg|svg|pdf))\b"
        r")",
        re.IGNORECASE,
    )

    found = set()
    for m in creation_context_pattern.finditer(content):
        raw = (m.group(1) or m.group(2) or "").strip().rstrip("'*`\".,;: ")
        if raw and "." in raw:
            found.add(raw)

    return sorted(found)


def _find_missing_deliverables(content: str) -> List[str]:
    """Check disk for files claimed as created or saved, returning any that do not exist."""
    claimed_paths = _extract_claimed_deliverables(content)
    missing_paths = []

    # Determine potential root locations for relative paths:
    # 1. Active workspace root (if set)
    # 2. Process current working directory
    # 3. Environment or config project root
    search_roots = []
    try:
        from aja.workspace.context import get_current_workspace
        ctx = get_current_workspace()
        if ctx and ctx.path:
            search_roots.append(ctx.path.resolve())
    except Exception:
        pass

    search_roots.append(Path.cwd().resolve())

    env_root = os.environ.get("AJA_PROJECT_ROOT") or os.environ.get("PROJECT_ROOT")
    if env_root:
        search_roots.append(Path(env_root).resolve())
    config_mod = sys.modules.get("aja.config")
    if config_mod and hasattr(config_mod, "PROJECT_ROOT") and config_mod.PROJECT_ROOT:
        search_roots.append(Path(config_mod.PROJECT_ROOT).resolve())

    for p_str in claimed_paths:
        # Exclude temporary, scratch, and log files from mandatory deliverable checks
        norm_p = p_str.replace("\\", "/").lower()
        is_tmp_scratch = norm_p.startswith("tmp/") or (
            "/tmp/" in norm_p and "/pytest-of-" not in norm_p
        )
        if is_tmp_scratch or any(
            scratch_dir in norm_p for scratch_dir in ("/scratch/", "scratch/", ".tmp", "/logs/", ".log")
        ):
            continue
        try:
            p = Path(p_str)
            if p.is_absolute():
                if not p.exists():
                    missing_paths.append(p_str)
            else:
                exists = any((root / p).exists() for root in search_roots)
                if not exists:
                    missing_paths.append(p_str)
        except Exception:
            pass
    return missing_paths


def _compute_error_signature(error_text: str) -> str:
    """Compute a normalized fingerprint of an error message to detect oscillation."""
    clean_text = re.sub(r":\d+", ":LINE", error_text or "")
    clean_text = re.sub(r"\bline\s+\d+\b", "line LINE", clean_text, flags=re.IGNORECASE)
    clean_text = re.sub(r"\s+", " ", clean_text).strip()
    return hashlib.sha256(clean_text[:1000].encode("utf-8")).hexdigest()[:16]


async def _run_verification_checks(
    *,
    verification_fn: Optional[Callable[[], Any]] = None,
    verification_cmd: Optional[str] = None,
    auto_verify: bool = False,
    ladder_verify: bool = False,
    test_target: Optional[str] = None,
    check_git: bool = True,
    cwd: Optional[Path | str] = None,
    files_to_check: Optional[Sequence[Path | str]] = None,
    auto_discover_tests: bool = True,
    task_type: str = "MODIFY",
    claimed_deliverables: Optional[Sequence[str]] = None,
    timeout: int = 60,
    oscillation_count: int = 0,
    v_cfg: Optional[Any] = None,
) -> Tuple[bool, str]:
    """Execute configured verification gates and return (passed, failure_prompt)."""
    # 1. Custom verification function
    if verification_fn:
        try:
            res = await verification_fn() if asyncio.iscoroutinefunction(verification_fn) else verification_fn()
            if isinstance(res, dict) and not res.get("passed", True):
                return False, res.get("message") or res.get("error") or str(res)
            if hasattr(res, "passed") and not res.passed:
                fn = getattr(res, "to_feedback_prompt", None)
                if fn:
                    try:
                        return False, fn(oscillation_count=oscillation_count)
                    except TypeError:
                        return False, fn()
                return False, str(res)
        except Exception as e:
            return False, f"Verification function error: {e}"

    # 2. Command verifier
    if verification_cmd:
        from aja.orchestration.verification_runner import run_command_verifier

        c_res = await run_command_verifier(verification_cmd, cwd=cwd)
        if not c_res.passed:
            return False, c_res.to_feedback_prompt(oscillation_count=oscillation_count)

    # 3. Verification Ladder (runs Tier 1 Syntax -> Tier 2 Targeted Tests -> Tier 3 Git Diff Sanity)
    if ladder_verify or auto_verify:
        from aja.orchestration.verification_runner import run_verification_ladder

        l_res = await run_verification_ladder(
            files_to_check=files_to_check,
            test_target=test_target,
            check_git=check_git,
            cwd=cwd,
            timeout=timeout,
            auto_discover_tests=auto_discover_tests,
            task_type=task_type,
            claimed_deliverables=claimed_deliverables,
            tier1_enabled=getattr(v_cfg, "tier1_syntax_enabled", True) if v_cfg else True,
            tier2_enabled=getattr(v_cfg, "tier2_tests_enabled", True) if v_cfg else True,
            tier3_enabled=getattr(v_cfg, "tier3_git_diff_enabled", True) if v_cfg else True,
            max_deletions=getattr(v_cfg, "destructive_wipeout_threshold", 500) if v_cfg else 500,
            max_files_scan=getattr(v_cfg, "tier1_max_files_scan", 150) if v_cfg else 150,
        )
        if not l_res.passed:
            try:
                from aja.memory.lesson_ledger import get_global_lesson_ledger

                get_global_lesson_ledger().record_failure(
                    task_objective=str(files_to_check or "verification"),
                    error_message=l_res.details or l_res.summary or "",
                    error_type=l_res.error_type or l_res.check_type,
                    domain_tags=list(dict.fromkeys(["ladder", l_res.check_type])),
                    lesson_learned=l_res.summary,
                    mitigation_rule=f"Resolve {l_res.check_type} failure before declaring task completion.",
                )
            except Exception as e:
                logger.debug("Lesson ledger record failed: %s", e)
            return False, l_res.to_feedback_prompt(oscillation_count=oscillation_count)

    return True, ""



async def run_direct_loop(
    objective: str,
    *,
    gateway,
    tools_registry,
    executor,
    system_prompt: Optional[str] = None,
    session_history: Optional[List[Dict[str, str]]] = None,
    output_contract: Optional[Dict[str, Any]] = None,
    max_turns: int = 25,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    dry_run: bool = False,
    interactive: bool = True,
    hooks: Optional[DirectLoopHooks] = None,
    presenter=None,
    console=None,
    history_compressor: Optional[Callable[..., None]] = None,
    result_truncator: Optional[Callable[[str], str]] = None,
    trace_id_fn: Optional[Callable[[], str]] = None,
    verification_cmd: Optional[str] = None,
    auto_verify: bool = False,
    ladder_verify: bool = False,
    test_target: Optional[str] = None,
    check_git: bool = True,
    plan_path: Optional[Union[Path, str]] = None,
    use_plan: bool = False,
    tool_profile: Optional[str] = None,
    fallback_chain: Optional[Union[List[str], str]] = None,
    settings: Optional[Any] = None,
    max_verification_retries: Optional[int] = None,
    verification_fn: Optional[Callable[[], Any]] = None,
    quotas: Optional[Any] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    run_journal: Optional[Any] = None,
    run_id: Optional[str] = None,
    context_reminder: Optional[str] = None,
    image_parts: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Run the single-agent tool-calling loop to completion.

    Returns a status dict (never raises for ordinary termination):

    * ``{"status": "completed", "turns": N, "attribution": ...}``
    * ``{"status": "completed", "turns": N, "result": <structured>, "attribution": ...}`` when
      ``output_contract`` was supplied and synthesis succeeded.
    * ``{"status": "empty_response", "turns": N, "attribution": ...}`` when the model returned nothing.
    * ``{"status": "incomplete", "reason": "max_turns", "turns": N, "attribution": ...}`` when
      ``max_turns`` was exhausted while the model kept requesting actions.
    * ``{"status": "quota_exceeded", "reason": ..., "attribution": ...}`` when a resource quota
      or workspace sandbox confinement constraint is breached.

    When ``session_history`` is provided it is mutated in place (caller-owned,
    enabling multi-turn sessions and provider-side prefix caching); otherwise
    a fresh ephemeral history is seeded from ``objective``.
    """
    hooks = hooks or DirectLoopHooks()
    compressor = history_compressor or _default_history_compressor
    truncator = result_truncator or _default_result_truncator
    trace_id_getter = trace_id_fn or _default_trace_id_fn

    # Setup QuotaTracker and ResourceAttribution (P3)
    from aja.runtime.execution.workspace_quotas import (
        QuotaTracker,
        QuotaExceededError,
        DiskQuotaExceededError,
        SubprocessQuotaExceededError,
        TimeQuotaExceededError,
        SandboxViolationError,
        verify_path_confinement,
    )

    effective_quotas = quotas
    if effective_quotas is None and settings is not None and getattr(settings, "quotas", None) is not None:
        effective_quotas = settings.quotas
    effective_root = workspace_root or os.environ.get("AJA_PROJECT_ROOT") or Path.cwd()
    quota_tracker = QuotaTracker(quotas=effective_quotas, workspace_root=effective_root)
    cumulative_tokens: Dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _make_exit_dict(
        status: str,
        *,
        reason: Optional[str] = None,
        error_message: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        attr_data = quota_tracker.get_attribution_data()
        attr_model = current_model if "current_model" in locals() and current_model else (active_chain[0] if "active_chain" in locals() and active_chain else model)
        attribution = ResourceAttribution(
            model=attr_model,
            turns=iteration,
            total_execution_seconds=attr_data["total_execution_seconds"],
            tool_calls_count=attr_data["tool_calls_count"],
            bytes_written=attr_data["bytes_written"],
            subprocess_calls=attr_data["subprocess_calls"],
            token_usage=dict(cumulative_tokens),
            status=status,
            error_message=error_message or reason,
        )
        if hooks and getattr(hooks, "on_resource_attribution", None):
            try:
                hooks.on_resource_attribution(attribution)
            except Exception as hook_err:
                logger.debug("on_resource_attribution hook failed: %s", hook_err)

        if run_journal and run_id:
            try:
                run_journal.complete_run(
                    run_id=run_id,
                    final_status="COMPLETED" if status == "completed" else "FAILED",
                    metadata={"status": status, "reason": reason, "error_message": error_message},
                )
            except Exception as j_err:
                logger.debug("Failed to complete_run in journal: %s", j_err)

        out: Dict[str, Any] = {"status": status, "turns": iteration, "attribution": attribution.to_dict()}
        if reason is not None:
            out["reason"] = reason
        if error_message is not None:
            out["error_message"] = error_message
        if extra:
            out.update(extra)
        return out

    # Determine active Living Disk State plan
    active_plan_path: Optional[Path] = None
    if plan_path:
        active_plan_path = Path(plan_path).resolve()
    elif use_plan and Path("PLAN.md").exists():
        active_plan_path = Path("PLAN.md").resolve()

    if run_journal:
        if not run_id:
            run_id = f"run-{uuid.uuid4().hex[:12]}"
        try:
            run_journal.start_run(
                run_id=run_id,
                task=objective,
                metadata={"model": model, "provider": provider},
            )
        except Exception as j_err:
            logger.debug("Failed to start_run in journal: %s", j_err)

    if not system_prompt:
        try:
            from aja.cognitive.prompts import build_system_prompt

            system_prompt = build_system_prompt(goal=objective)
        except Exception:
            pass

    if session_history is not None:
        history = session_history
    else:
        history = [
            {"role": "user", "content": f"Please execute this task directly: {objective}"}
        ]

    effective_profile = resolve_tool_profile(tool_profile=tool_profile, interactive=interactive)
    try:
        tool_schemas = tools_registry.get_schemas(interactive=interactive, profile=effective_profile)
    except TypeError:
        tool_schemas = tools_registry.get_schemas(interactive=interactive)
    import inspect
    try:
        _comp_sig = inspect.signature(compressor)
        _comp_has_extra = "tools" in _comp_sig.parameters and "system_prompt" in _comp_sig.parameters
    except Exception:
        _comp_has_extra = False

    iteration = 0
    verification_attempts = 0
    plan_attempts = 0
    deliverable_attempts = 0
    max_deliverable_retries = 3
    empty_response_nudges = 0
    max_empty_nudges = 2
    verified_completed_tasks: Set[int] = set()
    incremental_failure_counts: Dict[int, int] = {}
    touched_files: Set[str] = set()
    error_signature_history: List[str] = []
    consecutive_identical_failures: int = 0

    v_cfg = getattr(settings, "verification", None) if settings else None
    if v_cfg is None:
        try:
            from aja.config_schema import VerificationConfig
            v_cfg = VerificationConfig()
        except Exception:
            v_cfg = None

    if max_verification_retries is not None:
        effective_max_retries = max_verification_retries
    elif v_cfg:
        effective_max_retries = v_cfg.max_verification_retries
    else:
        effective_max_retries = 3

    flaky_retry_limit = getattr(v_cfg, "flaky_retry_limit", 3) if v_cfg else 3
    auto_discover_tests_cfg = getattr(v_cfg, "auto_discover_tests", True) if v_cfg else True

    if active_plan_path and active_plan_path.exists():
        try:
            from aja.orchestration.plan_state import TaskStatus, parse_plan
            init_p_state = parse_plan(active_plan_path)
            verified_completed_tasks = {
                t.index for t in init_p_state.tasks if t.status in (TaskStatus.DONE, TaskStatus.CANCELLED)
            }
        except Exception:
            pass

    from aja.config_schema import resolve_model_chain
    from aja.orchestration.errors import classify_gateway_error, ChainExhaustedError

    active_chain = resolve_model_chain(
        caller_chain=fallback_chain,
        model=model,
        settings=settings,
    )
    if not active_chain:
        raise ValueError("No active model or fallback chain could be resolved for direct loop execution.")

    # Capture the active turn's user message once before the loop so mid-turn
    # synthetic/feedback/guard user messages appended on later iterations never
    # steal ephemeral multimodal image_parts from the original prompt.
    _image_target_msg: Optional[Dict[str, Any]] = None
    if image_parts:
        for _m in reversed(history):
            if _m.get("role") == "user":
                _image_target_msg = _m
                break

    while iteration < max_turns:
        try:
            quota_tracker.check_time_limit()
        except TimeQuotaExceededError as e:
            logger.warning("[DirectLoop] Time quota exceeded: %s", e)
            _dispatch_hook(hooks, "on_quota_exceeded", e, quota_tracker.get_attribution_data())
            return _make_exit_dict("quota_exceeded", reason=str(e), error_message=str(e))

        iteration += 1
        if iteration > 1:
            try:
                tool_schemas = tools_registry.get_schemas(interactive=interactive, profile=effective_profile)
            except TypeError:
                tool_schemas = tools_registry.get_schemas(interactive=interactive)
            except Exception as schema_err:
                logger.debug("Tool schema refresh skipped: %s", schema_err)
        _dispatch_hook(hooks, "on_step_start", iteration, f"Step {iteration}")
        active_chain_idx = 0

        response = None
        turn_errors: List[Exception] = []
        used_streaming = False
        streamed_text_emitted = False
        streamed_thinking_emitted = False

        while active_chain_idx < len(active_chain):
            current_model = active_chain[active_chain_idx]
            effective_provider = provider
            if current_model and ":" in current_model:
                parts = current_model.split(":", 1)
                if parts[0] and parts[1]:
                    effective_provider = parts[0]

            try:
                if _comp_has_extra:
                    compressor(
                        history,
                        model=current_model,
                        provider=effective_provider,
                        system_prompt=system_prompt,
                        tools=tool_schemas,
                    )
                else:
                    compressor(history, model=current_model, provider=effective_provider)
            except Exception as e:  # best-effort: compression must never kill the loop
                logger.debug("History compression skipped: %s", e)

            # Ephemeral Plan Anchor (P1.2): keep system_prompt 100% static to preserve prefix
            # caching, and append the current plan snapshot as an ephemeral user message to call_prompt.
            call_prompt = list(history)
            if image_parts and _image_target_msg is not None:
                # Attach ephemeral multimodal image parts to the active turn's user message
                # without persisting bulky base64 blobs into session_history.
                for _idx in range(len(call_prompt) - 1, -1, -1):
                    if call_prompt[_idx] is _image_target_msg:
                        _base_content = call_prompt[_idx].get("content", "")
                        if isinstance(_base_content, list):
                            _mm_content = [*_base_content, *image_parts]
                        else:
                            _mm_content = [
                                {"type": "text", "text": str(_base_content)},
                                *image_parts,
                            ]
                        call_prompt[_idx] = {**call_prompt[_idx], "content": _mm_content}
                        break
            if active_plan_path and active_plan_path.exists():
                from aja.orchestration.plan_state import render_compact_progress
                try:
                    progress_block = render_compact_progress(active_plan_path)
                    anchor_msg = (
                        f"[Living Disk State — Current Snapshot]\n"
                        f"{progress_block}\n\n"
                        f"(Ground truth snapshot for turn {iteration}. Refer strictly to this snapshot for task status; do not repeat completed tasks.)"
                    )
                    call_prompt.append({"role": "user", "content": anchor_msg})
                except Exception as e:
                    logger.debug("Plan progress render skipped: %s", e)

            # Lesson Ledger Injection (Assimilated from Harness²):
            try:
                from aja.memory.lesson_ledger import get_global_lesson_ledger

                ledger = get_global_lesson_ledger()
                relevant_lessons = ledger.query_lessons(objective=objective, max_results=3)
                if relevant_lessons and iteration == 1:
                    lessons_block = ledger.format_lessons_for_prompt(relevant_lessons)
                    if lessons_block:
                        call_prompt.append({"role": "user", "content": f"[Memory Reminder]\n{lessons_block}"})
            except Exception as e:
                logger.debug("Lesson ledger query skipped: %s", e)

            if context_reminder and iteration == 1:
                call_prompt.append({"role": "user", "content": context_reminder})

            use_streaming = (
                hooks.on_delta is not None
                and not dry_run
                and not output_contract
                and _has_usable_stream_events(gateway)
            )
            used_streaming = False
            streamed_text_emitted = False
            streamed_thinking_emitted = False
            stream_tool_calls: List[Any] = []

            try:
                if use_streaming:
                    used_streaming = True
                    splitter = _IncrementalThinkSplitter()
                    stream_text_parts: List[str] = []
                    stream_thinking_parts: List[str] = []
                    stream_usage: Dict[str, Any] = {}

                    def _emit_split_items(
                        items: List[Tuple[str, str]],
                        _thinking_parts: List[str] = stream_thinking_parts,
                        _text_parts: List[str] = stream_text_parts,
                        _iter: int = iteration,
                    ) -> None:
                        nonlocal streamed_text_emitted, streamed_thinking_emitted
                        for kind, chunk in items:
                            if not chunk:
                                continue
                            if kind == "thinking":
                                _thinking_parts.append(chunk)
                                streamed_thinking_emitted = True
                                _dispatch_hook(hooks, "on_thinking", chunk, f"Step {_iter} Thought Process")
                            else:
                                _text_parts.append(chunk)
                                streamed_text_emitted = True
                                _dispatch_hook(hooks, "on_delta", chunk)

                    async for event in gateway.chat_stream_events(
                        model=current_model,
                        messages=call_prompt,
                        system=system_prompt,
                        tools=tool_schemas,
                    ):
                        if not isinstance(event, dict):
                            continue
                        ev_type = event.get("type")
                        if ev_type == "thinking":
                            delta = event.get("delta") or ""
                            if delta:
                                stream_thinking_parts.append(delta)
                                streamed_thinking_emitted = True
                                _dispatch_hook(hooks, "on_thinking", delta, f"Step {iteration} Thought Process")
                        elif ev_type == "text":
                            delta = event.get("delta") or ""
                            if delta:
                                _emit_split_items(splitter.feed(delta))
                        elif ev_type == "tool_call":
                            tcs = event.get("tool_calls")
                            if isinstance(tcs, list):
                                stream_tool_calls.extend(tcs)
                        elif ev_type == "usage":
                            u_ev = event.get("usage")
                            if isinstance(u_ev, dict):
                                stream_usage.update(u_ev)

                    _emit_split_items(splitter.flush())
                    response = {
                        "content": "".join(stream_text_parts),
                        "tool_calls": stream_tool_calls,
                        "reasoning": "".join(stream_thinking_parts),
                    }
                    if stream_usage:
                        response["usage"] = stream_usage
                else:
                    response = await gateway.chat(
                        model=current_model,
                        prompt=call_prompt,
                        system=system_prompt,
                        tools=tool_schemas,
                    )
                break  # Successful response on current_model
            except Exception as e:
                classified = classify_gateway_error(e, model=current_model)
                turn_errors.append(classified)
                if console:
                    console.print(f"[red][Direct Mode] LLM Chat Error on {current_model}: {e}[/red]")

                # Never retry/fallback after partial streamed output or tool calls were emitted
                can_fallback = not (
                    streamed_text_emitted or streamed_thinking_emitted or stream_tool_calls
                )
                if (
                    can_fallback
                    and classified.is_fallback_candidate
                    and (active_chain_idx + 1 < len(active_chain))
                ):
                    from_model = current_model
                    active_chain_idx += 1
                    to_model = active_chain[active_chain_idx]
                    logger.warning(
                        "[DirectLoop] Falling back from model '%s' to '%s' due to: %s",
                        from_model,
                        to_model,
                        classified,
                    )
                    if hooks and hooks.on_model_fallback:
                        try:
                            hooks.on_model_fallback(from_model, to_model, classified, active_chain_idx)
                        except Exception as hook_err:
                            logger.debug("on_model_fallback hook failed: %s", hook_err)
                    continue

                if dry_run:
                    response = "I have simulated the direct task completion successfully, Sir."
                    break
                else:
                    if (
                        can_fallback
                        and len(active_chain) > 1
                        and active_chain_idx + 1 >= len(active_chain)
                    ):
                        if hooks and hooks.on_chain_exhausted:
                            try:
                                hooks.on_chain_exhausted(active_chain, turn_errors)
                            except Exception as hook_err:
                                logger.debug("on_chain_exhausted hook failed: %s", hook_err)
                        raise ChainExhaustedError(active_chain, turn_errors) from classified
                    raise e

        if not response:
            if console:
                console.print("[yellow][Direct Mode] Empty response from assistant. Exiting.[/yellow]")
            return _make_exit_dict("empty_response")

        # Track token usage if provided in response
        u = None
        if isinstance(response, dict):
            u = response.get("usage")
        elif hasattr(response, "usage"):
            u = getattr(response, "usage", None)
        if isinstance(u, dict):
            _accumulate_usage(cumulative_tokens, u)

        if isinstance(response, dict):
            content = response.get("content", "")
            tool_calls = response.get("tool_calls", [])
            reasoning = response.get("reasoning", "")
        else:
            content = response
            tool_calls = []
            reasoning = ""

        # Extract <think>...</think> reasoning blocks if present (already split when streaming)
        raw_text = content or ""
        if not used_streaming and "<think>" in raw_text:
            think_match = re.search(r"<think>(.*?)(?:</think>|$)", raw_text, flags=re.DOTALL)
            if think_match:
                extracted = think_match.group(1).strip()
                if extracted:
                    reasoning = f"{reasoning}\n{extracted}".strip() if reasoning else extracted
                raw_text = re.sub(r"<think>.*?(?:</think>|$)", "", raw_text, flags=re.DOTALL).strip()
                content = raw_text
                if isinstance(response, dict):
                    response["content"] = content

        if reasoning and not streamed_thinking_emitted:
            _dispatch_hook(hooks, "on_thinking", reasoning, f"Step {iteration} Thought Process")
        elif not streamed_thinking_emitted and not streamed_text_emitted and content and tool_calls:
            # Model emitted reasoning/plan text prior to issuing tool calls
            _dispatch_hook(hooks, "on_thinking", content, f"Step {iteration} Action Plan")

        # Filter out hallucinated technical text "[Invoking N tool(s)]" when no actual tool calls were returned
        if not tool_calls and content and re.match(r"^\[Invoking \d+ tool\(s\)\]$", content.strip()):
            content = ""

        tools_executed = False
        if tool_calls:
            tools_executed = True
            formatted_calls = []
            std_tool_calls = []
            for tc in tool_calls:
                call_id = tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"
                t_name = tc.get("name") or (tc.get("function", {}).get("name") if isinstance(tc.get("function"), dict) else "")
                t_args_str = tc.get("arguments") or (tc.get("function", {}).get("arguments") if isinstance(tc.get("function"), dict) else "{}")
                try:
                    t_args = json.loads(t_args_str) if isinstance(t_args_str, str) else t_args_str
                except Exception:
                    t_args = {}
                formatted_calls.append({"tool": t_name, "args": t_args})
                std_tool_calls.append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": t_name,
                        "arguments": t_args_str if isinstance(t_args_str, str) else json.dumps(t_args),
                    },
                })

            MAX_PARALLEL_TOOL_DISPATCH = 25
            total_requested = len(formatted_calls)
            deferred_count = 0
            if total_requested > MAX_PARALLEL_TOOL_DISPATCH:
                deferred_count = total_requested - MAX_PARALLEL_TOOL_DISPATCH
                formatted_calls = formatted_calls[:MAX_PARALLEL_TOOL_DISPATCH]
                std_tool_calls = std_tool_calls[:MAX_PARALLEL_TOOL_DISPATCH]

            # Pre-flight resource quota and workspace sandboxing verification (P3)
            candidate_touched_files: Dict[int, str] = {}
            for idx, call in enumerate(formatted_calls):
                t_name_lower = (call.get("tool") or "").lower()
                t_args = call.get("args") or {}

                # 1. Subprocess tools
                if t_name_lower in (
                    "run_shell_command", "exec_command", "run_command",
                    "run_terminal_command", "execute_command", "bash",
                    "git_status", "git_diff", "git_commit"
                ):
                    try:
                        quota_tracker.record_subprocess_call()
                    except SubprocessQuotaExceededError as e:
                        logger.warning("[DirectLoop] Subprocess quota exceeded: %s", e)
                        _dispatch_hook(hooks, "on_quota_exceeded", e, quota_tracker.get_attribution_data())
                        return _make_exit_dict("quota_exceeded", reason=str(e), error_message=str(e))

                # 2. File write / modification / deletion tools
                elif t_name_lower in (
                    "write_file", "edit_file", "save_file", "create_file",
                    "append_file", "multi_replace", "create_directory",
                    "delete_file", "remove_file", "delete_directory",
                    "write_to_file", "replace_file_content", "apply_patch"
                ):
                    target_path = (
                        t_args.get("path")
                        or t_args.get("file_path")
                        or t_args.get("target_path")
                        or t_args.get("filepath")
                        or t_args.get("filename")
                        or t_args.get("directory")
                        or t_args.get("dir_path")
                    )
                    if target_path:
                        candidate_touched_files[idx] = str(target_path)
                    content_val = (
                        t_args.get("content")
                        or t_args.get("text")
                        or t_args.get("replacement")
                        or t_args.get("code")
                        or ""
                    )
                    if not content_val and "replacements" in t_args and isinstance(t_args["replacements"], list):
                        content_val = "".join(str(r.get("replacement", "")) for r in t_args["replacements"])

                    size_bytes = len(str(content_val).encode("utf-8"))
                    try:
                        quota_tracker.check_and_reserve_write(size_bytes=size_bytes, target_path=target_path)
                    except (DiskQuotaExceededError, SandboxViolationError) as e:
                        logger.warning("[DirectLoop] Disk/Sandbox quota violation on tool '%s': %s", t_name_lower, e)
                        _dispatch_hook(hooks, "on_quota_exceeded", e, quota_tracker.get_attribution_data())
                        return _make_exit_dict("quota_exceeded", reason=str(e), error_message=str(e))

                # 3. Read / inspection tools (sandboxing)
                elif t_name_lower in ("read_file", "view_file", "list_directory", "list_dir", "grep_search", "find_files", "get_file_info"):
                    target_path = (
                        t_args.get("path")
                        or t_args.get("file_path")
                        or t_args.get("directory")
                        or t_args.get("dir_path")
                        or t_args.get("search_path")
                        or t_args.get("target_path")
                    )
                    if target_path and quota_tracker.workspace_root:
                        try:
                            verify_path_confinement(
                                target_path,
                                quota_tracker.workspace_root,
                                allow_out_of_bounds=quota_tracker.quotas.allow_out_of_bounds_paths,
                            )
                        except SandboxViolationError as e:
                            logger.warning("[DirectLoop] Sandbox violation on read tool '%s': %s", t_name_lower, e)
                            _dispatch_hook(hooks, "on_quota_exceeded", e, quota_tracker.get_attribution_data())
                            return _make_exit_dict("quota_exceeded", reason=str(e), error_message=str(e))

                quota_tracker.record_tool_call()

            asst_msg: Dict[str, Any] = {
                "role": "assistant",
                "content": content or "",
                "tool_calls": std_tool_calls,
            }
            if content and presenter:
                presenter.assistant(content)
            history.append(asst_msg)

            if console:
                if deferred_count > 0:
                    console.print(
                        f"[bold cyan]⚙ Calling {len(formatted_calls)} Tool(s) (capped from {total_requested})...[/]"
                    )
                else:
                    console.print(f"[bold cyan]⚙ Calling {len(formatted_calls)} Tool(s)...[/]")
            # Propose-Probe-Compose: Pre-execution probing gate (Assimilated from Harness²)
            probe_overrides: Dict[int, Any] = {}
            if ladder_verify or auto_verify:
                from aja.orchestration.verification_runner import probe_shell_command, probe_python_snippet

                for idx, call in enumerate(formatted_calls):
                    t_name_lower = (call.get("tool") or "").lower()
                    t_args = call.get("args") or {}

                    if t_name_lower in ("run_shell_command", "exec_command", "run_command", "bash"):
                        cmd = t_args.get("command") or t_args.get("cmd") or ""
                        if cmd:
                            probe_res = probe_shell_command(cmd, dry_run=True)
                            if not probe_res.passed:
                                probe_overrides[idx] = SimpleNamespace(
                                    tool=call.get("tool"),
                                    success=False,
                                    error=f"[Probe Safety Rejection]: {probe_res.summary}",
                                    data=None,
                                    stderr=probe_res.details or probe_res.summary,
                                )

                    elif t_name_lower in ("write_file", "save_file", "create_file", "write_to_file"):
                        t_path = str(
                            t_args.get("path")
                            or t_args.get("file_path")
                            or t_args.get("target_path")
                            or t_args.get("filepath")
                            or t_args.get("filename")
                            or ""
                        )
                        if t_path.endswith(".py"):
                            code = t_args.get("content") or t_args.get("text") or t_args.get("code") or ""
                            if code:
                                probe_res = probe_python_snippet(code, check_syntax_only=True)
                                if not probe_res.passed:
                                    probe_overrides[idx] = SimpleNamespace(
                                        tool=call.get("tool"),
                                        success=False,
                                        error=f"[Probe Pre-Write Syntax Failure]: {probe_res.summary}",
                                        data=None,
                                        stderr=probe_res.details or probe_res.summary,
                                    )

            calls_to_dispatch = [call for i, call in enumerate(formatted_calls) if i not in probe_overrides]
            dispatched_results = []
            if calls_to_dispatch:
                from aja.orchestration.concurrency import determine_execution_mode, ExecutionMode
                exec_mode, exec_reason = determine_execution_mode(calls_to_dispatch)

                if run_journal and run_id:
                    for call in calls_to_dispatch:
                        try:
                            run_journal.append_event(
                                run_id=run_id,
                                event_type="tool_intent",
                                step_index=iteration,
                                payload={
                                    "tool": call.get("tool"),
                                    "args": call.get("args"),
                                    "mode": exec_mode.value,
                                },
                            )
                        except Exception as j_err:
                            logger.debug("Failed to append tool_intent to journal: %s", j_err)

                raw_dispatched = await executor.dispatch_tool_calls(
                    tool_calls=calls_to_dispatch,
                    trace_id=trace_id_getter(),
                    dry_run=dry_run,
                )
                dispatched_results = list(raw_dispatched) if raw_dispatched is not None else []

                if run_journal and run_id:
                    for res in dispatched_results:
                        try:
                            run_journal.append_event(
                                run_id=run_id,
                                event_type="tool_result",
                                step_index=iteration,
                                payload={
                                    "tool": getattr(res, "tool", "unknown"),
                                    "success": getattr(res, "success", True),
                                    "error": getattr(res, "error", None),
                                },
                            )
                        except Exception as j_err:
                            logger.debug("Failed to append tool_result to journal: %s", j_err)

            # Recombine results in original call order
            results = []
            disp_iter = iter(dispatched_results)
            for idx, call in enumerate(formatted_calls):
                if idx in probe_overrides:
                    results.append(probe_overrides[idx])
                else:
                    res = next(disp_iter, None)
                    if res is None:
                        t_name = call.get("tool") or call.get("name") or "?"
                        t_call_id = (
                            std_tool_calls[idx]["id"]
                            if idx < len(std_tool_calls)
                            else call.get("id")
                        )
                        err_msg = (
                            f"Tool '{t_name}' did not return a result "
                            "(executor returned fewer results than requested tool calls)."
                        )
                        logger.warning("[DirectLoop] %s", err_msg)
                        res = SimpleNamespace(
                            tool=t_name,
                            name=t_name,
                            success=False,
                            data=None,
                            output=err_msg,
                            error=err_msg,
                            stderr=err_msg,
                            call_id=t_call_id,
                        )
                    results.append(res)
            for idx, r in enumerate(results):
                if r.success and idx in candidate_touched_files:
                    touched_files.add(candidate_touched_files[idx])
                if hooks.on_tool_result:
                    hooks.on_tool_result(r)
                if console:
                    if r.success:
                        console.print(f"[bold green]✔ Tool '{r.tool}' succeeded[/bold green]")
                        if r.data:
                            from aja.utils.redact import redact_secrets
                            from rich.markup import escape

                            console.print(f"[dim]{escape(redact_secrets(str(r.data)))}[/dim]")
                    else:
                        from aja.utils.redact import redact_secrets
                        from rich.markup import escape

                        err_msg = r.error or getattr(r, "stderr", None) or r.data
                        console.print(
                            f"[bold red]✘ Tool '{r.tool}' failed: {escape(redact_secrets(str(err_msg)))}[/bold red]"
                        )

                raw_output = str(r.data or r.error or getattr(r, "stderr", "") or "")
                safe_output = truncator(raw_output)
                tool_call_id = std_tool_calls[idx]["id"] if idx < len(std_tool_calls) else f"call_{idx}"
                history.append({
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": safe_output,
                })

            if deferred_count > 0:
                guard_msg = (
                    f"[Batch Guard: Executed {MAX_PARALLEL_TOOL_DISPATCH} of {total_requested} requested tool calls. "
                    f"{deferred_count} remaining calls were deferred to protect context budget. "
                    f"Please analyze these results first before issuing further tool calls.]"
                )
                history.append({"role": "user", "content": guard_msg})
        elif content:
            if presenter:
                presenter.assistant(content)
            history.append({"role": "assistant", "content": content})
        else:
            # Both content and tool_calls are empty
            has_prior_activity = any(m.get("role") in ("tool", "assistant") and m.get("content") for m in history)
            if has_prior_activity and empty_response_nudges < max_empty_nudges and iteration < max_turns:
                empty_response_nudges += 1
                history.append({
                    "role": "user",
                    "content": "[Please provide your final answer or summary based on the results above.]",
                })
                continue
            if console:
                console.print("[yellow][Direct Mode] Empty response from assistant. Exiting.[/yellow]")
            return _make_exit_dict("empty_response")

        # Incremental Per-Task Verification Gate (P0.3)
        if active_plan_path and active_plan_path.exists() and (ladder_verify or auto_verify):
            try:
                from aja.orchestration.plan_state import TaskStatus, parse_plan, update_task_status
                from aja.orchestration.verification_runner import run_verification_ladder

                p_state = parse_plan(active_plan_path)
                current_done_tasks = {
                    t.index for t in p_state.tasks if t.status in (TaskStatus.DONE, TaskStatus.CANCELLED)
                }
                newly_done = current_done_tasks - verified_completed_tasks

                if newly_done:
                    # Run fast Tier 1 (and targeted Tier 2) incremental check
                    inc_timeout = min(30, getattr(v_cfg, "test_runner_timeout_seconds", 60) if v_cfg else 30)
                    inc_res = await run_verification_ladder(
                        files_to_check=list(touched_files) if touched_files else None,
                        test_target=test_target,
                        check_git=False,
                        timeout=inc_timeout,
                        cwd=workspace_root or (quota_tracker.workspace_root if quota_tracker else None),
                        auto_discover_tests=auto_discover_tests_cfg,
                        task_type="MODIFY" if touched_files else "READ_ONLY",
                        tier1_enabled=getattr(v_cfg, "tier1_syntax_enabled", True) if v_cfg else True,
                        tier2_enabled=getattr(v_cfg, "tier2_tests_enabled", True) if v_cfg else True,
                        tier3_enabled=False,
                        max_files_scan=getattr(v_cfg, "tier1_max_files_scan", 150) if v_cfg else 150,
                    )
                    if not inc_res.passed:
                        err_sig = _compute_error_signature(inc_res.error_message or "")
                        is_cyclic = error_signature_history[-8:].count(err_sig) >= 1
                        if error_signature_history and err_sig == error_signature_history[-1]:
                            consecutive_identical_failures += 1
                        elif is_cyclic:
                            consecutive_identical_failures = max(consecutive_identical_failures + 1, 2)
                        else:
                            consecutive_identical_failures = 1
                        error_signature_history.append(err_sig)

                        for idx in sorted(newly_done):
                            incremental_failure_counts[idx] = incremental_failure_counts.get(idx, 0) + 1
                            if incremental_failure_counts[idx] <= flaky_retry_limit:
                                # Revert task back to IN_PROGRESS so agent heals it
                                with contextlib.suppress(Exception):
                                    update_task_status(active_plan_path, idx, TaskStatus.IN_PROGRESS)
                                if console:
                                    console.print(
                                        f"[bold red]✘ [Incremental Task Verification Failed][/bold red] Task #{idx} broke checks."
                                    )
                                feedback = inc_res.to_feedback_prompt(oscillation_count=consecutive_identical_failures)
                                diagnostic_msg = (
                                    f"[Incremental Task Verification Failed for Task #{idx}]\n"
                                    f"{feedback}\n"
                                    f"Task #{idx} has been reverted to IN_PROGRESS. Please fix the issues before proceeding."
                                )
                                history.append({"role": "user", "content": diagnostic_msg})
                            else:
                                # Escape hatch for flaky tests / budget exhaustion guard
                                verified_completed_tasks.add(idx)
                                if console:
                                    console.print(
                                        f"[bold yellow]⚠ [Incremental Warning][/bold yellow] Task #{idx} retry budget exhausted ({flaky_retry_limit} attempts). Deferring to final Exit Contract."
                                    )
                    else:
                        consecutive_identical_failures = 0
                        verified_completed_tasks.update(newly_done)
                        if console:
                            console.print(
                                f"[bold green]✔ Incremental verification passed for task(s): {sorted(newly_done)}[/bold green]"
                            )
            except Exception as e:
                logger.warning("[DirectLoop] Incremental verification error: %s", e)
                if console:
                    console.print(f"[yellow]⚠ [Incremental Verification Warning] {e}[/yellow]")

        commands = [] if tools_executed else _extract_bash_commands(content)


        if not commands and not tools_executed:
            # Deliverable Verification Gate: ensure files claimed as created/saved actually exist on disk
            # ONLY run if the objective involves creating/generating/saving deliverables!
            if _is_creation_objective(objective):
                missing_paths = _find_missing_deliverables(content)
                if missing_paths and deliverable_attempts < max_deliverable_retries:
                    deliverable_attempts += 1
                    if console:
                        console.print(
                            f"[bold red]✘ [Deliverable Verification Failed][/bold red] Claimed deliverable(s) missing on disk: {missing_paths}"
                        )
                    missing_str = ", ".join(f"'{p}'" for p in missing_paths)
                    feedback_msg = (
                        f"[Deliverable Notice]\n"
                        f"The following deliverable(s) were reported as created or saved, but were not found on disk:\n"
                        f"{missing_str}\n\n"
                        f"If these files were meant to be generated by a script or command, please ensure the execution succeeded and produced the files at the specified paths.\n"
                        f"If you did not create these files or they were only referenced for review/analysis, please clarify your status."
                    )
                    history.append({"role": "user", "content": feedback_msg})
                    continue

            # Plan Completion Gate (Living Disk State)
            if active_plan_path and active_plan_path.exists():
                from aja.orchestration.plan_state import parse_plan
                try:
                    p_state = parse_plan(active_plan_path)
                    if not p_state.is_complete:
                        if plan_attempts < effective_max_retries:
                            plan_attempts += 1
                            curr = p_state.current_task
                            curr_desc = f"#{curr.index} '{curr.text}'" if curr else "None"
                            if console:
                                console.print(
                                    f"[bold red]✘ [Exit Contract Rejected: Incomplete Plan][/bold red] Remaining uncompleted tasks in {active_plan_path.name}"
                                )
                            feedback_msg = (
                                f"[Exit Contract Violation: Incomplete Plan]\n"
                                f"Cannot complete task while planned items remain uncompleted in {active_plan_path.name}.\n"
                                f"Progress: {p_state.completed_count}/{p_state.total_count} tasks completed ({p_state.progress_pct}%).\n"
                                f"Current uncompleted task: {curr_desc}.\n"
                                f"Please execute and verify the remaining tasks, or mark them as cancelled ([-]) if descoped."
                            )
                            history.append({"role": "user", "content": feedback_msg})
                            continue
                        else:
                            if console:
                                console.print(
                                    f"[bold yellow]⚠ [Exit Contract] Plan completion retries ({effective_max_retries}) exhausted.[/bold yellow]"
                                )
                            return _make_exit_dict("incomplete", reason="plan_incomplete")
                except Exception as e:
                    logger.debug("[DirectLoop] Plan verification check skipped: %s", e)

            # Autonomous Verification Gate (Deterministic Multi-Tier Verification Ladder)
            needs_verification = bool(verification_cmd or auto_verify or verification_fn or ladder_verify)
            if needs_verification and verification_attempts < effective_max_retries:
                verification_attempts += 1
                if console:
                    console.print(
                        f"[bold cyan]🔍 [Verification Gate] Running verification (attempt {verification_attempts}/{effective_max_retries})...[/]"
                    )

                claimed_files = _extract_claimed_deliverables(content or "")

                passed, failure_prompt = await _run_verification_checks(
                    verification_fn=verification_fn,
                    verification_cmd=verification_cmd,
                    auto_verify=auto_verify,
                    ladder_verify=ladder_verify,
                    test_target=test_target,
                    check_git=check_git,
                    cwd=workspace_root or (quota_tracker.workspace_root if quota_tracker else None),
                    files_to_check=list(touched_files) if touched_files else None,
                    auto_discover_tests=auto_discover_tests_cfg,
                    task_type="MODIFY" if (touched_files or _is_creation_objective(objective)) else "READ_ONLY",
                    claimed_deliverables=claimed_files if claimed_files else None,
                    timeout=getattr(v_cfg, "test_runner_timeout_seconds", 60) if v_cfg else 60,
                    oscillation_count=consecutive_identical_failures,
                    v_cfg=v_cfg,
                )

                if not passed:
                    err_sig = _compute_error_signature(failure_prompt)
                    is_cyclic = error_signature_history[-8:].count(err_sig) >= 1
                    if error_signature_history and err_sig == error_signature_history[-1]:
                        consecutive_identical_failures += 1
                    elif is_cyclic:
                        consecutive_identical_failures = max(consecutive_identical_failures + 1, 2)
                    else:
                        consecutive_identical_failures = 1
                    error_signature_history.append(err_sig)

                    if run_journal and run_id:
                        try:
                            run_journal.append_event(
                                run_id=run_id,
                                event_type="verification_result",
                                step_index=iteration,
                                payload={
                                    "passed": False,
                                    "attempts": verification_attempts,
                                    "consecutive_identical_failures": consecutive_identical_failures,
                                    "error_sig": err_sig,
                                },
                            )
                        except Exception as j_err:
                            logger.debug("Failed to append verification_result to journal: %s", j_err)

                    if console:
                        console.print(
                            "[bold red]✘ [Verification Gate Failed][/bold red] Injecting failure feedback for self-correction..."
                        )

                    oscillation_note = ""
                    if consecutive_identical_failures >= 2 and "Repeated Failure Detected" not in failure_prompt:
                        oscillation_note = (
                            f"\n\n[Warning: Repeated Failure Detected ({consecutive_identical_failures} consecutive identical failures)]\n"
                            "The same verification error has repeated without resolution.\n"
                            "Do NOT re-apply the exact same change. Step back, re-evaluate assumptions, inspect related dependencies, or adopt an alternative approach."
                        )

                    feedback_msg = (
                        f"{failure_prompt}"
                        f"{oscillation_note}\n\n"
                        f"[Autonomous Self-Healing: Attempt {verification_attempts} of {effective_max_retries}. "
                        "The task cannot be completed until verification passes. Please correct the code.]"
                    )
                    history.append({"role": "user", "content": feedback_msg})
                    continue  # Loop again to allow the model to fix the error!
                else:
                    consecutive_identical_failures = 0
                    if console:
                        console.print("[bold green]✔ [Verification Gate Passed][/bold green] All checks verified.")

                    if run_journal and run_id:
                        try:
                            run_journal.append_event(
                                run_id=run_id,
                                event_type="verification_result",
                                step_index=iteration,
                                payload={
                                    "passed": True,
                                    "attempts": verification_attempts,
                                },
                            )
                        except Exception as j_err:
                            logger.debug("Failed to append verification_result to journal: %s", j_err)

            elif needs_verification and verification_attempts >= effective_max_retries:
                if console:
                    console.print(
                        f"[bold yellow]⚠ [Verification Gate] Maximum verification retries ({effective_max_retries}) exhausted.[/bold yellow]"
                    )
                return _make_exit_dict(
                    "incomplete",
                    reason="verification_failed",
                    extra={"verified": False, "attempts": verification_attempts},
                )

            # No further actions suggested: direct execution has finished.
            if console:
                console.print("\n[bold green][+] Direct In-Process task completed successfully.[/bold green]")
            if output_contract:
                from aja.llm_structured import structured_completion

                transcript = "\n".join(
                    f"{m.get('role', 'user')}: {m.get('content', '')}" for m in history[-12:]
                )
                synthesis_prompt = (
                    f"Objective: {objective}\n\n"
                    f"Execution transcript:\n{transcript}\n\n"
                    "Synthesize the final result. Return ONLY JSON conforming to the schema."
                )
                structured = await structured_completion(
                    gateway,
                    synthesis_prompt,
                    output_contract,
                    system=system_prompt,
                    model=model,
                )
                if hooks.on_synthesis:
                    hooks.on_synthesis(structured)
                return _make_exit_dict("completed", extra={"result": structured, "verified": needs_verification})
            return _make_exit_dict("completed", extra={"verified": needs_verification})

        for cmd in commands:
            if presenter:
                presenter.command(cmd)

            try:
                quota_tracker.record_subprocess_call()
            except SubprocessQuotaExceededError as e:
                logger.warning("[DirectLoop] Subprocess quota exceeded for bash command: %s", e)
                _dispatch_hook(hooks, "on_quota_exceeded", e, quota_tracker.get_attribution_data())
                return _make_exit_dict("quota_exceeded", reason=str(e), error_message=str(e))

            if dry_run:
                from aja.security.command_guard import classify_command

                classification = classify_command(cmd)
                if console:
                    console.print(
                        f"[bold yellow][DRY-RUN AUDIT][/bold yellow] Command: '{cmd}' | "
                        f"Safety: {classification['decision'].upper()} (Risk: {classification['risk_level']})"
                    )
                sim_stdout = f"[DRY-RUN SIMULATION OUTPUT] Successfully simulated command: {cmd}"
                result = {"status": "success", "stdout": sim_stdout, "stderr": "", "code": 0}
            else:
                # This loop always runs on an event loop; the sync executor
                # would block it via thread.join(). Use the async-native path
                # when available, else offload the sync bridge to a thread.
                import asyncio

                execute_async = getattr(executor, "execute_async", None)
                if execute_async is not None:
                    result = await execute_async(cmd)
                else:
                    result = await asyncio.to_thread(executor.execute, cmd)

            if hooks.on_command:
                hooks.on_command(cmd, result)

            if console:
                if result.get("status") == "success":
                    console.print(f"[bold green]✔ Command succeeded with code {result.get('code', 0)}[/bold green]")
                    if result.get("stdout"):
                        from aja.utils.redact import redact_secrets

                        console.print(f"[dim]{redact_secrets(result['stdout'])}[/dim]")
                else:
                    console.print(
                        f"[bold red]✘ Command failed: {result.get('message', 'Unknown failure') or result.get('stderr')}[/bold red]"
                    )

            result_str = (
                f"Command executed: {cmd}\n"
                f"Status: {result.get('status')}\n"
                f"Exit Code: {result.get('code', -1)}\n"
                f"Stdout:\n{result.get('stdout', '')}\n"
                f"Stderr:\n{result.get('stderr', '') or result.get('message', '')}"
            )
            history.append({"role": "user", "content": result_str})

    logger.info("Direct loop hit max_turns (%d) for objective.", max_turns)
    return _make_exit_dict("incomplete", reason="max_turns")
