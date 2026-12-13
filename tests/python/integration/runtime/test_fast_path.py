import pytest
import asyncio
from unittest.mock import MagicMock, patch, AsyncMock
from aja.goals.goal_engine import GoalEngine, Goal
from aja.gateway.tg_client import TelegramAdapter
from aja.gateway.orchestrator import UnifiedGateway
from aja.runtime.event_bus import EVENTS

def test_safe_read_only_command_detection():
    engine = GoalEngine()
    # Safe commands
    assert engine._is_safe_read_only("dir") is True
    assert engine._is_safe_read_only("ls -la") is True
    assert engine._is_safe_read_only("cat file.txt") is True
    assert engine._is_safe_read_only("type file.py") is True
    assert engine._is_safe_read_only("/run dir") is True
    assert engine._is_safe_read_only("/ls") is True
    assert engine._is_safe_read_only("echo 'hello'") is True
    assert engine._is_safe_read_only("pwd") is True
    assert engine._is_safe_read_only("whoami") is True

    # Unsafe commands / chaining / injection
    assert engine._is_safe_read_only("rm -rf /") is False
    assert engine._is_safe_read_only("dir; rm -rf") is False
    assert engine._is_safe_read_only("ls && cat file") is False
    assert engine._is_safe_read_only("cat file | grep text") is False
    assert engine._is_safe_read_only("echo `whoami`") is False
    assert engine._is_safe_read_only("type file.txt > output.txt") is False

def test_complexity_aware_bypass():
    engine = GoalEngine()
    goal = Goal("dir", 1)
    
    with patch('aja.planning.scorer.estimate_complexity') as mock_estimate:
        mock_estimate.return_value = "LOW"
        plan = engine.expand_goal(goal)
        assert plan is not None
        # Should return _fallback_graph plan nodes
        assert hasattr(plan, "nodes")
        assert len(plan.nodes) > 0

def test_telegram_telemetry_lancedb_events_bypass_dedup():
    async def scenario():
        adapter = TelegramAdapter({"token": "test-token"})
        adapter.is_running = True
        
        # Mock send_message and send_notification
        adapter.send_message = AsyncMock()
        adapter.send_notification = AsyncMock()
        
        # Queue MISSION_RESULT event (via bounded producer, as the bus would)
        adapter._put_telemetry({
            "event_id": "e1",
            "kind": "MISSION_RESULT",
            "target": "m1",
            "status": "SUCCESS",
            "message": "Results of dir",
            "command": "dir",
            "timestamp": "2026-05-21T12:00:00Z"
        })

        # Queue PLAN_CREATED event
        adapter._put_telemetry({
            "event_id": "e2",
            "kind": "PLAN_CREATED",
            "target": "m1",
            "status": "SUCCESS",
            "message": "Plan: node A -> B",
            "command": "",
            "timestamp": "2026-05-21T12:00:01Z"
        })

        # Run a short tail_events cycle via the tracked lifecycle API
        adapter.start_tail("123")
        await asyncio.sleep(0.1)

        # Stop and await tail
        adapter.is_running = False
        adapter._put_telemetry({
            "event_id": "stop",
            "kind": "STOP",
            "target": "stop",
            "status": "INFO",
            "message": "stop",
            "command": "",
            "timestamp": ""
        })
        try:
            await asyncio.wait_for(adapter._tail_tasks["123"], timeout=1.0)
        except Exception:
            pass
        if getattr(adapter, "_dispatcher_task", None):
            adapter._dispatcher_task.cancel()
            
        # Check that send_notification was called with "normal" importance for the non-deduped kinds
        assert adapter.send_notification.call_count >= 2
        
        calls = adapter.send_notification.call_args_list
        kinds_found = []
        for call in calls:
            args, kwargs = call
            if "Results of dir" in args[1]:
                assert kwargs.get("importance") == "normal"
                kinds_found.append("MISSION_RESULT")
            elif "Plan: node A -> B" in args[1]:
                assert kwargs.get("importance") == "normal"
                kinds_found.append("PLAN_CREATED")
                
        assert "MISSION_RESULT" in kinds_found
        assert "PLAN_CREATED" in kinds_found
    asyncio.run(scenario())

def test_intent_router_safe_verbs():
    async def scenario():
        gateway = UnifiedGateway()
        # Test deterministic verbs
        assert await gateway.route_intent("dir") == "MISSION"
        assert await gateway.route_intent("ls") == "MISSION"
        assert await gateway.route_intent("open file.txt") == "MISSION"
        assert await gateway.route_intent("list files") == "MISSION"
        assert await gateway.route_intent("read main.py") == "MISSION"
    asyncio.run(scenario())

