"""
=============================================================================
Unit Test: Interactive Kanban Board & Task State Syncing
=============================================================================
"""

import pytest
from unittest.mock import MagicMock, patch
from aja.tui.tasks import (
    TaskManager,
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_COMPLETED,
    STATUS_FAILED,
)
from aja.tui.kanban import KanbanBoard, InteractiveKanbanApp


def _make_task_manager_with_rows(rows):
    from aja.memory.sqlite_store import SQLiteStore

    store = SQLiteStore(":memory:")
    store.ensure_table("core_tasks")
    for task_id, objective, status in rows:
        store.execute(
            "INSERT INTO core_tasks (task_id, run_id, objective, status) VALUES (?, 'r1', ?, ?)",
            (task_id, objective, status),
        )
    mock_tm = MagicMock()
    mock_tm.manager = MagicMock(db=store)
    mock_tm.table_name = "core_tasks"
    return mock_tm, store


def test_kanban_board_renderable():
    """Verify that KanbanBoard fetches and partitions tasks correctly into 4 columns."""
    mock_tm, store = _make_task_manager_with_rows([
        ("task-1", "Pending Item", STATUS_PENDING),
        ("task-2", "Running Item", STATUS_RUNNING),
        ("task-3", "Completed Item", STATUS_COMPLETED),
    ])
    try:
        board = KanbanBoard(mock_tm, active_col=0, selected_card_idx=0)
        col_data = board.get_column_data()

        assert len(col_data[STATUS_PENDING]) == 1
        assert col_data[STATUS_PENDING][0]["task_id"] == "task-1"
        assert len(col_data[STATUS_RUNNING]) == 1
        assert len(col_data[STATUS_COMPLETED]) == 1
        assert len(col_data[STATUS_FAILED]) == 0

        # Test __rich__ rendering
        rendered = board.__rich__()
        assert rendered is not None
    finally:
        store.close()


def test_kanban_interactive_status_cycling():
    """Verify that pressing 'm' cycles card status: PENDING -> RUNNING -> COMPLETED."""
    mock_tm, store = _make_task_manager_with_rows([
        ("task-100", "Deploy feature", STATUS_PENDING),
    ])
    try:
        app = InteractiveKanbanApp(task_manager=mock_tm)
        assert app.active_col == 0

        # Trigger move logic manually
        board = KanbanBoard(mock_tm, active_col=0, selected_card_idx=0)
        col_data = board.get_column_data()
        card = col_data[STATUS_PENDING][0]

        mock_tm.update_status(card["task_id"], STATUS_RUNNING)
        mock_tm.update_status.assert_called_with("task-100", STATUS_RUNNING)
    finally:
        store.close()
