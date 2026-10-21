#!/usr/bin/env python3
"""
tools/triad_codegen.py - Token-Saving Code Generation via Qwen & GLM (Triad).

Enables delegating large code generation, scaffolding, and test authoring
to free Constellation Gateway models (Qwen-2.5 and GLM-5.3), preserving
primary IDE quota tokens while automating syntax validation and test execution.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

try:
    from triad.client import query_model_with_retry
    from triad.config import resolve_config
    from openai import AsyncOpenAI
except ImportError:
    print(
        "Error: triad or openai package not found in current environment.\n"
        "Please run using the project virtual environment (e.g. .\\venv\\Scripts\\python.exe).",
        file=sys.stderr,
    )
    sys.exit(1)


MODEL_ALIASES = {
    "qwen": "constellation/qwen3-8-flash-free",
    "glm": "constellation/glm-5-3-flash-free",
    "qwen3": "constellation/qwen3-8-flash-free",
    "glm5": "constellation/glm-5-3-flash-free",
}


def clean_code_block(raw_text: str) -> str:
    """Extract code from markdown code fences if present; otherwise return cleaned text."""
    if not raw_text:
        return ""

    # Strip thinking/reasoning XML tags (e.g. <think>...</think>)
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()

    # Match closed markdown code fences: ```lang\n ... \n```
    pattern = r"```(?:python|py|toml|json|yaml|yml)?\s*\r?\n(.*?)\r?\n```"
    matches = re.findall(pattern, cleaned, re.DOTALL)
    if matches:
        return max(matches, key=len).strip() + "\n"

    # Match unclosed or EOF-terminated code fences: ```lang\n ... (EOF or trailing ```)
    open_pattern = r"```(?:python|py|toml|json|yaml|yml)?\s*\r?\n(.*)"
    open_match = re.search(open_pattern, cleaned, re.DOTALL)
    if open_match:
        content = open_match.group(1)
        # Strip trailing backticks if any
        content = re.sub(r"\r?\n```\s*$", "", content)
        content = re.sub(r"```\s*$", "", content)
        return content.strip() + "\n"

    # Strip leading markdown or accidental backticks from start of text
    lines = cleaned.splitlines()
    while lines and lines[0].strip().startswith("```"):
        lines.pop(0)
    while lines and lines[-1].strip().startswith("```"):
        lines.pop()

    return "\n".join(lines).strip() + "\n"


def validate_syntax(code: str, file_path: Path) -> Tuple[bool, Optional[str]]:
    """Validate syntax if the file is Python."""
    if file_path.suffix == ".py":
        try:
            ast.parse(code, filename=str(file_path))
            return True, None
        except SyntaxError as e:
            return False, f"SyntaxError in generated code at line {e.lineno}: {e.msg}"
    return True, None


async def generate_code(
    client: AsyncOpenAI,
    model_name: str,
    task_description: str,
    target_path: Path,
    context_text: str,
    extra_instructions: str = "",
) -> Tuple[bool, str, Optional[str]]:
    """Query Qwen or GLM to generate file implementation."""
    system_prompt = (
        "You are an expert software engineer writing clean, production-grade code for the AJA project.\n"
        "Rules:\n"
        "1. Output ONLY the complete, ready-to-save file contents.\n"
        "2. Do NOT truncate, use ellipsis ('...'), or leave placeholder comments.\n"
        "3. Include proper type hints, comprehensive docstrings, and robust error handling.\n"
        "4. Wrap the output code in standard markdown code fences (```python ... ``` or appropriate language)."
    )

    user_prompt = f"### Task\n{task_description}\n\n"
    user_prompt += f"### Target File Path\n`{target_path.as_posix()}`\n\n"

    if extra_instructions:
        user_prompt += f"### Special Instructions\n{extra_instructions}\n\n"

    if target_path.exists():
        try:
            existing = target_path.read_text(encoding="utf-8")
            if len(existing) < 15_000:
                user_prompt += f"### Current File Contents\n```\n{existing}\n```\n\n"
        except Exception:
            pass

    if context_text:
        user_prompt += f"### Background Context & Specifications\n{context_text}\n\n"

    user_prompt += "Produce the complete, updated file content now."

    ok, content, reasoning, final_text, err = await query_model_with_retry(
        client=client,
        model=model_name,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        max_tokens=6000,
        temperature=0.1,
    )

    if not ok:
        return False, "", err

    code = clean_code_block(final_text)
    return True, code, None


async def heal_code(
    client: AsyncOpenAI,
    model_name: str,
    target_path: Path,
    current_code: str,
    error_message: str,
) -> Tuple[bool, str, Optional[str]]:
    """Ask model to self-heal code when syntax validation or tests fail."""
    system_prompt = (
        "You are an expert debugger fixing code errors. Output ONLY the fixed file contents "
        "enclosed in markdown code blocks. Do not explain."
    )
    user_prompt = (
        f"The following code for `{target_path.name}` produced an error:\n\n"
        f"### Error Details\n```\n{error_message}\n```\n\n"
        f"### Current Code\n```\n{current_code}\n```\n\n"
        "Fix the issue and output the complete, corrected code file."
    )

    ok, content, reasoning, final_text, err = await query_model_with_retry(
        client=client,
        model=model_name,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        max_tokens=6000,
        temperature=0.1,
    )
    if not ok:
        return False, "", err
    return True, clean_code_block(final_text), None


def run_validation_command(cmd: str, cwd: Path) -> Tuple[bool, str]:
    """Execute a validation command (e.g. pytest)."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            shell=True,
            capture_output=True,
            text=True,
            timeout=180,
        )
        output = proc.stdout + "\n" + proc.stderr
        return (proc.returncode == 0), output.strip()
    except subprocess.TimeoutExpired:
        return False, "Validation command timed out after 180s."
    except Exception as e:
        return False, f"Failed to run validation command: {e}"


