"""Backend contract, read-only inventory scanner, path validation, and orderly adapter.

All functions in this module are pure or filesystem-only and perform zero CLI I/O
(no print(), input(), or global logger handler mutation) so they can safely run on
background worker threads for the GUI and Watchtower pipelines.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Collection, Mapping
from pathlib import Path
from types import MappingProxyType

from orderly.analysis import analyze_folder as _orderly_analyze_folder
from orderly.config import OrderlyConfig, load_config
from orderly.journal import check_history
from orderly.journal import list_runs as _orderly_list_runs
from orderly.moves import MoveAction, plan_moves
from orderly.operations import execute_moves, plan_undo
from orderly.operations import execute_undo as _orderly_execute_undo

from .models import (
    CategoryBreakdown,
    FileStamp,
    FolderAnalysis,
    InventorySnapshot,
    OperationError,
    OrganizePlan,
    OrganizeResult,
    PathValidationError,
    PlannedMove,
    RunHistoryResult,
    RunRecord,
    SnapshotDiff,
    UndoPlan,
    UndoResult,
)

DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset({".orderly"})


def _coerce_non_empty_path(raw: Path | str, label: str) -> Path:
    if isinstance(raw, str) and not raw.strip():
        raise PathValidationError(f"{label} path cannot be empty.")
    return Path(raw)


def _assert_disjoint_paths(src: Path, dst: Path) -> None:
    src_cmp = Path(os.path.normcase(str(src)))
    dst_cmp = Path(os.path.normcase(str(dst)))
    if src_cmp == dst_cmp:
        raise PathValidationError(
            "Source and destination cannot be the same directory."
        )
    if dst_cmp.is_relative_to(src_cmp):
        raise PathValidationError("Destination cannot be nested inside source.")
    if src_cmp.is_relative_to(dst_cmp):
        raise PathValidationError("Source cannot be nested inside destination.")


def validate_directory_root(root: Path | str) -> Path:
    """Validate an existing, real (non-symlink) directory root without mutating disk."""
    path = _coerce_non_empty_path(root, "Directory")
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise PathValidationError(f"Directory does not exist: {path}") from exc
    except OSError as exc:
        raise PathValidationError(f"Cannot access directory '{path}': {exc}") from exc

    if stat.S_ISLNK(metadata.st_mode):
        raise PathValidationError(
            f"Root path must be a real directory, not a symbolic link: {path}"
        )
    if not stat.S_ISDIR(metadata.st_mode):
        raise PathValidationError(f"Path is not a directory: {path}")

    return path.resolve(strict=True)


def validate_source_destination(
    source: Path | str,
    destination: Path | str,
) -> tuple[Path, Path]:
    """Validate disjoint source/destination paths for Watchtower/backup workflows.

    The destination need not exist yet and is never created by validation.
    Rejects symlinked source/destination, non-directory files, identical paths,
    destination nested inside source, and source nested inside destination.
    """
    src_path = _coerce_non_empty_path(source, "Source")
    dst_path = _coerce_non_empty_path(destination, "Destination")

    src_resolved = validate_directory_root(src_path)

    try:
        dst_meta = dst_path.lstat()
    except FileNotFoundError:
        dst_meta = None
    except OSError as exc:
        raise PathValidationError(
            f"Invalid destination path '{dst_path}': {exc}"
        ) from exc

    if dst_meta is not None:
        if stat.S_ISLNK(dst_meta.st_mode):
            raise PathValidationError(
                f"Destination must not be a symbolic link: {dst_path}"
            )
        if not stat.S_ISDIR(dst_meta.st_mode):
            raise PathValidationError(
                f"Destination exists and is not a directory: {dst_path}"
            )
    else:
        # On Windows, lstat() on a child of a regular file raises FileNotFoundError
        # rather than NotADirectoryError; verify the nearest existing ancestor is a dir.
        for ancestor in dst_path.parents:
            try:
                anc_meta = ancestor.stat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise PathValidationError(
                    f"Invalid destination path '{dst_path}': {exc}"
                ) from exc
            if not stat.S_ISDIR(anc_meta.st_mode):
                raise PathValidationError(
                    f"Invalid destination path '{dst_path}': "
                    f"parent '{ancestor}' is not a directory."
                )
            break

    dst_resolved = dst_path.resolve(strict=False)

    # Check both canonical resolved paths and unresolved absolute paths so
    # aliases or not-yet-created nested paths cannot bypass containment checks.
    _assert_disjoint_paths(src_resolved, dst_resolved)
    _assert_disjoint_paths(
        Path(os.path.abspath(src_path)),
        Path(os.path.abspath(dst_path)),
    )

    return src_resolved, dst_resolved


def scan_inventory(
    root: Path | str,
    *,
    recursive: bool = True,
    exclude_dir_names: Collection[str] = DEFAULT_EXCLUDE_DIRS,
    ignore_suffixes: Collection[str] = (),
) -> InventorySnapshot:
    """Scan a directory read-only and capture relative POSIX path -> (size, mtime_ns).

    Skips symlinks and special files, excludes configured directory names ('.orderly'
    by default), tracks empty subdirectories, and records per-entry I/O failures as
    structured OperationError items instead of crashing traversal.
    """
    resolved_root = validate_directory_root(root)
    excluded = frozenset(exclude_dir_names)
    suffixes = tuple(s.lower() for s in ignore_suffixes if s)

    entries_map: dict[str, FileStamp] = {}
    empty_dirs: list[str] = []
    skipped_links = 0
    skipped_special = 0
    errors: list[OperationError] = []

    pending: list[Path] = [resolved_root]
    while pending:
        directory = pending.pop()
        rel_dir = (
            ""
            if directory == resolved_root
            else directory.relative_to(resolved_root).as_posix()
        )
        try:
            dir_meta = directory.lstat()
        except OSError as exc:
            errors.append(
                OperationError(
                    code="io_error",
                    message=str(exc),
                    path=rel_dir or None,
                )
            )
            continue

        if stat.S_ISLNK(dir_meta.st_mode):
            skipped_links += 1
            continue
        if not stat.S_ISDIR(dir_meta.st_mode):
            errors.append(
                OperationError(
                    code="io_error",
                    message=f"Directory changed during scan: {directory}",
                    path=rel_dir or None,
                )
            )
            continue

        non_excluded_children = 0
        had_entry_error = False
        try:
            with os.scandir(directory) as scanner:
                for entry in scanner:
                    entry_path = Path(entry.path)
                    rel_posix = entry_path.relative_to(resolved_root).as_posix()
                    try:
                        meta = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        had_entry_error = True
                        errors.append(
                            OperationError(
                                code="io_error",
                                message=str(exc),
                                path=rel_posix,
                            )
                        )
                        continue

                    if stat.S_ISLNK(meta.st_mode):
                        skipped_links += 1
                        non_excluded_children += 1
                    elif stat.S_ISDIR(meta.st_mode):
                        if entry.name in excluded:
                            continue
                        non_excluded_children += 1
                        if recursive:
                            pending.append(entry_path)
                    elif stat.S_ISREG(meta.st_mode):
                        non_excluded_children += 1
                        if suffixes and entry.name.lower().endswith(suffixes):
                            continue
                        entries_map[rel_posix] = (meta.st_size, meta.st_mtime_ns)
                    else:
                        skipped_special += 1
                        non_excluded_children += 1
        except OSError as exc:
            errors.append(
                OperationError(
                    code="io_error",
                    message=str(exc),
                    path=rel_dir or None,
                )
            )
            continue

        if (
            directory != resolved_root
            and non_excluded_children == 0
            and not had_entry_error
        ):
            empty_dirs.append(rel_dir)

    return InventorySnapshot(
        root=resolved_root,
        entries=MappingProxyType(dict(sorted(entries_map.items()))),
        empty_dirs=tuple(sorted(empty_dirs)),
        skipped_links=skipped_links,
        skipped_special=skipped_special,
        errors=tuple(errors),
    )


def diff_snapshots(
    before: InventorySnapshot | Mapping[str, FileStamp],
    after: InventorySnapshot | Mapping[str, FileStamp],
) -> SnapshotDiff:
    """Compute sorted added, changed, and missing relative paths between snapshots."""
    before_map = before.entries if isinstance(before, InventorySnapshot) else before
    after_map = after.entries if isinstance(after, InventorySnapshot) else after

    added = tuple(sorted(path for path in after_map if path not in before_map))
    missing = tuple(sorted(path for path in before_map if path not in after_map))
    changed = tuple(
        sorted(
            path
            for path in before_map
            if path in after_map and before_map[path] != after_map[path]
        )
    )
    return SnapshotDiff(added=added, changed=changed, missing=missing)


def _convert_action(action: MoveAction) -> PlannedMove:
    size_bytes = action.fingerprint[2] if len(action.fingerprint) >= 3 else 0
    return PlannedMove(
        source=action.source,
        destination=action.destination,
        category=action.category,
        size_bytes=size_bytes,
        transfer=action.transfer,
        state=action.state,
        digest=action.digest,
    )


def _load_orderly_config(
    config_path: Path | str | None,
    root: Path,
) -> tuple[OrderlyConfig | None, Path | None, OperationError | None]:
    resolved_cfg_path: Path | None = None
    if config_path is not None:
        if isinstance(config_path, str) and not config_path.strip():
            return (
                None,
                None,
                OperationError(
                    code="config_error",
                    message="Configuration file path cannot be empty.",
                ),
            )
        resolved_cfg_path = Path(config_path)

    try:
        cfg = load_config(resolved_cfg_path, root_dir=root)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        return (
            None,
            resolved_cfg_path,
            OperationError(
                code="config_error",
                message=str(exc),
                path=str(resolved_cfg_path) if resolved_cfg_path is not None else None,
            ),
        )
    return cfg, resolved_cfg_path, None


def analyze_folder(
    root: Path | str,
    *,
    config_path: Path | str | None = None,
) -> FolderAnalysis:
    """Analyze a directory read-only via orderly.analysis.analyze_folder()."""
    resolved_root = validate_directory_root(root)
    cfg, _, cfg_error = _load_orderly_config(config_path, resolved_root)
    if cfg_error is not None:
        return FolderAnalysis(root=resolved_root, errors=(cfg_error,))

    try:
        report = _orderly_analyze_folder(resolved_root, config=cfg)
    except (ValueError, OSError) as exc:
        return FolderAnalysis(
            root=resolved_root,
            errors=(OperationError(code="analysis_error", message=str(exc)),),
        )

    categories = tuple(
        CategoryBreakdown(
            name=name,
            file_count=summary.file_count,
            size_bytes=summary.size_bytes,
        )
        for name, summary in report.categories.items()
    )
    return FolderAnalysis(
        root=resolved_root,
        file_count=report.file_count,
        folder_count=report.folder_count,
        total_size_bytes=report.total_size,
        categories=categories,
        extensions=MappingProxyType(dict(sorted(report.extensions.items()))),
        largest_path=(
            report.largest.path.as_posix() if report.largest is not None else None
        ),
        largest_size_bytes=(
            report.largest.size if report.largest is not None else None
        ),
        smallest_path=(
            report.smallest.path.as_posix() if report.smallest is not None else None
        ),
        smallest_size_bytes=(
            report.smallest.size if report.smallest is not None else None
        ),
        skipped_links=report.skipped_links,
        skipped_special=report.skipped_special,
        error_count=report.error_count,
    )


def preview_organize(
    root: Path | str,
    *,
    config_path: Path | str | None = None,
    allow_copy: bool = False,
    prune_empty_dirs: bool = False,
) -> OrganizePlan:
    """Build a read-only in-place organization preview using orderly.moves.plan_moves.

    Never passes interactive=True and proactively checks journal history so
    unrecovered runs surface during preview rather than only at execution time.
    """
    resolved_root = validate_directory_root(root)
    cfg, resolved_cfg_path, cfg_error = _load_orderly_config(config_path, resolved_root)
    if cfg_error is not None:
        return OrganizePlan(
            root=resolved_root,
            status="blocked",
            allow_copy=allow_copy,
            prune_empty_dirs=prune_empty_dirs,
            config_path=resolved_cfg_path,
            errors=(cfg_error,),
        )

    history_errors: list[OperationError] = []
    try:
        for message in check_history(resolved_root, config=cfg):
            history_errors.append(OperationError(code="history_error", message=message))
    except (OSError, ValueError) as exc:
        history_errors.append(OperationError(code="history_error", message=str(exc)))

    try:
        raw_plan = plan_moves(
            resolved_root,
            config=cfg,
            allow_copy=allow_copy,
            prune_empty_dirs=prune_empty_dirs,
            interactive=False,
        )
    except (OSError, ValueError) as exc:
        all_errors = (
            *history_errors,
            OperationError(code="preflight_error", message=str(exc)),
        )
        return OrganizePlan(
            root=resolved_root,
            status="blocked",
            allow_copy=allow_copy,
            prune_empty_dirs=prune_empty_dirs,
            config_path=resolved_cfg_path,
            errors=all_errors,
        )

    preflight_errors = tuple(
        OperationError(code="preflight_error", message=msg) for msg in raw_plan.errors
    )
    all_errors = (*history_errors, *preflight_errors)
    status = "blocked" if all_errors else raw_plan.status

    return OrganizePlan(
        root=resolved_root,
        actions=tuple(_convert_action(a) for a in raw_plan.actions),
        errors=all_errors,
        status=status,
        allow_copy=raw_plan.allow_copy,
        prune_empty_dirs=raw_plan.prune_empty_dirs,
        skipped_links=raw_plan.skipped_links,
        skipped_special=raw_plan.skipped_special,
        excluded_directories=raw_plan.excluded_directories,
        config_path=resolved_cfg_path,
        _raw_plan=raw_plan,
        _raw_config=cfg,
    )


def execute_organize(
    plan: OrganizePlan,
    *,
    execute: bool = False,
) -> OrganizeResult:
    """Execute a validated OrganizePlan, defaulting to dry-run (execute=False)."""
    if not execute:
        return OrganizeResult(
            root=plan.root,
            executed=False,
            status="dry_run",
            actions=plan.actions,
            errors=plan.errors,
        )

    if plan.errors:
        return OrganizeResult(
            root=plan.root,
            executed=False,
            status="blocked",
            actions=plan.actions,
            errors=plan.errors,
        )

    if not plan.actions:
        return OrganizeResult(
            root=plan.root,
            executed=False,
            status="no_op",
        )

    raw_plan = plan._raw_plan
    if raw_plan is None or getattr(raw_plan, "status", None) != "preview":
        return OrganizeResult(
            root=plan.root,
            executed=False,
            status="blocked",
            actions=plan.actions,
            errors=(
                OperationError(
                    code="not_executable",
                    message=(
                        "Organize plan has already been executed or is not in "
                        "preview state."
                    ),
                ),
            ),
        )

    try:
        completed = execute_moves(raw_plan, config=plan._raw_config)
    except (OSError, ValueError, NotImplementedError) as exc:
        return OrganizeResult(
            root=plan.root,
            executed=False,
            status="blocked",
            actions=plan.actions,
            errors=(OperationError(code="execution_error", message=str(exc)),),
        )

    errors = tuple(
        OperationError(code="execution_error", message=msg) for msg in completed.errors
    )
    if errors and completed.status == "preview":
        # Re-validation under lock blocked before creating a journal.
        completed.status = "blocked"
        result_status = "blocked"
        did_execute = False
    else:
        result_status = completed.status
        did_execute = completed.run_id is not None or completed.status in {
            "complete",
            "interrupted",
        }

    return OrganizeResult(
        root=plan.root,
        executed=did_execute,
        status=result_status,
        run_id=completed.run_id,
        actions=tuple(_convert_action(a) for a in completed.actions),
        created_directories=tuple(sorted(completed.created_directories.keys())),
        pruned_directories=tuple(completed.pruned_directories),
        errors=errors,
    )


def list_runs(
    root: Path | str,
    *,
    config_path: Path | str | None = None,
) -> RunHistoryResult:
    """List recorded orderly runs in <root>/.orderly/ without modifying disk."""
    resolved_root = validate_directory_root(root)
    cfg, _, cfg_error = _load_orderly_config(config_path, resolved_root)
    if cfg_error is not None:
        return RunHistoryResult(root=resolved_root, errors=(cfg_error,))

    try:
        raw_runs = _orderly_list_runs(resolved_root, config=cfg)
    except (OSError, ValueError) as exc:
        return RunHistoryResult(
            root=resolved_root,
            errors=(OperationError(code="history_error", message=str(exc)),),
        )

    records = tuple(
        RunRecord(
            run_id=str(item["run_id"]),
            status=str(item["status"]),
            file_count=int(item["file_count"]),
            moved_files=int(item["moved_files"]),
            restored_files=int(item["restored_files"]),
            size_bytes=int(item["size_bytes"]),
            needs_recovery=bool(item["needs_recovery"]),
            error=str(item["error"]) if "error" in item else None,
        )
        for item in raw_runs
    )
    return RunHistoryResult(root=resolved_root, runs=records)


def preview_undo(
    root: Path | str,
    run_id: str,
    *,
    config_path: Path | str | None = None,
) -> UndoPlan:
    """Build a read-only undo plan for a recorded orderly run."""
    resolved_root = validate_directory_root(root)
    cfg, _, cfg_error = _load_orderly_config(config_path, resolved_root)
    if cfg_error is not None:
        return UndoPlan(
            root=resolved_root,
            run_id=run_id,
            status="blocked",
            errors=(cfg_error,),
        )

    try:
        raw_plan = plan_undo(resolved_root, run_id, config=cfg)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        json.JSONDecodeError,
    ) as exc:
        return UndoPlan(
            root=resolved_root,
            run_id=run_id,
            status="blocked",
            errors=(OperationError(code="undo_error", message=str(exc)),),
        )

    errors = tuple(
        OperationError(code="undo_error", message=msg) for msg in raw_plan.errors
    )
    return UndoPlan(
        root=resolved_root,
        run_id=raw_plan.run_id or run_id,
        actions=tuple(_convert_action(a) for a in raw_plan.actions),
        errors=errors,
        status="blocked" if errors else raw_plan.status,
        created_directories=tuple(sorted(raw_plan.created_directories.keys())),
        pruned_directories=tuple(raw_plan.pruned_directories),
        _raw_plan=raw_plan,
        _raw_config=cfg,
    )


def execute_undo(
    plan: UndoPlan,
    *,
    execute: bool = False,
) -> UndoResult:
    """Execute a validated UndoPlan, defaulting to dry-run (execute=False)."""
    if not execute:
        return UndoResult(
            root=plan.root,
            run_id=plan.run_id,
            executed=False,
            status="dry_run",
            actions=plan.actions,
            errors=plan.errors,
        )

    if plan.errors:
        return UndoResult(
            root=plan.root,
            run_id=plan.run_id,
            executed=False,
            status="blocked",
            actions=plan.actions,
            errors=plan.errors,
        )

    raw_plan = plan._raw_plan
    if plan.status == "undone" or (
        raw_plan is not None and getattr(raw_plan, "status", None) == "undone"
    ):
        return UndoResult(
            root=plan.root,
            run_id=plan.run_id,
            executed=False,
            status="no_op",
            actions=plan.actions,
        )

    if raw_plan is None:
        return UndoResult(
            root=plan.root,
            run_id=plan.run_id,
            executed=False,
            status="blocked",
            actions=plan.actions,
            errors=(
                OperationError(
                    code="not_executable",
                    message="Undo plan is not executable.",
                ),
            ),
        )

    try:
        completed = _orderly_execute_undo(raw_plan, config=plan._raw_config)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        NotImplementedError,
    ) as exc:
        return UndoResult(
            root=plan.root,
            run_id=plan.run_id,
            executed=False,
            status="blocked",
            actions=plan.actions,
            errors=(OperationError(code="undo_error", message=str(exc)),),
        )

    errors = tuple(
        OperationError(code="undo_error", message=msg) for msg in completed.errors
    )
    if errors and completed.status not in {"interrupted", "blocked"}:
        result_status = "blocked"
        did_execute = False
    else:
        result_status = completed.status
        did_execute = completed.status in {"undone", "interrupted"}
        if completed.status == "undone":
            raw_plan.status = "undone"

    return UndoResult(
        root=plan.root,
        run_id=completed.run_id or plan.run_id,
        executed=did_execute,
        status=result_status,
        actions=tuple(_convert_action(a) for a in completed.actions),
        errors=errors,
    )
