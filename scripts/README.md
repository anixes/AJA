# Scripts Directory

Operational, onboarding, VPS deployment, release certification, and diagnostic scripts for AJA.

## Quickstart & Runtime Entry Scripts
| Script | Purpose |
|--------|---------|
| `scripts/quickstart.sh` | Interactive POSIX clone-to-chat setup (venv, install, `.env`, `aja doctor`, `aja serve`) |
| `scripts/quickstart.ps1` | Interactive Windows PowerShell equivalent of `quickstart.sh` |
| `scripts/start_aja.py` | Local launcher helper for starting AJA components |

## VPS Deployment (`scripts/vps/`)
| File | Purpose |
|------|---------|
| `scripts/vps/install.sh` | Automated bare-metal Linux VPS installer (systemd user, venv, logrotate, `aja-ctl`) |
| `scripts/vps/aja-ctl` | Management CLI installed at `/usr/local/bin/aja-ctl` (`status`, `logs`, `restart`, `stop`, `start`, `update`, `doctor`, `shell`) |
| `scripts/vps/aja.service` | `systemd` service unit running `aja serve` as unprivileged `aja` user |
| `scripts/vps/logrotate.aja` | `/etc/logrotate.d/aja` log rotation config |

*(For Docker Compose VPS deployment, see [`docs/operator/VPS.md`](../docs/operator/VPS.md). For systemd deployment, see [`docs/deployment/vps.md`](../docs/deployment/vps.md).)*

## Release, Profiling, Evaluation & Diagnostics
| Script | Purpose |
|--------|---------|
| `scripts/release_check.py` | Canonical local release validator (detailed below) |
| `scripts/eval_harness.py` | Evaluation harness runner |
| `scripts/profile_mission.py` | Micro-suite & mission profiler (redirects `AJA_DATA_DIR` to temp dir) |
| `scripts/verify_rag.py` | RAG / retrieval verification helper |
| `scripts/diag_mem.py` | Memory diagnostic utility |
| `scripts/diag_schema.py` | Schema diagnostic utility |
| `scripts/forensics_probe.py` | Runtime forensics probe |
| `scripts/reinit_db.py` | Database re-initialization helper (use with caution) |

---

# Local CI Simulation & Release Certification Workflow

This directory contains `release_check.py`, the canonical local release validator for AJA. This script replicates the GitHub Actions CI environment deterministically on your local machine to catch packaging, runtime, and integration failures *before* pushing to GitHub.

## `release_check.py`

This is a pure Python script that builds and validates a clean release artifact.

### Phases Executed
1. **Environment Contamination Audit:** Verifies you aren't shadowed by `PYTHONPATH` or an existing editable install.
2. **Stale Artifact Detection:** Warns/fails if `dist/`, `build/`, or `target/` contain stale binaries that could contaminate the build.
3. **Cleanroom Setup:** Provisions a fresh, isolated `venv` solely for CI validation.
4. **Build Wheel:** Builds the universal `aja` `py3-none-any` wheel via `pip wheel --no-deps --wheel-dir dist .`.
5. **Clean Wheel Install Test:** Uninstalls local packages and installs only the built wheel, strictly verifying that AJA imports from `site-packages` and not a local shadow directory.
6. **Validation:** Executes `aja doctor --ci` and runs the full Pytest suite against the built wheel.
7. **Docker Certification:** Replicates `docker-publish.yml` by building and running smoke tests inside an isolated Docker container.

### Usage

Run standard developer validation:
```bash
python scripts/release_check.py
```
*(If Docker is not running, Phase 7 will be skipped with a non-blocking warning.)*

Run strict pre-release certification:
```bash
python scripts/release_check.py --strict
```
*(In strict mode: warnings become blocking errors, stale artifacts fail the build, and Docker is mandatory. Use this right before cutting a release.)*

---

## `act` Integration (Optional Workflow Emulator)

While `release_check.py` is the canonical AJA-specific release validator, you may also use [act](https://github.com/nektos/act) if you need to test the exact syntax of the `.github/workflows` YAML files. 

`act` is treated as an optional workflow reproduction layer, kept strictly separate from `release_check.py` to prevent platform divergence and coupling.

**To test GitHub Actions locally using `act`:**

Run a specific job (e.g., `validate_wheels`):
```bash
act -j validate_wheels
```

Run a specific workflow (e.g., `ci.yml`):
```bash
act -W .github/workflows/ci.yml
```

> **Note:** Running `act` requires a Docker daemon and uses heavily virtualized runner images. For routine pre-push validation of the AJA runtime, prefer `python scripts/release_check.py`.
