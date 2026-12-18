"""Watchdog filesystem observer, path normalizer, and debounced stability queue.

Phase 3 implements read-only intake observation and stability gating:
- Ignores directories, excluded dirs (.orderly), symlinks, and temp suffixes.
- Coalesces rapid bursts of events for the same file path.
- Waits for consecutive unchanged (size, mtime_ns) checks plus readable open
  verification before publishing a ReadyFile.
- Supports configurable debounce/stability/timeout thresholds and clean shutdown.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import queue
import shutil
import stat
import threading
import time
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import Any

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from .core import (
    DEFAULT_EXCLUDE_DIRS,
    diff_snapshots,
    scan_inventory,
    validate_directory_root,
    validate_source_destination,
)
from .models import (
    BackupRecord,
    BackupRunResult,
    DroppedCandidate,
    FileStamp,
    OperationError,
    OrderlyGuiError,
    ReadyFile,
    StabilityConfig,
    WatchEvent,
    WatchtowerConfig,
)

logger = logging.getLogger(__name__)


def normalize_event_path(
    raw_path: str | bytes | Path,
    resolved_root: Path,
) -> tuple[Path, str] | None:
    """Normalize a watchdog event path against root without following leaf links.

    Returns ``(normalized_absolute_path, posix_relative_path)`` if the path lies inside
    ``resolved_root``, or ``None`` if it falls outside the watched tree.
    """
    decoded = os.fsdecode(raw_path)
    if not decoded:
        return None
    raw = Path(os.path.abspath(decoded))
    # Resolve only the parent directory so ancestor symlinks (e.g. /var -> /private/var)
    # align with resolved_root without resolving a symlink leaf itself.
    try:
        normalized_abs = raw.parent.resolve(strict=False) / raw.name
    except OSError:
        return None

    root_cmp = Path(os.path.normcase(str(resolved_root)))
    cand_cmp = Path(os.path.normcase(str(normalized_abs)))
    if cand_cmp == root_cmp or not cand_cmp.is_relative_to(root_cmp):
        return None

    try:
        rel_parts = normalized_abs.relative_to(resolved_root).parts
    except ValueError:
        # Fallback for case-insensitive filesystems where casing differs from root.
        rel_parts = cand_cmp.relative_to(root_cmp).parts
        if not rel_parts:
            return None
        actual_tail = normalized_abs.parts[-len(rel_parts) :]
        rel_parts = actual_tail

    if not rel_parts:
        return None
    return normalized_abs, PurePosixPath(*rel_parts).as_posix()


def should_ignore_relative_path(
    relative_posix: str,
    *,
    exclude_dir_names: Collection[str],
    ignore_suffixes: Collection[str],
    recursive: bool,
) -> bool:
    """Return True if a relative POSIX path should be ignored by the intake watcher."""
    if not relative_posix or relative_posix == ".":
        return True
    posix_path = PurePosixPath(relative_posix)
    parts = posix_path.parts
    if not parts:
        return True
    if not recursive and len(parts) > 1:
        return True
    excluded = frozenset(exclude_dir_names)
    if any(part in excluded for part in parts):
        return True
    lowered_name = posix_path.name.lower()
    suffixes = tuple(s.lower() for s in ignore_suffixes if s)
    return bool(suffixes and lowered_name.endswith(suffixes))


@dataclass
class _Candidate:
    relative_path: str
    absolute_path: Path
    event_type: str
    first_seen_monotonic: float
    last_event_monotonic: float
    next_check_monotonic: float
    last_stamp: FileStamp | None = None
    stable_checks: int = 0
    last_error: str | None = None


def _probe_regular_file(path: Path) -> tuple[FileStamp | None, str | None, str | None]:
    """Inspect a candidate file without following symlinks and verify readability.

    Returns ``(stamp, drop_reason, detail)``:
    - On success: ``((size, mtime_ns), None, None)``
    - On fatal drop (missing, symlink, non-regular): ``(None, reason, detail)``
    - On transient unreadable/locked error: ``(None, "retry_unreadable", detail)``
    """
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return None, "missing", "File no longer exists."
    except OSError as exc:
        return None, "retry_unreadable", str(exc)

    if stat.S_ISLNK(meta.st_mode):
        return None, "symlink", "Symbolic links are ignored."
    if not stat.S_ISREG(meta.st_mode):
        return None, "not_regular", "Path is not a regular file."

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, "missing", "File disappeared before opening."
    except OSError as exc:
        return None, "retry_unreadable", str(exc)
    else:
        try:
            fmeta = os.fstat(fd)
            if not stat.S_ISREG(fmeta.st_mode):
                return None, "not_regular", "Opened target is not a regular file."
            return (fmeta.st_size, fmeta.st_mtime_ns), None, None
        finally:
            os.close(fd)


class StabilityQueue:
    """Debounced background queue waiting for stable (size, mtime_ns) checks.

    Rapid events for the same path coalesce into a single candidate entry. A file is
    marked ready only after ``required_stable_checks`` consecutive unchanged readings
    spaced by ``check_interval_seconds`` after the initial ``debounce_seconds`` quiet
    period.
    """

    def __init__(
        self,
        config: StabilityConfig | None = None,
        *,
        on_ready: Callable[[ReadyFile], None] | None = None,
        on_dropped: Callable[[DroppedCandidate], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.config = config or StabilityConfig()
        self.ready_queue: queue.Queue[ReadyFile] = queue.Queue()
        self._on_ready = on_ready
        self._on_dropped = on_dropped
        self._stop_event = stop_event or threading.Event()
        self._cond = threading.Condition()
        self._pending: dict[str, _Candidate] = {}
        self._dropped: list[DroppedCandidate] = []
        self._worker: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        """True while the stability worker thread is alive."""
        return self._worker is not None and self._worker.is_alive()

    @property
    def pending_count(self) -> int:
        """Current number of paths waiting for debounce/stability checks."""
        with self._cond:
            return len(self._pending)

    @property
    def dropped_candidates(self) -> tuple[DroppedCandidate, ...]:
        """Thread-safe snapshot of discarded candidates."""
        with self._cond:
            return tuple(self._dropped)

    def start(self) -> None:
        """Start the background stability worker thread."""
        with self._cond:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop_event.clear()
            self._worker = threading.Thread(
                target=self._run,
                name="orderly-stability-worker",
                daemon=True,
            )
            self._worker.start()

    def stop(self) -> None:
        """Signal the worker thread to exit cleanly."""
        self._stop_event.set()
        with self._cond:
            self._cond.notify_all()

    def join(self, timeout: float = 5.0) -> None:
        """Wait for the worker thread to terminate."""
        worker = self._worker
        if worker is not None:
            worker.join(timeout=timeout)

    def submit(
        self,
        relative_path: str,
        absolute_path: Path,
        *,
        event_type: str = "modified",
    ) -> None:
        """Queue or debounce a candidate file path for stability verification."""
        now = time.monotonic()
        with self._cond:
            existing = self._pending.get(relative_path)
            if existing is not None:
                existing.absolute_path = absolute_path
                existing.event_type = event_type
                existing.last_event_monotonic = now
                existing.next_check_monotonic = now + self.config.debounce_seconds
                existing.stable_checks = 0
                existing.last_stamp = None
            else:
                self._pending[relative_path] = _Candidate(
                    relative_path=relative_path,
                    absolute_path=absolute_path,
                    event_type=event_type,
                    first_seen_monotonic=now,
                    last_event_monotonic=now,
                    next_check_monotonic=now + self.config.debounce_seconds,
                )
            self._cond.notify_all()

    def discard(self, relative_path: str, *, reason: str, detail: str) -> bool:
        """Remove a pending candidate immediately (e.g. on delete/rename away)."""
        removed = False
        dropped: DroppedCandidate | None = None
        with self._cond:
            if relative_path in self._pending:
                del self._pending[relative_path]
                dropped = DroppedCandidate(
                    relative_path=relative_path,
                    reason=reason,
                    detail=detail,
                )
                self._dropped.append(dropped)
                removed = True
                self._cond.notify_all()
        if dropped is not None:
            logger.debug(
                "Dropped queued candidate %s (%s): %s", relative_path, reason, detail
            )
            if self._on_dropped is not None:
                self._on_dropped(dropped)
        return removed

    def _run(self) -> None:
        while not self._stop_event.is_set():
            due: list[tuple[str, Path, float]] = []
            with self._cond:
                while not self._stop_event.is_set():
                    if not self._pending:
                        self._cond.wait(timeout=0.5)
                        continue
                    now = time.monotonic()
                    earliest = min(
                        cand.next_check_monotonic for cand in self._pending.values()
                    )
                    if earliest > now:
                        self._cond.wait(timeout=earliest - now)
                        continue
                    due = [
                        (c.relative_path, c.absolute_path, c.last_event_monotonic)
                        for c in self._pending.values()
                        if c.next_check_monotonic <= now
                    ]
                    break

            if self._stop_event.is_set():
                break

            for rel_path, abs_path, observed_event_ts in due:
                if self._stop_event.is_set():
                    break
                self._evaluate_candidate(rel_path, abs_path, observed_event_ts)

    def _evaluate_candidate(
        self,
        relative_path: str,
        absolute_path: Path,
        observed_event_ts: float,
    ) -> None:
        stamp, drop_reason, detail = _probe_regular_file(absolute_path)
        now = time.monotonic()
        ready_item: ReadyFile | None = None
        dropped_item: DroppedCandidate | None = None

        with self._cond:
            cand = self._pending.get(relative_path)
            if cand is None:
                return
            # A newer filesystem event arrived while we were probing disk: let the
            # newer debounce cycle run without applying stale probe results.
            if cand.last_event_monotonic != observed_event_ts:
                return

            elapsed = now - cand.first_seen_monotonic

            if drop_reason in {"missing", "symlink", "not_regular"}:
                del self._pending[relative_path]
                dropped_item = DroppedCandidate(
                    relative_path=relative_path,
                    reason=drop_reason,
                    detail=detail or drop_reason,
                )
                self._dropped.append(dropped_item)
            elif drop_reason == "retry_unreadable":
                cand.last_error = detail
                if elapsed >= self.config.stability_timeout_seconds:
                    del self._pending[relative_path]
                    dropped_item = DroppedCandidate(
                        relative_path=relative_path,
                        reason="unreadable",
                        detail=detail or "File remained unreadable until timeout.",
                    )
                    self._dropped.append(dropped_item)
                else:
                    cand.stable_checks = 0
                    cand.last_stamp = None
                    cand.next_check_monotonic = now + self.config.check_interval_seconds
            elif stamp is not None:
                if cand.last_stamp == stamp:
                    cand.stable_checks += 1
                    if cand.stable_checks >= self.config.required_stable_checks:
                        del self._pending[relative_path]
                        ready_item = ReadyFile(
                            relative_path=relative_path,
                            absolute_path=cand.absolute_path,
                            size_bytes=stamp[0],
                            mtime_ns=stamp[1],
                            event_type=cand.event_type,
                            ready_at=time.time(),
                        )
                    elif elapsed >= self.config.stability_timeout_seconds:
                        del self._pending[relative_path]
                        dropped_item = DroppedCandidate(
                            relative_path=relative_path,
                            reason="timeout",
                            detail="File did not stabilize before timeout.",
                        )
                        self._dropped.append(dropped_item)
                    else:
                        cand.next_check_monotonic = (
                            now + self.config.check_interval_seconds
                        )
                else:
                    if elapsed >= self.config.stability_timeout_seconds:
                        del self._pending[relative_path]
                        dropped_item = DroppedCandidate(
                            relative_path=relative_path,
                            reason="timeout",
                            detail="File continued changing past stability timeout.",
                        )
                        self._dropped.append(dropped_item)
                    else:
                        cand.last_stamp = stamp
                        cand.stable_checks = 0
                        cand.next_check_monotonic = (
                            now + self.config.check_interval_seconds
                        )

        if dropped_item is not None:
            logger.warning(
                "Dropped candidate %s (%s): %s",
                dropped_item.relative_path,
                dropped_item.reason,
                dropped_item.detail,
            )
            if self._on_dropped is not None:
                self._on_dropped(dropped_item)

        if ready_item is not None:
            logger.info(
                "File ready: %s (%d bytes)",
                ready_item.relative_path,
                ready_item.size_bytes,
            )
            self.ready_queue.put(ready_item)
            if self._on_ready is not None:
                self._on_ready(ready_item)


class IntakeEventHandler(FileSystemEventHandler):
    """Watchdog handler filtering directories/temp files and feeding StabilityQueue."""

    def __init__(
        self,
        resolved_root: Path,
        stability_queue: StabilityQueue,
        *,
        recursive: bool = True,
        on_event: Callable[[WatchEvent], None] | None = None,
    ) -> None:
        super().__init__()
        self._root = resolved_root
        self._queue = stability_queue
        self._recursive = recursive
        self._on_event = on_event

    def _enqueue(
        self,
        raw_path: str | bytes,
        event_type: str,
        *,
        source_path: str | None = None,
    ) -> None:
        normalized = normalize_event_path(raw_path, self._root)
        if normalized is None:
            return
        abs_path, rel_posix = normalized
        cfg = self._queue.config
        if should_ignore_relative_path(
            rel_posix,
            exclude_dir_names=cfg.exclude_dir_names,
            ignore_suffixes=cfg.ignore_suffixes,
            recursive=self._recursive,
        ):
            return
        watch_event = WatchEvent(
            event_type=event_type,
            relative_path=rel_posix,
            absolute_path=abs_path,
            timestamp=time.time(),
            source_path=source_path,
        )
        logger.debug("Observed %s event for %s", event_type, rel_posix)
        if self._on_event is not None:
            self._on_event(watch_event)
        self._queue.submit(rel_posix, abs_path, event_type=event_type)

    def on_created(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        self._enqueue(event.src_path, "created")

    def on_modified(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        self._enqueue(event.src_path, "modified")

    def on_moved(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        src_norm = normalize_event_path(event.src_path, self._root)
        if src_norm is not None:
            self._queue.discard(
                src_norm[1],
                reason="missing",
                detail="File was renamed or moved.",
            )
        dest_raw = getattr(event, "dest_path", "")
        if dest_raw:
            self._enqueue(
                dest_raw,
                "moved",
                source_path=src_norm[1] if src_norm is not None else None,
            )

    def on_deleted(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        src_norm = normalize_event_path(event.src_path, self._root)
        if src_norm is not None:
            self._queue.discard(
                src_norm[1],
                reason="missing",
                detail="File was deleted.",
            )


class FolderWatcher:
    """Read-only intake watcher wrapping watchdog Observer and StabilityQueue."""

    def __init__(
        self,
        source: Path | str,
        *,
        recursive: bool = True,
        stability_config: StabilityConfig | None = None,
        on_ready: Callable[[ReadyFile], None] | None = None,
        on_dropped: Callable[[DroppedCandidate], None] | None = None,
        on_event: Callable[[WatchEvent], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.source = validate_directory_root(source)
        self.recursive = recursive
        self.stability_config = stability_config or StabilityConfig()
        self.stop_event = stop_event or threading.Event()
        self._events_lock = threading.Lock()
        self._events: list[WatchEvent] = []
        self._user_on_event = on_event

        self.stability_queue = StabilityQueue(
            self.stability_config,
            on_ready=on_ready,
            on_dropped=on_dropped,
            stop_event=self.stop_event,
        )
        self._handler = IntakeEventHandler(
            self.source,
            self.stability_queue,
            recursive=self.recursive,
            on_event=self._record_event,
        )
        self._observer: BaseObserver | None = None

    def _record_event(self, event: WatchEvent) -> None:
        with self._events_lock:
            self._events.append(event)
        if self._user_on_event is not None:
            self._user_on_event(event)

    @property
    def ready_queue(self) -> queue.Queue[ReadyFile]:
        """Queue of files that passed stability verification."""
        return self.stability_queue.ready_queue

    @property
    def recorded_events(self) -> tuple[WatchEvent, ...]:
        """Thread-safe snapshot of normalized events observed so far."""
        with self._events_lock:
            return tuple(self._events)

    @property
    def dropped_candidates(self) -> tuple[DroppedCandidate, ...]:
        """Thread-safe snapshot of candidates dropped before becoming ready."""
        return self.stability_queue.dropped_candidates

    @property
    def is_running(self) -> bool:
        """True while both observer and stability worker are active."""
        return (
            self._observer is not None
            and self._observer.is_alive()
            and self.stability_queue.is_running
        )

    def start(self) -> None:
        """Start the stability queue and watchdog filesystem observer."""
        if self.is_running:
            return
        self.stop_event.clear()
        self.stability_queue.start()
        observer = Observer()
        observer.schedule(self._handler, str(self.source), recursive=self.recursive)
        observer.start()
        self._observer = observer
        logger.info("Started watcher on %s (recursive=%s)", self.source, self.recursive)

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the observer and stability queue cleanly without hanging threads."""
        self.stop_event.set()
        observer = self._observer
        if observer is not None:
            observer.stop()
            observer.join(timeout=timeout)
            self._observer = None
        self.stability_queue.stop()
        self.stability_queue.join(timeout=timeout)
        logger.info("Stopped watcher on %s", self.source)

    def __enter__(self) -> FolderWatcher:
        self.start()
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_val: BaseException | None,
        _exc_tb: TracebackType | None,
    ) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# Phase 4: Atomic Versioned Vault, Reconciliation, Config & WatchtowerService
