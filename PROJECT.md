> [!WARNING] **Superseded / Historical Plan**
> This document describes an earlier visual indicator milestone. `OceanCognitiveIndicator` was subsequently **removed** and is explicitly asserted absent in `tests/python/unit/interface/test_jury_council_findings.py`. For current TUI architecture and repo state, see [`CONTEXT.md`](CONTEXT.md) and [`docs/operator/OPERATOR.md`](docs/operator/OPERATOR.md).

# Project: The Apex Kinetic Engine & Abyssal Oceanic Visual System

## Architecture
The Apex Kinetic Engine (Paradigm B with Paradigm C Abyssal Palette) for AJA OS TUI:
1. **Presentation & Styling Layer**:
   - Abyssal Oceanic Palette: Deep Abyssal Navy (`#030712`, `#060d1b`), Bioluminescent Cyan (`#38bdf8`, `#06b6d4`, `#67e8f9`), Dark Steel Hairlines (`#1e293b`, `#334155`), Deep Oceanic Slate (`#64748b`, `#94a3b8`), and Crisp Seafoam Text (`#f1f5f9`).
   - Borderless conversation containers with glowing left-accent gutters (`border-left: thick #38bdf8;` for user turns, `border-left: thick #06b6d4;` for assistant turns).
   - Rounded `InputDock` (`border: round #1e293b;`) glowing to `#38bdf8` on `:focus-within`.
   - Zero-State Hero (`ZeroStateHero`): Ambient full-screen welcome expanse shown when turn count is 0; gracefully yields on Turn 1 and restores on `/clear`.
   - Complete excision of obsolete `SharkTankWidget` (68×12) and `/sharks` command.
2. **Kinetic Mind Indicator Subsystem (`OceanCognitiveIndicator`)**:
   - Fixed 3-row strip (`height: 3; width: 100%; background: #030712; color: #38bdf8; border-top: solid #1e293b;`) mounted inside `#main-vertical` between `ConversationViewport` and `InputDock`.
   - Anisotropic terminal aspect ratio compensation ($k_y \approx 2.0$) applied to all kinematic, distance, and normal vectors.
   - 20-node vertebrae spline shark: Distance-preserving FABRIK inverse kinematics ($L_i = 1.05$) + carangiform sinusoidal tail propagation $w(i, t) = A_{\max} (i/19)^{1.8} \sin(2\pi f t - 2\pi i / \lambda)$.
   - Couzin boid schooling simulation: 3 concentric zones (Repulsion $r_r = 2.2$, Orientation $r_o = 6.5$, Attraction $r_a = 15.0$) with 18 bait-fish, predator evasion force, and soft vertical boundary springs.
   - Bandwidth-safe 10 FPS timer (`set_interval(0.1, ...)`) with pure-Python vectorized rasterization into a 3-row Rich `Text` buffer running in $< 0.15 \text{ ms}$ per tick.
3. **Runtime State Mapping & Telemetry Layer**:
   - 6-state FSM: `IDLE`, `REASONING`, `TOOL_EXECUTION`, `SWARM_PARALLEL_EXECUTION`, `ERROR`, `MISSION_COMPLETE`.
   - Dual-channel thread-safe ingestion: Reactive attribute `state` + `app.post_message(OceanStateChanged)` bridging background `EventBus` signals.
4. **Automated Verification Layer**:
   - Mathematical property tests (spline distances, aspect isotropy, boid zones, velocity clamps).
   - Textual pilot tests (DOM layout contract, 3-row height, docking order, resize responsiveness, zero-state hero collapse, event streaming).
   - Invariant purge tests (negative assertions for `SharkTankWidget` and `/sharks`).

---

