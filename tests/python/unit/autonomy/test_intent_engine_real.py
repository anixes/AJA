import pytest
from unittest.mock import MagicMock
from aja.autonomy.intent_engine import IntentEngine, Intent
from aja.core.exceptions import CapabilityUnavailableError

def test_intent_engine_executes_real_goal_via_execute_goal():
    mock_goal_engine = MagicMock()
    mock_goal_engine.add_goal.return_value = "goal-456"
    mock_goal_engine.execute_goal.return_value = {"success": True, "output": "Real execution finished"}

    mock_exp = MagicMock()
    mock_fail = MagicMock()

    engine = IntentEngine(
        goal_engine_instance=mock_goal_engine,
        experience_store_instance=mock_exp,
        failure_memory_instance=mock_fail,
    )
    intent = Intent(objective="Generate test coverage report", category="testing")
    res = engine.execute(intent)

    mock_goal_engine.execute_goal.assert_called_once_with("goal-456")
    assert res["success"] is True
    assert res["output"] == "Real execution finished"
    mock_exp.save.assert_called_once()

def test_intent_engine_raises_capability_unavailable_if_no_execute():
    # Object without execute_goal or execute
    mock_goal_engine = MagicMock(spec=["add_goal"])
    mock_goal_engine.add_goal.return_value = "goal-789"

    engine = IntentEngine(goal_engine_instance=mock_goal_engine)
    intent = Intent(objective="Run autonomous task", category="testing")

    with pytest.raises(CapabilityUnavailableError, match="Goal engine does not implement execute_goal"):
        engine.execute(intent)

def test_intent_engine_records_failure_when_execution_fails():
    mock_goal_engine = MagicMock()
    mock_goal_engine.add_goal.return_value = "goal-fail"
    mock_goal_engine.execute_goal.return_value = {"success": False, "error": "simulated execution failure"}

    mock_exp = MagicMock()
    mock_fail = MagicMock()

    engine = IntentEngine(
        goal_engine_instance=mock_goal_engine,
        experience_store_instance=mock_exp,
        failure_memory_instance=mock_fail,
    )
    intent = Intent(objective="Failed task", category="testing")
    res = engine.execute(intent)

    assert res["success"] is False
    assert engine.intent_failures["Failed task"] == 1
    mock_fail.update.assert_called_once()
