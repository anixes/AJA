"""
CI Forensics Probe - Full Failure Context Collection
Run with: python scripts/forensics_probe.py
"""
import sys
import os
import asyncio
import importlib
import importlib.metadata as meta
import subprocess
import traceback

results = {}

def section(title):
    print(f"\n{'='*60}")
    print(f"  {title}")
    print(f"{'='*60}")

# ─── SECTION 1: Environment ──────────────────────────────────────
section("1. PYTHON ENVIRONMENT")
print(f"Python version: {sys.version}")
print(f"Executable:     {sys.executable}")
print(f"Platform:       {sys.platform}")
print(f"os.name:        {os.name}")

# ─── SECTION 2: Core Imports ────────────────────────────────────
section("2. CORE PACKAGE IMPORTS")

for mod in ["aja", "aja.main", "aja.config", "aja.llm",
            "aja.runtime.sandbox", "aja.runtime.execution.manager",
            "aja.runtime.execution.contracts",
            "aja.runtime.execution.governance",
            "aja.runtime.handover",
            "aja.capabilities.terminal",
            "aja.orchestration.tools.executor",
            "aja.memory.manager",
            "aja.utils.diagnostics"]:
    try:
        importlib.import_module(mod)
        print(f"  OK  {mod}")
    except Exception as e:
        print(f"  FAIL {mod}: {e}")

# ─── SECTION 3: Entry Points ────────────────────────────────────
section("3. ENTRY POINTS AUDIT")
try:
    eps = list(meta.entry_points(group="console_scripts"))
    aja_eps = [ep for ep in eps if "aja" in ep.name]
    print(f"  console_scripts: {[ep.name for ep in aja_eps]}")
except Exception as e:
    print(f"  console_scripts FAIL: {e}")

try:
    eps = list(meta.entry_points(group="aja.model_providers"))
    print(f"  aja.model_providers: {[ep.name for ep in eps]}")
    declared = ["google", "openai", "openrouter", "llama_cpp", "copilot"]
    missing = [p for p in declared if p not in [ep.name for ep in eps]]
    if missing:
        print(f"  MISSING FROM WHEEL: {missing}")
except Exception as e:
    print(f"  aja.model_providers FAIL: {e}")

# ─── SECTION 5: Sandbox + ExecutionManager ───────────────────────
section("5. SANDBOX EXECUTION SMOKE TEST")

async def test_execution():
    from aja.runtime.execution.manager import ExecutionManager
    from aja.runtime.execution.contracts import ExecutionRequest
    mgr = ExecutionManager()
    req = ExecutionRequest(
        command=f'"{sys.executable}" -c "print(\'exec_ok\')"',
        shell=True,
        timeout=15.0,
    )
    res = await mgr.run(req)
    return res

try:
    res = asyncio.run(test_execution())
    if res.success:
        print(f"  ExecutionManager: PASS (stdout={res.stdout.strip()!r})")
    else:
        print(f"  ExecutionManager: FAIL state={res.state} error={res.error!r}")
        print(f"    exit_code={res.exit_code}, stdout={res.stdout!r}")
except Exception as e:
    print(f"  ExecutionManager: EXCEPTION: {e}")
    traceback.print_exc()

# ─── SECTION 6: ToolExecutor ────────────────────────────────────
section("6. TOOL EXECUTOR SMOKE TEST")
try:
    from aja.orchestration.tools.executor import ToolExecutor
    te = ToolExecutor()

    # Block test
    blocked = te.execute("mkfs /dev/sda")
    if blocked.get("status") == "error" and "blocked" in blocked.get("message", "").lower():
        print(f"  Block test: PASS")
    else:
        print(f"  Block test: FAIL - got {blocked}")

    # Allow test
    allowed = te.execute(f'"{sys.executable}" -c "print(\'tool_ok\')"')
    if allowed.get("status") == "success" and "tool_ok" in allowed.get("stdout", ""):
        print(f"  Allow test: PASS")
    else:
        print(f"  Allow test: FAIL - got {allowed}")