## Feature Inventory
| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| 1 | Purge `SharkTankWidget` | Remove obsolete 68×12 `SharkTankWidget` class from `sharks.py` | M1 | Survey (Explorer 2) |
| 2 | Purge `/sharks` Command | Remove `/sharks` from `SlashHintBar.COMMANDS`, command dispatcher, and help text in `tui_app.py` | M1 | Survey (Explorer 2) |
| 3 | Purge Obsolete Shark Tests | Clean `test_sharks.py` and `test_tui_layout.py` of obsolete `SharkTankWidget` imports and assertions | M1 | Survey (Explorer 2) |
| 4 | Abyssal Oceanic Palette Overhaul | Replace all GitHub Dark colors (`#0d1117`, `#161b22`, `#30363d`) with Abyssal Palette across all 21 CSS blocks | M1 | Survey (Explorer 1) |
| 5 | Borderless Message Containers | Strip 4-sided borders; apply glowing left-accent gutters (`#38bdf8` user, `#06b6d4` assistant) | M1 | Survey (Explorer 1) |
| 6 | Rounded InputDock Glow | Set `border: round #1e293b;` on `#060d1b`, glowing to `#38bdf8` on `:focus-within` | M1 | Survey (Explorer 1) |
| 7 | Zero-State Hero Expanse | Implement `ZeroStateHero` full-screen container yielding cleanly on Turn 1 and restoring on `/clear` | M1 | Survey (Explorer 1) |
| 8 | `OceanCognitiveIndicator` Layout Contract | Dock fixed 3-row strip in `#main-vertical` above `InputDock` (`height: 3; width: 100%; border-top: solid #1e293b;`) | M2 | Survey (Explorer 1, 2) |
| 9 | Anisotropic Aspect Ratio Compensation | Implement $k_y \approx 2.0$ metric scaling factor on all vertical coordinate and distance calculations | M2 | Survey (Explorer 2) |
| 10 | 20-Node Vertebrae Spline Kinematics | Implement 20-node FABRIK distance-preserving inverse kinematics chain with biological carangiform wave | M2 | Survey (Explorer 2) |
| 11 | Couzin Boid Schooling Simulation | Implement 3-zone schooling ($r_r, r_o, r_a$) with 18 bait-fish, predator evasion, and boundary springs | M2 | Survey (Explorer 2) |
| 12 | 10 FPS Reactive Render Loop | Vectorized pure-Python rasterizer producing 3-row Rich `Text` buffer in $< 0.15 \text{ ms}$ per tick | M2 | Survey (Explorer 2) |
| 13 | State 1: `IDLE` Mode | Calm slow sinusoidal cruise across strip ($v_x \approx 0.8, A \approx 0.4, \omega \approx 2.0$) | M3 | Survey (Explorer 3) |
| 14 | State 2: `REASONING` Mode | Perimeter patrolling shark + tight orbiting bait-fish vortex ($r < 8.0, \omega_\theta \approx 4.0$) | M3 | Survey (Explorer 3) |
| 15 | State 3: `TOOL_EXECUTION` Mode | Predatory strike dash ($v_{dash} \approx 3.5 \times v_{cruise}$) with impact wake burst | M3 | Survey (Explorer 3) |
| 16 | State 4: `SWARM_PARALLEL` Mode | Primary apex shark escorted by 2 remoras/mini-sharks in V-formation | M3 | Survey (Explorer 3) |
| 17 | State 5: `ERROR` Mode | Abrupt trajectory reversal + radial panic scatter ($F_{scatter} = 5.0$, 1.8s auto-decay) | M3 | Survey (Explorer 3) |
| 18 | State 6: `MISSION_COMPLETE` Mode | Apex breach arc breaching surface crest (row 0) with celebratory spray before settling to `IDLE` | M3 | Survey (Explorer 3) |
| 19 | EventBus & Core Dual Ingestion | Thread-safe reactive attribute + `OceanStateChanged` message bridging background `EventBus` signals | M3 | Survey (Explorer 3) |
| 20 | Kinematic & Boid Property Tests | Unit tests verifying vertebrae segment lengths, $k_y=2.0$ isotropy, boid velocity bounds, and vortex formation | M4 | Survey (Explorer 3) |
| 21 | Textual Pilot Layout & E2E Tests | Textual Pilot tests verifying height=3, dock order, resize responsiveness, zero-state hero collapse, and mocked event streaming | M4 | Survey (Explorer 3) |
| 22 | Purge Invariant Verification Tests | Strict negative assertions that `SharkTankWidget` cannot be imported and `/sharks` cannot be triggered | M4 | Survey (Explorer 3) |

---

