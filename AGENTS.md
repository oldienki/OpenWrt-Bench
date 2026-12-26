# OpenWrt-Bench — Agent Operating Guidelines & Documentation Index

This file defines the project-level rules, documentation map, and mandatory workflow for AI agents working in this repository.

---

## Documentation Structure (`docs/`)

| Document | Purpose |
| :--- | :--- |
| [docs/SKETCH.md](docs/SKETCH.md) | High-level target vision and large design sketches, later decomposed into smaller architecture proposals and implemented. |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Current state of the project: what is already implemented, how the system is structured, and how it works. Built and updated per [agentic/REVERSE.md](agentic/REVERSE.md). |
| [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) | How we test the project itself: bench infrastructure, images, and tooling. |

> `docs/SKETCH.md` holds broad design sketches and requirements; these are broken down into focused architecture proposals (`agentic/ARCHITECT.md`), and as features are implemented, the live system design is maintained in `docs/ARCHITECTURE.md`.

---

## Development Process (Agentic Workflow)

All work in this project follows the workflow defined in [agentic/](agentic/) (see [agentic/AGENTS.md](agentic/AGENTS.md) for the master router and baseline constraints).

Every architectural or feature change MUST be executed **in strict order**, without skipping phases:

1. **Architecture Change Proposal** — per [agentic/ARCHITECT.md](agentic/ARCHITECT.md).
2. **Proposal Validation** — verify the proposal against the current codebase per [agentic/VALIDATE.md](agentic/VALIDATE.md).
3. **Plan Creation & Execution** — phased implementation, testing, and atomic commits per [agentic/WORKFLOW.md](agentic/WORKFLOW.md).

> **Project-Specific Override (`docs/proposals/done/`):** Unlike the default rule in `agentic/ARCHITECT.md`, `docs/proposals/done/` MUST remain **tracked in Git** (do NOT add it to `.gitignore`) to preserve architectural change history for later analysis.

For auxiliary tasks (code review, architecture extraction, etc.), use the corresponding routes in [agentic/AGENTS.md](agentic/AGENTS.md) and language-specific guides in `agentic/{rust,python,bash}/`.

---

## Technology & Style Principles

- **Language Convention** — all documents in `docs/`, code and script comments, as well as log and console output MUST be written in English unless explicitly specified otherwise.
- **Rust** — for tools requiring high performance or zero runtime dependencies (including services/agents running directly on the OpenWrt router).
- **Python** — for bench orchestration, automation, tests, and benchmarks (offloading performance-critical paths to dedicated Rust tools/modules where needed).
- **Bash / POSIX `sh`** — for thin host scripts, container entrypoints, and scripts inside the OpenWrt overlay.
- **Uniform Virtual & Physical Hardware** — the control interface for router power/reset, UART, TFTP, networking, and tunneling is designed identically for QEMU/KVM and real physical routers.
