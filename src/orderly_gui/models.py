"""Typed data models and domain exceptions for orderly-gui."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

type FileStamp = tuple[int, int]  # (size_bytes, mtime_ns)

_EMPTY_INT_MAPPING: Mapping[str, int] = MappingProxyType({})


class OrderlyGuiError(Exception):
    """Base domain exception with an actionable, user-facing message."""


class PathValidationError(OrderlyGuiError):
    """Raised when top-level root, source, or destination paths are invalid."""


@dataclass(frozen=True)
class OperationError:
    """Structured non-fatal error surfaced to GUI dialogs and CLI output."""

    code: str
    message: str
    path: str | None = None


@dataclass(frozen=True)
class InventorySnapshot:
    """Read-only point-in-time directory inventory."""

    root: Path
    entries: Mapping[str, FileStamp]
    empty_dirs: tuple[str, ...] = ()
    skipped_links: int = 0
    skipped_special: int = 0
    errors: tuple[OperationError, ...] = ()

    @property
    def file_count(self) -> int:
        """Number of regular files captured in this snapshot."""
        return len(self.entries)

    @property
    def is_empty(self) -> bool:
        """True when no regular files were captured in this snapshot."""
        return not self.entries

    @property
    def complete(self) -> bool:
        """True when traversal completed without any I/O errors."""
        return not self.errors


@dataclass(frozen=True)
class SnapshotDiff:
    """Deterministic diff between two directory snapshots."""

    added: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()

    @property
    def has_changes(self) -> bool:
        """True when at least one file was added, changed, or went missing."""
        return bool(self.added or self.changed or self.missing)

    def summary(self) -> str:
        """Return a concise human-readable diff summary."""
        if not self.has_changes:
            return "No changes detected."
        return (
            f"{len(self.added)} added, "
            f"{len(self.changed)} changed, "
            f"{len(self.missing)} missing"
        )


@dataclass(frozen=True)
class PlannedMove:
    """Typed view of an orderly MoveAction."""

    source: str
    destination: str
    category: str
    size_bytes: int
    transfer: str = "link"
    state: str = "planned"
    digest: str | None = None


@dataclass(frozen=True)
class OrganizePlan:
    """Typed read-only preview of an in-place orderly organization run."""

    root: Path
    actions: tuple[PlannedMove, ...] = ()
    errors: tuple[OperationError, ...] = ()
    status: str = "preview"
    allow_copy: bool = False
    prune_empty_dirs: bool = False
    skipped_links: int = 0
    skipped_special: int = 0
    excluded_directories: int = 0
    config_path: Path | None = None
    _raw_plan: Any = field(default=None, repr=False, compare=False)
    _raw_config: Any = field(default=None, repr=False, compare=False)

    @property
    def has_errors(self) -> bool:
        """True when preflight, config, or history checks recorded errors."""
        return bool(self.errors)

    @property
    def can_execute(self) -> bool:
        """True when this preview is valid and ready for confirmed execution."""
        return (
            self.status == "preview"
            and not self.errors
            and bool(self.actions)
            and self._raw_plan is not None
            and getattr(self._raw_plan, "status", None) == "preview"
        )


@dataclass(frozen=True)
class OrganizeResult:
    """Typed outcome of an orderly organization dry-run or execution."""

    root: Path
    executed: bool
    status: str
    run_id: str | None = None
    actions: tuple[PlannedMove, ...] = ()
    created_directories: tuple[str, ...] = ()
    pruned_directories: tuple[str, ...] = ()
    errors: tuple[OperationError, ...] = ()

    @property
    def ok(self) -> bool:
        """True when the operation completed cleanly without errors."""
        return not self.errors and self.status in {"dry_run", "complete", "no_op"}


@dataclass(frozen=True)
class UndoPlan:
    """Typed read-only preview of an orderly undo run."""

    root: Path
    run_id: str
    actions: tuple[PlannedMove, ...] = ()
    errors: tuple[OperationError, ...] = ()
    status: str = "complete"
    created_directories: tuple[str, ...] = ()
    pruned_directories: tuple[str, ...] = ()
    _raw_plan: Any = field(default=None, repr=False, compare=False)
    _raw_config: Any = field(default=None, repr=False, compare=False)

    @property
    def has_errors(self) -> bool:
        """True when loading or reconciling the undo plan produced errors."""
        return bool(self.errors)

    @property
    def can_execute(self) -> bool:
        """True when the run can be undone (including closing interrupted runs)."""
        return (
            not self.errors
            and self.status != "undone"
            and self._raw_plan is not None
            and getattr(self._raw_plan, "status", None) != "undone"
        )


@dataclass(frozen=True)
class UndoResult:
    """Typed outcome of an orderly undo dry-run or execution."""

    root: Path
    run_id: str
    executed: bool
    status: str
    actions: tuple[PlannedMove, ...] = ()
    errors: tuple[OperationError, ...] = ()

    @property
    def ok(self) -> bool:
        """True when the undo dry-run or execution succeeded without errors."""
        return not self.errors and self.status in {"dry_run", "undone", "no_op"}


@dataclass(frozen=True)
class CategoryBreakdown:
    """Aggregated file count and byte size for one classification category."""

    name: str
    file_count: int
    size_bytes: int


@dataclass(frozen=True)
class FolderAnalysis:
    """Typed read-only summary returned by analyze_folder()."""

    root: Path
    file_count: int = 0
    folder_count: int = 0
    total_size_bytes: int = 0
    categories: tuple[CategoryBreakdown, ...] = ()
    extensions: Mapping[str, int] = field(default_factory=lambda: _EMPTY_INT_MAPPING)
    largest_path: str | None = None
    largest_size_bytes: int | None = None
    smallest_path: str | None = None
    smallest_size_bytes: int | None = None
    skipped_links: int = 0
    skipped_special: int = 0
    error_count: int = 0
    errors: tuple[OperationError, ...] = ()

    @property
    def complete(self) -> bool:
        """True when folder analysis finished with zero errors."""
        return self.error_count == 0 and not self.errors


@dataclass(frozen=True)
class RunRecord:
    """Summary of one journaled orderly organization run."""

    run_id: str
    status: str
    file_count: int
    moved_files: int
    restored_files: int
    size_bytes: int
    needs_recovery: bool
    error: str | None = None


@dataclass(frozen=True)
class RunHistoryResult:
    """Typed listing of recorded runs in <root>/.orderly/."""

    root: Path
    runs: tuple[RunRecord, ...] = ()
    errors: tuple[OperationError, ...] = ()

    @property
    def ok(self) -> bool:
        """True when run history could be listed without errors."""
        return not self.errors


@dataclass(frozen=True)
class ArchiveHistoryResult:
    """Typed outcome of archiving stale or corrupted .orderly journal files."""

    root: Path
    executed: bool
    archived_files: tuple[str, ...] = ()
    archive_dir: Path | None = None
    errors: tuple[OperationError, ...] = ()

    @property
    def ok(self) -> bool:
        """True when stale history archiving succeeded without errors."""
        return not self.errors


@dataclass(frozen=True)
class WatchEvent:
    """Normalized filesystem event emitted by the intake watcher."""

    event_type: str
    relative_path: str
    absolute_path: Path
    timestamp: float
    source_path: str | None = None


@dataclass(frozen=True)
class StabilityConfig:
    """Configurable debounce, stability-check, and filter thresholds."""

    debounce_seconds: float = 0.3
    check_interval_seconds: float = 0.2
    required_stable_checks: int = 2
    stability_timeout_seconds: float = 30.0
    ignore_suffixes: tuple[str, ...] = (".tmp", ".part", ".crdownload", "~")
    exclude_dir_names: tuple[str, ...] = (".orderly",)

    def __post_init__(self) -> None:
        if self.debounce_seconds < 0:
            raise ValueError("debounce_seconds must be >= 0")
        if self.check_interval_seconds <= 0:
            raise ValueError("check_interval_seconds must be > 0")
        if self.required_stable_checks < 1:
            raise ValueError("required_stable_checks must be >= 1")
        if self.stability_timeout_seconds <= 0:
            raise ValueError("stability_timeout_seconds must be > 0")


@dataclass(frozen=True)
class ReadyFile:
    """A watched file whose (size, mtime_ns) stayed stable across consecutive checks."""

    relative_path: str
    absolute_path: Path
    size_bytes: int
    mtime_ns: int
    event_type: str
    ready_at: float


@dataclass(frozen=True)
class DroppedCandidate:
    """Candidate discarded before becoming ready (missing, symlink, or timeout)."""

    relative_path: str
    reason: str
    detail: str


@dataclass(frozen=True)
class WatchtowerConfig:
    """Validated configuration for the Watchtower backup and watcher pipeline."""

    source: Path
    destination: Path
    recursive: bool = True
    execute: bool = False
    once: bool = False
    verify_sha256: bool = True
    stability: StabilityConfig = field(default_factory=StabilityConfig)
    state_file: Path | None = None
    log_file: Path | None = None


@dataclass(frozen=True)
class BackupRecord:
    """Outcome for one file processed by the versioned backup vault."""

    source_relative: str
    destination_path: Path
    status: str  # "planned" | "copied" | "skipped" | "failed"
    size_bytes: int
    sha256: str | None = None
    versioned: bool = False
    error: str | None = None


@dataclass(frozen=True)
class BackupRunResult:
    """Aggregate result of a Watchtower backup or reconciliation pass."""

    source: Path
    destination: Path
    executed: bool
    status: str  # "dry_run" | "complete" | "partial" | "cancelled" | "failed"
    records: tuple[BackupRecord, ...] = ()
    errors: tuple[OperationError, ...] = ()

    @property
    def copied_count(self) -> int:
        return sum(1 for r in self.records if r.status == "copied")

    @property
    def planned_count(self) -> int:
        return sum(1 for r in self.records if r.status == "planned")

    @property
    def skipped_count(self) -> int:
        return sum(1 for r in self.records if r.status == "skipped")

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.records if r.status == "failed")

    @property
    def ok(self) -> bool:
        return (
            not self.errors
            and self.failed_count == 0
            and self.status in {"dry_run", "complete"}
        )