# ---------------------------------------------------------------------------

DEFAULT_STATE_FILENAME = ".watchtower_state.json"
_COPY_CHUNK_BYTES = 1024 * 1024
_WATCHTOWER_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "source",
        "destination",
        "recursive",
        "execute",
        "once",
        "verify_sha256",
        "debounce_seconds",
        "check_interval_seconds",
        "required_stable_checks",
        "stability_timeout_seconds",
        "ignore_suffixes",
        "exclude_dir_names",
        "state_file",
        "log_file",
    }
)


def _sync_directory(directory: Path) -> None:
    """Flush directory entries on POSIX filesystems where supported."""
    if os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(directory, flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _path_occupied(path: Path) -> bool:
    """Return True if path exists on disk, including broken symlinks."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _utc_version_stamp() -> str:
    return datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")


def _versioned_candidate(preferred: Path, stamp: str, counter: int) -> Path:
    suffix = "".join(preferred.suffixes)
    stem = preferred.name[: -len(suffix)] if suffix else preferred.name
    if counter == 0:
        return preferred.with_name(f"{stem}__v{stamp}{suffix}")
    return preferred.with_name(f"{stem}__v{stamp}_{counter}{suffix}")


def plan_collision_safe_path(
    preferred: Path,
    *,
    timestamp: str | None = None,
) -> tuple[Path, bool]:
    """Choose a non-overwriting destination path without mutating disk.

    Returns ``(candidate_path, is_versioned)``.
    """
    if not _path_occupied(preferred):
        return preferred, False
    stamp = timestamp or _utc_version_stamp()
    counter = 0
    while True:
        candidate = _versioned_candidate(preferred, stamp, counter)
        if not _path_occupied(candidate):
            return candidate, True
        counter += 1


def _ensure_safe_destination_parents(
    destination_root: Path,
    relative_posix: str,
) -> Path:
    """Ensure parent directories inside destination_root exist without symlinks."""
    rel = PurePosixPath(relative_posix)
    if rel.is_absolute() or not rel.parts or any(p in ("..", ".") for p in rel.parts):
        raise ValueError(f"Unsafe relative path: {relative_posix}")

    current = destination_root
    # Ensure destination root itself exists and is not a symlink.
    if _path_occupied(current):
        root_meta = current.lstat()
        if stat.S_ISLNK(root_meta.st_mode) or not stat.S_ISDIR(root_meta.st_mode):
            raise ValueError(f"Unsafe destination root: {current}")
    else:
        current.mkdir(parents=True, exist_ok=True)
        _sync_directory(current.parent)

    for part in rel.parts[:-1]:
        current = current / part
        if _path_occupied(current):
            meta = current.lstat()
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
                raise ValueError(f"Unsafe destination subdirectory: {current}")
        else:
            current.mkdir()
            _sync_directory(current.parent)

    return current / rel.parts[-1]


def _hash_file_sha256(path: Path) -> tuple[str, int]:
    """Compute SHA-256 digest and byte count of a regular non-symlink file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    hasher = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode):
            raise ValueError(f"Not a regular file: {path}")
        while chunk := stream.read(_COPY_CHUNK_BYTES):
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def _publish_non_destructive(
    temp_path: Path,
    preferred: Path,
    *,
    timestamp: str | None = None,
) -> tuple[Path, bool]:
    """Publish temp_path to preferred or a unique versioned name without overwriting."""
    stamp = timestamp or _utc_version_stamp()
    attempt = -1
    while True:
        if attempt == -1:
            candidate = preferred
            versioned = False
        else:
            candidate = _versioned_candidate(preferred, stamp, attempt)
            versioned = True
        attempt += 1

        try:
            if os.link in os.supports_follow_symlinks:
                os.link(temp_path, candidate, follow_symlinks=False)
            else:
                os.link(temp_path, candidate)
        except FileExistsError:
            continue
        except (NotImplementedError, OSError) as exc:
            # Hard links unavailable on this filesystem: fall back to checked rename.
            if isinstance(exc, OSError) and exc.errno not in {
                errno.EXDEV,
                errno.EPERM,
                errno.EACCES,
                errno.EOPNOTSUPP,
                getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
            }:
                raise
            if _path_occupied(candidate):
                continue
            try:
                os.rename(temp_path, candidate)
            except FileExistsError:
                continue
            _sync_directory(candidate.parent)
            return candidate, versioned
        else:
            temp_path.unlink()
            _sync_directory(candidate.parent)
            return candidate, versioned


