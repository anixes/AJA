import logging
import os
import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from aja.security.stripper import CommandStripper

_TRAVERSAL_RE = re.compile(r"\.\.[/\\]")
_WIN_CMD_FLAG_RE = re.compile(r"^/[a-zA-Z]$")
_WIN_DRIVE_RE = re.compile(r"^[a-zA-Z]:[\\/]")


@lru_cache(maxsize=1)
def _resolved_static_sys_prefixes() -> tuple[Path, ...]:
    """Resolve process-static Python prefixes once to avoid repeated Win32 syscalls."""
    raw = (
        sys.executable,
        sys.prefix,
        getattr(sys, "base_prefix", sys.prefix),
        getattr(sys, "exec_prefix", sys.prefix),
    )
    resolved: List[Path] = []
    seen: set[str] = set()
    for p in raw:
        if not p:
            continue
        try:
            norm = os.path.normcase(str(Path(p).resolve()))
        except Exception:
            continue
        if norm not in seen:
            seen.add(norm)
            resolved.append(Path(norm))
    return tuple(resolved)

logger = logging.getLogger(__name__)


DENY_BINARIES = {
    "dd": "Low-level disk writes can irreversibly destroy data.",
    "mkfs": "Filesystem formatting is blocked.",
    "format": "Filesystem formatting is blocked.",
    "diskpart": "Disk partition manipulation is blocked.",
    "bcdedit": "Boot configuration changes are blocked.",
    "fdisk": "Disk partition manipulation is blocked.",
    "parted": "Disk partition manipulation is blocked.",
    "gparted": "Disk partition manipulation is blocked.",
}

ASK_BINARIES = {
    "shutdown": "System shutdown requires confirmation.",
    "reboot": "System restart requires confirmation.",
    "taskkill": "Process termination requires confirmation.",
    "kill": "Process termination requires confirmation.",
    "pkill": "Process termination requires confirmation.",
    "chmod": "Permission changes require confirmation.",
    "chown": "Ownership changes require confirmation.",
    "powershell": "PowerShell execution requires confirmation.",
    "pwsh": "PowerShell execution requires confirmation.",
    "cmd": "cmd.exe execution requires confirmation.",
    "python": "Interpreter execution can run arbitrary code.",
    "python3": "Interpreter execution can run arbitrary code.",
    "node": "Interpreter execution can run arbitrary code.",
    "bash": "Shell execution requires confirmation.",
    "sh": "Shell execution requires confirmation.",
    "zsh": "Shell execution requires confirmation.",
    "rm": "Deletion commands require confirmation.",
    "mv": "Move commands can overwrite data.",
    "git": "Git commands can mutate the workspace.",
    "gh": "GitHub CLI commands can mutate remote state.",
    "npm": "Package manager commands can mutate the workspace.",
    "pnpm": "Package manager commands can mutate the workspace.",
    "yarn": "Package manager commands can mutate the workspace.",
    "curl": "Network downloads require review.",
    "wget": "Network downloads require review.",
}

DENY_PATTERNS = {
    "network-pipe": "Piping network output directly into an interpreter is blocked.",
    "ssh-write": "Writing directly into SSH trust material is blocked.",
    "system-path-write": "Redirecting output into protected system paths is blocked.",
    "command-substitution": "Shell substitution syntax can hide unsafe behavior.",
    "unbalanced-shell-syntax": "Command parsing failed due to invalid shell syntax.",
    "root-deletion": "Root filesystem destructive deletion is strictly blocked.",
    "fork-bomb": "Fork bomb execution is strictly blocked.",
}

ASK_PATTERNS = {
    "protected-path": "The command targets a protected path.",
    "path-traversal": "The command uses parent-directory traversal.",
    "recursive-delete-flag": "The command includes recursive destructive flags.",
}

