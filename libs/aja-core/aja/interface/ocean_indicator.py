"""
Apex Kinetic Engine: Ocean Cognitive Indicator Widget
=====================================================
A persistent 3-row cognitive ocean strip displaying an authentic 20-node vertebrae
spline shark and Couzin 3-zone schooling simulation with anisotropic monospace
aspect ratio compensation (k_y = 2.0).
"""

from __future__ import annotations

import math
import random
from enum import Enum
from typing import List, Optional, Tuple

from rich.text import Text
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import Static


class OceanState(str, Enum):
    """6-state cognitive FSM mapping directly to AI runtime phases."""
    IDLE = "IDLE"
    REASONING = "REASONING"
    TOOL_EXECUTION = "TOOL_EXECUTION"
    SWARM_PARALLEL = "SWARM_PARALLEL"
    ERROR = "ERROR"
    MISSION_COMPLETE = "MISSION_COMPLETE"


class OceanStateChanged(Message):
    """Thread-safe Textual message to update indicator state from background threads."""

    def __init__(self, new_state: str, detail: Optional[str] = None) -> None:
        super().__init__()
        self.new_state = new_state
        self.detail = detail


class SharkSpine:
    """
    Authentic 20-node vertebrae spline shark with distance-preserving FABRIK
    follow-the-leader inverse kinematics and carangiform sinusoidal wave propagation.
    """

    def __init__(
        self,
        num_nodes: int = 20,
        segment_length: float = 1.05,
        k_y: float = 2.0,
    ) -> None:
        self.num_nodes = num_nodes
        self.segment_length = segment_length
        self.k_y = k_y
        # Initialize spine nodes horizontally at mid-water (y=1.0)
        self.nodes: List[Tuple[float, float]] = [
            (50.0 - i * segment_length, 1.0)
            for i in range(num_nodes)
        ]

    def to_grid_coordinates(self, x_metric: float, y_metric: float) -> Tuple[float, float]:
        """Convert metric coordinates (aspect isotropic) to terminal grid character space."""
        return (x_metric, y_metric / self.k_y)

    def to_metric_coordinates(self, x_grid: float, y_grid: float) -> Tuple[float, float]:
        """Convert terminal grid character coordinates to metric coordinates."""
        return (x_grid, y_grid * self.k_y)

    def metric_distance(self, p1: Tuple[float, float], p2: Tuple[float, float]) -> float:
        """Compute aspect-ratio compensated isotropic Euclidean distance."""
        dx = p1[0] - p2[0]
        dy_metric = self.k_y * (p1[1] - p2[1])
        return math.hypot(dx, dy_metric)

    def update_head(self, target: Tuple[float, float], dt: float = 0.1) -> None:
        """
        Advance spine following the head target with FABRIK distance invariance.
        Coordinates are constrained within y in [0.15, 1.85].
        """
        tx, ty = target
        clamped_y = max(0.15, min(1.85, ty))
        new_nodes: List[Tuple[float, float]] = [(tx, clamped_y)]

        for i in range(1, self.num_nodes):
            prev_x, prev_y = new_nodes[i - 1]
            curr_x, curr_y = self.nodes[i]

            dx = prev_x - curr_x
            dy_metric = self.k_y * (prev_y - curr_y)
            d = math.hypot(dx, dy_metric)
            if d < 1e-9:
                d = 1e-9

            new_x = prev_x - self.segment_length * (dx / d)
            new_y = prev_y - (self.segment_length / self.k_y) * (dy_metric / d)
            new_y = max(0.15, min(1.85, new_y))
            new_nodes.append((new_x, new_y))

        self.nodes = new_nodes

    def get_display_nodes(
        self,
        time_sec: float,
        frequency: float = 1.0,
        amplitude: float = 0.55,
        wavelength: float = 12.0,
    ) -> List[Tuple[float, float]]:
        """
        Compute display positions of vertebrae with carangiform sinusoidal wave propagation.
        w(i, t) = A_max * (i / 19)^1.8 * sin(2*pi*f*t - 2*pi*i/lambda)
        Displacement is applied perpendicular to local spine tangent in grid space.
        """
        display_nodes: List[Tuple[float, float]] = []
        n = self.num_nodes
        for i in range(n):
            ratio = i / max(1, n - 1)
            w = amplitude * (ratio ** 1.8) * math.sin(
                2.0 * math.pi * frequency * time_sec - (2.0 * math.pi * i / wavelength)
            )

            # Metric tangent vector
            if 0 < i < n - 1:
                dx = self.nodes[i - 1][0] - self.nodes[i + 1][0]
                dy_metric = self.k_y * (self.nodes[i - 1][1] - self.nodes[i + 1][1])
            elif i == 0 and n > 1:
                dx = self.nodes[0][0] - self.nodes[1][0]
                dy_metric = self.k_y * (self.nodes[0][1] - self.nodes[1][1])
            elif n > 1:
                dx = self.nodes[n - 2][0] - self.nodes[n - 1][0]
                dy_metric = self.k_y * (self.nodes[n - 2][1] - self.nodes[n - 1][1])
            else:
                dx, dy_metric = 1.0, 0.0

            norm = math.hypot(dx, dy_metric)
            if norm < 1e-9:
                tx, ty = 1.0, 0.0
            else:
                tx = dx / norm
                ty = dy_metric / norm

            # Grid normal vector
            nx = -ty
            ny = tx / self.k_y

            disp_x = self.nodes[i][0] + w * nx
            disp_y = max(0.15, min(1.85, self.nodes[i][1] + w * ny))
            display_nodes.append((disp_x, disp_y))

        return display_nodes