def backup_file_to_vault(
    source_root: Path,
    destination_root: Path,
    relative_posix: str,
    *,
    execute: bool = False,
    verify_sha256: bool = True,
    timestamp: str | None = None,
) -> BackupRecord:
    """Copy one file into the destination vault safely without deleting originals.

    When ``execute=False`` (default dry-run), makes zero filesystem modifications
    and returns a ``status="planned"`` record. When ``execute=True``, copies to a
    temp file in the destination folder, verifies size (and optional SHA-256), and
    publishes non-destructively with collision-safe versioned naming.
    """
    src_file = source_root / PurePosixPath(relative_posix)
    preferred_dst = destination_root / PurePosixPath(relative_posix)

    try:
        src_meta = src_file.lstat()
    except OSError as exc:
        return BackupRecord(
            source_relative=relative_posix,
            destination_path=preferred_dst,
            status="failed",
            size_bytes=0,
            error=f"Cannot access source file: {exc}",
        )

    if stat.S_ISLNK(src_meta.st_mode) or not stat.S_ISREG(src_meta.st_mode):
        return BackupRecord(
            source_relative=relative_posix,
            destination_path=preferred_dst,
            status="skipped",
            size_bytes=0,
            error="Source is a symlink or non-regular file.",
        )

    if not execute:
        planned_path, versioned = plan_collision_safe_path(
            preferred_dst, timestamp=timestamp
        )
        return BackupRecord(
            source_relative=relative_posix,
            destination_path=planned_path,
            status="planned",
            size_bytes=src_meta.st_size,
            versioned=versioned,
        )

    temp_path: Path | None = None
    try:
        target = _ensure_safe_destination_parents(destination_root, relative_posix)
        temp_name = f".watchtower-tmp-{uuid.uuid4().hex}.part"
        temp_path = target.parent / temp_name

        src_flags = (
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        )
        dst_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )

        src_fd = os.open(src_file, src_flags)
        try:
            dst_fd = os.open(temp_path, dst_flags, 0o600)
        except Exception:
            os.close(src_fd)
            raise

        hasher = hashlib.sha256()
        copied_bytes = 0
        with (
            os.fdopen(src_fd, "rb") as src_stream,
            os.fdopen(dst_fd, "wb") as dst_stream,
        ):
            src_fstat_start = os.fstat(src_stream.fileno())
            if not stat.S_ISREG(src_fstat_start.st_mode):
                raise ValueError(f"Source is not a regular file: {relative_posix}")
            while chunk := src_stream.read(_COPY_CHUNK_BYTES):
                hasher.update(chunk)
                dst_stream.write(chunk)
                copied_bytes += len(chunk)
            dst_stream.flush()
            os.fsync(dst_stream.fileno())
            src_fstat_end = os.fstat(src_stream.fileno())

        source_digest = hasher.hexdigest()

        # Verify source did not change size during copy and temp size matches.
        if src_fstat_start.st_size != src_fstat_end.st_size:
            raise OSError(f"Source file changed size during copy: {relative_posix}")
        temp_size = temp_path.lstat().st_size
        if temp_size != copied_bytes or temp_size != src_fstat_end.st_size:
            raise OSError(
                f"Size verification failed for {relative_posix}: "
                f"expected {src_fstat_end.st_size}, wrote {temp_size}"
            )

        if verify_sha256:
            written_digest, written_size = _hash_file_sha256(temp_path)
            if written_size != copied_bytes or written_digest != source_digest:
                raise OSError(f"SHA-256 verification failed for {relative_posix}")

        with contextlib.suppress(OSError):
            shutil.copystat(src_file, temp_path)

        final_path, versioned = _publish_non_destructive(
            temp_path, target, timestamp=timestamp
        )
        temp_path = None  # Published cleanly; nothing left to delete.

        logger.info(
            "Backed up %s -> %s (%d bytes, versioned=%s)",
            relative_posix,
            final_path,
            copied_bytes,
            versioned,
        )
        return BackupRecord(
            source_relative=relative_posix,
            destination_path=final_path,
            status="copied",
            size_bytes=copied_bytes,
            sha256=source_digest if verify_sha256 else None,
            versioned=versioned,
        )
    except (OSError, ValueError) as exc:
        logger.error("Backup failed for %s: %s", relative_posix, exc)
        return BackupRecord(
            source_relative=relative_posix,
            destination_path=preferred_dst,
            status="failed",
            size_bytes=src_meta.st_size,
            error=str(exc),
        )
    finally:
        if temp_path is not None:
            with contextlib.suppress(OSError):
                temp_path.unlink(missing_ok=True)