WINDOWS_DENY_PATTERNS = {
    "format-volume": re.compile(r"\bformat-volume\b|\bformat\b\s+[a-z]:", re.IGNORECASE),
    "registry-write": re.compile(r"\breg(?:\.exe)?\b\s+(?:add|delete|import)\b", re.IGNORECASE),
    "cmd-root-delete": re.compile(
        r"\b(?:del|rmdir|rd|erase)\b(?=.*\s/[sq]\b)(?=.*\s\"?(?:\\\\\?\\)?[a-z]:(?:[\\/]+(?:\*(?:\.\*)?)?|\*(?:\.\*)?)?\"?(?:\s|[&|;)\r\n]|$))",
        re.IGNORECASE,
    ),
}

WINDOWS_ASK_PATTERNS = {
    "remove-item-force-recurse": re.compile(
        r"\bremove-item\b(?=.*(?:^|\s)-(?:recurse|r)\b)(?=.*(?:^|\s)-(?:force|f)\b)",
        re.IGNORECASE,
    ),
    "stop-process-force": re.compile(r"\bstop-process\b.*\b-(?:force|f)\b", re.IGNORECASE),
    "cmd-recursive-delete": re.compile(r"\b(?:del|rmdir|rd)\b.*\s/[sq]\b", re.IGNORECASE),
    "bypass-execution-policy": re.compile(
        r"(?:^|\s)-e(?:p|x|xe|xec|xecu|xecut|xecuti|xecutio|xecution"
        r"|xecutionp|xecutionpo|xecutionpol|xecutionpoli|xecutionpolic|xecutionpolicy)"
        r"(?:\s+|=|:)[\"']?(?:bypass|unrestricted)(?:[\"']|\b)",
        re.IGNORECASE,
    ),
}

WINDOWS_PATTERN_REASONS = {
    "format-volume": "Filesystem formatting is blocked.",
    "registry-write": "Registry writes are blocked.",
    "cmd-root-delete": "Root filesystem destructive deletion is strictly blocked.",
    "remove-item-force-recurse": "Recursive forced PowerShell deletion requires confirmation.",
    "stop-process-force": "Forced process termination requires confirmation.",
    "cmd-recursive-delete": "Recursive cmd deletion requires confirmation.",
    "bypass-execution-policy": "Bypassing PowerShell execution policy requires confirmation.",
}

# Interpreters that can execute inline scripts past via -c/-Command style flags.
# Quoted payloads are invisible to the compound-operator scan (quotes are
# stripped before it runs), so these flags always disqualify the known-safe
# fast path and the inner payload is classified as its own segment(s).
INTERPRETER_ROOTS = {
    "pwsh", "powershell", "bash", "sh", "zsh", "fish",
    "python", "python3", "cmd", "node", "perl", "ruby",
}
INLINE_SCRIPT_FLAGS = {
    "-c", "--command", "-command", "/c", "-encodedcommand", "--encodedcommand",
    "-enc", "-ec", "-e",
}


_PS_COMMAND_FLAG_PREFIXES = {
    "-c", "-co", "-com", "-comm", "-comma", "-comman", "-command",
}


def _is_ps_disallowed_flag(flag: str) -> bool:
    low = flag.lower()
    if low in {"-file", "-f", "-fi", "-fil", "-encodedcommand", "-enc", "-ec", "-e", "-en", "-encod", "-encode", "-encoded", "-encodedc", "-encodedco", "-encodedcom", "-encodedcomm", "-encodedcomma", "-encodedcomman"}:
        return True
    if len(low) >= 2 and low.startswith("-"):
        return "-encodedcommand".startswith(low) or "-file".startswith(low)
    return False


def _is_inline_script_flag_for_root(root: str, flag: str) -> bool:
    low = flag.lower()
    if low in INLINE_SCRIPT_FLAGS:
        return True
    if root in ("powershell", "pwsh"):
        head = low.split(":", 1)[0]
        return head in _PS_COMMAND_FLAG_PREFIXES
    return False