def test_llm_gateway_conversation_memory():
    async def scenario():
        from aja.orchestration.gateway import LLMGateway
        
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
            {"role": "user", "content": "how are you?"}
        ]
        
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock()
        mock_client.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(content="mock-response"))]
        )
        
        # LLMGateway uses client_factory abstraction
        with patch("aja.orchestration.gateway.get_async_openai_client", return_value=mock_client):
            gw = LLMGateway(provider="openrouter", api_key="test-key")
            response = await gw.chat(model="test-model", prompt=messages, system="You are helpful")
            
            assert response == "mock-response"
            called_messages = mock_client.chat.completions.create.call_args[1]["messages"]
            assert called_messages[0] == {"role": "system", "content": "You are helpful"}
            assert called_messages[1] == {"role": "user", "content": "hello"}
            assert called_messages[2] == {"role": "assistant", "content": "hi there"}
            assert called_messages[3] == {"role": "user", "content": "how are you?"}
    asyncio.run(scenario())

def test_unified_gateway_chat_history():
    async def scenario():
        from aja.gateway.orchestrator import UnifiedGateway
        gw = UnifiedGateway()
        gw.trajectory_manager = MagicMock()
        gw.trajectory_manager.analyze.return_value = '{"should_compress": false, "compress_start": 0, "compress_end": 0}'
        
        chat_history = [
            {"role": "user", "text": "hello bot"},
            {"role": "assistant", "text": "hello user"}
        ]
        
        with patch('aja.gateway.orchestrator.completion') as mock_completion:
            mock_completion.return_value = "response text"
            
            response = await gw.chat("how are you?", chat_history=chat_history)
            
            assert response == "response text"
            called_prompt = mock_completion.call_args[1]["prompt"]
            assert len(called_prompt) == 3
            assert called_prompt[0] == {"role": "user", "content": "hello bot"}
            assert called_prompt[1] == {"role": "assistant", "content": "hello user"}
            assert called_prompt[2] == {"role": "user", "content": "how are you?"}
    asyncio.run(scenario())

def test_manual_swarm_override_routing():
    async def scenario():
        from aja.gateway.orchestrator import UnifiedGateway
        from aja.gateway.base import MessageEvent, MessageType
        import json
        
        gw = UnifiedGateway()
        # Mock tg_adapter and aja_memory (start_tail is synchronous on TelegramAdapter)
        gw.telegram_adapter = AsyncMock()
        gw.telegram_adapter.send_message = AsyncMock()
        gw.telegram_adapter.start_tail = MagicMock()
        
        gw.aja_memory = MagicMock()
        mock_mission = {"mission_id": "M-TEST1", "goal": "dir"}
        gw.aja_memory.create_mission.return_value = mock_mission
        gw.aja_memory.get_active_workers.return_value = []
        
        # Message starting with /swarm
        event1 = MessageEvent(
            platform="telegram",
            chat_id="123",
            user_id="user1",
            text="/swarm dir",
            message_type=MessageType.TEXT,
            raw_event=None
        )
        
        with patch.object(gw, '_is_telegram_user_authorized', return_value=True):
            await gw.handle_gateway_event(event1)
            
            # Verify it created a mission for "dir" (stripped of /swarm)
            gw.aja_memory.create_mission.assert_called_with("dir")
            
            # Verify it updated the metadata with force_swarm: True
            gw.aja_memory.update_mission.assert_called_with(
                "M-TEST1",
                {"metadata_json": json.dumps({"force_swarm": True})}
            )
    asyncio.run(scenario())

def test_goal_engine_honors_force_swarm():
    from aja.goals.goal_engine import GoalEngine, Goal
    from unittest.mock import patch, MagicMock
    
    engine = GoalEngine()
    goal = Goal("dir", 1)
    
    # 1. Without force_swarm, dir is a safe read-only command
    assert engine._is_safe_read_only(goal.objective) is True
    
    # 2. With force_swarm: True inside metadata
    goal.metadata = {"force_swarm": True}
    
    # Check that expand_goal does NOT bypass to low-complexity low-level graph when force_swarm is True
    with patch('aja.planning.scorer.estimate_complexity') as mock_complexity:
        mock_complexity.return_value = "LOW"
        # We patch planner.decompose so it returns a dummy plan instead of trying to run actual LLM
        mock_plan = MagicMock()
        engine.planner.decompose = MagicMock(return_value=mock_plan)
        
        plan = engine.expand_goal(goal)
        # Should not return the _fallback_graph plan, but instead call decompose
        engine.planner.decompose.assert_called_once()
        assert plan == mock_plan