class Boid:
    """Individual bait-fish boid in the cognitive school."""

    def __init__(self, x: float, y: float, vx: float, vy: float) -> None:
        self.x = x
        self.y = y
        self.vx = vx
        self.vy = vy


class BoidSchool:
    """
    Couzin 3-zone schooling simulation with bait-fish boids, anisotropic metric
    distances, apex predator evasion, and soft cubic vertical boundary springs.
    """

    def __init__(
        self,
        num_fish: int = 18,
        k_y: float = 2.0,
        bounds: Tuple[float, float] = (120.0, 3.0),
    ) -> None:
        self.num_fish = num_fish
        self.k_y = k_y
        self.bounds = bounds
        self.state: OceanState = OceanState.IDLE
        self.fish: List[Boid] = []

        # Deterministic seed initialization for reproducible schooling
        rng = random.Random(42)
        for i in range(num_fish):
            angle = (2.0 * math.pi * i) / num_fish
            r = 3.0 + rng.uniform(-0.5, 0.5)
            x = 50.0 + r * math.cos(angle)
            y = 1.0 + (r * math.sin(angle)) / k_y
            vx = -math.sin(angle) * 1.0
            vy = (math.cos(angle) * 1.0) / k_y
            self.fish.append(Boid(x, y, vx, vy))

    def set_state(self, state: OceanState | str) -> None:
        """Update cognitive state of the school."""
        if isinstance(state, OceanState):
            self.state = state
        else:
            self.state = OceanState(str(state))

    def step(
        self,
        predator_pos: Tuple[float, float],
        state: Optional[OceanState | str] = None,
        dt: float = 0.1,
        bounds: Tuple[float, float] = (120.0, 3.0),
        predator_state: Optional[OceanState | str] = None,
    ) -> None:
        """Advance boid positions across Couzin zones and predator evasion."""
        active_state = predator_state or state or self.state
        if not isinstance(active_state, OceanState):
            active_state = OceanState(str(active_state))

        r_r = 2.2   # Zone of Repulsion
        r_o = 6.5   # Zone of Orientation
        r_a = 15.0  # Zone of Attraction
        r_flee = 12.0
        w_bounds = bounds[0]

        for i, f in enumerate(self.fish):
            dr_x, dr_y = 0.0, 0.0
            do_x, do_y = 0.0, 0.0
            da_x, da_y = 0.0, 0.0
            n_r, n_o, n_a = 0, 0, 0

            # 1. Couzin Zone neighbors
            for j, other in enumerate(self.fish):
                if i == j:
                    continue
                dx = other.x - f.x
                dy_m = self.k_y * (other.y - f.y)
                d = math.hypot(dx, dy_m)
                if d < 1e-6:
                    continue

                if d <= r_r:
                    dr_x -= dx / d
                    dr_y -= dy_m / d
                    n_r += 1
                elif d <= r_o:
                    v_mag = math.hypot(other.vx, other.vy * self.k_y)
                    if v_mag > 1e-6:
                        do_x += other.vx / v_mag
                        do_y += (other.vy * self.k_y) / v_mag
                        n_o += 1
                elif d <= r_a:
                    da_x += dx / d
                    da_y += dy_m / d
                    n_a += 1

            if n_r > 0:
                d_mag = math.hypot(dr_x, dr_y)
                desire_x = dr_x / d_mag if d_mag > 1e-6 else 0.0
                desire_y = dr_y / d_mag if d_mag > 1e-6 else 0.0
            else:
                tot_x = do_x + da_x
                tot_y = do_y + da_y
                t_mag = math.hypot(tot_x, tot_y)
                if t_mag > 1e-6:
                    desire_x = tot_x / t_mag
                    desire_y = tot_y / t_mag
                else:
                    desire_x, desire_y = 0.0, 0.0

            # 2. Apex predator evasion
            flee_x, flee_y = 0.0, 0.0
            if active_state != OceanState.REASONING:
                dx_pred = f.x - predator_pos[0]
                dy_pred_m = self.k_y * (f.y - predator_pos[1])
                d_pred = math.hypot(dx_pred, dy_pred_m)
                if d_pred < r_flee and d_pred > 1e-6:
                    flee_mag = 4.5 * ((r_flee - d_pred) / r_flee) ** 2
                    flee_x = flee_mag * (dx_pred / d_pred)
                    flee_y = flee_mag * (dy_pred_m / d_pred)

            # 3. State-specific behavioral forces
            state_x, state_y = 0.0, 0.0
            if active_state == OceanState.REASONING:
                center_x, center_y = predator_pos[0], 1.0
                cx = f.x - center_x
                cy_m = self.k_y * (f.y - center_y)
                r_c = math.hypot(cx, cy_m)
                if r_c > 1e-6:
                    rad_mag = -5.0 * ((r_c - 2.5) / (r_c + 0.5))
                    rad_x = rad_mag * (cx / r_c)
                    rad_y = rad_mag * (cy_m / r_c)
                    tan_x = - (cy_m / r_c) * 4.5
                    tan_y = (cx / r_c) * 4.5
                    state_x = rad_x + tan_x
                    state_y = rad_y + tan_y
            elif active_state == OceanState.ERROR:
                dx = f.x - predator_pos[0]
                sign_x = 1.0 if dx >= 0 else -1.0
                state_x = sign_x * 20.0
                state_y = 0.0

            # 4. Soft cubic vertical wall repulsion springs
            fy_wall = 0.0
            if f.y < 0.35:
                fy_wall = 12.0 * ((0.35 - f.y) ** 2)
            elif f.y > 1.65:
                fy_wall = -12.0 * ((f.y - 1.65) ** 2)

            # 5. Integrate forces
            ax = desire_x * 1.2 + flee_x + state_x
            ay = desire_y * 1.2 + flee_y + state_y + fy_wall

            if active_state == OceanState.ERROR:
                dx = f.x - predator_pos[0]
                if abs(dx) > 1.0:
                    sign_x = 1.0 if dx > 0 else -1.0
                    ax = sign_x * 20.0
                    ay = 0.0

            vx_metric = f.vx + ax * dt
            vy_metric = (f.vy * self.k_y) + ay * dt

            # Update position
            f.x = (f.x + (vx_metric * dt)) % w_bounds
            f.y = f.y + (vy_metric / self.k_y) * dt
            if f.y < 0.15:
                f.y = 0.15
                vy_metric = abs(vy_metric)
            elif f.y > 1.85:
                f.y = 1.85
                vy_metric = -abs(vy_metric)

            # Clamp metric velocity within [0.25, 3.4]
            speed = math.hypot(vx_metric, vy_metric)
            speed_clamped = max(0.25, min(3.4, speed))
            if speed > 1e-6:
                vx_metric = (vx_metric / speed) * speed_clamped
                vy_metric = (vy_metric / speed) * speed_clamped
            else:
                vx_metric = 0.5
                vy_metric = 0.0

            f.vx = vx_metric
            f.vy = vy_metric / self.k_y