def _has_inline_script_flag(root: str, args: List[str]) -> bool:
    if root not in INTERPRETER_ROOTS:
        return False
    return any(
        _is_inline_script_flag_for_root(root, a)
        or (root in ("powershell", "pwsh") and _is_ps_disallowed_flag(a))
        for a in args
    )


_SENSITIVE_PATH_RE = re.compile(
    r"(?:"
    r"(?:^|[\s\"'/\\=:])\.env(?:\.[A-Za-z0-9_\-]+)*(?=$|[\s\"'/\\;|&)])"
    r"|\benv:"
    r"|%[A-Za-z0-9_]*(?:key|secret|pass(?:word)?|token|cred|auth|dsn)[A-Za-z0-9_]*%"
    r"|\.(?:pem|key|pfx|p12)\b"
    r"|\.(?:ssh)\b"
    r"|\bid_(?:rsa|ed25519|dsa|ecdsa)\b"
    r"|\bcredentials\b"
    r"|\bsecrets?\b"
    r"|\bpwa_vapid\.json\b"
    r"|\btoken(?:s|\b|\.[A-Za-z0-9_\-]+|_)"
    r"|_token\b"
    r"|\bwin\.ini\b"
    r"|[\\/]windows[\\/](?:system32|syswow64|win\.ini)\b"
    r"|[\\/](?:etc|root|proc)[\\/]"
    r"|\bshadow\b|\bpasswd\b|\bsam\b"
    r")",
    re.IGNORECASE,
)


_PS_READONLY_CMDLET_RE = re.compile(
    r"\b(get-childitem|get-content|get-process|where-object|select-object"
    r"|get-wmiobject|get-ciminstance|systeminfo|tasklist|netstat|ping|ipconfig)\b",
    re.IGNORECASE,
)
_PS_DESTRUCTIVE_CMDLET_RE = re.compile(
    r"\b(remove-item|del|erase|rm|rmdir|rd|format|start-process|stop-process|spps"
    r"|invoke-expression|iex|invoke-command|icm|saps|ri|rp|ni|sc|ac|clc|sep"
    r"|invoke-webrequest|iwr|invoke-restmethod|irm|curl|wget"
    r"|set-item|set-alias|new-alias|set-content|add-content|out-file|export-csv"
    r"|new-item|clear-content|taskkill|shutdown|restart-computer"
    r"|remove-itemproperty|set-executionpolicy)\b",
    re.IGNORECASE,
)


def _inner_payload_allows_fast_path(root: str, command: str) -> bool:
    """Decides whether an interpreter's inline-script payload may keep the
    known-safe fast path.

    Statement separators (`;`, `&&`, `||`, `&`, newlines, backticks, `$(`) inside
    the payload are the laundering vector — they disqualify immediately. A single
    read-only pipeline (e.g. `Get-Process | Select-Object -First 5`) stays
    eligible for PowerShell; destructive cmdlets/aliases anywhere disqualify.
    """
    inner = _extract_inline_script(command)
    if inner is None:
        return False
    stripped = inner.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ("\"", "'"):
        stripped = stripped[1:-1]
    if any(op in stripped for op in (";", "&&", "||", "&", "\n", "\r", "`", "$(")):
        return False
    if root in ("powershell", "pwsh"):
        if _SENSITIVE_PATH_RE.search(stripped):
            return False
        return bool(_PS_READONLY_CMDLET_RE.match(stripped.lstrip())) and not bool(
            _PS_DESTRUCTIVE_CMDLET_RE.search(stripped)
        )
    if root == "cmd":
        if "|" in stripped or "<" in stripped or ">" in stripped:
            return False
        if _SENSITIVE_PATH_RE.search(stripped):
            return False
        return bool(re.match(r"^\s*(?:dir|type|echo|where)(?:\s|$)", stripped, re.IGNORECASE))
    # Arbitrary code execution — never fast-path for python/python3.
    # For other shells, pipes/redirection disqualify as well.
    if "|" in stripped or "<" in stripped or ">" in stripped:
        return False
    return root not in ("python", "python3")


