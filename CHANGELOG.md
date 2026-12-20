# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Shipped starter JSON config templates (`examples/orderly-config.example.json` and `examples/watchtower-config.example.json`) plus a **Save Example JSON...** button in the desktop GUI.
- Non-destructive `archive_stale_history()` API and **Archive Stale History...** recovery banner in the GUI to resolve copied/mismatched `.orderly/` journals (such as `"The root changed since planning"`) while preserving user files and `.orderly/config.json`.
- Preview table stats strip, filename search filter, category dropdown filter, click-to-sort columns, human-readable Run History labels, `Ignore Suffixes` input in Backup mode, `Clear` config button, `Open` folder shortcuts, and a header Light/Dark/System theme selector.

### Changed
- Replaced the small top-right mode dropdown with a prominent **Organize In-Place** / **Backup to Vault** switcher and context-aware form layout that only displays fields relevant to the active mode.
- Styled the `ttk.Treeview` preview table to match Dark/Light appearance modes with color-coded status rows and auto-scrolled the summary box to the top on updates.

## [0.1.0] - 2026-12-18

### Added
- **Backend contract & read-only inventory (`src/orderly_gui/models.py`, `src/orderly_gui/core.py`):**
  - Recursive read-only directory scanner returning deterministic POSIX relative path → `(size, mtime_ns)` snapshots with empty-directory tracking, symlink/special-file skipping, `.orderly` exclusion, suffix filtering, and non-fatal I/O error reporting.
  - Pure snapshot diffing (`added`, `changed`, `missing`) and path-overlap validation rejecting identical or nested source/destination directories.
  - Typed, CLI-decoupled adapter over `orderly` (`analyze_folder`, `preview_organize`, `execute_organize`, `list_runs`, `preview_undo`, `execute_undo`) enforcing dry-run by default and preserving `"orderly"` logger handlers.
- **Thread-safe Desktop GUI (`src/orderly_gui/gui.py`):**
  - CustomTkinter desktop interface supporting both in-place folder organization (preview, confirm-execute, run history, SHA-256 verified undo) and source → destination backup preview/execution.
  - Native `tkinter.filedialog` / `tkinter.messagebox` prompts, scrollable preview table, progress bar, cooperative cancellation, disabled conflicting controls during active runs, and traceback-free error messages via `queue.Queue` + `after()` polling.
- **Watchtower watcher & atomic versioned vault (`src/orderly_gui/watcher.py`, `src/orderly_gui/main.py`):**
  - `watchdog` filesystem observer ignoring directories and temporary suffixes, feeding a debounced stability queue requiring consecutive unchanged `(size, mtime_ns)` checks before publishing ready files.
  - Non-destructive versioned vault publisher copying to hidden temp files in destination, verifying size and optional SHA-256, publishing without overwriting via collision-safe `__v<timestamp>` naming, and never deleting or moving originals.
  - Startup reconciliation scan with atomic `.watchtower_state.json` persistence, JSON configuration loader with CLI override precedence (`--source`, `--destination`, `--config`, `--recursive`, `--execute`, `--once`, `--log-file`), rotating file logs, and clean shutdown.
- **Documentation & tests:**
  - Automated `pytest` suite (`tests/test_core.py`, `tests/test_gui_logic.py`, `tests/test_watcher.py`, `tests/test_main.py`) plus `ruff` and `pyright` checks.
  - End-user `README.md` with quickstart, OS path examples, safety warnings, and limitations.