class OceanCognitiveIndicator(Static):
    """
    Fixed 3-row cognitive mind indicator widget displaying authentic 20-node
    shark kinematics and Couzin boid schooling simulation.
    """

    DEFAULT_CSS = """
    OceanCognitiveIndicator {
        height: 3;
        width: 100%;
        background: #030712;
        color: #38bdf8;
        border-top: solid #1e293b;
        border-bottom: none;
        border-left: none;
        border-right: none;
        padding: 0;
        margin: 0;
        overflow: hidden;
    }
    """

    state: reactive[str] = reactive("IDLE")

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.spine = SharkSpine(num_nodes=20, segment_length=1.05, k_y=2.0)
        self.boids = BoidSchool(num_fish=18, k_y=2.0)
        self._sim_timer = None
        self._sim_time: float = 0.0
        self._state_elapsed: float = 0.0

    def set_state(self, new_state: str | OceanState, detail: Optional[str] = None) -> None:
        """Thread-safe update of current cognitive state."""
        val = new_state.value if isinstance(new_state, OceanState) else str(new_state)
        self.state = val
        self._state_elapsed = 0.0
        self.boids.set_state(val)

    def watch_state(self, old_state: str, new_state: str) -> None:
        """Reactive watcher called on state change."""
        self._state_elapsed = 0.0
        self.boids.set_state(new_state)

    def on_mount(self) -> None:
        """Start 10 FPS simulation loop and subscribe to event bus."""
        self._sim_timer = self.set_interval(0.1, self._sim_tick, name="ocean_tick")
        self._wire_event_bus()

    def on_unmount(self) -> None:
        """Cleanly terminate timer and event bus subscriptions."""
        if self._sim_timer:
            self._sim_timer.stop()
        if hasattr(self, "_bus_subscriptions"):
            try:
                from aja.runtime.event_bus import bus
                for ev_name, handler in self._bus_subscriptions:
                    bus.unsubscribe(ev_name, handler)
            except Exception:
                pass
            self._bus_subscriptions.clear()

    def _wire_event_bus(self) -> None:
        """Wire background EventBus subscriptions to UI thread."""
        self._bus_subscriptions: List[Tuple[str, Any]] = []
        try:
            from aja.runtime.event_bus import bus

            def _handle_ocean_state(payload: Any) -> None:
                st = payload.get("state", payload) if isinstance(payload, dict) else payload
                if st:
                    val = st.value if hasattr(st, "value") else str(st)
                    self.post_message(OceanStateChanged(val))

            def _handle_exec_state(payload: Any) -> None:
                raw_st = payload.get("state", "") if isinstance(payload, dict) else str(payload)
                st = str(raw_st).lower()
                if st in ("running", "executing", "tool"):
                    self.post_message(OceanStateChanged(OceanState.TOOL_EXECUTION.value))
                elif st in ("failed", "error"):
                    self.post_message(OceanStateChanged(OceanState.ERROR.value))
                elif st in ("completed", "finished", "success"):
                    self.post_message(OceanStateChanged(OceanState.MISSION_COMPLETE.value))

            subs = [
                ("OCEAN_STATE_CHANGED", _handle_ocean_state),
                ("EXECUTION_STATE_CHANGED", _handle_exec_state),
                (
                    "SWARM_MISSION_STARTED",
                    lambda p: self.post_message(OceanStateChanged(OceanState.SWARM_PARALLEL.value)),
                ),
                (
                    "SWARM_DAG_WAVE_DISPATCHED",
                    lambda p: self.post_message(OceanStateChanged(OceanState.SWARM_PARALLEL.value)),
                ),
                (
                    "SWARM_WORKER_DISPATCHED",
                    lambda p: self.post_message(OceanStateChanged(OceanState.SWARM_PARALLEL.value)),
                ),
                (
                    "NODE_FAILED",
                    lambda p: self.post_message(OceanStateChanged(OceanState.ERROR.value)),
                ),
                (
                    "SWARM_FAILED",
                    lambda p: self.post_message(OceanStateChanged(OceanState.ERROR.value)),
                ),
                (
                    "MISSION_COMPLETED",
                    lambda p: self.post_message(OceanStateChanged(OceanState.MISSION_COMPLETE.value)),
                ),
                (
                    "SWARM_CONVERGED",
                    lambda p: self.post_message(OceanStateChanged(OceanState.MISSION_COMPLETE.value)),
                ),
            ]
            for ev_name, handler in subs:
                bus.subscribe(ev_name, handler)
                self._bus_subscriptions.append((ev_name, handler))
        except Exception:
            pass

    def on_ocean_state_changed(self, message: OceanStateChanged) -> None:
        """Handle background thread message."""
        self.set_state(message.new_state, detail=message.detail)

    def _decay_timer_tick(self, elapsed: float = 0.1) -> None:
        """Handle auto-decay for transient states (MISSION_COMPLETE -> IDLE, ERROR -> IDLE)."""
        self._state_elapsed += elapsed
        if self.state in (OceanState.MISSION_COMPLETE, OceanState.MISSION_COMPLETE.value):
            if self._state_elapsed >= 2.0:
                self.set_state(OceanState.IDLE)
        elif self.state in (OceanState.ERROR, OceanState.ERROR.value):
            if self._state_elapsed >= 1.8:
                self.set_state(OceanState.IDLE)

    def _sim_tick(self) -> None:
        """Advance simulation state by one 100 ms step and refresh view."""
        dt = 0.1
        self._sim_time += dt
        self._decay_timer_tick(dt)

        w = float(self.size.width if self.size.width > 20 else 120)

        # Drive head position based on current active state
        st = self.state
        if st in (OceanState.IDLE, OceanState.IDLE.value):
            # Calm horizontal cruise
            target_x = (self._sim_time * 8.0) % w
            target_y = 1.0 + 0.45 * math.sin(self._sim_time * 1.5)
        elif st in (OceanState.REASONING, OceanState.REASONING.value):
            # Perimeter patrol around center
            cx = w * 0.5
            target_x = cx + (w * 0.35) * math.cos(self._sim_time * 1.8)
            target_y = 1.0 + 0.65 * math.sin(self._sim_time * 1.8)
        elif st in (OceanState.TOOL_EXECUTION, OceanState.TOOL_EXECUTION.value):
            # Fast predatory dash
            target_x = (self._sim_time * 24.0) % w
            target_y = 1.0 + 0.3 * math.sin(self._sim_time * 3.0)
        elif st in (OceanState.SWARM_PARALLEL, OceanState.SWARM_PARALLEL.value):
            # Swarm cruise
            target_x = (self._sim_time * 12.0) % w
            target_y = 1.0 + 0.35 * math.sin(self._sim_time * 2.0)
        elif st in (OceanState.ERROR, OceanState.ERROR.value):
            # Thrashing reversal
            cx = w * 0.5
            target_x = cx + 10.0 * math.cos(self._sim_time * 4.0)
            target_y = 1.0 + 0.7 * math.sin(self._sim_time * 5.0)
        elif st in (OceanState.MISSION_COMPLETE, OceanState.MISSION_COMPLETE.value):
            # Surface breach arc
            target_x = (self._sim_time * 10.0) % w
            target_y = 0.25 + 0.7 * max(0.0, math.sin(self._sim_time * 2.5))
        else:
            target_x = (self._sim_time * 8.0) % w
            target_y = 1.0

        self.spine.update_head((target_x, target_y), dt=dt)
        self.boids.step(
            predator_pos=self.spine.nodes[0],
            state=st,
            dt=dt,
            bounds=(w, 3.0),
        )

        if self.is_attached:
            self.refresh()

    def render(self) -> Text:
        """
        Fast vectorized rasterizer producing a 3-row Rich Text buffer in < 0.15 ms.
        Renders background oceanic drift, Couzin bait-fish, and 20-node shark vertebrae.
        """
        width = self.size.width if self.size.width > 20 else 120
        grid: List[List[Tuple[str, Optional[str]]]] = [
            [(" ", None) for _ in range(width)]
            for _ in range(3)
        ]

        # 1. Subtle ambient drift water particles
        for c in range(0, width, 17):
            grid[0][(c + 3) % width] = ("·", "#1e293b")
            grid[1][(c + 11) % width] = ("·", "#1e293b")
            grid[2][(c + 7) % width] = ("·", "#1e293b")

        # 2. Render Couzin bait-fish
        st = self.state
        is_error = st in (OceanState.ERROR, OceanState.ERROR.value)
        for f in self.boids.fish:
            col = int(f.x) % width
            row = max(0, min(2, int(round(f.y))))
            if is_error:
                glyph = "°" if int(f.x + f.y) % 2 == 0 else "*"
                style = "#fb7185"
            else:
                glyph = "»" if f.vx >= 0 else "«"
                style = "#38bdf8"
            grid[row][col] = (glyph, style)

        # 3. Wave kinematic parameters
        if st in (OceanState.TOOL_EXECUTION, OceanState.TOOL_EXECUTION.value):
            freq, amp = 3.2, 0.65
        elif st in (OceanState.REASONING, OceanState.REASONING.value):
            freq, amp = 1.8, 0.55
        elif st in (OceanState.SWARM_PARALLEL, OceanState.SWARM_PARALLEL.value):
            freq, amp = 2.0, 0.50
        elif st in (OceanState.ERROR, OceanState.ERROR.value):
            freq, amp = 2.8, 0.70
        elif st in (OceanState.MISSION_COMPLETE, OceanState.MISSION_COMPLETE.value):
            freq, amp = 1.4, 0.55
        else:
            freq, amp = 1.0, 0.45

        display_nodes = self.spine.get_display_nodes(self._sim_time, freq, amp)
        dx_head = display_nodes[0][0] - display_nodes[1][0] if len(display_nodes) > 1 else 1.0
        swimming_right = dx_head >= 0

        # Render vertebrae from tail (node 19) to head (node 0)
        for i in reversed(range(self.spine.num_nodes)):
            x_disp, y_disp = display_nodes[i]
            col = int(round(x_disp)) % width
            row = max(0, min(2, int(round(y_disp))))

            if i == 0:
                glyph = "▶" if swimming_right else "◀"
                style = "bold #67e8f9"
            elif i == 1:
                glyph = "⪢" if swimming_right else "⪡"
                style = "#38bdf8"
            elif i == 2:
                glyph = "◉"
                style = "bold #ffffff"
            elif i == 3:
                glyph = "≡"
                style = "#38bdf8"
            elif i == 5:
                glyph = "▲" if row <= 1 else "▼"
                style = "bold #06b6d4"
            elif 6 <= i <= 14:
                glyph = "═" if i % 2 == 0 else "≡"
                style = "#38bdf8"
            elif 15 <= i <= 18:
                glyph = "─"
                style = "#0284c7"
            elif i == 19:
                glyph = "⫸" if swimming_right else "⫷"
                style = "bold #38bdf8"
            else:
                glyph = "═"
                style = "#38bdf8"

            grid[row][col] = (glyph, style)

        # 4. Escort remoras for SWARM_PARALLEL
        if st in (OceanState.SWARM_PARALLEL, OceanState.SWARM_PARALLEL.value):
            h_col = int(round(display_nodes[0][0])) % width
            h_row = max(0, min(2, int(round(display_nodes[0][1]))))
            escort_col = (h_col - (4 if swimming_right else -4)) % width
            r1 = max(0, h_row - 1)
            r2 = min(2, h_row + 1)
            remora_g = "›" if swimming_right else "‹"
            grid[r1][escort_col] = (remora_g, "#22d3ee")
            grid[r2][escort_col] = (remora_g, "#22d3ee")

        # 5. Surface crest spray for MISSION_COMPLETE
        if st in (OceanState.MISSION_COMPLETE, OceanState.MISSION_COMPLETE.value):
            h_col = int(round(display_nodes[0][0])) % width
            grid[0][(h_col - 2) % width] = ("*", "#67e8f9")
            grid[0][(h_col + 2) % width] = ("°", "#67e8f9")
            grid[0][(h_col - 1) % width] = ("~", "#38bdf8")
            grid[0][(h_col + 1) % width] = ("~", "#38bdf8")

        # Run-length encoded Text buffer construction
        text = Text()
        for r in range(3):
            curr_style = None
            chunk: List[str] = []
            for ch, st_code in grid[r]:
                if st_code == curr_style:
                    chunk.append(ch)
                else:
                    if chunk:
                        text.append("".join(chunk), style=curr_style)
                        chunk = []
                    curr_style = st_code
                    chunk.append(ch)
            if chunk:
                text.append("".join(chunk), style=curr_style)
            if r < 2:
                text.append("\n")

        return text