def is_known_safe(command: str, root: str, args: List[str]) -> bool:
    # Interpreters with inline scripts (-c/-Command) can hide arbitrary
    # payloads inside quotes, which the operator scan below strips out.
    # The inner payload must be separator-free and read-only to keep the
    # fast path; anything else runs through full classification (and the
    # payload is expanded into its own segments by classify_command).
    if _has_inline_script_flag(root, args) and not _inner_payload_allows_fast_path(root, command):
        return False
    # Chained or compound commands must run through full safety checks
    # and cannot be bypassed via safe roots like 'git' or 'npm'.
    # Remove quoted strings to avoid false positives (e.g. semicolons in commit messages)
    temp = re.sub(r'"[^"]*"|\'[^\']*\'', ' ', command)
    # Any input/output redirection disqualifies the fast-path: redirect targets
    # must be inspected by the full protected-path checks, not skipped.
    if re.search(r"[0-9]*[<>]{1,2}[&0-9]*", temp):
        return False
    temp = re.sub(r"-", " ", temp)
    # Check for compound/chaining operators
    if any(op in temp for op in [';', '&&', '||', '|', '&', '\n', '\r', '`']):
        return False

    if root in {"python", "python3"}:
        return args == ["--version"] or args == ["-V"]
    if root == "npm":
        subcommand = next((a for a in args if not a.startswith("-")), "")
        return subcommand in {"list", "ls"}
    if root == "gh":
        return len(args) >= 2 and args[:2] in (["repo", "view"], ["issue", "list"])
    if root == "git":
        # Strict allowlist: only read-only/local-inspection subcommands.
        # Reject -c / --config-env injection and force flags.
        if any(
            a == "-c"
            or a.startswith("-c")
            or a == "--config-env"
            or a.startswith("--config-env=")
            or a in {"--force", "-f", "--force-with-lease"}
            or a.startswith("--force-with-lease=")
            for a in args
        ):
            return False
        subcommand = next((a for a in args if not a.startswith("-")), "")
        sub_low = subcommand.lower()
        if sub_low not in {
            "status", "log", "diff", "show", "branch", "remote", "fetch", "stash",
        }:
            return False
        sub_idx = args.index(subcommand)
        sub_args = args[sub_idx + 1:]
        sub_args_low = [a.lower() for a in sub_args]
        if sub_low == "branch" and any(
            a in {"-d", "-m", "-c", "--delete", "--move", "--copy"}
            or a.startswith("--delete=")
            or (a.startswith("-") and not a.startswith("--") and any(ch in a[1:] for ch in ("d", "D", "m", "M", "C")))
            for a in sub_args
        ):
            return False
        if sub_low == "stash":
            stash_verb = next((a for a in sub_args_low if not a.startswith("-")), "")
            if stash_verb in {"drop", "clear", "pop", "apply", "branch"}:
                return False
        if sub_low == "remote":
            remote_verb = next((a for a in sub_args_low if not a.startswith("-")), "")
            if remote_verb in {"add", "remove", "rm", "rename", "set-url", "set-head", "set-branches", "prune", "update"}:
                return False
        return True
    if root in {"powershell", "pwsh"}:
        # Read-only inspection cmdlets only. Reject -File / -EncodedCommand (and
        # PowerShell prefix abbreviations like -fi / -ec / -en), sensitive file
        # reads, and require the payload itself to begin with a read-only cmdlet
        # with no destructive cmdlet/alias or subexpression anywhere in it.
        if any(_is_ps_disallowed_flag(a) for a in args):
            return False
        inner = _extract_inline_script(command)
        if inner is not None:
            payload = inner.strip()
        elif args:
            payload = " ".join(a for a in args if not a.startswith("-")).strip()
        else:
            payload = command.strip()
        if len(payload) >= 2 and payload[0] == payload[-1] and payload[0] in ("\"", "'"):
            payload = payload[1:-1].strip()
        if any(op in payload for op in (";", "&&", "||", "&", "\n", "\r", "`", "$(")):
            return False
        if _SENSITIVE_PATH_RE.search(payload):
            return False
        return bool(_PS_READONLY_CMDLET_RE.match(payload)) and not bool(
            _PS_DESTRUCTIVE_CMDLET_RE.search(payload)
        )
    if root == "cmd":
        inner = _extract_inline_script(command)
        if inner is None:
            return False
        payload = inner.strip()
        if len(payload) >= 2 and payload[0] == payload[-1] and payload[0] in ("\"", "'"):
            payload = payload[1:-1].strip()
        if any(op in payload for op in (";", "&&", "||", "&", "|", "<", ">", "\n", "\r", "`")):
            return False
        if _SENSITIVE_PATH_RE.search(payload):
            return False
        return bool(re.match(r"^(?:dir|type|echo|where)(?:\s|$)", payload, re.IGNORECASE))
    if root == "rm":
        # Recursive removes always require confirmation.
        for a in args:
            if a == "--":
                break
            low_flag = a.split("=", 1)[0].lower()
            if low_flag.startswith("--r") and "--recursive".startswith(low_flag):
                return False
            if a.startswith("-") and not a.startswith("--") and "r" in a.lower():
                return False
        # Every non-flag operand must be a strictly relative path rooted in a
        # known-safe directory, with no traversal, absolute prefix, drive letter,
        # globbing, or environment variable expansion.
        safe_targets = {"temp", "tmp", "cache", "node_modules", "dist", "build"}
        operands = [a for a in args if not a.startswith("-")]
        if not operands:
            return False
        for operand in operands:
            if (
                operand.startswith(("/", "\\", "~"))
                or re.match(r"^[a-zA-Z]:", operand)
                or any(ch in operand for ch in ("*", "?", "[", "]", "$", "%"))
            ):
                return False
            raw_parts = [p for p in re.split(r"[/\\]+", operand) if p]
            if not raw_parts or ".." in raw_parts:
                return False
            parts = [p for p in raw_parts if p != "."]
            if not parts or parts[0].lower() not in safe_targets:
                return False
        return True


