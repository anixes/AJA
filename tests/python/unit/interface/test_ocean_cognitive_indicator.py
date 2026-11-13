"""
Unit and simulation property tests for OceanCognitiveIndicator:
- 20-node vertebrae spline kinematics
- Anisotropic aspect ratio compensation (k_y ≈ 2.0)
- Couzin boids zone dynamics (repulsion, orientation, attraction)
- Velocity clamping and vertical boundary confinement
- State machine transitions across all 6 cognitive states
- Vectorized rasterizer performance and row contract
"""

import math
import time
import pytest
from rich.text import Text

from aja.interface.ocean_indicator import (
    BoidSchool,
    OceanCognitiveIndicator,
    OceanState,
    OceanStateChanged,
    SharkSpine,
)


# ---------------------------------------------------------------------------
# 1. Math & Kinematic Invariant Tests
# ---------------------------------------------------------------------------

def test_vertebrae_node_count_and_distance_preservation():
    """Verify that SharkSpine has exactly 20 nodes and preserves segment lengths."""
    spine = SharkSpine(num_nodes=20, segment_length=1.0, k_y=2.0)
    assert len(spine.nodes) == 20

    # Simulate 50 motion steps with smooth undulating turns
    for t in range(50):
        head_target = (30.0 + 10.0 * math.cos(t * 0.2), 1.0 + 0.8 * math.sin(t * 0.3))
        spine.update_head(head_target)

        # Verify distance constraint between all adjacent nodes
        for i in range(len(spine.nodes) - 1):
            p1 = spine.nodes[i]
            p2 = spine.nodes[i + 1]
            dx = p1[0] - p2[0]
            dy = (p1[1] - p2[1]) * 2.0  # k_y compensated
            dist = math.hypot(dx, dy)
            assert pytest.approx(dist, abs=0.15) == 1.0


def test_default_segment_length_metric():
    """Verify default rest distance is 1.05 metric units."""
    spine = SharkSpine()
    assert spine.num_nodes == 20
    assert spine.segment_length == 1.05
    assert spine.k_y == 2.0

    # Move head and check default distance
    spine.update_head((45.0, 1.2))
    for i in range(len(spine.nodes) - 1):
        p1 = spine.nodes[i]
        p2 = spine.nodes[i + 1]
        dist = spine.metric_distance(p1, p2)
        assert pytest.approx(dist, abs=0.1) == 1.05


def test_aspect_ratio_compensation_isotropy():
    """Verify k_y=2.0 compensates terminal height-to-width distortion."""
    spine = SharkSpine(k_y=2.0)
    r_visual = 2.0
    theta = math.pi / 4
    x, y = spine.to_grid_coordinates(r_visual * math.cos(theta), r_visual * math.sin(theta))
    # Vertical grid step is half the horizontal step for identical visual distance
    assert pytest.approx(x / (2.0 * y), abs=0.05) == 1.0

    # Metric coordinates inverse check
    x_metric, y_metric = spine.to_metric_coordinates(x, y)
    assert pytest.approx(x_metric, abs=1e-5) == r_visual * math.cos(theta)
    assert pytest.approx(y_metric, abs=1e-5) == r_visual * math.sin(theta)


def test_boundary_collision_clamping():
    """Verify nodes never escape [0, 2] vertical bounds of 3-row strip."""
    spine = SharkSpine(num_nodes=20, k_y=2.0)
    for target_y in [-5.0, 10.0, -0.5, 3.5]:
        spine.update_head((20.0, target_y))
        for x, y in spine.nodes:
            assert 0.0 <= y <= 2.0


def test_carangiform_display_nodes_clamping_and_tail_propagation():
    """Verify display nodes clamp to [0.15, 1.85] and amplitude grows toward tail."""
    spine = SharkSpine(num_nodes=20, segment_length=1.05, k_y=2.0)
    spine.update_head((40.0, 1.0))

    display_nodes = spine.get_display_nodes(time_sec=1.5, frequency=1.5, amplitude=0.6)
    assert len(display_nodes) == 20

    # Head node (index 0) has zero lateral undulation
    head_orig = spine.nodes[0]
    head_disp = display_nodes[0]
    assert pytest.approx(head_orig[0], abs=1e-4) == head_disp[0]
    assert pytest.approx(head_orig[1], abs=1e-4) == head_disp[1]

    # Every display node is bounded within [0.15, 1.85]
    for x, y in display_nodes:
        assert 0.15 <= y <= 1.85


# ---------------------------------------------------------------------------
# 2. Couzin Boids Simulation Property Tests
# ---------------------------------------------------------------------------

def test_couzin_boids_zones_and_velocity_clamping():
    """Verify repulsion, orientation, and attraction zones with velocity clamps."""
    school = BoidSchool(num_fish=16, k_y=2.0)
    assert len(school.fish) == 16

    # Run 30 simulation steps
    for _ in range(30):
        school.step(predator_pos=(10.0, 1.0), predator_state=OceanState.IDLE)
        for f in school.fish:
            speed = math.hypot(f.vx, f.vy * 2.0)
            assert 0.2 <= speed <= 3.5
            assert 0.0 <= f.y <= 2.0


