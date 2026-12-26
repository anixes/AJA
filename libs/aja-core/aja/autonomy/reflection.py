import json
import logging
from pathlib import Path
from typing import Dict, Any, List
from aja.config import PROJECT_ROOT, DATA_DIR
from aja.llm import get_gateway
from aja.skills.skill_store import SkillStore

logger = logging.getLogger("agent.autonomy.reflection")

class ReflectionEngine:
    """
    Advanced Reflective Skill Synthesis.
    Analyzes completed tasks to extract reusable skills.
    """
    def __init__(self):
        self.gateway = get_gateway()
        self.skill_store = SkillStore()
        self.baton_dir = DATA_DIR / "batons"

    def _resolve_arrow_ref(self, arrow_ref: str) -> Path:
        ref_path = Path(arrow_ref)
        if not ref_path.is_absolute():
            ref_path = self.baton_dir / ref_path
        return ref_path.resolve()

    def _load_baton(self, baton_path: Path) -> Dict[str, Any] | None:
        """Load baton payload from a .json pointer (resolving Arrow v2) or raw .arrow file."""
        from aja.runtime.baton_state import BatonCorruptionError, read_baton

        baton_dir_resolved = self.baton_dir.resolve()

        if baton_path.suffix == ".arrow":
            state_obj = read_baton(baton_path, mmap=False)
            state = state_obj.to_state()
            state_meta = state.get("metadata") or {}
            return {
                "task": state.get("objective") or state_meta.get("task", "Unknown Task"),
                "worker_stdout": state_meta.get("worker_stdout", ""),
                "history": state.get("history", []),
                "status": state_meta.get("status", ""),
                "reflected": bool(state_meta.get("reflected", False)),
            }

        with open(baton_path, "r", encoding="utf-8") as f:
            meta = json.load(f)

        arrow_ref = meta.get("arrow_ref")
        if arrow_ref:
            arrow_path = self._resolve_arrow_ref(arrow_ref)
            try:
                arrow_path.relative_to(baton_dir_resolved)
            except ValueError:
                logger.error("Rejected baton %s: arrow_ref %s escapes baton directory", baton_path.name, arrow_path)
                return None
            if not arrow_path.exists():
                logger.warning("Baton pointer %s references missing file %s", baton_path.name, arrow_path)
                return None
            try:
                state_obj = read_baton(arrow_path, mmap=False)
            except BatonCorruptionError as exc:
                logger.error("Failed to read Arrow baton %s: %s", arrow_path.name, exc)
                return None
            state = state_obj.to_state()
            state_meta = state.get("metadata") or {}
            return {
                **meta,
                "task": state.get("objective") or state_meta.get("task") or meta.get("task", "Unknown Task"),
                "worker_stdout": state_meta.get("worker_stdout") or meta.get("worker_stdout", ""),
                "history": state.get("history") or meta.get("history", []),
                "status": meta.get("status") or state_meta.get("status", ""),
                "reflected": bool(meta.get("reflected") or state_meta.get("reflected")),
            }

        return meta

    async def reflect_on_completed_tasks(self):
        """Scan baton directory and synthesize skills from successful runs."""
        if not self.baton_dir.exists():
            return

        logger.info("Starting reflective skill synthesis...")
        seen_arrows: set[Path] = set()
        for baton_path in self.baton_dir.glob("*.json"):
            try:
                with open(baton_path, "r", encoding="utf-8") as f:
                    raw_meta = json.load(f)
                if raw_meta.get("arrow_ref"):
                    seen_arrows.add(self._resolve_arrow_ref(raw_meta["arrow_ref"]))
                baton = self._load_baton(baton_path)
                if baton and baton.get("status") == "completed" and not baton.get("reflected"):
                    await self._synthesize_skill(baton)
                    # Mark as reflected on the JSON pointer (never mutate immutable .arrow IPC files)
                    raw_meta["reflected"] = True
                    with open(baton_path, "w", encoding="utf-8") as f:
                        json.dump(raw_meta, f, indent=2)
            except Exception as e:
                logger.error(f"Failed to reflect on {baton_path.name}: {e}")

        for arrow_path in self.baton_dir.glob("*.arrow"):
            if arrow_path.resolve() in seen_arrows:
                continue
            pointer_path = arrow_path.with_suffix(".json")
            if pointer_path.exists():
                continue
            try:
                baton = self._load_baton(arrow_path)
                if baton and baton.get("status") == "completed" and not baton.get("reflected"):
                    await self._synthesize_skill(baton)
                    pointer_meta = {
                        "arrow_ref": str(arrow_path.resolve()),
                        "status": baton.get("status"),
                        "reflected": True,
                    }
                    with open(pointer_path, "w", encoding="utf-8") as f:
                        json.dump(pointer_meta, f, indent=2)
            except Exception as e:
                logger.error(f"Failed to reflect on {arrow_path.name}: {e}")

    async def _synthesize_skill(self, baton: Dict[str, Any]):
        """Use LLM to extract a reusable skill from a task outcome."""
        objective = baton.get("task", "Unknown Task")
        output = baton.get("worker_stdout", "")
        history = baton.get("history", [])
        
        prompt = f"""
        Objective: {objective}
        Outcome: {output}
        Process History: {json.dumps(history)}

        Analyze this task. If it represents a reusable pattern, extract it as a Skill.
        A Skill should be a sequence of tool calls or a generalized strategy.

        Example Skill Extraction:
        {{
          "is_reusable": true,
          "name": "disk-cleanup",
          "description": "Finds and deletes large temporary files in a target directory.",
          "input_pattern": "cleanup.*temp|remove.*large.*files",
          "tool_sequence": ["ls -R", "du -h", "rm"],
          "risk_level": "MEDIUM"
        }}

        Return ONLY a JSON object in this format:
        {{
          "is_reusable": true,
          "name": "concise-name",
          "description": "what this skill does",
          "input_pattern": "keywords or regex that trigger this skill",
          "tool_sequence": ["list", "of", "tools"],
          "risk_level": "LOW | MEDIUM | HIGH"
        }}
        If it's not a reusable pattern, return {{"is_reusable": false}}.
        """

        response_str = await self.gateway.chat(
            prompt=prompt,
            system="You are the Agent Reflection Engine. Your goal is to build a high-quality skill library."
        )
        if not response_str:
            logger.warning("Reflection gateway returned no output; skipping skill synthesis.")
            return

        try:
            # Robust JSON extraction from markdown or raw text
            import re
            json_match = re.search(r"\{.*\}", response_str, re.DOTALL)
            if json_match:
                response_str = json_match.group(0)
            
            data = json.loads(response_str)
            if data.get("is_reusable"):
                logger.info(f"Synthesized new skill: {data['name']}")
                self.skill_store.save_skill({
                    "name": data["name"],
                    "description": data["description"],
                    "input_pattern": data["input_pattern"],
                    "tool_sequence": data["tool_sequence"],
                    "risk_level": data["risk_level"],
                    "tags": ["synthetic", "reflective"],
                    "metadata": {"source_baton": objective}
                })
        except Exception as e:
            logger.error(f"Failed to synthesize skill: {e}")

    async def consolidate_skills(self):
        """
        Recursive Reflection: Review existing skills and merge redundant ones.
        """
        skills = self.skill_store.list_skills()
        if len(skills) < 2:
            return

        logger.info("Starting recursive skill consolidation...")
        
        # We group skills by name similarity or overlap and ask LLM to merge
        # For now, we'll just batch them all and ask for a cleanup
        skills_summary = "\n".join([f"- {s['name']}: {s['description']}" for s in skills])
        
        prompt = f"""
        Here is the current Skill Library for Agent:
        {skills_summary}

        Identify any redundant or overlapping skills. 
        If two skills can be merged into a more general one, suggest the merger.
        Return ONLY a list of actions in JSON:
        {{
          "merges": [
            {{ "source": "skill-a", "target": "skill-b", "new_definition": {{ ... }} }}
          ],
          "deletions": ["skill-name"]
        }}
        """

        response_str = await self.gateway.chat(
            prompt=prompt,
            system="You are the Agent Consolidation Engine. Keep the library efficient and clean."
        )
        if not response_str:
            logger.warning("Consolidation gateway returned no output; skipping.")
            return

        try:
            # Simple cleaning for now
            if "```json" in response_str:
                response_str = response_str.split("```json")[1].split("```")[0]
            data = json.loads(response_str)
            
            for merge in data.get("merges", []):
                source_name = merge.get("source")
                target_name = merge.get("target")
                new_def = merge.get("new_definition")
                
                if not source_name or not target_name or not new_def:
                    continue

                logger.info(f"Merging {source_name} into {target_name}")
                
                # Find skills in current list
                source_skill = next((s for s in skills if s["name"] == source_name), None)
                target_skill = next((s for s in skills if s["name"] == target_name), None)
                
                if target_skill:
                    self.skill_store.update_skill(target_skill["skill_id"], new_def)
                    if source_skill:
                        self.skill_store.delete_skill(source_skill["skill_id"])
            
            for deletion in data.get("deletions", []):
                logger.info(f"Deleting redundant skill: {deletion}")
                skill_to_del = next((s for s in skills if s["name"] == deletion), None)
                if skill_to_del:
                    self.skill_store.delete_skill(skill_to_del["skill_id"])
        except Exception as e:
            logger.error(f"Consolidation failed: {e}")

async def run_reflection():
    engine = ReflectionEngine()
    await engine.reflect_on_completed_tasks()
    # Consolidate every 5 tasks or so
    await engine.consolidate_skills()

if __name__ == "__main__":
    import asyncio
    asyncio.run(run_reflection())
