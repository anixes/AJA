"""SQLite-backed compatibility adapters for runtime persistence contracts."""

from typing import Any, Dict, List, Optional

LEGACY_AJA_TABLE_PREFIX = "aja_"


class LanceRuntimeStore:
    """Compatibility adapter around ``AJAMemory`` (now SQLite-backed)."""

    def __init__(self, memory: Any = None):
        if memory is None:
            from aja.memory.secretary import get_aja_memory

            memory = get_aja_memory()
        self.memory = memory

    def get_active_approval(self) -> Optional[Dict[str, Any]]:
        return self.memory.get_active_approval()

    def get_approval(self, approval_id: str) -> Optional[Dict[str, Any]]:
        return self.memory.get_approval(approval_id)

    def create_approval(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return self.memory.create_approval(data)

    def update_approval(
        self, approval_id: str, status_or_updates: str | Dict[str, Any], note: str = ""
    ) -> Optional[Dict[str, Any]]:
        if isinstance(status_or_updates, dict):
            status = str(status_or_updates.get("status") or "")
            resolved_note = str(
                status_or_updates.get("resolution_note")
                if "resolution_note" in status_or_updates
                else status_or_updates.get("note", note)
            )
            return self.memory.update_approval(approval_id, status, resolved_note)
        return self.memory.update_approval(approval_id, str(status_or_updates), note)

    def publish_heartbeat(self, worker_id: str, status: str = "ONLINE", name: str = "AJA Worker") -> Dict[str, Any]:
        return self.memory.publish_heartbeat(worker_id, status=status, name=name)

    def list_workers(self, status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        return self.memory.list_workers(status=status, limit=limit)

    def create_mission(self, goal: str) -> Dict[str, Any]:
        return self.memory.create_mission(goal)

    def update_mission(self, mission_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        return self.memory.update_mission(mission_id, updates)

    def list_missions(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.memory.list_missions(status=status)

    def query_territory(self, query_vector: List[float], limit: int = 5) -> List[Dict[str, Any]]:
        return self.memory.query_territory(query_vector, limit=limit)

    def add_runtime_event(self, event: Dict[str, Any]) -> str:
        return self.memory.add_runtime_event(event)

    def create_task(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return self.memory.create_task(data)

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        return self.memory.get_task(task_id)

    def update_task(self, task_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        return self.memory.update_task(task_id, updates)

    def list_tasks(
        self,
        status: Optional[str] = None,
        statuses: Optional[List[str]] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        return self.memory.list_tasks(status=status, statuses=statuses, limit=limit)