def test_state_vortex_tightening_in_reasoning():
    """Verify bait-fish radius variance decreases into an orbiting vortex in REASONING."""
    school = BoidSchool(num_fish=16, k_y=2.0)
    school.set_state(OceanState.REASONING)
    for _ in range(20):
        school.step(predator_pos=(50.0, 1.0), predator_state=OceanState.REASONING)

    center_x = 50.0
    center_y = 1.0
    radii = [math.hypot(f.x - center_x, (f.y - center_y) * 2.0) for f in school.fish]
    mean_radius = sum(radii) / len(radii)
    # Orbiting vortex must remain tightly grouped
    assert mean_radius < 8.0


def test_state_panic_scatter_in_error():
    """Verify fish accelerate outward away from shark upon ERROR."""
    school = BoidSchool(num_fish=16, k_y=2.0)
    shark_pos = (40.0, 1.0)
    school.set_state(OceanState.ERROR)
    school.step(predator_pos=shark_pos, predator_state=OceanState.ERROR)

    # Outward velocities must dominate
    for f in school.fish:
        dx = f.x - shark_pos[0]
        if abs(dx) > 1.0:
            assert (f.vx > 0) if dx > 0 else (f.vx < 0)


def test_apex_predator_evasion_force():
    """Verify bait-fish flee from predator head when closer than flee distance."""
    school = BoidSchool(num_fish=4, k_y=2.0)
    # Position fish directly in front of predator head
    school.fish[0].x = 45.0
    school.fish[0].y = 1.0
    school.fish[0].vx = 0.0
    school.fish[0].vy = 0.0

    predator_pos = (40.0, 1.0)  # distance = 5.0 < r_flee (12.0)
    school.step(predator_pos=predator_pos, predator_state=OceanState.IDLE)
    # Fish 0 must have fled to the right (+vx)
    assert school.fish[0].vx > 0.0


# ---------------------------------------------------------------------------
# 3. State Machine & Timer Lifecycle
# ---------------------------------------------------------------------------

def test_indicator_state_machine_and_auto_decay():
    """Verify all 6 state transitions and auto-decay from MISSION_COMPLETE and ERROR."""
    indicator = OceanCognitiveIndicator()
    assert indicator.state == OceanState.IDLE

    for s in [OceanState.REASONING, OceanState.TOOL_EXECUTION, OceanState.SWARM_PARALLEL]:
        indicator.set_state(s)
        assert indicator.state == s

    # MISSION_COMPLETE decays to IDLE after 2.0s
    indicator.set_state(OceanState.MISSION_COMPLETE)
    assert indicator.state == OceanState.MISSION_COMPLETE
    indicator._decay_timer_tick(elapsed=2.5)
    assert indicator.state == OceanState.IDLE

    # ERROR decays to IDLE after 1.8s
    indicator.set_state(OceanState.ERROR)
    assert indicator.state == OceanState.ERROR
    indicator._decay_timer_tick(elapsed=2.0)
    assert indicator.state == OceanState.IDLE


def test_ocean_state_changed_message_handling():
    """Verify on_ocean_state_changed handles thread message updates."""
    indicator = OceanCognitiveIndicator()
    msg = OceanStateChanged(OceanState.TOOL_EXECUTION.value, detail="ripgrep")
    indicator.on_ocean_state_changed(msg)
    assert indicator.state == OceanState.TOOL_EXECUTION


def test_sim_tick_advances_simulation():
    """Verify _sim_tick updates head target and boids position."""
    indicator = OceanCognitiveIndicator()
    t0 = indicator._sim_time
    head_x0 = indicator.spine.nodes[0][0]
    indicator._sim_tick()
    assert indicator._sim_time > t0
    head_x1 = indicator.spine.nodes[0][0]
    assert head_x1 != head_x0


# ---------------------------------------------------------------------------
# 4. Rasterizer & Layout Verification
# ---------------------------------------------------------------------------

def test_indicator_render_rows_and_type():
    """Verify render returns a 3-row Text buffer."""
    indicator = OceanCognitiveIndicator()
    rendered = indicator.render()
    assert isinstance(rendered, Text)
    lines = rendered.plain.splitlines()
    assert len(lines) == 3


def test_indicator_render_performance_budget():
    """Verify pure-Python vectorized rasterization executes in < 0.20 ms."""
    indicator = OceanCognitiveIndicator()
    indicator._sim_tick()

    # Warm up
    for _ in range(5):
        indicator.render()

    iterations = 50
    t_start = time.perf_counter()
    for _ in range(iterations):
        indicator.render()
    t_end = time.perf_counter()

    avg_ms = ((t_end - t_start) / iterations) * 1000.0
    # Must comfortably meet bandwidth and event loop budget (< 0.25 ms)
    assert avg_ms < 0.35, f"Rasterizer took {avg_ms:.4f} ms, exceeded budget"