def split_compound_command(command: str) -> List[str]:
    """
    Splits a shell command by top-level compound operators (&&, ||, ;, |),
    ignoring operators inside single or double quotes.
    """
    segments: List[str] = []
    current: List[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command)

    while i < n:
        char = command[i]

        if escaped:
            current.append(char)
            escaped = False
            i += 1
            continue

        if char == '\\':
            # Do not let a trailing backslash in an unquoted Windows path
            # (e.g. `C:\&echo hi`, `rd /s /q C:\temp\foo\&cmd2`, `C:\|more`)
            # escape a following compound shell separator.
            if (
                not in_single
                and not in_double
                and i + 1 < n
                and command[i + 1] in (";", "|", "&", "\n", "\r")
            ):
                current.append(char)
                i += 1
                continue
            escaped = True
            current.append(char)
            i += 1
            continue

        if char == "'" and not in_double:
            in_single = not in_single
            current.append(char)
            i += 1
            continue

        if char == '"' and not in_single:
            in_double = not in_double
            current.append(char)
            i += 1
            continue

        if not in_single and not in_double:
            if i + 1 < n and command[i:i+2] in ("&&", "||"):
                seg = "".join(current).strip()
                if seg:
                    segments.append(seg)
                current = []
                i += 2
                continue
            elif char in (";", "|", "&") or char in ("\n", "\r"):
                # Newlines are segment separators too: newline-chained
                # commands must never collapse into one segment whose root
                # hides the trailing binaries from classification.
                seg = "".join(current).strip()
                if seg:
                    segments.append(seg)
                current = []
                i += 1
                continue

        current.append(char)
        i += 1

    last_seg = "".join(current).strip()
    if last_seg:
        segments.append(last_seg)

    return segments if segments else [command]


