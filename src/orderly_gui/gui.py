"""Thread-safe CustomTkinter desktop GUI and decoupled controller for orderly-gui.

All filesystem operations run off the UI thread via ``threading.Thread`` and report
results back through a ``queue.Queue`` polled on the Tk main thread with ``after()``.
No file I/O occurs directly inside Tk button callbacks, and raw tracebacks are never
displayed in user-facing dialogs.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Literal

from .core import (
    analyze_folder,
    archive_stale_history,
    execute_organize,
    execute_undo,
    explain_history_error,
    list_runs,
    preview_organize,
    preview_undo,
    scan_inventory,
    validate_directory_root,
    validate_source_destination,
    write_example_config,
)
from .models import (
    ArchiveHistoryResult,
    InventorySnapshot,
    OrderlyGuiError,
    OrganizePlan,
    OrganizeResult,
    RunHistoryResult,
    RunRecord,
    UndoPlan,
    UndoResult,
)

logger = logging.getLogger(__name__)

type ModeName = Literal["organize", "backup"]
type JobKind = Literal["started", "progress", "finished", "error", "cancelled"]
type SortColumn = Literal["source", "category", "destination", "size", "status"]

DEFAULT_IGNORE_SUFFIXES: tuple[str, ...] = (".tmp", ".part", ".crdownload", "~")

MODE_LABELS: dict[ModeName, str] = {
    "organize": "Organize In-Place",
    "backup": "Backup to Vault",
}
LABEL_TO_MODE: dict[str, ModeName] = {v: k for k, v in MODE_LABELS.items()}

MODE_DESCRIPTIONS: dict[ModeName, str] = {
    "organize": (
        "Sorts files into category subfolders inside the selected folder "
        "(with SHA-256 verified Undo)."
    ),
    "backup": (
        "Copies files non-destructively from Source to a separate Destination "
        "vault with versioned collision-safe names."
    ),
}


def format_size(size_bytes: int) -> str:
    """Format byte counts into concise human-readable decimal units."""
    if size_bytes < 1_000:
        return f"{size_bytes} B"
    value = float(size_bytes)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1_000
        if value < 1_000 or unit == "TB":
            return f"{value:.2f} {unit}"
    return f"{value:.2f} TB"


def parse_ignore_suffixes(raw: str) -> tuple[str, ...]:
    """Parse a comma- or semicolon-separated string of temporary filename suffixes."""
    parts = [item.strip() for item in raw.replace(";", ",").split(",")]
    return tuple(p for p in parts if p)


def format_run_label(record: RunRecord) -> str:
    """Format a RunRecord into a concise, human-readable dropdown label."""
    short_id = record.run_id[:8] + "…" if len(record.run_id) > 8 else record.run_id
    if record.status == "corrupted":
        return f"{short_id} — corrupted (needs recovery)"
    if record.needs_recovery:
        return f"{short_id} — {record.status} (needs recovery)"
    return f"{short_id} — {record.status} ({record.file_count} files)"


def open_in_file_manager(path: Path | str) -> str | None:
    """Open an existing directory in the OS file manager without blocking."""
    raw = str(path).strip()
    if not raw:
        return "Select a folder path first."
    target = Path(raw)
    if not target.exists():
        return f"Folder does not exist yet: {target}"
    try:
        startfile = getattr(os, "startfile", None)
        if startfile is not None:
            startfile(str(target))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
    except OSError as exc:
        return f"Could not open folder: {exc}"
    return None


@dataclass(frozen=True)
class PreviewRow:
    """One row displayed in the GUI preview table."""

    source: str
    category: str
    destination: str
    size_display: str
    status: str
    size_bytes: int = 0


def available_categories(rows: Sequence[PreviewRow]) -> tuple[str, ...]:
    """Return sorted unique category names prefixed with 'All'."""
    cats = sorted({row.category for row in rows if row.category})
    return ("All", *cats)


def filter_and_sort_rows(
    rows: Sequence[PreviewRow],
    *,
    query: str = "",
    category: str = "All",
    sort_column: SortColumn = "source",
    descending: bool = False,
) -> tuple[PreviewRow, ...]:
    """Filter preview rows by category/search text and sort by the active column."""
    needle = query.strip().lower()
    filtered = [
        row
        for row in rows
        if (category in ("", "All") or row.category == category)
        and (
            not needle
            or needle in row.source.lower()
            or needle in row.destination.lower()
            or needle in row.category.lower()
            or needle in row.status.lower()
        )
    ]

    if sort_column == "size":
        filtered.sort(
            key=lambda r: (r.size_bytes, r.source.lower()),
            reverse=descending,
        )
    else:
        filtered.sort(
            key=lambda r: (str(getattr(r, sort_column)).lower(), r.source.lower()),
            reverse=descending,
        )
    return tuple(filtered)


def format_preview_stats(
    all_rows: Sequence[PreviewRow],
    visible_rows: Sequence[PreviewRow],
) -> str:
    """Build a compact stats badge for the preview table header."""
    if not all_rows:
        return "No files in preview."
    total_bytes = sum(r.size_bytes for r in all_rows)
    category_count = len({r.category for r in all_rows if r.category})
    noun = "file" if len(all_rows) == 1 else "files"
    cat_noun = "category" if category_count == 1 else "categories"
    if len(visible_rows) != len(all_rows):
        return (
            f"Showing {len(visible_rows)} of {len(all_rows)} {noun} · "
            f"{format_size(total_bytes)} · {category_count} {cat_noun}"
        )
    return (
        f"{len(all_rows)} {noun} · {format_size(total_bytes)} · "
        f"{category_count} {cat_noun}"
    )


@dataclass(frozen=True)
class BackupPreview:
    """Read-only preview of files discovered for a source -> destination backup."""

    source: Path
    destination: Path
    snapshot: InventorySnapshot
    existing_dest: InventorySnapshot | None
    recursive: bool = True
    ignore_suffixes: tuple[str, ...] = DEFAULT_IGNORE_SUFFIXES
    rows: tuple[PreviewRow, ...] = ()
    collision_count: int = 0

    @property
    def can_execute(self) -> bool:
        """True when there is at least one file to back up and scan succeeded."""
        return not self.snapshot.is_empty and self.snapshot.complete


@dataclass(frozen=True)
class JobEvent:
    """Thread-safe message sent from a background worker to the UI thread."""

    kind: JobKind
    job_type: str
    message: str
    progress: float | None = None
    payload: Any = None


@dataclass(frozen=True)
class ControlStates:
    """Enable/disable state snapshot for GUI controls."""

    inputs_enabled: bool
    preview_enabled: bool
    execute_enabled: bool
    undo_enabled: bool
    cancel_enabled: bool
    mode_switch_enabled: bool
    archive_history_enabled: bool = False


@dataclass
class GuiState:
    """Mutable state managed exclusively on the UI thread by GuiController."""

    mode: ModeName = "organize"
    source_path: str = ""
    destination_path: str = ""
    config_path: str = ""
    allow_copy: bool = False
    prune_empty_dirs: bool = False
    backup_recursive: bool = True
    ignore_suffixes_text: str = ", ".join(DEFAULT_IGNORE_SUFFIXES)
    appearance_mode: str = "System"
    is_busy: bool = False
    active_job: str | None = None
    cancel_requested: bool = False
    status_text: str = "Ready (dry-run preview mode)."
    summary_text: str = (
        "Select a folder and click Preview (Dry-Run) to inspect planned changes "
        "without modifying any files."
    )
    warning_banner_text: str = ""
    can_archive_stale_history: bool = False
    progress: float = 0.0
    organize_plan: OrganizePlan | None = None
    last_organize_result: OrganizeResult | None = None
    undo_plan: UndoPlan | None = None
    last_undo_result: UndoResult | None = None
    last_archive_result: ArchiveHistoryResult | None = None
    run_history: RunHistoryResult | None = None
    selected_run_id: str = ""
    backup_preview: BackupPreview | None = None
    preview_rows: tuple[PreviewRow, ...] = ()
    filter_query: str = ""
    filter_category: str = "All"
    sort_column: SortColumn = "source"
    sort_descending: bool = False
    last_error: str | None = None
    extra_notes: list[str] = field(default_factory=list)


def build_organize_preview_rows(plan: OrganizePlan) -> tuple[PreviewRow, ...]:
    """Convert an OrganizePlan into displayable table rows."""
    return tuple(
        PreviewRow(
            source=action.source,
            category=action.category,
            destination=action.destination,
            size_display=format_size(action.size_bytes),
            status="Blocked" if plan.has_errors else action.state.capitalize(),
            size_bytes=action.size_bytes,
        )
        for action in plan.actions
    )


def build_backup_preview(
    source: Path | str,
    destination: Path | str,
    *,
    recursive: bool = True,
    ignore_suffixes: tuple[str, ...] = DEFAULT_IGNORE_SUFFIXES,
) -> BackupPreview:
    """Build a strictly read-only backup preview after validating disjoint paths."""
    src_resolved, dst_resolved = validate_source_destination(source, destination)
    source_snap = scan_inventory(
        src_resolved,
        recursive=recursive,
        ignore_suffixes=ignore_suffixes,
    )
    existing_dest: InventorySnapshot | None = None
    if dst_resolved.exists():
        existing_dest = scan_inventory(dst_resolved, recursive=True)

    dest_entries = existing_dest.entries if existing_dest is not None else {}
    rows: list[PreviewRow] = []
    collisions = 0
    for rel_path, (size_bytes, _mtime_ns) in source_snap.entries.items():
        if rel_path in dest_entries:
            collisions += 1
            status = "New version (collision)"
        else:
            status = "Planned copy"
        rows.append(
            PreviewRow(
                source=rel_path,
                category="Backup",
                destination=(dst_resolved / rel_path).as_posix(),
                size_display=format_size(size_bytes),
                status=status,
                size_bytes=size_bytes,
            )
        )

    return BackupPreview(
        source=src_resolved,
        destination=dst_resolved,
        snapshot=source_snap,
        existing_dest=existing_dest,
        recursive=recursive,
        ignore_suffixes=ignore_suffixes,
        rows=tuple(rows),
        collision_count=collisions,
    )


def format_organize_plan_summary(plan: OrganizePlan) -> str:
    """Format an actionable, user-facing summary of an OrganizePlan."""
    lines = [
        f"Folder: {plan.root}",
        "Mode: Preview (dry-run — zero files modified)",
        f"Planned moves: {len(plan.actions)}",
    ]
    if plan.skipped_links or plan.skipped_special:
        lines.append(
            f"Skipped: {plan.skipped_links} symlink(s), "
            f"{plan.skipped_special} special file(s)"
        )
    if plan.excluded_directories:
        lines.append(
            f"Excluded top-level directories (.orderly / categories): "
            f"{plan.excluded_directories}"
        )
    if plan.errors:
        lines.append("")
        lines.append(f"Blocked by {len(plan.errors)} issue(s):")
        for err in plan.errors:
            lines.append(f"  - [{err.code}] {err.message}")
            if err.code == "history_error":
                hint = explain_history_error(err.message)
                if hint != err.message:
                    lines.append(f"    How to fix: {hint}")
    elif not plan.actions:
        lines.append("Nothing to organize — folder has no eligible files to move.")
    else:
        total_bytes = sum(a.size_bytes for a in plan.actions)
        lines.append(f"Total planned volume: {format_size(total_bytes)}")
        lines.append("Click 'Execute...' and confirm to apply these moves.")
    return "\n".join(lines)


def format_organize_result_summary(result: OrganizeResult) -> str:
    """Format an actionable summary after organize dry-run or execution."""
    lines = [
        f"Folder: {result.root}",
        f"Status: {result.status} ({'executed' if result.executed else 'no changes'})",
    ]
    if result.run_id:
        lines.append(f"Run ID (for Undo): {result.run_id}")
    moved = sum(1 for a in result.actions if a.state == "moved")
    if result.executed:
        lines.append(f"Files moved: {moved} / {len(result.actions)}")
    if result.created_directories:
        lines.append(f"Created directories: {len(result.created_directories)}")
    if result.pruned_directories:
        lines.append(f"Pruned empty directories: {len(result.pruned_directories)}")
    if result.errors:
        lines.append("")
        lines.append(f"Errors ({len(result.errors)}):")
        for err in result.errors:
            lines.append(f"  - [{err.code}] {err.message}")
    return "\n".join(lines)


def format_undo_result_summary(result: UndoResult) -> str:
    """Format an actionable summary after undo execution."""
    lines = [
        f"Folder: {result.root}",
        f"Run ID: {result.run_id}",
        f"Undo status: {result.status}",
    ]
    restored = sum(1 for a in result.actions if a.state == "restored")
    if result.executed:
        lines.append(f"Files restored: {restored} / {len(result.actions)}")
    if result.errors:
        lines.append("")
        lines.append(f"Errors ({len(result.errors)}):")
        for err in result.errors:
            lines.append(f"  - [{err.code}] {err.message}")
    return "\n".join(lines)


def format_backup_preview_summary(preview: BackupPreview) -> str:
    """Format an actionable summary of a read-only backup preview."""
    lines = [
        f"Source: {preview.source}",
        f"Destination: {preview.destination}",
        "Mode: Preview (dry-run — destination untouched)",
        f"Files discovered: {preview.snapshot.file_count}",
    ]
    if preview.snapshot.empty_dirs:
        lines.append(f"Empty subdirectories: {len(preview.snapshot.empty_dirs)}")
    if preview.collision_count:
        lines.append(
            f"Existing destination collisions: {preview.collision_count} "
            "(will be saved with non-overwriting versioned names)"
        )
    if preview.snapshot.skipped_links or preview.snapshot.skipped_special:
        lines.append(
            f"Skipped: {preview.snapshot.skipped_links} symlink(s), "
            f"{preview.snapshot.skipped_special} special file(s)"
        )
    if preview.snapshot.errors:
        lines.append("")
        lines.append(f"Scan warnings ({len(preview.snapshot.errors)}):")
        for err in preview.snapshot.errors:
            loc = f" ({err.path})" if err.path else ""
            lines.append(f"  - [{err.code}]{loc} {err.message}")
    elif preview.snapshot.is_empty:
        lines.append("Source folder contains no eligible files to back up.")
    else:
        lines.append("Originals are never deleted or moved during backups.")
    return "\n".join(lines)


def _friendly_error_message(exc: Exception) -> str:
    """Convert any exception into a concise user-facing message without tracebacks."""
    if isinstance(exc, OrderlyGuiError):
        return str(exc)
    if isinstance(exc, PermissionError):
        return f"Permission denied: {exc.filename or exc}"
    if isinstance(exc, FileNotFoundError):
        return f"Path not found: {exc.filename or exc}"
    if isinstance(exc, OSError):
        return f"Filesystem error: {exc.strerror or exc}"
    detail = str(exc).strip()
    return detail if detail else f"Unexpected error ({type(exc).__name__})."


type BackupExecutorFn = Callable[
    [BackupPreview, threading.Event, Callable[[float, str], None]],
    tuple[str, str],
]


class GuiController:
    """Headless, thread-safe coordinator between GUI widgets and core backend APIs.

    Designed so all validation, state transitions, worker threading, queue polling,
    cancellation, filtering/sorting, and confirmation logic can be tested directly
    without a display.
    """

    def __init__(
        self,
        *,
        backup_executor: BackupExecutorFn | None = None,
    ) -> None:
        self.state = GuiState()
        self.event_queue: queue.Queue[JobEvent] = queue.Queue()
        self._cancel_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._backup_executor = backup_executor

    @property
    def worker_alive(self) -> bool:
        """True if a background worker thread is currently running."""
        return self._worker_thread is not None and self._worker_thread.is_alive()

    def control_states(self) -> ControlStates:
        """Compute deterministic enabled/disabled states for every UI control."""
        if self.state.is_busy:
            return ControlStates(
                inputs_enabled=False,
                preview_enabled=False,
                execute_enabled=False,
                undo_enabled=False,
                cancel_enabled=True,
                mode_switch_enabled=False,
                archive_history_enabled=False,
            )

        if self.state.mode == "organize":
            can_exec = (
                self.state.organize_plan is not None
                and self.state.organize_plan.can_execute
            )
            has_runs = bool(
                self.state.run_history is not None
                and self.state.run_history.runs
                and self.state.selected_run_id
            )
            return ControlStates(
                inputs_enabled=True,
                preview_enabled=bool(self.state.source_path.strip()),
                execute_enabled=can_exec,
                undo_enabled=has_runs,
                cancel_enabled=False,
                mode_switch_enabled=True,
                archive_history_enabled=self.state.can_archive_stale_history,
            )

        # Backup mode
        can_preview = bool(
            self.state.source_path.strip() and self.state.destination_path.strip()
        )
        can_exec_backup = (
            self.state.backup_preview is not None
            and self.state.backup_preview.can_execute
            and self._backup_executor is not None
        )
        return ControlStates(
            inputs_enabled=True,
            preview_enabled=can_preview,
            execute_enabled=can_exec_backup,
            undo_enabled=False,
            cancel_enabled=False,
            mode_switch_enabled=True,
            archive_history_enabled=False,
        )

    def visible_preview_rows(self) -> tuple[PreviewRow, ...]:
        """Return currently filtered and sorted preview rows."""
        return filter_and_sort_rows(
            self.state.preview_rows,
            query=self.state.filter_query,
            category=self.state.filter_category,
            sort_column=self.state.sort_column,
            descending=self.state.sort_descending,
        )

    def set_filter(
        self,
        *,
        query: str | None = None,
        category: str | None = None,
    ) -> None:
        if query is not None:
            self.state.filter_query = query
        if category is not None:
            self.state.filter_category = category

    def toggle_sort(self, column: SortColumn) -> None:
        """Sort by ``column``, toggling ascending/descending if already active."""
        if self.state.sort_column == column:
            self.state.sort_descending = not self.state.sort_descending
        else:
            self.state.sort_column = column
            self.state.sort_descending = False

    def invalidate_previews(self) -> None:
        """Clear stale plans whenever paths or options change."""
        self.state.organize_plan = None
        self.state.undo_plan = None
        self.state.backup_preview = None
        self.state.preview_rows = ()
        self.state.filter_category = "All"
        self.state.warning_banner_text = ""
        self.state.can_archive_stale_history = False

    def set_mode(self, mode: ModeName) -> None:
        if self.state.is_busy:
            return
        if self.state.mode != mode:
            self.state.mode = mode
            self.invalidate_previews()
            self.state.last_error = None
            self.state.status_text = (
                "Organize In-Place mode — preview before moving files."
                if mode == "organize"
                else "Backup to Vault mode — preview before copying files."
            )

    def set_paths(
        self,
        *,
        source: str | None = None,
        destination: str | None = None,
        config: str | None = None,
    ) -> None:
        if self.state.is_busy:
            return
        changed = False
        if source is not None and source != self.state.source_path:
            self.state.source_path = source
            self.state.run_history = None
            self.state.selected_run_id = ""
            changed = True
        if destination is not None and destination != self.state.destination_path:
            self.state.destination_path = destination
            changed = True
        if config is not None and config != self.state.config_path:
            self.state.config_path = config
            changed = True
        if changed:
            self.invalidate_previews()
            self.state.last_error = None

    def set_options(
        self,
        *,
        allow_copy: bool | None = None,
        prune_empty_dirs: bool | None = None,
        backup_recursive: bool | None = None,
        ignore_suffixes_text: str | None = None,
    ) -> None:
        if self.state.is_busy:
            return
        changed = False
        if allow_copy is not None and allow_copy != self.state.allow_copy:
            self.state.allow_copy = allow_copy
            changed = True
        if (
            prune_empty_dirs is not None
            and prune_empty_dirs != self.state.prune_empty_dirs
        ):
            self.state.prune_empty_dirs = prune_empty_dirs
            changed = True
        if (
            backup_recursive is not None
            and backup_recursive != self.state.backup_recursive
        ):
            self.state.backup_recursive = backup_recursive
            changed = True
        if (
            ignore_suffixes_text is not None
            and ignore_suffixes_text != self.state.ignore_suffixes_text
        ):
            self.state.ignore_suffixes_text = ignore_suffixes_text
            changed = True
        if changed:
            self.invalidate_previews()

    def validate_current_inputs(self) -> str | None:
        """Validate selected paths synchronously without writing anything.

        Returns an actionable error message if invalid, or None if valid.
        """
        try:
            if self.state.mode == "organize":
                validate_directory_root(self.state.source_path)
            else:
                validate_source_destination(
                    self.state.source_path,
                    self.state.destination_path,
                )
        except OrderlyGuiError as exc:
            self.state.last_error = str(exc)
            return str(exc)
        self.state.last_error = None
        return None

    def build_execute_confirmation_message(self) -> str | None:
        """Return confirmation prompt text before executing, or None if blocked."""
        if self.state.mode == "organize":
            plan = self.state.organize_plan
            if plan is None or not plan.can_execute:
                return None
            total = format_size(sum(a.size_bytes for a in plan.actions))
            return (
                f"Organize {len(plan.actions)} file(s) ({total}) in-place inside:\n\n"
                f"{plan.root}\n\n"
                "Changes are journaled in .orderly/ so you can undo this run later.\n"
                "Proceed with execution?"
            )

        preview = self.state.backup_preview
        if preview is None or not preview.can_execute:
            return None
        return (
            f"Back up {preview.snapshot.file_count} file(s) from:\n"
            f"  {preview.source}\n"
            f"to:\n"
            f"  {preview.destination}\n\n"
            "Existing files at the destination will never be overwritten, and "
            "originals will not be deleted or moved.\n"
            "Proceed with backup?"
        )

    def build_undo_confirmation_message(self) -> str | None:
        """Return confirmation prompt text before undoing a recorded run."""
        run_id = self.state.selected_run_id.strip()
        if not run_id or not self.state.source_path.strip():
            return None
        return (
            f"Restore files from run {run_id} inside:\n\n"
            f"{self.state.source_path}\n\n"
            "Orderly verifies SHA-256 checksums before moving files back.\n"
            "Proceed with undo?"
        )

    def build_archive_history_confirmation_message(self) -> str | None:
        """Return confirmation prompt text before archiving stale .orderly journals."""
        if (
            not self.state.can_archive_stale_history
            or not self.state.source_path.strip()
        ):
            return None
        return (
            "Move stale or corrupted .orderly/ journal file(s) inside:\n\n"
            f"{self.state.source_path}\n\n"
            "into .orderly/archived_history/<timestamp>/ and re-run Preview?\n\n"
            "Your user files and .orderly/config.json will not be deleted or modified."
        )

    def request_cancel(self) -> bool:
        """Signal the active background worker to cancel cooperatively."""
        if not self.state.is_busy:
            return False
        self._cancel_event.set()
        self.state.cancel_requested = True
        self.state.status_text = (
            "Cancellation requested — finishing active step safely..."
        )
        return True

    def _start_worker(
        self,
        job_type: str,
        status_message: str,
        target: Callable[[threading.Event], None],
    ) -> bool:
        if self.state.is_busy:
            return False
        self._cancel_event.clear()
        self.state.is_busy = True
        self.state.active_job = job_type
        self.state.cancel_requested = False
        self.state.last_error = None
        self.state.progress = 0.1
        self.state.status_text = status_message

        def _runner() -> None:
            self.event_queue.put(
                JobEvent(
                    kind="started",
                    job_type=job_type,
                    message=status_message,
                    progress=0.15,
                )
            )
            try:
                target(self._cancel_event)
            except Exception as exc:  # Isolated worker boundary
                logger.exception("Background GUI job '%s' failed", job_type)
                self.event_queue.put(
                    JobEvent(
                        kind="error",
                        job_type=job_type,
                        message=_friendly_error_message(exc),
                        progress=0.0,
                    )
                )

        self._worker_thread = threading.Thread(
            target=_runner,
            name=f"orderly-gui-{job_type}",
            daemon=True,
        )
        self._worker_thread.start()
        return True

    def start_preview(self) -> str | None:
        """Start a read-only preview worker for the current mode.

        Returns a validation error string immediately if inputs are invalid,
        or None once the background preview job has started.
        """
        err = self.validate_current_inputs()
        if err is not None:
            return err

        if self.state.mode == "organize":
            source = self.state.source_path
            config = self.state.config_path.strip() or None
            allow_copy = self.state.allow_copy
            prune_empty = self.state.prune_empty_dirs

            def _run_organize_preview(cancel: threading.Event) -> None:
                if cancel.is_set():
                    self.event_queue.put(
                        JobEvent(
                            kind="cancelled",
                            job_type="preview_organize",
                            message="Preview cancelled.",
                            progress=0.0,
                        )
                    )
                    return
                self.event_queue.put(
                    JobEvent(
                        kind="progress",
                        job_type="preview_organize",
                        message="Scanning folder and planning moves (read-only)...",
                        progress=0.4,
                    )
                )
                plan = preview_organize(
                    source,
                    config_path=config,
                    allow_copy=allow_copy,
                    prune_empty_dirs=prune_empty,
                )
                if cancel.is_set():
                    self.event_queue.put(
                        JobEvent(
                            kind="cancelled",
                            job_type="preview_organize",
                            message="Preview cancelled.",
                            progress=0.0,
                        )
                    )
                    return
                history = list_runs(source, config_path=config)
                self.event_queue.put(
                    JobEvent(
                        kind="finished",
                        job_type="preview_organize",
                        message=(
                            f"Preview ready: {len(plan.actions)} move(s) planned."
                            if not plan.has_errors
                            else f"Preview blocked: {len(plan.errors)} issue(s) found."
                        ),
                        progress=1.0,
                        payload=(plan, history),
                    )
                )

            self._start_worker(
                "preview_organize",
                "Building read-only organization preview...",
                _run_organize_preview,
            )
            return None

        # Backup preview mode
        source = self.state.source_path
        destination = self.state.destination_path
        recursive = self.state.backup_recursive
        suffixes = parse_ignore_suffixes(self.state.ignore_suffixes_text)

        def _run_backup_preview(cancel: threading.Event) -> None:
            if cancel.is_set():
                self.event_queue.put(
                    JobEvent(
                        kind="cancelled",
                        job_type="preview_backup",
                        message="Backup preview cancelled.",
                        progress=0.0,
                    )
                )
                return
            self.event_queue.put(
                JobEvent(
                    kind="progress",
                    job_type="preview_backup",
                    message="Scanning source and destination (read-only)...",
                    progress=0.45,
                )
            )
            preview = build_backup_preview(
                source,
                destination,
                recursive=recursive,
                ignore_suffixes=suffixes,
            )
            if cancel.is_set():
                self.event_queue.put(
                    JobEvent(
                        kind="cancelled",
                        job_type="preview_backup",
                        message="Backup preview cancelled.",
                        progress=0.0,
                    )
                )
                return
            self.event_queue.put(
                JobEvent(
                    kind="finished",
                    job_type="preview_backup",
                    message=(
                        f"Backup preview ready: {preview.snapshot.file_count} file(s)."
                    ),
                    progress=1.0,
                    payload=preview,
                )
            )

        self._start_worker(
            "preview_backup",
            "Building read-only backup preview...",
            _run_backup_preview,
        )
        return None

    def start_archive_stale_history(self, *, confirmed: bool) -> str | None:
        """Archive stale/corrupted .orderly journals and refresh preview."""
        if not confirmed:
            return "Archive cancelled: explicit confirmation is required."
        if self.state.mode != "organize":
            return "Stale history archiving applies to Organize mode only."
        err = self.validate_current_inputs()
        if err is not None:
            return err

        source = self.state.source_path
        config = self.state.config_path.strip() or None
        allow_copy = self.state.allow_copy
        prune_empty = self.state.prune_empty_dirs

        def _run_archive(cancel: threading.Event) -> None:
            if cancel.is_set():
                self.event_queue.put(
                    JobEvent(
                        kind="cancelled",
                        job_type="archive_history",
                        message="Archive cancelled before starting.",
                        progress=0.0,
                    )
                )
                return
            self.event_queue.put(
                JobEvent(
                    kind="progress",
                    job_type="archive_history",
                    message="Archiving stale .orderly journal file(s)...",
                    progress=0.4,
                )
            )
            archive_res = archive_stale_history(
                source, config_path=config, execute=True
            )
            self.event_queue.put(
                JobEvent(
                    kind="progress",
                    job_type="archive_history",
                    message="Refreshing organization preview...",
                    progress=0.75,
                )
            )
            plan = preview_organize(
                source,
                config_path=config,
                allow_copy=allow_copy,
                prune_empty_dirs=prune_empty,
            )
            history = list_runs(source, config_path=config)
            status_msg = (
                f"Archived {len(archive_res.archived_files)} stale journal file(s); "
                f"preview ready ({len(plan.actions)} move(s))."
                if archive_res.ok and not plan.has_errors
                else "Stale history archive finished; review remaining issues."
            )
            self.event_queue.put(
                JobEvent(
                    kind="finished",
                    job_type="archive_history",
                    message=status_msg,
                    progress=1.0,
                    payload=(archive_res, plan, history),
                )
            )

        self._start_worker(
            "archive_history",
            "Archiving stale .orderly history...",
            _run_archive,
        )
        return None

    def start_analyze(self) -> str | None:
        """Start a read-only folder analysis worker (Organize mode)."""
        err = self.validate_current_inputs()
        if err is not None:
            return err

        source = self.state.source_path
        config = self.state.config_path.strip() or None

        def _run_analyze(cancel: threading.Event) -> None:
            if cancel.is_set():
                self.event_queue.put(
                    JobEvent(
                        kind="cancelled",
                        job_type="analyze",
                        message="Analysis cancelled.",
                        progress=0.0,
                    )
                )
                return
            analysis = analyze_folder(source, config_path=config)
            if cancel.is_set():
                self.event_queue.put(
                    JobEvent(
                        kind="cancelled",
                        job_type="analyze",
                        message="Analysis cancelled.",
                        progress=0.0,
                    )
                )
                return
            self.event_queue.put(
                JobEvent(
                    kind="finished",
                    job_type="analyze",
                    message=f"Analyzed {analysis.file_count} file(s).",
                    progress=1.0,
                    payload=analysis,
                )
            )

        self._start_worker("analyze", "Analyzing folder (read-only)...", _run_analyze)
        return None

    def start_execute(self, *, confirmed: bool) -> str | None:
        """Start confirmed execution for the active mode.

        Refuses to mutate files unless ``confirmed=True``.
        """
        if not confirmed:
            return "Execution cancelled: explicit confirmation is required."

        if self.state.mode == "organize":
            plan = self.state.organize_plan
            if plan is None or not plan.can_execute:
                return "Run a clean Preview before executing organization."
            source = str(plan.root)
            config = self.state.config_path.strip() or None

            def _run_execute_organize(cancel: threading.Event) -> None:
                if cancel.is_set():
                    self.event_queue.put(
                        JobEvent(
                            kind="cancelled",
                            job_type="execute_organize",
                            message="Organization cancelled before starting.",
                            progress=0.0,
                        )
                    )
                    return
                self.event_queue.put(
                    JobEvent(
                        kind="progress",
                        job_type="execute_organize",
                        message="Executing verified orderly moves...",
                        progress=0.5,
                    )
                )
                result = execute_organize(plan, execute=True)
                history = list_runs(source, config_path=config)
                self.event_queue.put(
                    JobEvent(
                        kind="finished",
                        job_type="execute_organize",
                        message=(
                            f"Organization complete (run {result.run_id})."
                            if result.ok
                            else f"Organization finished with status: {result.status}."
                        ),
                        progress=1.0,
                        payload=(result, history),
                    )
                )

            self._start_worker(
                "execute_organize",
                "Executing organization moves...",
                _run_execute_organize,
            )
            return None

        # Backup execute mode
        preview = self.state.backup_preview
        if preview is None or not preview.can_execute:
            return "Run a clean Backup Preview before executing."
        if self._backup_executor is None:
            return "Backup execution backend is not configured."

        executor = self._backup_executor

        def _run_execute_backup(cancel: threading.Event) -> None:
            if cancel.is_set():
                self.event_queue.put(
                    JobEvent(
                        kind="cancelled",
                        job_type="execute_backup",
                        message="Backup cancelled before starting.",
                        progress=0.0,
                    )
                )
                return

            def _report(fraction: float, msg: str) -> None:
                self.event_queue.put(
                    JobEvent(
                        kind="progress",
                        job_type="execute_backup",
                        message=msg,
                        progress=max(0.0, min(1.0, fraction)),
                    )
                )

            status_msg, summary_msg = executor(preview, cancel, _report)
            if cancel.is_set():
                self.event_queue.put(
                    JobEvent(
                        kind="cancelled",
                        job_type="execute_backup",
                        message=status_msg,
                        progress=0.0,
                        payload=summary_msg,
                    )
                )
                return
            self.event_queue.put(
                JobEvent(
                    kind="finished",
                    job_type="execute_backup",
                    message=status_msg,
                    progress=1.0,
                    payload=summary_msg,
                )
            )

        self._start_worker(
            "execute_backup",
            "Backing up files safely...",
            _run_execute_backup,
        )
        return None

    def start_undo(self, *, confirmed: bool) -> str | None:
        """Start confirmed undo for the selected orderly run ID."""
        if not confirmed:
            return "Undo cancelled: explicit confirmation is required."
        err = self.validate_current_inputs()
        if err is not None:
            return err
        run_id = self.state.selected_run_id.strip()
        if not run_id:
            return "Select a recorded run ID before undoing."

        source = self.state.source_path
        config = self.state.config_path.strip() or None

        def _run_undo(cancel: threading.Event) -> None:
            if cancel.is_set():
                self.event_queue.put(
                    JobEvent(
                        kind="cancelled",
                        job_type="execute_undo",
                        message="Undo cancelled before starting.",
                        progress=0.0,
                    )
                )
                return
            self.event_queue.put(
                JobEvent(
                    kind="progress",
                    job_type="execute_undo",
                    message=f"Verifying run {run_id} and restoring files...",
                    progress=0.45,
                )
            )
            plan = preview_undo(source, run_id, config_path=config)
            result = execute_undo(plan, execute=True)
            history = list_runs(source, config_path=config)
            self.event_queue.put(
                JobEvent(
                    kind="finished",
                    job_type="execute_undo",
                    message=(
                        f"Undo complete for run {run_id}."
                        if result.ok
                        else f"Undo blocked ({result.status})."
                    ),
                    progress=1.0,
                    payload=(result, history),
                )
            )

        self._start_worker(
            "execute_undo",
            f"Undoing run {run_id}...",
            _run_undo,
        )
        return None

    def drain_events(self) -> list[JobEvent]:
        """Consume all pending worker events on the UI thread and update state."""
        drained: list[JobEvent] = []
        while True:
            try:
                event = self.event_queue.get_nowait()
            except queue.Empty:
                break
            drained.append(event)
            self._apply_event(event)
        return drained

    def join_worker(self, timeout: float = 5.0) -> None:
        """Wait for the active background worker thread to exit."""
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=timeout)

    def _update_organize_banner(self, plan: OrganizePlan) -> None:
        if not plan.errors:
            self.state.warning_banner_text = ""
            self.state.can_archive_stale_history = False
            return

        history_errs = [e for e in plan.errors if e.code == "history_error"]
        if history_errs:
            explanation = explain_history_error(history_errs[0].message)
            self.state.warning_banner_text = f"Execution blocked: {explanation}"
            self.state.can_archive_stale_history = True
        else:
            first = plan.errors[0]
            extra = (
                f" (+{len(plan.errors) - 1} more — see Summary below)"
                if len(plan.errors) > 1
                else ""
            )
            self.state.warning_banner_text = (
                f"Execution blocked [{first.code}]: {first.message}{extra}"
            )
            self.state.can_archive_stale_history = False

    def _apply_event(self, event: JobEvent) -> None:
        if event.progress is not None:
            self.state.progress = event.progress

        if event.kind in {"started", "progress"}:
            self.state.status_text = event.message
            return

        # Terminal event: unlock controls.
        self.state.is_busy = False
        self.state.active_job = None
        self.state.cancel_requested = False
        self.state.status_text = event.message

        if event.kind == "error":
            self.state.last_error = event.message
            self.state.warning_banner_text = f"Error: {event.message}"
            self.state.can_archive_stale_history = False
            self.state.summary_text = f"Error: {event.message}"
            return

        if event.kind == "cancelled":
            if isinstance(event.payload, str) and event.payload:
                self.state.summary_text = event.payload
            else:
                self.state.summary_text = event.message
            return

        # Finished event
        if event.job_type == "preview_organize":
            plan, history = event.payload
            self.state.organize_plan = plan
            self.state.run_history = history
            self._sync_selected_run(history)
            self.state.preview_rows = build_organize_preview_rows(plan)
            self.state.filter_category = "All"
            self.state.summary_text = format_organize_plan_summary(plan)
            self._update_organize_banner(plan)
            if plan.has_errors:
                self.state.last_error = plan.errors[0].message
        elif event.job_type == "archive_history":
            archive_res, plan, history = event.payload
            self.state.last_archive_result = archive_res
            self.state.organize_plan = plan
            self.state.run_history = history
            self._sync_selected_run(history)
            self.state.preview_rows = build_organize_preview_rows(plan)
            self.state.filter_category = "All"
            self._update_organize_banner(plan)

            prefix_lines: list[str] = []
            if archive_res.archived_files and archive_res.archive_dir is not None:
                prefix_lines.append(
                    f"Archived {len(archive_res.archived_files)} stale journal "
                    f"file(s) to {archive_res.archive_dir}"
                )
            elif archive_res.errors:
                for err in archive_res.errors:
                    prefix_lines.append(f"Archive error [{err.code}]: {err.message}")
            plan_summary = format_organize_plan_summary(plan)
            self.state.summary_text = (
                "\n".join(prefix_lines) + "\n\n" + plan_summary
                if prefix_lines
                else plan_summary
            )
            if plan.has_errors:
                self.state.last_error = plan.errors[0].message
            elif archive_res.errors:
                self.state.last_error = archive_res.errors[0].message
        elif event.job_type == "execute_organize":
            result, history = event.payload
            self.state.last_organize_result = result
            self.state.run_history = history
            self._sync_selected_run(history, preferred=result.run_id)
            self.state.preview_rows = tuple(
                PreviewRow(
                    source=a.source,
                    category=a.category,
                    destination=a.destination,
                    size_display=format_size(a.size_bytes),
                    status=a.state.capitalize(),
                    size_bytes=a.size_bytes,
                )
                for a in result.actions
            )
            self.state.summary_text = format_organize_result_summary(result)
            if result.errors:
                self.state.last_error = result.errors[0].message
                self.state.warning_banner_text = (
                    f"Organization issue: {result.errors[0].message}"
                )
            else:
                self.state.warning_banner_text = ""
            self.state.can_archive_stale_history = False
        elif event.job_type == "execute_undo":
            result, history = event.payload
            self.state.last_undo_result = result
            self.state.run_history = history
            self._sync_selected_run(history)
            self.state.organize_plan = None
            self.state.preview_rows = tuple(
                PreviewRow(
                    source=a.source,
                    category=a.category,
                    destination=a.destination,
                    size_display=format_size(a.size_bytes),
                    status=a.state.capitalize(),
                    size_bytes=a.size_bytes,
                )
                for a in result.actions
            )
            self.state.summary_text = format_undo_result_summary(result)
            if result.errors:
                self.state.last_error = result.errors[0].message
                self.state.warning_banner_text = (
                    f"Undo blocked: {result.errors[0].message}"
                )
            else:
                self.state.warning_banner_text = ""
            self.state.can_archive_stale_history = False
        elif event.job_type == "analyze":
            analysis = event.payload
            lines = [
                f"Folder analysis: {analysis.root}",
                f"Files: {analysis.file_count} | Subfolders: {analysis.folder_count}",
                f"Total size: {format_size(analysis.total_size_bytes)}",
            ]
            for cat in analysis.categories:
                if cat.file_count > 0:
                    lines.append(
                        f"  - {cat.name}: {cat.file_count} file(s) "
                        f"({format_size(cat.size_bytes)})"
                    )
            if analysis.errors:
                lines.append("")
                for err in analysis.errors:
                    lines.append(f"  - [{err.code}] {err.message}")
            self.state.summary_text = "\n".join(lines)
        elif event.job_type == "preview_backup":
            preview = event.payload
            self.state.backup_preview = preview
            self.state.preview_rows = preview.rows
            self.state.filter_category = "All"
            self.state.summary_text = format_backup_preview_summary(preview)
            if preview.snapshot.errors:
                self.state.warning_banner_text = (
                    f"Backup scan had {len(preview.snapshot.errors)} warning(s) — "
                    "see Summary below."
                )
            else:
                self.state.warning_banner_text = ""
            self.state.can_archive_stale_history = False
        elif event.job_type == "execute_backup":
            self.state.backup_preview = None
            self.state.warning_banner_text = ""
            self.state.can_archive_stale_history = False
            if isinstance(event.payload, str):
                self.state.summary_text = event.payload

    def _sync_selected_run(
        self,
        history: RunHistoryResult | None,
        *,
        preferred: str | None = None,
    ) -> None:
        if history is None or not history.runs:
            self.state.selected_run_id = ""
            return
        ids = [r.run_id for r in history.runs]
        if preferred and preferred in ids:
            self.state.selected_run_id = preferred
            return
        if self.state.selected_run_id in ids:
            return
        undoable = [r.run_id for r in history.runs if r.status != "undone"]
        self.state.selected_run_id = undoable[-1] if undoable else ids[-1]


def _default_backup_executor() -> BackupExecutorFn | None:
    """Resolve Phase 4 vault backup executor lazily when available."""
    try:
        watcher_mod = importlib.import_module("orderly_gui.watcher")
    except ImportError:
        return None
    execute_backup_plan = getattr(watcher_mod, "execute_backup_plan", None)
    if execute_backup_plan is None:
        return None

    def _exec(
        preview: BackupPreview,
        cancel: threading.Event,
        report: Callable[[float, str], None],
    ) -> tuple[str, str]:
        result = execute_backup_plan(
            preview.source,
            preview.destination,
            recursive=preview.recursive,
            ignore_suffixes=preview.ignore_suffixes,
            execute=True,
            verify_sha256=True,
            cancel_event=cancel,
            progress_callback=report,
        )
        lines = [
            f"Source: {preview.source}",
            f"Destination: {preview.destination}",
            f"Status: {result.status}",
            f"Copied: {result.copied_count} | Skipped: {result.skipped_count} "
            f"| Failed: {result.failed_count}",
        ]
        if result.errors:
            lines.append("")
            for err in result.errors:
                loc = f" ({err.path})" if err.path else ""
                lines.append(f"  - [{err.code}]{loc} {err.message}")
        status_line = (
            f"Backup complete: {result.copied_count} file(s) copied."
            if result.ok
            else f"Backup finished with {result.failed_count} error(s)."
        )
        return status_line, "\n".join(lines)

    return _exec


def _row_status_tag(status: str, index: int) -> str:
    lowered = status.lower()
    if "blocked" in lowered or "failed" in lowered:
        return "blocked"
    if "collision" in lowered or "version" in lowered:
        return "collision"
    if lowered in {"moved", "restored", "copied"}:
        return "done"
    return "even" if index % 2 == 0 else "odd"


def create_app(
    *,
    initial_source: Path | None = None,
    initial_destination: Path | None = None,
    initial_config: Path | None = None,
    controller: GuiController | None = None,
) -> Any:
    """Create and configure the CustomTkinter desktop window."""
    import customtkinter as ctk

    ctk.set_appearance_mode("System")
    ctk.set_default_color_theme("blue")

    ctrl = controller or GuiController(backup_executor=_default_backup_executor())
    if initial_source is not None:
        ctrl.set_paths(source=str(initial_source))
    if initial_destination is not None:
        ctrl.set_paths(destination=str(initial_destination))
    if initial_config is not None:
        ctrl.set_paths(config=str(initial_config))

    class OrderlyApp(ctk.CTk):
        """Main CustomTkinter application window."""

        POLL_INTERVAL_MS = 60

        def __init__(self) -> None:
            super().__init__()
            self.controller = ctrl
            self._poll_after_id: str | None = None
            self._run_label_to_id: dict[str, str] = {}
            self._tree_style = ttk.Style(self)

            self.title("Orderly Desktop — Safe Organizer & Backup Vault")
            self.geometry("1040x760")
            self.minsize(860, 620)

            self._build_layout()
            self._apply_treeview_theme()
            self._sync_inputs_from_state()
            self._refresh_ui()
            self.protocol("WM_DELETE_WINDOW", self._on_close)
            self._schedule_poll()

        def _build_layout(self) -> None:
            self.grid_columnconfigure(0, weight=1)
            self.grid_rowconfigure(3, weight=1)

            # Row 0: Header with prominent mode switcher + appearance selector
            header = ctk.CTkFrame(self)
            header.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
            header.grid_columnconfigure(1, weight=1)

            title_box = ctk.CTkFrame(header, fg_color="transparent")
            title_box.grid(row=0, column=0, padx=12, pady=(8, 8), sticky="w")
            ctk.CTkLabel(
                title_box,
                text="Orderly Desktop",
                font=ctk.CTkFont(size=18, weight="bold"),
            ).pack(anchor="w")
            self.mode_subtitle = ctk.CTkLabel(
                title_box,
                text=MODE_DESCRIPTIONS[self.controller.state.mode],
                font=ctk.CTkFont(size=12),
                text_color=("gray35", "gray72"),
            )
            self.mode_subtitle.pack(anchor="w")

            self.mode_var = tk.StringVar(value=MODE_LABELS[self.controller.state.mode])
            self.mode_switch = ctk.CTkSegmentedButton(
                header,
                values=[MODE_LABELS["organize"], MODE_LABELS["backup"]],
                variable=self.mode_var,
                command=self._on_mode_change,
            )
            self.mode_switch.grid(row=0, column=1, padx=12, pady=10, sticky="e")

            self.theme_var = tk.StringVar(value=self.controller.state.appearance_mode)
            self.theme_menu = ctk.CTkOptionMenu(
                header,
                values=["System", "Dark", "Light"],
                variable=self.theme_var,
                command=self._on_theme_change,
                width=96,
            )
            self.theme_menu.grid(row=0, column=2, padx=(0, 12), pady=10, sticky="e")

            # Row 1: Context-aware path & option form
            self.form = ctk.CTkFrame(self)
            self.form.grid(row=1, column=0, sticky="ew", padx=12, pady=6)
            self.form.grid_columnconfigure(1, weight=1)

            # Form Row 0: Target/Source folder (always shown)
            self.source_label = ctk.CTkLabel(self.form, text="Target Folder:")
            self.source_label.grid(row=0, column=0, padx=10, pady=6, sticky="w")
            self.source_var = tk.StringVar()
            self.source_entry = ctk.CTkEntry(self.form, textvariable=self.source_var)
            self.source_entry.grid(row=0, column=1, padx=6, pady=6, sticky="ew")
            self.source_entry.bind("<KeyRelease>", self._on_text_edited)
            self.source_btns = ctk.CTkFrame(self.form, fg_color="transparent")
            self.source_btns.grid(row=0, column=2, padx=(4, 10), pady=6, sticky="e")
            self.source_browse_btn = ctk.CTkButton(
                self.source_btns,
                text="Browse...",
                width=88,
                command=self._browse_source,
            )
            self.source_browse_btn.pack(side="left", padx=(0, 6))
            self.source_open_btn = ctk.CTkButton(
                self.source_btns,
                text="Open",
                width=64,
                fg_color=("gray75", "gray30"),
                text_color=("gray10", "gray95"),
                command=self._open_source_folder,
            )
            self.source_open_btn.pack(side="left")

            # Form Row 1: Destination folder (Backup mode only)
            self.dest_label = ctk.CTkLabel(self.form, text="Destination Vault:")
            self.dest_var = tk.StringVar()
            self.dest_entry = ctk.CTkEntry(self.form, textvariable=self.dest_var)
            self.dest_entry.bind("<KeyRelease>", self._on_text_edited)
            self.dest_btns = ctk.CTkFrame(self.form, fg_color="transparent")
            self.dest_browse_btn = ctk.CTkButton(
                self.dest_btns,
                text="Browse...",
                width=88,
                command=self._browse_destination,
            )
            self.dest_browse_btn.pack(side="left", padx=(0, 6))
            self.dest_open_btn = ctk.CTkButton(
                self.dest_btns,
                text="Open",
                width=64,
                fg_color=("gray75", "gray30"),
                text_color=("gray10", "gray95"),
                command=self._open_dest_folder,
            )
            self.dest_open_btn.pack(side="left")

            # Form Row 2: Config JSON (Organize mode only)
            self.config_label = ctk.CTkLabel(self.form, text="Config JSON (optional):")
            self.config_var = tk.StringVar()
            self.config_entry = ctk.CTkEntry(self.form, textvariable=self.config_var)
            self.config_entry.bind("<KeyRelease>", self._on_text_edited)
            self.config_btns = ctk.CTkFrame(self.form, fg_color="transparent")
            self.config_browse_btn = ctk.CTkButton(
                self.config_btns,
                text="Browse...",
                width=88,
                command=self._browse_config,
            )
            self.config_browse_btn.pack(side="left", padx=(0, 6))
            self.config_clear_btn = ctk.CTkButton(
                self.config_btns,
                text="Clear",
                width=64,
                fg_color=("gray75", "gray30"),
                text_color=("gray10", "gray95"),
                command=self._clear_config,
            )
            self.config_clear_btn.pack(side="left")

            # Form Row 3: Ignore suffixes (Backup mode only)
            self.suffix_label = ctk.CTkLabel(self.form, text="Ignore Suffixes:")
            self.suffix_var = tk.StringVar()
            self.suffix_entry = ctk.CTkEntry(self.form, textvariable=self.suffix_var)
            self.suffix_entry.bind("<KeyRelease>", self._on_suffix_edited)

            # Form Row 4: Mode-specific options + Save Example JSON button
            self.options_row = ctk.CTkFrame(self.form, fg_color="transparent")
            self.options_row.grid(
                row=4, column=0, columnspan=3, sticky="ew", padx=10, pady=(4, 8)
            )

            self.allow_copy_var = tk.BooleanVar(value=False)
            self.allow_copy_cb = ctk.CTkCheckBox(
                self.options_row,
                text="Allow cross-device copy",
                variable=self.allow_copy_var,
                command=self._on_option_change,
            )

            self.prune_dirs_var = tk.BooleanVar(value=False)
            self.prune_dirs_cb = ctk.CTkCheckBox(
                self.options_row,
                text="Prune empty dirs",
                variable=self.prune_dirs_var,
                command=self._on_option_change,
            )

            self.recursive_var = tk.BooleanVar(value=True)
            self.recursive_cb = ctk.CTkCheckBox(
                self.options_row,
                text="Recursive backup scan",
                variable=self.recursive_var,
                command=self._on_option_change,
            )

            self.save_example_btn = ctk.CTkButton(
                self.options_row,
                text="Save Example JSON...",
                width=155,
                fg_color=("gray75", "gray30"),
                text_color=("gray10", "gray95"),
                command=self._save_example_json,
            )
            self.save_example_btn.pack(side="right")

            # Row 2: Highlighted warning/recovery banner (shown only when needed)
            self.alert_frame = ctk.CTkFrame(
                self,
                fg_color=("#fdecec", "#4a1f1f"),
                border_color=("#d9534f", "#c94a4a"),
                border_width=1,
            )
            self.alert_frame.grid_columnconfigure(0, weight=1)
            self.alert_label = ctk.CTkLabel(
                self.alert_frame,
                text="",
                anchor="w",
                justify="left",
                wraplength=760,
                text_color=("#8b1a1a", "#ffd6d6"),
            )
            self.alert_label.grid(row=0, column=0, padx=12, pady=8, sticky="ew")
            self.archive_history_btn = ctk.CTkButton(
                self.alert_frame,
                text="Archive Stale History...",
                width=165,
                fg_color="#b85d00",
                hover_color="#944b00",
                command=self._on_archive_history,
            )

            # Row 3: Preview table with stats strip, filter bar, and sortable headers
            table_frame = ctk.CTkFrame(self)
            table_frame.grid(row=3, column=0, sticky="nsew", padx=12, pady=6)
            table_frame.grid_columnconfigure(0, weight=1)
            table_frame.grid_rowconfigure(1, weight=1)

            table_header = ctk.CTkFrame(table_frame, fg_color="transparent")
            table_header.grid(
                row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=(8, 6)
            )
            table_header.grid_columnconfigure(1, weight=1)

            ctk.CTkLabel(
                table_header,
                text="Preview Plan",
                font=ctk.CTkFont(weight="bold"),
            ).grid(row=0, column=0, sticky="w")

            self.stats_label = ctk.CTkLabel(
                table_header,
                text="No files in preview.",
                text_color=("gray35", "gray72"),
            )
            self.stats_label.grid(row=0, column=1, padx=12, sticky="w")

            self.search_var = tk.StringVar()
            self.search_entry = ctk.CTkEntry(
                table_header,
                textvariable=self.search_var,
                placeholder_text="Filter files...",
                width=180,
            )
            self.search_entry.grid(row=0, column=2, padx=(0, 8))
            self.search_entry.bind("<KeyRelease>", self._on_filter_changed)

            self.category_filter_var = tk.StringVar(value="All")
            self.category_filter_menu = ctk.CTkOptionMenu(
                table_header,
                values=["All"],
                variable=self.category_filter_var,
                command=self._on_category_filter_change,
                width=135,
            )
            self.category_filter_menu.grid(row=0, column=3)

            columns: tuple[SortColumn, ...] = (
                "source",
                "category",
                "destination",
                "size",
                "status",
            )
            self._column_titles: dict[SortColumn, str] = {
                "source": "Source",
                "category": "Category",
                "destination": "Destination",
                "size": "Size",
                "status": "Status",
            }
            self.tree = ttk.Treeview(
                table_frame,
                columns=columns,
                show="headings",
                height=10,
                style="Orderly.Treeview",
            )
            column_specs: tuple[tuple[SortColumn, int, Literal["w", "e"]], ...] = (
                ("source", 250, "w"),
                ("category", 115, "w"),
                ("destination", 310, "w"),
                ("size", 95, "e"),
                ("status", 150, "w"),
            )
            for col, width, anchor in column_specs:
                self.tree.heading(
                    col,
                    text=self._column_titles[col],
                    command=lambda c=col: self._on_sort_column(c),
                )
                self.tree.column(col, width=width, anchor=anchor)

            y_scroll = ttk.Scrollbar(
                table_frame, orient="vertical", command=self.tree.yview
            )
            self.tree.configure(yscrollcommand=y_scroll.set)
            self.tree.grid(row=1, column=0, sticky="nsew", padx=(10, 0), pady=(0, 10))
            y_scroll.grid(row=1, column=1, sticky="ns", padx=(0, 10), pady=(0, 10))

            # Row 4: Action buttons + Organize Undo bar
            actions = ctk.CTkFrame(self)
            actions.grid(row=4, column=0, sticky="ew", padx=12, pady=6)

            self.preview_btn = ctk.CTkButton(
                actions, text="Preview (Dry-Run)", command=self._on_preview
            )
            self.preview_btn.pack(side="left", padx=8, pady=8)

            self.execute_btn = ctk.CTkButton(
                actions,
                text="Execute...",
                fg_color="#1f6aa5",
                command=self._on_execute,
            )
            self.execute_btn.pack(side="left", padx=8, pady=8)

            self.cancel_btn = ctk.CTkButton(
                actions,
                text="Cancel",
                fg_color="#a83232",
                command=self._on_cancel,
            )
            self.cancel_btn.pack(side="left", padx=8, pady=8)

            self.undo_container = ctk.CTkFrame(actions, fg_color="transparent")
            self.run_var = tk.StringVar(value="(no runs)")
            self.run_menu = ctk.CTkOptionMenu(
                self.undo_container,
                values=["(no runs)"],
                variable=self.run_var,
                command=self._on_run_selected,
                width=270,
            )
            self.run_menu.pack(side="right", padx=(8, 0))
            self.undo_btn = ctk.CTkButton(
                self.undo_container, text="Undo Run...", command=self._on_undo
            )
            self.undo_btn.pack(side="right")

            # Row 5: Progress bar + Summary panel
            footer = ctk.CTkFrame(self)
            footer.grid(row=5, column=0, sticky="ew", padx=12, pady=(6, 12))
            footer.grid_columnconfigure(0, weight=1)

            self.status_label = ctk.CTkLabel(footer, text="", anchor="w")
            self.status_label.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))

            self.progress_bar = ctk.CTkProgressBar(footer)
            self.progress_bar.grid(row=1, column=0, sticky="ew", padx=10, pady=4)
            self.progress_bar.set(0.0)

            ctk.CTkLabel(
                footer,
                text="Summary & Details",
                font=ctk.CTkFont(size=12, weight="bold"),
                anchor="w",
            ).grid(row=2, column=0, sticky="ew", padx=10, pady=(4, 2))

            self.summary_box = ctk.CTkTextbox(footer, height=125)
            self.summary_box.grid(row=3, column=0, sticky="ew", padx=10, pady=(0, 10))
            self.summary_box.configure(state="disabled")

        def _apply_treeview_theme(self) -> None:
            is_dark = ctk.get_appearance_mode().lower() == "dark"
            with contextlib.suppress(tk.TclError):
                self._tree_style.theme_use("clam")

            if is_dark:
                bg = "#2b2b2b"
                alt_bg = "#323232"
                fg = "#f0f0f0"
                head_bg = "#1f1f1f"
                head_fg = "#ffffff"
                sel_bg = "#1f6aa5"
                blocked_bg, blocked_fg = "#4b2323", "#ffd0d0"
                collision_bg, collision_fg = "#4a3b18", "#ffe4a3"
                done_bg, done_fg = "#1f422b", "#c8f7d6"
            else:
                bg = "#ffffff"
                alt_bg = "#f5f7fa"
                fg = "#1a1a1a"
                head_bg = "#e6e9ef"
                head_fg = "#1a1a1a"
                sel_bg = "#1f6aa5"
                blocked_bg, blocked_fg = "#fde8e8", "#8b1a1a"
                collision_bg, collision_fg = "#fff4d6", "#7a4f01"
                done_bg, done_fg = "#e6f6ec", "#14532d"

            self._tree_style.configure(
                "Orderly.Treeview",
                background=bg,
                fieldbackground=bg,
                foreground=fg,
                rowheight=26,
                borderwidth=0,
            )
            self._tree_style.configure(
                "Orderly.Treeview.Heading",
                background=head_bg,
                foreground=head_fg,
                relief="flat",
                padding=(6, 5),
            )
            self._tree_style.map(
                "Orderly.Treeview",
                background=[("selected", sel_bg)],
                foreground=[("selected", "#ffffff")],
            )
            self._tree_style.map(
                "Orderly.Treeview.Heading",
                background=[("active", sel_bg)],
                foreground=[("active", "#ffffff")],
            )

            self.tree.tag_configure("even", background=bg, foreground=fg)
            self.tree.tag_configure("odd", background=alt_bg, foreground=fg)
            self.tree.tag_configure(
                "blocked", background=blocked_bg, foreground=blocked_fg
            )
            self.tree.tag_configure(
                "collision", background=collision_bg, foreground=collision_fg
            )
            self.tree.tag_configure("done", background=done_bg, foreground=done_fg)

        def _sync_inputs_from_state(self) -> None:
            st = self.controller.state
            self.mode_var.set(MODE_LABELS[st.mode])
            self.theme_var.set(st.appearance_mode)
            self.source_var.set(st.source_path)
            self.dest_var.set(st.destination_path)
            self.config_var.set(st.config_path)
            self.suffix_var.set(st.ignore_suffixes_text)
            self.allow_copy_var.set(st.allow_copy)
            self.prune_dirs_var.set(st.prune_empty_dirs)
            self.recursive_var.set(st.backup_recursive)

        def _layout_mode_controls(self) -> None:
            mode = self.controller.state.mode
            self.mode_subtitle.configure(text=MODE_DESCRIPTIONS[mode])
            self.source_label.configure(
                text="Target Folder:" if mode == "organize" else "Source Folder:"
            )

            if mode == "organize":
                self.dest_label.grid_remove()
                self.dest_entry.grid_remove()
                self.dest_btns.grid_remove()
                self.suffix_label.grid_remove()
                self.suffix_entry.grid_remove()
                self.recursive_cb.pack_forget()

                self.config_label.grid(row=2, column=0, padx=10, pady=6, sticky="w")
                self.config_entry.grid(row=2, column=1, padx=6, pady=6, sticky="ew")
                self.config_btns.grid(row=2, column=2, padx=(4, 10), pady=6, sticky="e")

                self.allow_copy_cb.pack(side="left", padx=(0, 14))
                self.prune_dirs_cb.pack(side="left", padx=(0, 14))
                self.undo_container.pack(side="right", padx=8, pady=8)
            else:
                self.config_label.grid_remove()
                self.config_entry.grid_remove()
                self.config_btns.grid_remove()
                self.allow_copy_cb.pack_forget()
                self.prune_dirs_cb.pack_forget()
                self.undo_container.pack_forget()

                self.dest_label.grid(row=1, column=0, padx=10, pady=6, sticky="w")
                self.dest_entry.grid(row=1, column=1, padx=6, pady=6, sticky="ew")
                self.dest_btns.grid(row=1, column=2, padx=(4, 10), pady=6, sticky="e")

                self.suffix_label.grid(row=3, column=0, padx=10, pady=6, sticky="w")
                self.suffix_entry.grid(
                    row=3, column=1, columnspan=2, padx=(6, 10), pady=6, sticky="ew"
                )
                self.recursive_cb.pack(side="left", padx=(0, 14))

        def _browse_source(self) -> None:
            title = (
                "Select Folder to Organize"
                if self.controller.state.mode == "organize"
                else "Select Source Folder"
            )
            chosen = filedialog.askdirectory(title=title)
            if chosen:
                self.source_var.set(chosen)
                self.controller.set_paths(source=chosen)
                self._refresh_ui()

        def _browse_destination(self) -> None:
            chosen = filedialog.askdirectory(title="Select Destination Backup Vault")
            if chosen:
                self.dest_var.set(chosen)
                self.controller.set_paths(destination=chosen)
                self._refresh_ui()

        def _browse_config(self) -> None:
            chosen = filedialog.askopenfilename(
                title="Select Orderly Config JSON",
                filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
            )
            if chosen:
                self.config_var.set(chosen)
                self.controller.set_paths(config=chosen)
                self._refresh_ui()

        def _clear_config(self) -> None:
            self.config_var.set("")
            self.controller.set_paths(config="")
            self._refresh_ui()

        def _open_source_folder(self) -> None:
            err = open_in_file_manager(self.source_var.get())
            if err is not None:
                messagebox.showinfo("Open Folder", err)

        def _open_dest_folder(self) -> None:
            err = open_in_file_manager(self.dest_var.get())
            if err is not None:
                messagebox.showinfo("Open Folder", err)

        def _save_example_json(self) -> None:
            kind = (
                "orderly" if self.controller.state.mode == "organize" else "watchtower"
            )
            default_name = (
                "orderly-config.example.json"
                if kind == "orderly"
                else "watchtower-config.example.json"
            )
            chosen = filedialog.asksaveasfilename(
                title=f"Save Example {kind.capitalize()} Config JSON",
                defaultextension=".json",
                initialfile=default_name,
                filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
            )
            if not chosen:
                return
            try:
                saved = write_example_config(chosen, kind=kind)
            except (OSError, ValueError) as exc:
                messagebox.showerror("Save Failed", _friendly_error_message(exc))
                return
            if kind == "orderly":
                self.config_var.set(str(saved))
                self.controller.set_paths(config=str(saved))
                self._refresh_ui()
            messagebox.showinfo(
                "Example Config Saved",
                f"Saved starter {kind} configuration to:\n\n{saved}",
            )

        def _on_text_edited(self, _event: Any = None) -> None:
            self.controller.set_paths(
                source=self.source_var.get(),
                destination=self.dest_var.get(),
                config=self.config_var.get(),
            )
            self._refresh_ui()

        def _on_suffix_edited(self, _event: Any = None) -> None:
            self.controller.set_options(ignore_suffixes_text=self.suffix_var.get())
            self._refresh_ui()

        def _on_mode_change(self, selected: str) -> None:
            mode: ModeName = LABEL_TO_MODE.get(selected, "organize")
            self.controller.set_mode(mode)
            self._refresh_ui()

        def _on_theme_change(self, selected: str) -> None:
            self.controller.state.appearance_mode = selected
            ctk.set_appearance_mode(selected)
            self._apply_treeview_theme()

        def _on_option_change(self) -> None:
            self.controller.set_options(
                allow_copy=self.allow_copy_var.get(),
                prune_empty_dirs=self.prune_dirs_var.get(),
                backup_recursive=self.recursive_var.get(),
            )
            self._refresh_ui()

        def _on_filter_changed(self, _event: Any = None) -> None:
            self.controller.set_filter(query=self.search_var.get())
            self._refresh_table()

        def _on_category_filter_change(self, selected: str) -> None:
            self.controller.set_filter(category=selected)
            self._refresh_table()

        def _on_sort_column(self, col: SortColumn) -> None:
            self.controller.toggle_sort(col)
            self._refresh_table()

        def _on_run_selected(self, selected_label: str) -> None:
            run_id = self._run_label_to_id.get(selected_label, "")
            if run_id:
                self.controller.state.selected_run_id = run_id
            self._refresh_ui()

        def _on_preview(self) -> None:
            self._on_text_edited()
            self._on_suffix_edited()
            err = self.controller.start_preview()
            if err is not None:
                messagebox.showerror("Validation Error", err)
            self._refresh_ui()

        def _on_execute(self) -> None:
            prompt = self.controller.build_execute_confirmation_message()
            if prompt is None:
                messagebox.showwarning(
                    "Preview Required",
                    "Run a clean Preview before executing.",
                )
                return
            confirmed = messagebox.askyesno("Confirm Execution", prompt)
            if not confirmed:
                return
            err = self.controller.start_execute(confirmed=True)
            if err is not None:
                messagebox.showerror("Execution Error", err)
            self._refresh_ui()

        def _on_archive_history(self) -> None:
            prompt = self.controller.build_archive_history_confirmation_message()
            if prompt is None:
                return
            if not messagebox.askyesno("Archive Stale History", prompt):
                return
            err = self.controller.start_archive_stale_history(confirmed=True)
            if err is not None:
                messagebox.showerror("Archive Error", err)
            self._refresh_ui()

        def _on_undo(self) -> None:
            prompt = self.controller.build_undo_confirmation_message()
            if prompt is None:
                messagebox.showwarning(
                    "No Run Selected",
                    "Select a recorded run before undoing.",
                )
                return
            confirmed = messagebox.askyesno("Confirm Undo", prompt)
            if not confirmed:
                return
            err = self.controller.start_undo(confirmed=True)
            if err is not None:
                messagebox.showerror("Undo Error", err)
            self._refresh_ui()

        def _on_cancel(self) -> None:
            self.controller.request_cancel()
            self._refresh_ui()

        def _schedule_poll(self) -> None:
            self._poll_after_id = self.after(self.POLL_INTERVAL_MS, self._poll_queue)

        def _poll_queue(self) -> None:
            events = self.controller.drain_events()
            if events:
                self._refresh_ui()
                for ev in events:
                    if ev.kind == "error":
                        messagebox.showerror("Operation Failed", ev.message)
            self._schedule_poll()

        def _refresh_table(self) -> None:
            st = self.controller.state
            categories = list(available_categories(st.preview_rows))
            self.category_filter_menu.configure(values=categories)
            if st.filter_category not in categories:
                st.filter_category = "All"
            self.category_filter_var.set(st.filter_category)

            visible = self.controller.visible_preview_rows()
            self.stats_label.configure(
                text=format_preview_stats(st.preview_rows, visible)
            )

            for col, base_title in self._column_titles.items():
                if st.sort_column == col:
                    arrow = " ▼" if st.sort_descending else " ▲"
                    self.tree.heading(col, text=f"{base_title}{arrow}")
                else:
                    self.tree.heading(col, text=base_title)

            existing = self.tree.get_children()
            if existing:
                self.tree.delete(*existing)
            for idx, row in enumerate(visible):
                tag = _row_status_tag(row.status, idx)
                self.tree.insert(
                    "",
                    "end",
                    values=(
                        row.source,
                        row.category,
                        row.destination,
                        row.size_display,
                        row.status,
                    ),
                    tags=(tag,),
                )

        def _refresh_ui(self) -> None:
            st = self.controller.state
            controls = self.controller.control_states()

            self._layout_mode_controls()

            input_state = "normal" if controls.inputs_enabled else "disabled"
            for widget in (
                self.source_entry,
                self.source_browse_btn,
                self.source_open_btn,
                self.dest_entry,
                self.dest_browse_btn,
                self.dest_open_btn,
                self.config_entry,
                self.config_browse_btn,
                self.config_clear_btn,
                self.suffix_entry,
                self.allow_copy_cb,
                self.prune_dirs_cb,
                self.recursive_cb,
                self.save_example_btn,
            ):
                widget.configure(state=input_state)

            self.mode_switch.configure(
                state="normal" if controls.mode_switch_enabled else "disabled"
            )
            self.preview_btn.configure(
                state="normal" if controls.preview_enabled else "disabled"
            )
            self.execute_btn.configure(
                state="normal" if controls.execute_enabled else "disabled"
            )
            self.cancel_btn.configure(
                state="normal" if controls.cancel_enabled else "disabled"
            )
            self.undo_btn.configure(
                state="normal" if controls.undo_enabled else "disabled"
            )

            # Warning / Recovery banner
            if st.warning_banner_text:
                self.alert_label.configure(text=st.warning_banner_text)
                self.alert_frame.grid(row=2, column=0, sticky="ew", padx=12, pady=4)
                if st.can_archive_stale_history:
                    self.archive_history_btn.configure(
                        state="normal"
                        if controls.archive_history_enabled
                        else "disabled"
                    )
                    self.archive_history_btn.grid(
                        row=0, column=1, padx=(0, 12), pady=8, sticky="e"
                    )
                else:
                    self.archive_history_btn.grid_remove()
            else:
                self.alert_frame.grid_remove()

            # Human-readable run history dropdown
            self._run_label_to_id.clear()
            if st.run_history is not None and st.run_history.runs:
                labels: list[str] = []
                selected_label = ""
                for run in st.run_history.runs:
                    label = format_run_label(run)
                    self._run_label_to_id[label] = run.run_id
                    labels.append(label)
                    if run.run_id == st.selected_run_id:
                        selected_label = label
                self.run_menu.configure(
                    values=labels,
                    state="normal" if controls.undo_enabled else "disabled",
                )
                self.run_var.set(selected_label or labels[-1])
            else:
                self.run_menu.configure(values=["(no runs)"], state="disabled")
                self.run_var.set("(no runs)")

            # Status, progress, summary (scrolled to top!), and preview table
            self.status_label.configure(text=st.status_text)
            self.progress_bar.set(st.progress)

            self.summary_box.configure(state="normal")
            self.summary_box.delete("1.0", "end")
            self.summary_box.insert("1.0", st.summary_text)
            self.summary_box.see("1.0")
            self.summary_box.configure(state="disabled")

            self._refresh_table()

        def _on_close(self) -> None:
            if self.controller.state.is_busy:
                if not messagebox.askyesno(
                    "Job In Progress",
                    "An operation is currently running. "
                    "Request cancellation and close?",
                ):
                    return
                self.controller.request_cancel()
            if self._poll_after_id is not None:
                self.after_cancel(self._poll_after_id)
                self._poll_after_id = None
            self.controller.join_worker(timeout=2.0)
            self.destroy()

    return OrderlyApp()


def launch_gui(
    *,
    initial_source: Path | None = None,
    initial_destination: Path | None = None,
    initial_config: Path | None = None,
) -> int:
    """Launch the CustomTkinter desktop GUI event loop."""
    app = create_app(
        initial_source=initial_source,
        initial_destination=initial_destination,
        initial_config=initial_config,
    )
    app.mainloop()
    return 0