class BackupStateStore:
    """Persists backed-up (size, mtime_ns) stamps for restart reconciliation."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> dict[str, FileStamp]:
        """Load recorded stamps read-only; returns empty dict if file does not exist."""
        with self._lock:
            try:
                meta = self.path.lstat()
            except FileNotFoundError:
                return {}
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
                raise OrderlyGuiError(
                    f"State file must be a regular non-symlink file: {self.path}"
                )
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise OrderlyGuiError(
                    f"Cannot read Watchtower state file '{self.path}': {exc}"
                ) from exc
            if not isinstance(raw, dict):
                raise OrderlyGuiError(
                    f"Invalid Watchtower state file format: {self.path}"
                )
            files_data = raw.get("files", {})
            if not isinstance(files_data, dict):
                raise OrderlyGuiError(
                    f"Invalid 'files' mapping in state file: {self.path}"
                )
            stamps: dict[str, FileStamp] = {}
            for key, value in files_data.items():
                if (
                    isinstance(key, str)
                    and isinstance(value, list)
                    and len(value) == 2
                    and isinstance(value[0], int)
                    and isinstance(value[1], int)
                ):
                    stamps[key] = (value[0], value[1])
            return stamps

    def save(self, stamps: Mapping[str, FileStamp]) -> None:
        """Atomically persist stamps to disk via temp file + os.replace."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if _path_occupied(self.path):
                meta = self.path.lstat()
                if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
                    raise OrderlyGuiError(
                        f"Refusing to overwrite non-regular state file: {self.path}"
                    )
            payload = {
                "version": 1,
                "files": {k: [v[0], v[1]] for k, v in sorted(stamps.items())},
            }
            temp_path = self.path.parent / f".state-tmp-{uuid.uuid4().hex}.json"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(temp_path, flags, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(payload, stream, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_path, self.path)
                _sync_directory(self.path.parent)
                temp_path = None
            finally:
                if temp_path is not None:
                    with contextlib.suppress(OSError):
                        temp_path.unlink(missing_ok=True)


def _state_store_for(config: WatchtowerConfig) -> BackupStateStore:
    state_path = config.state_file or (config.destination / DEFAULT_STATE_FILENAME)
    return BackupStateStore(state_path)


def reconcile_source(
    config: WatchtowerConfig,
    *,
    state_store: BackupStateStore | None = None,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float, str], None] | None = None,
) -> BackupRunResult:
    """Perform a startup/one-shot reconciliation scan and dry-run or real backup.

    Dry-run (``config.execute=False``) never creates or modifies destination files or
    the state ledger. Missing files are logged and never deleted from destination.
    """
    src_resolved, dst_resolved = validate_source_destination(
        config.source, config.destination
    )
    store = state_store or _state_store_for(
        WatchtowerConfig(
            source=src_resolved,
            destination=dst_resolved,
            recursive=config.recursive,
            execute=config.execute,
            once=config.once,
            verify_sha256=config.verify_sha256,
            stability=config.stability,
            state_file=config.state_file,
            log_file=config.log_file,
        )
    )

    try:
        previous_stamps = store.load()
    except OrderlyGuiError as exc:
        return BackupRunResult(
            source=src_resolved,
            destination=dst_resolved,
            executed=False,
            status="failed",
            errors=(OperationError(code="state_error", message=str(exc)),),
        )

    snapshot = scan_inventory(
        src_resolved,
        recursive=config.recursive,
        exclude_dir_names=config.stability.exclude_dir_names,
        ignore_suffixes=config.stability.ignore_suffixes,
    )
    diff = diff_snapshots(previous_stamps, snapshot)
    if diff.missing:
        logger.info(
            "Startup reconciliation noticed %d missing source file(s) "
            "(backups retained safely).",
            len(diff.missing),
        )

    updated_stamps = dict(previous_stamps)
    records: list[BackupRecord] = []
    errors: list[OperationError] = list(snapshot.errors)

    all_items = list(snapshot.entries.items())
    total = len(all_items)
    changed_or_added = set(diff.added) | set(diff.changed)

    cancelled = False
    for index, (rel_posix, stamp) in enumerate(all_items, start=1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        if progress_callback is not None and total > 0:
            progress_callback(
                index / total,
                f"Processing {rel_posix} ({index}/{total})...",
            )

        preferred_dst = dst_resolved / PurePosixPath(rel_posix)
        needs_backup = rel_posix in changed_or_added or not _path_occupied(
            preferred_dst
        )
        if not needs_backup:
            records.append(
                BackupRecord(
                    source_relative=rel_posix,
                    destination_path=preferred_dst,
                    status="skipped",
                    size_bytes=stamp[0],
                )
            )
            continue

        record = backup_file_to_vault(
            src_resolved,
            dst_resolved,
            rel_posix,
            execute=config.execute,
            verify_sha256=config.verify_sha256,
        )
        records.append(record)
        if record.status == "copied":
            updated_stamps[rel_posix] = stamp
        elif record.status == "failed":
            errors.append(
                OperationError(
                    code="backup_error",
                    message=record.error or "Backup failed.",
                    path=rel_posix,
                )
            )

    if config.execute and updated_stamps != previous_stamps:
        try:
            store.save(updated_stamps)
        except (OrderlyGuiError, OSError) as exc:
            errors.append(OperationError(code="state_error", message=str(exc)))

    if cancelled:
        status = "cancelled"
    elif not config.execute:
        status = "failed" if errors else "dry_run"
    elif errors:
        status = "partial" if any(r.status == "copied" for r in records) else "failed"
    else:
        status = "complete"

    return BackupRunResult(
        source=src_resolved,
        destination=dst_resolved,
        executed=config.execute and not cancelled,
        status=status,
        records=tuple(records),
        errors=tuple(errors),
    )


def execute_backup_plan(
    source: Path | str,
    destination: Path | str,
    *,
    recursive: bool = True,
    ignore_suffixes: Collection[str] = (".tmp", ".part", ".crdownload", "~"),
    execute: bool = False,
    verify_sha256: bool = True,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float, str], None] | None = None,
) -> BackupRunResult:
    """High-level entry point wired into both the Desktop GUI and CLI."""
    cfg = WatchtowerConfig(
        source=Path(source),
        destination=Path(destination),
        recursive=recursive,
        execute=execute,
        once=True,
        verify_sha256=verify_sha256,
        stability=StabilityConfig(
            ignore_suffixes=tuple(ignore_suffixes),
            exclude_dir_names=tuple(sorted(DEFAULT_EXCLUDE_DIRS)),
        ),
    )
    return reconcile_source(
        cfg,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
    )


