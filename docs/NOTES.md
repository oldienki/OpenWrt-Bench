# NOTES.md — OpenWrt-Bench Engineering Notes

This document records project-specific rules and overrides for agents.
Generic workflow rules live in `agentic/`. The rules in this file take precedence over the generic defaults in `agentic/`.

## Project Overrides

- **Proposal archive policy:** Git tracks `docs/proposals/done/`. Do not add it to `.gitignore`. The archive preserves the architectural change history for later analysis.
- **Verification commands:** `docs/TESTING_NOTES.md` defines the test tiers, runners, and linters. Its commands replace the generic commands in `agentic/lang/python/PYTHON_WORKFLOW.md`.
  - The project has no `pyproject.toml` and uses the Python standard library only. Skip the `pip install -e`, `python -m build`, and `pip check` steps.
  - The Fast gate and the Phase 0 baseline check run Tiers 1–2: `pytest -m "not integration and not hil"` plus linters.
  - Changes to Docker images, U-Boot, `overlay.py`, `compose.py`, or network scripts add Tier 3: `pytest -m integration`.
  - Changes to `drivers/physical.py` or physical target bring-up add Tier 4: `pytest -m hil`. Tier 4 needs real hardware. Ask the user before running it.

## Language Convention

- Write all documents in `docs/`, code comments, script comments, log output, and console output in English, unless the user explicitly asks for another language.

## Technology Split

- **Rust:** Tools that need high performance or zero runtime dependencies. This includes services and agents that run directly on the OpenWrt router.
- **Python:** Bench orchestration, automation, tests, and benchmarks. Move performance-critical paths to dedicated Rust tools or modules.
- **Bash / POSIX `sh`:** Thin host scripts, container entrypoints, and scripts inside the OpenWrt overlay. Scripts inside the overlay must stay POSIX `sh`, because OpenWrt ships BusyBox `ash`, not Bash.

## Design Principles

- **Uniform virtual and physical hardware:** The control interface for router power and reset, UART, TFTP, networking, and tunneling is identical for QEMU/KVM targets and real physical routers.