except Exception as e:
    print(f"  ToolExecutor FAIL: {e}")
    traceback.print_exc()

# ─── SECTION 7: TerminalExec capability ─────────────────────────
section("7. TERMINAL EXEC CAPABILITY")
try:
    from aja.capabilities.terminal import TerminalExec
    from aja.runtime import sandbox
    sandbox._DOCKER_AVAILABLE = False  # Force local
    r = TerminalExec().execute({"cmd": f'"{sys.executable}" -c "print(\'cap_ok\')"', "timeout": 15})
    if r.success:
        print(f"  TerminalExec: PASS mode={r.output.get('mode')} stdout={r.output.get('stdout', '').strip()!r}")
    else:
        print(f"  TerminalExec: FAIL success={r.success} output={r.output}")
except Exception as e:
    print(f"  TerminalExec FAIL: {e}")
    traceback.print_exc()

# ─── SECTION 8: PTY execution ───────────────────────────────────
section("8. PTY EXECUTION CROSS-PLATFORM")
async def test_pty():
    from aja.runtime.execution.manager import ExecutionManager
    from aja.runtime.execution.contracts import ExecutionRequest
    mgr = ExecutionManager()
    req = ExecutionRequest(
        command=f'"{sys.executable}" -c "print(\'pty_ok\')"',
        shell=True,
        use_pty=True,
        timeout=15.0,
    )
    return await mgr.run(req)

try:
    res = asyncio.run(test_pty())
    if res.success:
        print(f"  PTY test: PASS stdout={res.stdout.strip()!r}")
    else:
        print(f"  PTY test: FAIL state={res.state} error={res.error!r} exit_code={res.exit_code}")
        print(f"    stdout={res.stdout!r}")
except Exception as e:
    print(f"  PTY test: EXCEPTION: {e}")
    traceback.print_exc()

# ─── SECTION 9: pywinpty availability ───────────────────────────
section("9. PYWINPTY / PTY AVAILABILITY")
if os.name == "nt":
    try:
        import pywinpty
        print(f"  pywinpty: AVAILABLE version={getattr(pywinpty, '__version__', 'unknown')}")
    except ImportError:
        print(f"  pywinpty: NOT INSTALLED (pty-win extra not installed)")
else:
    print(f"  Platform is POSIX - pywinpty not applicable")

# ─── SECTION 10: Universal wheel contents ───────────────────────
section("10. WHEEL CONTENTS CHECK")
import glob
wheels = glob.glob("dist/*.whl")
if not wheels:
    print("  No wheels found in dist/")
else:
    for whl in wheels:
        print(f"  Wheel: {whl}")
        try:
            import zipfile
            with zipfile.ZipFile(whl) as zf:
                names = zf.namelist()
                binaries = [n for n in names if n.endswith((".pyd", ".so"))]
                py_src = [n for n in names if n.startswith("aja/") and n.endswith(".py")]
                print(f"    binary extensions: {binaries}")
                print(f"    Python source files: {len(py_src)} (first 5: {py_src[:5]})")
                # Check for aja.model_providers entry point in METADATA
                dist_info = [n for n in names if n.endswith("METADATA")]
                if dist_info:
                    content = zf.read(dist_info[0]).decode("utf-8", errors="replace")
                    if "aja.model_providers" in content:
                        print(f"    Entry points in wheel METADATA: FOUND aja.model_providers")
                    else:
                        print(f"    Entry points in wheel METADATA: aja.model_providers NOT FOUND")
                entry_points = [n for n in names if n.endswith("entry_points.txt")]
                if entry_points:
                    ep_content = zf.read(entry_points[0]).decode("utf-8", errors="replace")
                    print(f"    entry_points.txt:\n{ep_content}")
        except Exception as e:
            print(f"    ERROR reading wheel: {e}")