def _expect_bool(data: dict[str, Any], key: str, source_name: str) -> bool | None:
    if key not in data:
        return None
    val = data[key]
    if not isinstance(val, bool):
        raise OrderlyGuiError(
            f"Config key '{key}' in '{source_name}' must be a boolean."
        )
    return val


def _expect_number(
    data: dict[str, Any],
    key: str,
    source_name: str,
) -> float | None:
    if key not in data:
        return None
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise OrderlyGuiError(
            f"Config key '{key}' in '{source_name}' must be a number."
        )
    return float(val)


def _expect_str_list(
    data: dict[str, Any],
    key: str,
    source_name: str,
) -> tuple[str, ...] | None:
    if key not in data:
        return None
    val = data[key]
    if not isinstance(val, list) or not all(isinstance(x, str) and x for x in val):
        raise OrderlyGuiError(
            f"Config key '{key}' in '{source_name}' must be a list of "
            "non-empty strings."
        )
    return tuple(val)


def load_watchtower_config(
    *,
    config_path: Path | None = None,
    source: Path | None = None,
    destination: Path | None = None,
    recursive: bool | None = None,
    execute: bool | None = None,
    once: bool | None = None,
    verify_sha256: bool | None = None,
    log_file: Path | None = None,
) -> WatchtowerConfig:
    """Load Watchtower JSON config (if given), apply CLI overrides, and validate paths.

    CLI arguments always take precedence over JSON config values.
    """
    raw: dict[str, Any] = {}
    cfg_label = str(config_path) if config_path is not None else "config"
    if config_path is not None:
        try:
            meta = config_path.lstat()
        except FileNotFoundError as exc:
            raise OrderlyGuiError(
                f"Configuration file not found: {config_path}"
            ) from exc
        except OSError as exc:
            raise OrderlyGuiError(
                f"Cannot access configuration file '{config_path}': {exc}"
            ) from exc
        if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
            raise OrderlyGuiError(
                f"Configuration file must be a regular non-symlink file: {config_path}"
            )
        try:
            parsed = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise OrderlyGuiError(
                f"Malformed JSON in configuration file '{config_path}': {exc}"
            ) from exc
        except OSError as exc:
            raise OrderlyGuiError(
                f"Cannot read configuration file '{config_path}': {exc}"
            ) from exc

        if not isinstance(parsed, dict):
            raise OrderlyGuiError(
                f"Configuration in '{config_path}' must be a JSON object."
            )
        unknown = sorted(set(parsed) - _WATCHTOWER_CONFIG_KEYS)
        if unknown:
            raise OrderlyGuiError(
                f"Unknown configuration key(s) in '{config_path}': {', '.join(unknown)}"
            )
        raw = parsed

    def _path_from_raw(key: str) -> Path | None:
        if key not in raw or raw[key] is None:
            return None
        if not isinstance(raw[key], str) or not raw[key].strip():
            raise OrderlyGuiError(
                f"Config key '{key}' in '{cfg_label}' must be a non-empty path string."
            )
        return Path(raw[key])

    effective_source = source if source is not None else _path_from_raw("source")
    effective_dest = (
        destination if destination is not None else _path_from_raw("destination")
    )
    if effective_source is None:
        raise OrderlyGuiError(
            "Source directory is required (pass --source or set 'source' in config)."
        )
    if effective_dest is None:
        raise OrderlyGuiError(
            "Destination directory is required "
            "(pass --destination or set 'destination' in config)."
        )

    src_resolved, dst_resolved = validate_source_destination(
        effective_source, effective_dest
    )

    cfg_recursive = _expect_bool(raw, "recursive", cfg_label)
    cfg_execute = _expect_bool(raw, "execute", cfg_label)
    cfg_once = _expect_bool(raw, "once", cfg_label)
    cfg_sha256 = _expect_bool(raw, "verify_sha256", cfg_label)

    debounce = _expect_number(raw, "debounce_seconds", cfg_label)
    check_interval = _expect_number(raw, "check_interval_seconds", cfg_label)
    timeout = _expect_number(raw, "stability_timeout_seconds", cfg_label)
    required_checks_raw = raw.get("required_stable_checks")
    if required_checks_raw is not None and (
        isinstance(required_checks_raw, bool)
        or not isinstance(required_checks_raw, int)
    ):
        raise OrderlyGuiError(
            f"Config key 'required_stable_checks' in '{cfg_label}' must be an integer."
        )

    ignore_suffixes = _expect_str_list(raw, "ignore_suffixes", cfg_label)
    exclude_dirs = _expect_str_list(raw, "exclude_dir_names", cfg_label)

    defaults = StabilityConfig()
    try:
        stability = StabilityConfig(
            debounce_seconds=defaults.debounce_seconds
            if debounce is None
            else debounce,
            check_interval_seconds=(
                defaults.check_interval_seconds
                if check_interval is None
                else check_interval
            ),
            required_stable_checks=(
                defaults.required_stable_checks
                if required_checks_raw is None
                else required_checks_raw
            ),
            stability_timeout_seconds=(
                defaults.stability_timeout_seconds if timeout is None else timeout
            ),
            ignore_suffixes=(
                defaults.ignore_suffixes if ignore_suffixes is None else ignore_suffixes
            ),
            exclude_dir_names=(
                defaults.exclude_dir_names if exclude_dirs is None else exclude_dirs
            ),
        )
    except ValueError as exc:
        raise OrderlyGuiError(f"Invalid stability setting: {exc}") from exc

    effective_log = log_file if log_file is not None else _path_from_raw("log_file")
    effective_state = _path_from_raw("state_file")

    return WatchtowerConfig(
        source=src_resolved,
        destination=dst_resolved,
        recursive=True
        if (recursive is None and cfg_recursive is None)
        else (recursive if recursive is not None else bool(cfg_recursive)),
        execute=False
        if (execute is None and cfg_execute is None)
        else (execute if execute is not None else bool(cfg_execute)),
        once=False
        if (once is None and cfg_once is None)
        else (once if once is not None else bool(cfg_once)),
        verify_sha256=True
        if (verify_sha256 is None and cfg_sha256 is None)
        else (verify_sha256 if verify_sha256 is not None else bool(cfg_sha256)),
        stability=stability,
        state_file=effective_state,
        log_file=effective_log,
    )