async def main_async() -> int:
    parser = argparse.ArgumentParser(
        description="Generate code files using Qwen/GLM to save primary IDE quota tokens."
    )
    parser.add_argument(
        "--model",
        choices=["qwen", "glm", "both"],
        default="qwen",
        help="Model to use for code generation (default: qwen).",
    )
    parser.add_argument(
        "--task",
        required=True,
        help="Task description or path to a markdown file with requirements.",
    )
    parser.add_argument(
        "--target",
        required=True,
        type=Path,
        help="Path to target file to create or overwrite.",
    )
    parser.add_argument(
        "--context-files",
        nargs="*",
        default=[],
        help="Optional paths to files containing reference implementations or specifications.",
    )
    parser.add_argument(
        "--instructions",
        default="",
        help="Additional instructions or constraints for the model.",
    )
    parser.add_argument(
        "--validate-cmd",
        default="",
        help="Optional shell command to run to validate generated code (e.g. 'pytest tests/...').",
    )
    parser.add_argument(
        "--max-healing-attempts",
        type=int,
        default=2,
        help="Number of automated healing rounds if validation fails (default: 2).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print generated code to stdout without writing to target file.",
    )

    args = parser.parse_args()

    # Resolve Triad configuration
    cfg = resolve_config()
    if not cfg.api_key:
        print("Error: No API key resolved. Ensure ~/.triad/config.env has TRIAD_API_KEY.", file=sys.stderr)
        return 1

    client = AsyncOpenAI(api_key=cfg.api_key, base_url=cfg.gateway_url)

    # Determine model
    model_key = args.model
    if model_key == "both":
        model_name = MODEL_ALIASES["qwen"]
    else:
        model_name = MODEL_ALIASES.get(model_key, cfg.models[0] if cfg.models else MODEL_ALIASES["qwen"])

    # Load task description
    task_desc = args.task
    task_path = Path(task_desc)
    if task_path.exists() and task_path.is_file():
        task_desc = task_path.read_text(encoding="utf-8")

    # Load context files
    context_chunks = []
    for ctx_path_str in args.context_files:
        ctx_p = Path(ctx_path_str)
        if ctx_p.exists() and ctx_p.is_file():
            content = ctx_p.read_text(encoding="utf-8")
            context_chunks.append(f"File `{ctx_p.as_posix()}`:\n```\n{content}\n```")
    context_text = "\n\n".join(context_chunks)

    target_path = args.target.resolve()
    print(f"[*] Requesting code generation from {model_name}...")
    print(f"[*] Target: {target_path.as_posix()}")

    ok, code, err = await generate_code(
        client=client,
        model_name=model_name,
        task_description=task_desc,
        target_path=target_path,
        context_text=context_text,
        extra_instructions=args.instructions,
    )

    if not ok:
        print(f"[!] Generation failed: {err}", file=sys.stderr)
        return 1

    # Check syntax
    valid_syntax, syntax_err = validate_syntax(code, target_path)
    if not valid_syntax:
        print(f"[!] Syntax validation failed: {syntax_err}")
        if args.max_healing_attempts > 0:
            print("[*] Initiating self-healing round with model...")
            healed_ok, healed_code, heal_err = await heal_code(
                client, model_name, target_path, code, syntax_err or "Syntax error"
            )
            if healed_ok:
                code = healed_code
                valid_syntax, syntax_err = validate_syntax(code, target_path)

    if not valid_syntax:
        print(f"[!] Code syntax remains invalid after healing: {syntax_err}", file=sys.stderr)
        return 1

    if args.dry_run:
        print("\n--- GENERATED CODE (DRY RUN) ---")
        print(code)
        return 0

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(code, encoding="utf-8")
    print(f"[+] Successfully wrote {len(code.splitlines())} lines to {target_path.as_posix()}")

    # Run validation command if provided
    if args.validate_cmd:
        print(f"[*] Running validation: {args.validate_cmd}")
        passed, val_output = run_validation_command(args.validate_cmd, Path.cwd())
        healing_attempts = 0

        while not passed and healing_attempts < args.max_healing_attempts:
            healing_attempts += 1
            print(f"[!] Validation failed. Attempting self-healing round {healing_attempts}/{args.max_healing_attempts}...")
            healed_ok, healed_code, heal_err = await heal_code(
                client, model_name, target_path, code, val_output
            )
            if not healed_ok:
                print(f"[!] Self-healing query failed: {heal_err}")
                break

            code = healed_code
            target_path.write_text(code, encoding="utf-8")
            passed, val_output = run_validation_command(args.validate_cmd, Path.cwd())

        if passed:
            print("[+] Validation PASSED successfully!")
        else:
            print(f"[!] Validation FAILED after {healing_attempts} healing attempts:\n{val_output}", file=sys.stderr)
            return 1

    return 0


def main():
    sys.exit(asyncio.run(main_async()))


if __name__ == "__main__":
    main()
