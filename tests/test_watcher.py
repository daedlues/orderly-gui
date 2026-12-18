"""Phase 3 tests for watchdog observer, path normalization, stability, and shutdown."""

from __future__ import annotations

import os
import queue
import threading
import time
from pathlib import Path

import pytest
from watchdog.events import DirCreatedEvent, FileCreatedEvent

from orderly_gui.models import (
    DroppedCandidate,
    OrderlyGuiError,
    ReadyFile,
    StabilityConfig,
    WatchtowerConfig,
)
from orderly_gui.watcher import (
    FolderWatcher,
    IntakeEventHandler,
    StabilityQueue,
    WatchtowerService,
    backup_file_to_vault,
    execute_backup_plan,
    load_watchtower_config,
    normalize_event_path,
    reconcile_source,
    should_ignore_relative_path,
)


def _fast_config(
    *,
    debounce: float = 0.08,
    interval: float = 0.06,
    checks: int = 2,
    timeout: float = 5.0,
) -> StabilityConfig:
    return StabilityConfig(
        debounce_seconds=debounce,
        check_interval_seconds=interval,
        required_stable_checks=checks,
        stability_timeout_seconds=timeout,
    )


def _wait_ready(
    ready_q: queue.Queue[ReadyFile],
    timeout: float = 4.0,
) -> ReadyFile:
    return ready_q.get(timeout=timeout)


def test_stability_config_validation() -> None:
    with pytest.raises(ValueError, match="debounce_seconds"):
        StabilityConfig(debounce_seconds=-0.1)
    with pytest.raises(ValueError, match="check_interval_seconds"):
        StabilityConfig(check_interval_seconds=0.0)
    with pytest.raises(ValueError, match="required_stable_checks"):
        StabilityConfig(required_stable_checks=0)
    with pytest.raises(ValueError, match="stability_timeout_seconds"):
        StabilityConfig(stability_timeout_seconds=0.0)


def test_normalize_event_path_and_filtering(tmp_path: Path) -> None:
    root = tmp_path / "inbox"
    root.mkdir()
    resolved = root.resolve()

    # str, bytes, and nested paths normalize to POSIX relative paths
    nested = root / "sub" / "doc.txt"
    norm_str = normalize_event_path(str(nested), resolved)
    assert norm_str is not None
    assert norm_str[1] == "sub/doc.txt"

    norm_bytes = normalize_event_path(os.fsencode(nested), resolved)
    assert norm_bytes is not None
    assert norm_bytes[1] == "sub/doc.txt"

    # Outside root returns None
    outside = tmp_path / "other" / "file.txt"
    assert normalize_event_path(str(outside), resolved) is None
    assert normalize_event_path(str(root), resolved) is None

    # Filter checks
    assert should_ignore_relative_path(
        "draft.TMP",
        exclude_dir_names=(".orderly",),
        ignore_suffixes=(".tmp", ".part", "~"),
        recursive=True,
    )
    assert should_ignore_relative_path(
        ".orderly/run.jsonl",
        exclude_dir_names=(".orderly",),
        ignore_suffixes=(".tmp",),
        recursive=True,
    )
    assert should_ignore_relative_path(
        "nested/file.txt",
        exclude_dir_names=(".orderly",),
        ignore_suffixes=(".tmp",),
        recursive=False,
    )
    assert not should_ignore_relative_path(
        "nested/file.txt",
        exclude_dir_names=(".orderly",),
        ignore_suffixes=(".tmp",),
        recursive=True,
    )

    # Directory events are ignored by IntakeEventHandler
    sq = StabilityQueue(_fast_config())
    handler = IntakeEventHandler(resolved, sq, recursive=True)
    handler.on_created(DirCreatedEvent(str(root / "new_dir")))
    handler.on_created(FileCreatedEvent(str(root / "temp.part")))
    assert sq.pending_count == 0


