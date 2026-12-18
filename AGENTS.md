# AGENTS.md

Instructions for AI coding agents working in this repository.

## Project Layout

- `src/orderly_gui/` — application/package source code.
- `tests/` — `pytest` test suite.
- `pyproject.toml` — project metadata, dependencies, Ruff, pytest, and Pyright configuration.

## Commands

Always run project tools through `uv`:

```bash
uv sync
uv run orderly-gui
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run pyright
```

## Rules

- Manage dependencies with `uv add` / `uv add --dev`; do not run `pip install` directly or edit `.venv/`.
- Run `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, and `uv run pyright` before considering a task complete.

### README Writing Policy

The README.md is public-facing user documentation.

Always prioritize clarity, simplicity, and usability over technical completeness.
- Inspect the actual codebase before writing; only edit `README.md`.
- Aim for ~300–600 words of prose (excluding code blocks).
- Include only relevant user-facing sections (e.g., Overview, Features, Requirements, Installation, Quick Start, Examples, License).
- Write for end users, not developers.
- Keep it concise and easy to scan.
- Document existing functionality only.
- Never include private project plans, development roadmaps, personal goals, or speculative features.
- Do not expose internal implementation details unless users need them.
- Keep installation and usage instructions accurate and executable.
Do not turn the README into a project specification or development log.