# ─── SECTION 11: Wheel naming check ─────────────────────────────
section("11. WHEEL NAME CHECK")
wheels = glob.glob("dist/*.whl")
for whl in wheels:
    base = os.path.basename(whl)
    if base.startswith("aja-") and base.endswith("-py3-none-any.whl"):
        print(f"  OK: Universal wheel {base!r}")
    else:
        print(f"  NOTE: Unexpected wheel name {base!r}")

# ─── SECTION 12: LanceDB / Memory Manager ───────────────────────
section("12. LANCEDB MEMORY MANAGER")
try:
    from aja.memory.manager import get_memory_manager, list_tables_defensive
    mgr = get_memory_manager()
    tables = list_tables_defensive(mgr.db)
    print(f"  LanceDB connected. Tables: {tables}")
    expected = {"core_tasks", "core_tool_executions", "core_plans", "core_triggers"}
    missing = expected - set(tables)
    if missing:
        print(f"  MISSING TABLES: {missing}")
    else:
        print(f"  All expected tables present")
except Exception as e:
    print(f"  LanceDB FAIL: {e}")

# ─── SECTION 13: Replay / Rehydrator ────────────────────────────
section("13. REPLAY SYSTEM CHECK")
try:
    from aja.runtime.execution.rehydrator import EventRehydrator, JournalCorruptionError
    from aja.runtime.event_schema import REDUCERS
    print(f"  EventRehydrator: importable OK")
    print(f"  REDUCERS registered: {list(REDUCERS.keys())[:5]}... ({len(REDUCERS)} total)")
except Exception as e:
    print(f"  Replay FAIL: {e}")
    traceback.print_exc()

# ─── SECTION 14: CI Workflow Analysis ───────────────────────────
section("14. CI WORKFLOW STRUCTURAL ISSUES (STATIC ANALYSIS)")

issues = []

issues.append({
    "severity": "MEDIUM",
    "component": "Dockerfile.dev",
    "issue": "Dockerfile.dev doesn't copy source or install aja automatically. "
             "Relies on volume mount at /workspace and running aja-bootstrap.sh."
})

issues.append({
    "severity": "MEDIUM",
    "component": "ci.yml test_runtime / aja doctor --ci",
    "issue": "aja doctor --ci is run before pytest. The doctor checks Gemini API key and Telegram token. "
             "If these are not set as CI secrets, doctor may emit warnings or exit non-zero "
             "depending on --ci flag behavior. GEMINI_API_KEY was previously hard-coded (now removed), "
             "but if diagnostics.py returns False for any check and --ci flag makes it fatal, "
             "this will block all subsequent tests."
})

issues.append({
    "severity": "MEDIUM",
    "component": "Windows CREATE_NO_WINDOW fix",
    "issue": "The recent fix sets creationflags=subprocess.CREATE_NO_WINDOW on Windows in both "
             "manager.py and transport.py. However, this was the EXACT flag previously removed to "
             "fix a RecursionError. The RecursionError may return on Python 3.12 CI runner. "
             "The actual root cause was CREATE_NEW_PROCESS_GROUP, not CREATE_NO_WINDOW - these are different."
})

issues.append({
    "severity": "LOW",
    "component": "config.py",
    "issue": "find_project_root() references platformdirs BEFORE importing it (line 34 uses it, "
             "import is on line 37). This works due to Python's module-level execution order "
             "since platformdirs is imported at module load before find_project_root is called, "
             "but it's fragile and confusing."
})

for i, issue in enumerate(issues):
    print(f"\n  [{issue['severity']}] {issue['component']}")
    print(f"  {issue['issue']}")

print(f"\n\nTotal issues found: {len(issues)}")
print(f"  CRITICAL: {sum(1 for i in issues if i['severity']=='CRITICAL')}")
print(f"  HIGH:     {sum(1 for i in issues if i['severity']=='HIGH')}")
print(f"  MEDIUM:   {sum(1 for i in issues if i['severity']=='MEDIUM')}")
print(f"  LOW:      {sum(1 for i in issues if i['severity']=='LOW')}")