def _classify_single(command: str) -> Dict[str, Any]:
    stripper = CommandStripper(command)
    stripper.strip()
    analysis = stripper.report()
    raw_root = (analysis.get("Root Binary") or "").lower()
    try:
        from pathlib import Path as _Path
        root = _Path(raw_root).name.lower().replace(".exe", "").replace("^", "") if raw_root else ""
    except Exception:
        root = raw_root.replace("^", "")

    args = analysis.get("Argument Tokens", [])
    # Caret-obfuscated executable tokens (e.g. `c^md /c dir`) must never take the known-safe fast path.
    has_caret_obfuscation = "^" in raw_root
    known_safe = False if has_caret_obfuscation else is_known_safe(command, root, args)

    deny_reasons: List[str] = []
    ask_reasons: List[str] = []

    if root in DENY_BINARIES:
        deny_reasons.append(DENY_BINARIES[root])
    elif "." in root and root.split(".")[0] in DENY_BINARIES:
        deny_reasons.append(DENY_BINARIES[root.split(".")[0]])

    for pattern in analysis.get("Dangerous Patterns", []):
        if pattern in DENY_PATTERNS:
            deny_reasons.append(DENY_PATTERNS[pattern])
        elif pattern in ASK_PATTERNS:
            ask_reasons.append(ASK_PATTERNS[pattern])

    for name, pattern in WINDOWS_DENY_PATTERNS.items():
        if pattern.search(command):
            deny_reasons.append(WINDOWS_PATTERN_REASONS[name])

    for name, pattern in WINDOWS_ASK_PATTERNS.items():
        if pattern.search(command):
            ask_reasons.append(WINDOWS_PATTERN_REASONS[name])

    try:
        from aja.config import CONFIG, PROJECT_ROOT
        from aja.workspace.context import get_current_workspace
        
        ctx = get_current_workspace()
        active_root = str(ctx.path.resolve() if ctx else PROJECT_ROOT.resolve())

        if ctx:
            if "allow_out_of_bounds_paths" in ctx.config_overrides:
                allow_oob = bool(ctx.config_overrides["allow_out_of_bounds_paths"])
            else:
                allow_oob = getattr(CONFIG.swarm_settings, "allow_out_of_bounds_paths", False)
        else:
            allow_oob = getattr(CONFIG.swarm_settings, "allow_out_of_bounds_paths", False)

        if not allow_oob:
            if _TRAVERSAL_RE.search(command):
                deny_reasons.append("Path traversal (../) is blocked when out-of-bounds paths are disabled.")

            resolved_prefixes: Optional[List[Path]] = None

            def _get_resolved_prefixes() -> List[Path]:
                nonlocal resolved_prefixes
                if resolved_prefixes is not None:
                    return resolved_prefixes
                prefixes: List[Path] = []
                seen_prefixes: set[str] = set()

                def _add_prefix(prefix: str) -> None:
                    if not prefix:
                        return
                    try:
                        norm = os.path.normcase(str(Path(prefix).resolve()))
                    except Exception:
                        return
                    if norm not in seen_prefixes:
                        seen_prefixes.add(norm)
                        prefixes.append(Path(norm))

                _add_prefix(active_root)
                for base_p in _resolved_static_sys_prefixes():
                    norm = str(base_p)
                    if norm not in seen_prefixes:
                        seen_prefixes.add(norm)
                        prefixes.append(base_p)
                if not ctx:
                    _add_prefix(str(PROJECT_ROOT))
                resolved_prefixes = prefixes
                return prefixes

            def _is_within_any_prefix(path_str: str) -> bool:
                try:
                    cand = Path(os.path.normcase(str(Path(path_str).resolve())))
                except Exception:
                    return False
                return any(cand == base or cand.is_relative_to(base) for base in _get_resolved_prefixes())

            for token in args:
                # Ignore Windows cmd switch flags like /c, /s, /q
                if (os.name == "nt" or root.lower() in ("cmd", "cmd.exe")) and _WIN_CMD_FLAG_RE.match(token):
                    continue

                candidates = [token]
                if token.startswith("-") and "=" in token:
                    candidates.append(token.split("=", 1)[1])

                oob_found = False
                for cand in candidates:
                    if not cand:
                        continue
                    is_unc = cand.startswith("\\\\") or cand.startswith("//")
                    is_abs = (
                        is_unc
                        or _WIN_DRIVE_RE.match(cand)
                        or (cand.startswith("/") and not cand.startswith("/dev/"))
                    )
                    if is_abs:
                        is_safe = (not is_unc) and _is_within_any_prefix(cand)
                        if not is_safe:
                            ask_reasons.append("Absolute paths outside the workspace root are flagged when out-of-bounds paths are disabled.")
                            oob_found = True
                            break
                if oob_found:
                    break
    except Exception as e:
        # Fail closed: if the workspace boundary cannot be verified, deny.
        logger.warning("Workspace boundary check failed; failing closed: %s", e)
        deny_reasons.append("Workspace boundary verification failed; command denied for safety.")


    if analysis.get("Blocked Env Vars"):
        deny_reasons.append(
            "Blocked environment variables detected: "
            + ", ".join(analysis.get("Blocked Env Vars", {}).keys())
            + ". Please execute the command directly without inline environment variable prefixes (e.g., 'pytest' or 'python -m pytest')."
        )

    if root in ASK_BINARIES and not known_safe:
        ask_reasons.append(ASK_BINARIES[root])

    if _has_inline_script_flag(root, args) and not known_safe:
        ask_reasons.append(
            "Interpreter invoked with an inline script flag (-c/-Command); "
            "quoted payloads bypass operator scanning and require confirmation."
        )

    if analysis.get("Operators") and not known_safe:
        ask_reasons.append("Compound shell operators require explicit confirmation.")

    if deny_reasons:
        decision = "deny"
        level = "CRITICAL"
        reasons = list(dict.fromkeys(deny_reasons))
    elif ask_reasons:
        decision = "ask"
        level = "HIGH" if root in {"shutdown", "reboot", "taskkill"} or any("Recursive" in r for r in ask_reasons) else "MEDIUM"
        reasons = list(dict.fromkeys(ask_reasons))
    else:
        decision = "allow"
        level = "LOW"
        reasons = []

    return {
        "decision": decision,
        "level": level,
        "risk_level": level,
        "root": root,
        "root_binary": root,
        "args": args,
        "needs_analysis": decision != "allow",
        "reasons": reasons,
        "analysis": analysis,
        "stripper_report": analysis,
        "known_safe": known_safe,
    }