def test_watcher_waits_for_chunked_writes_to_stabilize(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    cfg = _fast_config(debounce=0.10, interval=0.08, checks=2, timeout=5.0)

    with FolderWatcher(inbox, stability_config=cfg) as watcher:
        target = inbox / "video.bin"
        chunk = b"x" * 1024
        with target.open("wb") as stream:
            for step in range(4):
                stream.write(chunk)
                stream.flush()
                if step < 3:
                    time.sleep(0.05)
                    # File is still growing -> must not be marked ready early.
                    assert watcher.ready_queue.empty()

        ready = _wait_ready(watcher.ready_queue, timeout=4.0)
        assert ready.relative_path == "video.bin"
        assert ready.size_bytes == 4 * 1024

        # Ensure no duplicate emission after stabilization.
        time.sleep(0.25)
        assert watcher.ready_queue.empty()


def test_watcher_coalesces_rapid_saves_into_single_ready_event(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    cfg = _fast_config(debounce=0.20, interval=0.06, checks=2, timeout=6.0)

    with FolderWatcher(inbox, stability_config=cfg) as watcher:
        doc = inbox / "notes.txt"
        for i in range(6):
            doc.write_text(f"revision-{i}-{'!' * i}", encoding="utf-8")
            time.sleep(0.02)

        ready = _wait_ready(watcher.ready_queue, timeout=6.0)
        assert ready.relative_path == "notes.txt"
        assert ready.size_bytes == len("revision-5-!!!!!")

        time.sleep(0.25)
        assert watcher.ready_queue.empty()


def test_watcher_handles_renames_temp_to_final_and_deletes(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    cfg = _fast_config(debounce=0.12, interval=0.06, checks=2, timeout=6.0)

    with FolderWatcher(inbox, stability_config=cfg) as watcher:
        # 1. Temp file renamed to final name (typical editor atomic save pattern)
        temp_file = inbox / "report.txt.tmp"
        temp_file.write_text("final-content", encoding="utf-8")
        final_file = inbox / "report.txt"
        temp_file.rename(final_file)

        ready = _wait_ready(watcher.ready_queue, timeout=6.0)
        assert ready.relative_path == "report.txt"
        assert ready.size_bytes == len("final-content")

        # 2. Queued file deleted before stabilization -> never emitted, no crash
        ephemeral = inbox / "ephemeral.txt"
        ephemeral.write_text("short-lived", encoding="utf-8")
        time.sleep(0.02)
        ephemeral.unlink()

        # 3. Queued file renamed to another valid name -> only final name ready
        old_name = inbox / "before.txt"
        new_name = inbox / "after.txt"
        old_name.write_text("renamed-body", encoding="utf-8")
        time.sleep(0.02)
        old_name.rename(new_name)

        ready_renamed = _wait_ready(watcher.ready_queue, timeout=6.0)
        assert ready_renamed.relative_path == "after.txt"
        assert ready_renamed.size_bytes == len("renamed-body")

        time.sleep(0.3)
        assert watcher.ready_queue.empty()

    # Deterministic check that StabilityQueue drops a missing file directly.
    dropped: list[DroppedCandidate] = []
    drop_ev = threading.Event()

    def _on_drop(item: DroppedCandidate) -> None:
        dropped.append(item)
        drop_ev.set()

    sq = StabilityQueue(
        _fast_config(debounce=0.02, interval=0.02, checks=1, timeout=1.0),
        on_dropped=_on_drop,
    )
    sq.start()
    try:
        sq.submit("gone.txt", inbox / "gone.txt", event_type="created")
        assert drop_ev.wait(timeout=2.0)
        assert any(
            d.relative_path == "gone.txt" and d.reason == "missing" for d in dropped
        )
    finally:
        sq.stop()
        sq.join()


def test_stability_queue_drops_symlinks_and_timeouts(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    # 1. Symlink dropped cleanly
    link = inbox / "sym.txt"
    try:
        link.symlink_to(outside)
    except (NotImplementedError, OSError):
        link = None

    dropped: list[DroppedCandidate] = []
    done_ev = threading.Event()

    def on_drop(item: DroppedCandidate) -> None:
        dropped.append(item)
        done_ev.set()

    if link is not None:
        sq = StabilityQueue(
            _fast_config(debounce=0.02, interval=0.02, checks=1, timeout=1.0),
            on_dropped=on_drop,
        )
        sq.start()
        try:
            sq.submit("sym.txt", link, event_type="created")
            assert done_ev.wait(timeout=2.0)
            assert any(
                d.relative_path == "sym.txt" and d.reason == "symlink" for d in dropped
            )
            assert sq.ready_queue.empty()
        finally:
            sq.stop()
            sq.join()

    # 2. File changing continuously past timeout -> dropped with reason="timeout"
    timeout_dropped: list[DroppedCandidate] = []
    timeout_ev = threading.Event()

    def on_timeout(item: DroppedCandidate) -> None:
        timeout_dropped.append(item)
        timeout_ev.set()

    sq2 = StabilityQueue(
        _fast_config(debounce=0.02, interval=0.04, checks=2, timeout=0.16),
        on_dropped=on_timeout,
    )
    sq2.start()
    try:
        growing = inbox / "growing.log"
        growing.write_bytes(b"0")
        sq2.submit("growing.log", growing, event_type="modified")
        deadline = time.monotonic() + 1.5
        counter = 1
        while not timeout_ev.is_set() and time.monotonic() < deadline:
            growing.write_bytes(b"x" * counter)
            counter += 1
            time.sleep(0.025)
        assert timeout_ev.is_set()
        assert any(d.reason == "timeout" for d in timeout_dropped)
        assert sq2.ready_queue.empty()
    finally:
        sq2.stop()
        sq2.join()


def test_watcher_clean_shutdown_while_waiting_on_long_debounce(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    # Long 30-second debounce should NOT block stop()/join().
    cfg = _fast_config(debounce=30.0, interval=10.0, checks=3, timeout=60.0)
    stop_event = threading.Event()

    watcher = FolderWatcher(inbox, stability_config=cfg, stop_event=stop_event)
    watcher.start()
    assert watcher.is_running

    (inbox / "waiting.txt").write_text("pending", encoding="utf-8")
    time.sleep(0.1)

    t0 = time.monotonic()
    watcher.stop(timeout=3.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 1.5
    assert stop_event.is_set()
    assert not watcher.is_running
    assert not watcher.stability_queue.is_running
    # Calling stop() again is idempotent.
    watcher.stop(timeout=1.0)


# ---------------------------------------------------------------------------
# Phase 4: Atomic Versioned Vault, Reconciliation & WatchtowerService
# ---------------------------------------------------------------------------


def test_vault_dry_run_leaves_destination_untouched(tmp_path: Path) -> None:
    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    (src / "notes.txt").write_text("important", encoding="utf-8")

    result = execute_backup_plan(src, dst, execute=False)
    assert result.ok
    assert not result.executed
    assert result.status == "dry_run"
    assert result.planned_count == 1
    assert result.copied_count == 0
    assert not dst.exists()
    assert (src / "notes.txt").read_text(encoding="utf-8") == "important"


def test_vault_creates_verified_distinct_versions_and_preserves_originals(
    tmp_path: Path,
) -> None:
    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    nested = src / "reports"
    nested.mkdir()
    doc = nested / "summary.txt"
    doc.write_text("version-1", encoding="utf-8")

    r1 = backup_file_to_vault(
        src, dst, "reports/summary.txt", execute=True, timestamp="20261218T120000Z"
    )
    assert r1.status == "copied"
    assert not r1.versioned
    assert r1.sha256 is not None
    assert r1.destination_path == dst / "reports" / "summary.txt"
    assert r1.destination_path.read_text(encoding="utf-8") == "version-1"
    assert doc.read_text(encoding="utf-8") == "version-1"

    # Second edit at same timestamp -> versioned without destroying version-1
    doc.write_text("version-2-updated", encoding="utf-8")
    r2 = backup_file_to_vault(
        src, dst, "reports/summary.txt", execute=True, timestamp="20261218T120000Z"
    )
    assert r2.status == "copied"
    assert r2.versioned
    assert r2.destination_path.name == "summary__v20261218T120000Z.txt"
    assert r2.destination_path.read_text(encoding="utf-8") == "version-2-updated"

    # Third edit within same second -> counter suffix _1 without destroying v1 or v2
    doc.write_text("version-3-final", encoding="utf-8")
    r3 = backup_file_to_vault(
        src, dst, "reports/summary.txt", execute=True, timestamp="20261218T120000Z"
    )
    assert r3.status == "copied"
    assert r3.versioned
    assert r3.destination_path.name == "summary__v20261218T120000Z_1.txt"
    assert r3.destination_path.read_text(encoding="utf-8") == "version-3-final"

    # All three versions exist intact, and original is untouched
    assert (dst / "reports" / "summary.txt").read_text(encoding="utf-8") == "version-1"
    assert doc.read_text(encoding="utf-8") == "version-3-final"


def test_vault_cleans_up_temp_file_on_failed_copy_or_checksum_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    (src / "data.bin").write_bytes(b"payload-123456")

    def fake_bad_hash(_path: Path) -> tuple[str, int]:
        return "0" * 64, 14

    monkeypatch.setattr("orderly_gui.watcher._hash_file_sha256", fake_bad_hash)

    rec = backup_file_to_vault(src, dst, "data.bin", execute=True, verify_sha256=True)
    assert rec.status == "failed"
    assert rec.error is not None
    assert "SHA-256 verification failed" in rec.error
    # No final file and no leftover temporary .watchtower-tmp-* file!
    assert not (dst / "data.bin").exists()
    leftover = list(dst.glob(".watchtower-tmp-*")) if dst.exists() else []
    assert leftover == []


def test_reconcile_source_handles_restart_offline_changes_and_retains_deleted(
    tmp_path: Path,
) -> None:
    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    file_a = src / "a.txt"
    file_b = src / "b.txt"
    file_a.write_text("alpha-v1", encoding="utf-8")
    file_b.write_text("beta-v1", encoding="utf-8")

    cfg = WatchtowerConfig(source=src, destination=dst, execute=True, once=True)
    run1 = reconcile_source(cfg)
    assert run1.ok
    assert run1.copied_count == 2
    assert (dst / "a.txt").read_text(encoding="utf-8") == "alpha-v1"
    assert (dst / "b.txt").read_text(encoding="utf-8") == "beta-v1"

    # Restart with no changes -> skips already backed-up unchanged files
    run2 = reconcile_source(cfg)
    assert run2.ok
    assert run2.copied_count == 0
    assert run2.skipped_count == 2

    # Offline edits: modify a.txt, delete b.txt, add c.txt
    file_a.write_text("alpha-v2-longer", encoding="utf-8")
    file_b.unlink()
    (src / "c.txt").write_text("gamma-new", encoding="utf-8")

    run3 = reconcile_source(cfg)
    assert run3.ok
    assert run3.copied_count == 2  # new version of a.txt + new c.txt
    assert (dst / "a.txt").read_text(encoding="utf-8") == "alpha-v1"
    a_versions = sorted(dst.glob("a__v*.txt"))
    assert len(a_versions) == 1
    assert a_versions[0].read_text(encoding="utf-8") == "alpha-v2-longer"
    assert (dst / "c.txt").read_text(encoding="utf-8") == "gamma-new"
    # b.txt backup MUST be retained even though source b.txt was removed.
    assert (dst / "b.txt").read_text(encoding="utf-8") == "beta-v1"


def test_watchtower_service_reconciles_and_watches_live_changes(tmp_path: Path) -> None:
    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    (src / "offline.txt").write_text("before-start", encoding="utf-8")

    stop_event = threading.Event()
    copied_files: list[str] = []
    live_done = threading.Event()

    def on_rec(rec: object) -> None:
        rel = getattr(rec, "source_relative", "")
        if getattr(rec, "status", "") == "copied":
            copied_files.append(rel)
            if rel == "live.txt":
                live_done.set()

    cfg = WatchtowerConfig(
        source=src,
        destination=dst,
        execute=True,
        stability=_fast_config(debounce=0.08, interval=0.05, checks=2, timeout=6.0),
    )
    service = WatchtowerService(cfg, stop_event=stop_event, on_record=on_rec)
    watcher_ready = threading.Event()

    thread = threading.Thread(
        target=service.run_forever,
        kwargs={"ready_event": watcher_ready},
        daemon=True,
    )
    thread.start()
    try:
        assert watcher_ready.wait(timeout=5.0)
        assert "offline.txt" in copied_files

        # Drop a live file while watcher is running
        (src / "live.txt").write_text("arrived-live", encoding="utf-8")
        assert live_done.wait(timeout=6.0)
        assert (dst / "live.txt").read_text(encoding="utf-8") == "arrived-live"
    finally:
        stop_event.set()
        thread.join(timeout=5.0)
    assert not thread.is_alive()


def test_load_watchtower_config_validation_and_cli_overrides(tmp_path: Path) -> None:
    src = tmp_path / "inbox"
    dst1 = tmp_path / "vault1"
    dst2 = tmp_path / "vault2"
    src.mkdir()

    cfg_file = tmp_path / "watchtower.json"
    cfg_file.write_text(
        '{"source": "'
        + src.as_posix()
        + '", "destination": "'
        + dst1.as_posix()
        + '", "recursive": false, "execute": false, "ignore_suffixes": [".tmp"]}',
        encoding="utf-8",
    )

    loaded = load_watchtower_config(
        config_path=cfg_file,
        destination=dst2,
        recursive=True,
        execute=True,
        once=True,
    )
    assert loaded.source == src.resolve()
    assert loaded.destination == dst2.resolve(strict=False)
    assert loaded.recursive is True
    assert loaded.execute is True
    assert loaded.once is True
    assert loaded.stability.ignore_suffixes == (".tmp",)

    bad_cfg = tmp_path / "unknown.json"
    bad_cfg.write_text('{"bogus_key": true}', encoding="utf-8")
    with pytest.raises(OrderlyGuiError, match="Unknown configuration key"):
        load_watchtower_config(config_path=bad_cfg, source=src, destination=dst1)


def test_vault_multipart_suffix_and_non_hardlink_filesystem_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify multi-part extensions and fallback publish when os.link is unsupported."""
    import errno as _errno

    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    archive = src / "release.tar.gz"
    archive.write_bytes(b"tarball-v1")

    def unsupported_link(*_args: object, **_kwargs: object) -> None:
        raise OSError(_errno.EOPNOTSUPP, "Hard links not supported")

    monkeypatch.setattr(os, "link", unsupported_link)

    r1 = backup_file_to_vault(
        src, dst, "release.tar.gz", execute=True, timestamp="20261218T140000Z"
    )
    assert r1.status == "copied"
    assert r1.destination_path == dst / "release.tar.gz"

    archive.write_bytes(b"tarball-v2-longer")
    r2 = backup_file_to_vault(
        src, dst, "release.tar.gz", execute=True, timestamp="20261218T140000Z"
    )
    assert r2.status == "copied"
    assert r2.versioned
    assert r2.destination_path.name == "release__v20261218T140000Z.tar.gz"
    assert (dst / "release.tar.gz").read_bytes() == b"tarball-v1"
    assert r2.destination_path.read_bytes() == b"tarball-v2-longer"


def test_watchtower_acceptance_25_mixed_files_and_slow_chunked_write(
    tmp_path: Path,
) -> None:
    """End-to-end acceptance test: 25+ files, ignored suffixes, empty, nested, slow."""
    src = tmp_path / "sandbox_inbox"
    dst = tmp_path / "sandbox_vault"
    src.mkdir()
    (src / "empty_folder").mkdir()

    # Seed 22 initial files: normal, empty 0-byte, nested, duplicate basenames in dirs,
    # plus 3 ignored temporary files (total 25 files on disk, 22 eligible initially).
    for idx in range(15):
        (src / f"doc_{idx:02d}.txt").write_text(f"doc-body-{idx}", encoding="utf-8")
    (src / "zero_bytes.txt").write_bytes(b"")
    (src / "nested_a").mkdir()
    (src / "nested_b").mkdir()
    (src / "nested_a" / "shared.csv").write_text("col\nA\n", encoding="utf-8")
    (src / "nested_b" / "shared.csv").write_text("col\nB\n", encoding="utf-8")
    (src / "nested_a" / "deep").mkdir()
    (src / "nested_a" / "deep" / "log.json").write_text(
        '{"ok": true}', encoding="utf-8"
    )
    (src / "editable.txt").write_text("rev-1", encoding="utf-8")
    (src / "ignored_1.tmp").write_text("skip-me", encoding="utf-8")
    (src / "ignored_2.part").write_text("skip-me", encoding="utf-8")
    (src / "ignored_3~").write_text("skip-me", encoding="utf-8")

    stop_event = threading.Event()
    slow_ready = threading.Event()
    edit_ready = threading.Event()
    copied_lock = threading.Lock()
    copied_paths: list[str] = []

    def on_record(rec: object) -> None:
        status = getattr(rec, "status", "")
        rel = getattr(rec, "source_relative", "")
        versioned = getattr(rec, "versioned", False)
        if status == "copied":
            with copied_lock:
                copied_paths.append(rel)
            if rel == "slow_upload.bin":
                slow_ready.set()
            if rel == "editable.txt" and versioned:
                edit_ready.set()

    cfg = WatchtowerConfig(
        source=src,
        destination=dst,
        recursive=True,
        execute=True,
        verify_sha256=True,
        stability=_fast_config(debounce=0.10, interval=0.07, checks=2, timeout=6.0),
    )
    service = WatchtowerService(cfg, stop_event=stop_event, on_record=on_record)
    watcher_ready = threading.Event()
    worker = threading.Thread(
        target=service.run_forever,
        kwargs={"ready_event": watcher_ready},
        daemon=True,
    )
    worker.start()

    try:
        # Wait until startup reconciliation finished AND observer is active
        assert watcher_ready.wait(timeout=5.0)
        with copied_lock:
            assert len(copied_paths) >= 20

        # Slowly write a chunked file while live watcher is active
        slow_file = src / "slow_upload.bin"
        with slow_file.open("wb") as stream:
            for _ in range(4):
                stream.write(b"Z" * 512)
                stream.flush()
                time.sleep(0.04)

        # Edit an existing file to verify non-destructive versioning
        (src / "editable.txt").write_text("rev-2-updated-body", encoding="utf-8")

        assert slow_ready.wait(timeout=6.0)
        assert edit_ready.wait(timeout=6.0)
    finally:
        stop_event.set()
        worker.join(timeout=5.0)

    assert not worker.is_alive()
    # Verify exact contents, zero ignored temp backups, and preserved versions
    assert (dst / "slow_upload.bin").read_bytes() == b"Z" * 2048
    assert (dst / "zero_bytes.txt").read_bytes() == b""
    assert (dst / "nested_a" / "shared.csv").read_text(encoding="utf-8") == "col\nA\n"
    assert (dst / "nested_b" / "shared.csv").read_text(encoding="utf-8") == "col\nB\n"
    assert (dst / "editable.txt").read_text(encoding="utf-8") == "rev-1"
    edited_versions = list(dst.glob("editable__v*.txt"))
    assert len(edited_versions) == 1
    assert edited_versions[0].read_text(encoding="utf-8") == "rev-2-updated-body"
    assert not (dst / "ignored_1.tmp").exists()
    assert not (dst / "ignored_2.part").exists()
    assert not (dst / "ignored_3~").exists()
    # Originals remain untouched
    assert (src / "editable.txt").read_text(encoding="utf-8") == "rev-2-updated-body"
    assert (src / "slow_upload.bin").read_bytes() == b"Z" * 2048