class WatchtowerService:
    """Coordinates startup reconciliation and continuous watchdog vault backups."""

    def __init__(
        self,
        config: WatchtowerConfig,
        *,
        stop_event: threading.Event | None = None,
        on_record: Callable[[BackupRecord], None] | None = None,
    ) -> None:
        src_resolved, dst_resolved = validate_source_destination(
            config.source, config.destination
        )
        self.config = WatchtowerConfig(
            source=src_resolved,
            destination=dst_resolved,
            recursive=config.recursive,
            execute=config.execute,
            once=config.once,
            verify_sha256=config.verify_sha256,
            stability=config.stability,
            state_file=config.state_file,
            log_file=config.log_file,
        )
        self.stop_event = stop_event or threading.Event()
        self._on_record = on_record
        self._state_store = _state_store_for(self.config)
        self._stamps: dict[str, FileStamp] = {}
        self._records: list[BackupRecord] = []
        self._errors: list[OperationError] = []

    def run_once(self) -> BackupRunResult:
        """Run a single startup reconciliation pass and return the result."""
        result = reconcile_source(
            self.config,
            state_store=self._state_store,
            cancel_event=self.stop_event,
        )
        self._records.extend(result.records)
        self._errors.extend(result.errors)
        if self._on_record is not None:
            for rec in result.records:
                self._on_record(rec)
        return result

    def run_forever(
        self,
        *,
        ready_event: threading.Event | None = None,
    ) -> BackupRunResult:
        """Run startup reconciliation, then watch for stable files until stopped."""
        initial = self.run_once()
        try:
            self._stamps = self._state_store.load()
        except OrderlyGuiError as exc:
            self._errors.append(OperationError(code="state_error", message=str(exc)))
            if ready_event is not None:
                ready_event.set()
            return BackupRunResult(
                source=self.config.source,
                destination=self.config.destination,
                executed=self.config.execute,
                status="failed",
                records=tuple(self._records),
                errors=tuple(self._errors),
            )

        watcher = FolderWatcher(
            self.config.source,
            recursive=self.config.recursive,
            stability_config=self.config.stability,
            stop_event=self.stop_event,
        )
        watcher.start()
        if ready_event is not None:
            ready_event.set()
        try:
            while not self.stop_event.is_set():
                try:
                    ready = watcher.ready_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                self._handle_ready_file(ready)
        except KeyboardInterrupt:
            logger.info("Shutdown requested via KeyboardInterrupt.")
            self.stop_event.set()
        finally:
            watcher.stop()

        if not self.config.execute:
            status = "failed" if self._errors else "dry_run"
        elif self._errors:
            status = (
                "partial"
                if any(r.status == "copied" for r in self._records)
                else "failed"
            )
        else:
            status = "complete" if initial.ok or self._records else initial.status

        return BackupRunResult(
            source=self.config.source,
            destination=self.config.destination,
            executed=self.config.execute,
            status=status,
            records=tuple(self._records),
            errors=tuple(self._errors),
        )

    def _handle_ready_file(self, ready: ReadyFile) -> None:
        stamp: FileStamp = (ready.size_bytes, ready.mtime_ns)
        preferred = self.config.destination / PurePosixPath(ready.relative_path)
        if self._stamps.get(ready.relative_path) == stamp and _path_occupied(preferred):
            rec = BackupRecord(
                source_relative=ready.relative_path,
                destination_path=preferred,
                status="skipped",
                size_bytes=ready.size_bytes,
            )
            self._records.append(rec)
            if self._on_record is not None:
                self._on_record(rec)
            return

        rec = backup_file_to_vault(
            self.config.source,
            self.config.destination,
            ready.relative_path,
            execute=self.config.execute,
            verify_sha256=self.config.verify_sha256,
        )
        self._records.append(rec)
        if rec.status == "copied":
            self._stamps[ready.relative_path] = stamp
            try:
                self._state_store.save(self._stamps)
            except (OrderlyGuiError, OSError) as exc:
                self._errors.append(
                    OperationError(code="state_error", message=str(exc))
                )
        elif rec.status == "failed":
            self._errors.append(
                OperationError(
                    code="backup_error",
                    message=rec.error or "Backup failed.",
                    path=ready.relative_path,
                )
            )
        if self._on_record is not None:
            self._on_record(rec)
