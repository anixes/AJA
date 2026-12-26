import sys
import os
from pathlib import Path
from typing import Optional, Any
from aja.gateway.client_factory import PLACEHOLDER_API_KEY
from aja.utils.health_check import run_health_check
from aja.orchestration.gateway import LLMGateway
from aja.llm import run_async_synchronously
from aja.core.exceptions import ExecutionFailedError

class SelfHealer:
    """
    Automated code repair component using LLM diagnostic reasoning.
    Never uses simulated hardcoded typo replacements.
    """

    def __init__(
        self,
        ai_key: Optional[str] = None,
        provider: str = "nvidia",
        model: str = "llama-3",
        gateway: Optional[Any] = None,
    ):
        self.key = ai_key if ai_key is not None else os.getenv("AI_KEY", PLACEHOLDER_API_KEY)
        self.provider = provider
        self.model = model
        self.gateway = gateway

    def heal(self, code: str, error_log: str = "") -> str:
        """
        Diagnoses and repairs code using LLM reasoning.
        Raises ExecutionFailedError if running in placeholder/unconfigured mode.
        """
        if not self.key or self.key in (PLACEHOLDER_API_KEY, "dummy"):
            raise ExecutionFailedError(
                "Self-healer requires a valid LLM key (AI_KEY). Dummy mode cannot safely heal code.",
                component="SelfHealer",
            )

        prompt = f"""
        You are the Agent Self-Healing Agent. 
        A production file is crashing.
        
        CODE:
        {code}
        
        ERROR LOG:
        {error_log}
        
        TASK: Fix the bug. Return ONLY the full corrected code for the file. 
        No explanations, no markdown backticks.
        """

        if self.gateway:
            res = self.gateway.chat(self.model, prompt)
            return run_async_synchronously(res) if hasattr(res, "__await__") or hasattr(res, "cr_running") else res

        gw = LLMGateway(self.provider, self.key)
        return run_async_synchronously(gw.chat(self.model, prompt))


# Module defaults
PROVIDER = "nvidia"
KEY = os.getenv("AI_KEY", PLACEHOLDER_API_KEY)
MODEL = "llama-3"

def heal_system(territory: str = ".", healer: Optional[SelfHealer] = None, extensions: Optional[tuple[str, ...]] = None) -> None:
    # 1. DETECT (Scoping to territory)
    print(f"[-] Territory Scan: {territory}")

    if healer is None:
        healer = SelfHealer(ai_key=KEY, provider=PROVIDER, model=MODEL)

    if extensions is None:
        raw_ext = (os.getenv("AJA_SELF_HEAL_EXTENSIONS") or "").strip()
        extensions = tuple(e.strip() for e in raw_ext.split(",") if e.strip()) if raw_ext else ("*.py", "*.ts")

    if os.path.isdir(territory):
        files = [f for pattern in extensions for f in Path(territory).glob(pattern)]
    else:
        files = [Path(territory)]

    for file_path in files:
        healthy, error_log = run_health_check(str(file_path))
        if healthy:
            continue

        print(f"\n--- INITIATING SELF-HEAL PROTOCOL FOR {file_path.name} ---")

        # 2. DIAGNOSE
        code = file_path.read_text(encoding="utf-8")
        print(f"[AI] Calling AI to diagnose and repair {file_path.name}...")

        fixed_code = healer.heal(code, error_log=error_log)

        if not fixed_code:
            print("[!] AI returned no fix (provider failure). Skipping write; escalating to operator.")
            return

        # 3. REPAIR
        print("[FS] Applying repairs to filesystem...")
        file_path.write_text(fixed_code, encoding="utf-8")

        # 4. VERIFY
        print("\n[V] RE-RUNNING HEALTH CHECK...")
        healthy_after, new_log = run_health_check(str(file_path))

        if healthy_after:
            print("\n[+] HEALING SUCCESSFUL! System is back online.")
        else:
            print("\n[!] Healing failed. Escalating to operator.")

        return

    print("\n[-] Territory scan complete. No further issues found.")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "."
    heal_system(target)