## Milestones
| # | Name | Scope | Dependencies | Status |
|---|------|-------|-------------|--------|
| M1 | Cleanup & Abyssal Oceanic Visual Foundation | Purge `SharkTankWidget` & `/sharks`; implement Abyssal palette, borderless glowing gutters, rounded input dock, and `ZeroStateHero` | None | DONE |
| M2 | Apex Kinetic Engine Core (`OceanCognitiveIndicator`) | Implement 3-row docked widget, $k_y \approx 2.0$ compensation, 20-node vertebrae spline, Couzin boid schooling, and 10 FPS render loop | M1 | DONE |
| M3 | Runtime State Mapping via EventBus & Core | Implement 6-state FSM (IDLE, REASONING, TOOL, SWARM, ERROR, MISSION_COMPLETE) with dual ingestion | M2 | DONE |
| M4 | Automated Verification Test Suite | Implement unit property tests, Textual pilot layout tests, and purge invariant tests; verify 100% pass | M1, M2, M3 | DONE |

---

## Interface Contracts & Module Boundaries

### 1. `ZeroStateHero` Contract (`libs/aja-core/aja/interface/tui_app.py`)
```python
class ZeroStateHero(Container):
    """Ambient full-screen welcome expanse shown when conversation turn count is 0."""
    def __init__(self, model_name: str, workspace_path: str, git_branch: str = "main", **kwargs) -> None: ...
    def compose(self) -> ComposeResult: ...
```

### 2. `OceanCognitiveIndicator` Contract (`libs/aja-core/aja/interface/ocean_indicator.py`)
```python
class OceanState(str, Enum):
    IDLE = "IDLE"
    REASONING = "REASONING"
    TOOL_EXECUTION = "TOOL_EXECUTION"
    SWARM_PARALLEL = "SWARM_PARALLEL"
    ERROR = "ERROR"
    MISSION_COMPLETE = "MISSION_COMPLETE"

class OceanStateChanged(Message):
    """Thread-safe Textual message to update indicator state from background threads."""
    def __init__(self, new_state: str, detail: Optional[str] = None) -> None: ...

class SharkSpine:
    def __init__(self, num_nodes: int = 20, segment_length: float = 1.05, k_y: float = 2.0) -> None: ...
    def update_head(self, target: Tuple[float, float], dt: float = 0.1) -> None: ...
    def get_display_nodes(self, time_sec: float, frequency: float, amplitude: float) -> List[Tuple[float, float]]: ...

class BoidSchool:
    def __init__(self, num_fish: int = 18, k_y: float = 2.0) -> None: ...
    def step(self, predator_pos: Tuple[float, float], state: OceanState, dt: float = 0.1, bounds: Tuple[float, float] = (120.0, 3.0)) -> None: ...

class OceanCognitiveIndicator(Static):
    DEFAULT_CSS = """
    OceanCognitiveIndicator {
        height: 3;
        width: 100%;
        background: #030712;
        color: #38bdf8;
        border-top: solid #1e293b;
        overflow: hidden;
    }
    """
    state: reactive[str] = reactive("IDLE")
    def set_state(self, new_state: str, detail: Optional[str] = None) -> None: ...
    def render(self) -> Text: ...
```

---

## Code Layout
- `libs/aja-core/aja/interface/tui_app.py`: TUI Application, TCSS styling, `ZeroStateHero`, layout composition in `#main-vertical`, and state dispatch hooks.
- `libs/aja-core/aja/interface/sharks.py`: Obsolete `SharkTankWidget` excised; shared ASCII character constants retained.
- `libs/aja-core/aja/interface/ocean_indicator.py`: New module hosting `OceanCognitiveIndicator`, `SharkSpine`, and `BoidSchool`.
- `tests/python/unit/interface/test_ocean_cognitive_indicator.py`: Math, kinematics, aspect ratio, boid simulation, and state transitions.
- `tests/python/unit/interface/test_tui_pilot_indicator.py`: Textual pilot DOM layout, dock order, resize, zero-state hero collapse, and mocked event streaming.
- `tests/python/unit/interface/test_purge_sharks_tank.py`: Strict negative invariant tests ensuring complete excision.