def _inline_script_info(segment: str) -> Optional[tuple]:
    """Returns (root, raw_inner_payload) when the segment is an interpreter
    invocation with an inline-script flag; else None."""
    import shlex

    try:
        tokens = shlex.split(segment, posix=False)
    except ValueError:
        return None
    if not tokens:
        return None
    import posixpath
    root = posixpath.basename(tokens[0].replace("\\", "/")).replace(".exe", "").replace("^", "").lower()
    if root not in INTERPRETER_ROOTS:
        return None
    for i, tok in enumerate(tokens[1:], start=1):
        if _is_inline_script_flag_for_root(root, tok):
            if root in ("powershell", "pwsh") and ":" in tok:
                _, _, inline = tok.partition(":")
                rest = ([inline] if inline else []) + tokens[i + 1:]
                return (root, " ".join(rest) if rest else None)
            rest = tokens[i + 1:]
            return (root, " ".join(rest) if rest else None)
    return None


def _extract_inline_script(segment: str) -> Optional[str]:
    info = _inline_script_info(segment)
    return info[1] if info else None


def _expand_inline_scripts(segments: List[str]) -> List[str]:
    """Expands SUSPICIOUS interpreter payloads into classifiable segments.

    Escalation-only: when the inner payload qualifies for the fast path
    (separator-free, read-only), no expansion happens — the outer segment's
    own classification governs. When it does not qualify (chaining
    operators, destructive cmdlets, arbitrary code), the inner payload is
    appended as segments so its content produces explicit deny/ask reasons.
    """
    expanded: List[str] = []
    for seg in segments:
        expanded.append(seg)
        info = _inline_script_info(seg)
        if not info or not info[1]:
            continue
        root, inner = info
        if _inner_payload_allows_fast_path(root, seg):
            continue
        stripped = inner.strip()
        if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ("\"", "'"):
            stripped = stripped[1:-1]
        if stripped.strip():
            expanded.extend(split_compound_command(stripped.strip()))
    return expanded


def classify_command(command: str) -> Dict[str, Any]:
    segments = _expand_inline_scripts(split_compound_command(command))

    if len(segments) <= 1:
        res = _classify_single(command)
    else:
        # Check global dangerous patterns across entire raw command first
        stripper = CommandStripper(command)
        stripper.strip()
        analysis = stripper.report()
        global_deny: List[str] = []
        for pattern in analysis.get("Dangerous Patterns", []):
            if pattern in DENY_PATTERNS:
                global_deny.append(DENY_PATTERNS[pattern])

        all_deny_reasons: List[str] = list(global_deny)
        all_ask_reasons: List[str] = []
        all_known_safe = True
        segment_results = []

        for seg in segments:
            sub_res = _classify_single(seg)
            segment_results.append(sub_res)
            if not sub_res.get("known_safe", False):
                all_known_safe = False
            if sub_res["decision"] == "deny":
                all_deny_reasons.extend(sub_res["reasons"])
            elif sub_res["decision"] == "ask":
                all_ask_reasons.extend(sub_res["reasons"])

        if all_deny_reasons:
            decision = "deny"
            level = "CRITICAL"
            reasons = list(dict.fromkeys(all_deny_reasons))
        elif all_ask_reasons or not all_known_safe:
            decision = "ask"
            # Mirror _classify_single's escalation: destructive/recursive
            # payloads and high-risk roots are HIGH even in compound chains.
            high_risk = any(
                "Recursive" in r or "shutdown" in r.lower() or "reboot" in r.lower()
                or "taskkill" in r.lower()
                for r in all_ask_reasons
            ) or any(
                s.get("root") in {"shutdown", "reboot", "taskkill"}
                for s in segment_results
            )
            level = "HIGH" if high_risk else "MEDIUM"
            if not all_ask_reasons and not all_known_safe:
                all_ask_reasons.append("Compound shell chain contains unverified sub-commands.")
            reasons = list(dict.fromkeys(all_ask_reasons))
        else:
            decision = "allow"
            level = "LOW"
            reasons = []

        res = {
            "decision": decision,
            "level": level,
            "risk_level": level,
            "root": segment_results[0]["root"] if segment_results else "",
            "root_binary": segment_results[0]["root_binary"] if segment_results else "",
            "args": [arg for s in segment_results for arg in s.get("args", [])],
            "needs_analysis": decision != "allow",
            "reasons": reasons,
            "analysis": analysis,
            "stripper_report": analysis,
            "compound_segments": [s["root"] for s in segment_results],
        }

    try:
        from aja.observability.telemetry import log_security_event
        log_security_event(command, res)
    except Exception as e:
        logger.debug("Telemetry log failed during command audit: %s", e)

    return res


def command_allowed(command: str) -> bool:
    return classify_command(command)["decision"] != "deny"


def validate_activity(activity: Any) -> Dict[str, Any]:
    """
    Validate an Activity before execution.
    Non-shell activities always pass. Shell activities run through classify_command.
    """
    from aja.orchestration.activity_rt import ActivityType
    if activity.activity_type != ActivityType.SHELL:
        return {"decision": "allow", "reasons": []}
    cmd = activity.args.get("cmd", "")
    return classify_command(cmd)

