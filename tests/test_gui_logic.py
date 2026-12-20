"""Phase 2 tests for GUI controller state, threading, validation, and dry-run safety."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from orderly_gui.core import execute_organize, preview_organize, scan_inventory
from orderly_gui.gui import (
    BackupPreview,
    GuiController,
    PreviewRow,
    available_categories,
    build_backup_preview,
    filter_and_sort_rows,
    format_preview_stats,
    format_run_label,
    format_size,
    parse_ignore_suffixes,
)
from orderly_gui.models import RunRecord


def _wait_and_drain(controller: GuiController, timeout: float = 5.0) -> None:
    """Wait for the active worker thread and drain all queued UI events."""
    controller.join_worker(timeout=timeout)
    deadline = time.monotonic() + timeout
    while controller.state.is_busy and time.monotonic() < deadline:
        controller.drain_events()
        time.sleep(0.01)
    controller.drain_events()
    assert not controller.state.is_busy


def test_formatting_and_suffix_helpers() -> None:
    assert format_size(0) == "0 B"
    assert format_size(999) == "999 B"
    assert format_size(1_500) == "1.50 KB"
    assert format_size(2_500_000) == "2.50 MB"
    assert parse_ignore_suffixes(".tmp, .part; ~ , ") == (".tmp", ".part", "~")


def test_initial_control_states_require_paths_and_preview() -> None:
    ctrl = GuiController()
    controls = ctrl.control_states()
    assert controls.inputs_enabled
    assert not controls.preview_enabled
    assert not controls.execute_enabled
    assert not controls.undo_enabled
    assert not controls.cancel_enabled
    assert controls.mode_switch_enabled


def test_validation_rejects_bad_paths_and_overlaps_without_mutations(
    tmp_path: Path,
) -> None:
    ctrl = GuiController()
    ctrl.set_paths(source=str(tmp_path / "does_not_exist"))
    err = ctrl.start_preview()
    assert err is not None
    assert "does not exist" in err.lower()
    assert "Traceback" not in err

    src = tmp_path / "inbox"
    src.mkdir()
    ctrl.set_mode("backup")
    ctrl.set_paths(source=str(src), destination=str(src / "nested_backup"))
    overlap_err = ctrl.start_preview()
    assert overlap_err is not None
    assert "nested inside source" in overlap_err.lower()
    assert not (src / "nested_backup").exists()

    ctrl.set_paths(destination=str(src))
    same_err = ctrl.start_preview()
    assert same_err is not None
    assert "same directory" in same_err.lower()


def test_organize_preview_confirm_execute_and_undo_flow(tmp_path: Path) -> None:
    root = tmp_path / "downloads"
    root.mkdir()
    (root / "budget.pdf").write_text("pdf", encoding="utf-8")
    (root / "holiday.png").write_text("png", encoding="utf-8")
    before = scan_inventory(root)

    ctrl = GuiController()
    ctrl.set_paths(source=str(root))
    assert ctrl.control_states().preview_enabled
    assert not ctrl.control_states().execute_enabled

    # 1. Read-only preview on background thread
    assert ctrl.start_preview() is None
    _wait_and_drain(ctrl)

    assert ctrl.state.organize_plan is not None
    assert ctrl.state.organize_plan.can_execute
    assert len(ctrl.state.preview_rows) == 2
    assert ctrl.control_states().execute_enabled
    assert "Preview (dry-run" in ctrl.state.summary_text
    assert not (root / ".orderly").exists()
    assert scan_inventory(root).entries == before.entries

    # 2. Unconfirmed execute is rejected and leaves disk untouched
    unconfirmed_err = ctrl.start_execute(confirmed=False)
    assert unconfirmed_err is not None
    assert not (root / ".orderly").exists()
    assert scan_inventory(root).entries == before.entries

    # 3. Confirmation prompt describes the operation
    prompt = ctrl.build_execute_confirmation_message()
    assert prompt is not None
    assert "2 file(s)" in prompt

    # 4. Confirmed execute runs off UI thread and moves files via orderly
    assert ctrl.start_execute(confirmed=True) is None
    _wait_and_drain(ctrl)

    assert ctrl.state.last_organize_result is not None
    assert ctrl.state.last_organize_result.ok
    assert ctrl.state.last_organize_result.run_id is not None
    assert (root / "Documents" / "budget.pdf").exists()
    assert (root / "Images" / "holiday.png").exists()
    assert ctrl.control_states().undo_enabled
    assert not ctrl.control_states().execute_enabled

    # 5. Undo requires explicit confirmation, then restores files cleanly
    assert ctrl.start_undo(confirmed=False) is not None
    assert ctrl.build_undo_confirmation_message() is not None
    assert ctrl.start_undo(confirmed=True) is None
    _wait_and_drain(ctrl)

    assert ctrl.state.last_undo_result is not None
    assert ctrl.state.last_undo_result.ok
    assert (root / "budget.pdf").exists()
    assert (root / "holiday.png").exists()


def test_editing_paths_or_options_invalidates_stale_preview(tmp_path: Path) -> None:
    root = tmp_path / "folder"
    root.mkdir()
    (root / "doc.txt").write_text("hello", encoding="utf-8")

    ctrl = GuiController()
    ctrl.set_paths(source=str(root))
    assert ctrl.start_preview() is None
    _wait_and_drain(ctrl)
    assert ctrl.control_states().execute_enabled

    # Changing an option must invalidate the preview so stale plans cannot execute.
    ctrl.set_options(prune_empty_dirs=True)
    assert ctrl.state.organize_plan is None
    assert ctrl.state.preview_rows == ()
    assert not ctrl.control_states().execute_enabled


def test_collision_preview_blocks_execution_in_gui(tmp_path: Path) -> None:
    root = tmp_path / "colliding"
    root.mkdir()
    (root / "notes.txt").write_text("new", encoding="utf-8")
    docs = root / "Documents"
    docs.mkdir()
    (docs / "notes.txt").write_text("existing", encoding="utf-8")

    ctrl = GuiController()
    ctrl.set_paths(source=str(root))
    assert ctrl.start_preview() is None
    _wait_and_drain(ctrl)

    assert ctrl.state.organize_plan is not None
    assert ctrl.state.organize_plan.has_errors
    assert not ctrl.control_states().execute_enabled
    assert ctrl.build_execute_confirmation_message() is None
    assert "Blocked" in ctrl.state.summary_text


def test_backup_mode_preview_collision_detection_and_cancellation(
    tmp_path: Path,
) -> None:
    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    dst.mkdir()
    (src / "a.txt").write_text("alpha", encoding="utf-8")
    (src / "b.txt").write_text("beta", encoding="utf-8")
    (src / "draft.tmp").write_text("ignored", encoding="utf-8")
    (dst / "a.txt").write_text("existing-v1", encoding="utf-8")

    preview = build_backup_preview(src, dst)
    assert preview.snapshot.file_count == 2
    assert preview.collision_count == 1
    statuses = {row.source: row.status for row in preview.rows}
    assert statuses["a.txt"] == "New version (collision)"
    assert statuses["b.txt"] == "Planned copy"

    started = threading.Event()
    proceed = threading.Event()

    def slow_executor(
        _prev: BackupPreview,
        cancel: threading.Event,
        report: Callable[[float, str], None],
    ) -> tuple[str, str]:
        report(0.25, "Working...")
        started.set()
        proceed.wait(timeout=3.0)
        if cancel.is_set():
            return "Backup cancelled cleanly.", "Cancelled before copying."
        return "Done", "Copied 2 files."

    ctrl = GuiController(backup_executor=slow_executor)
    ctrl.set_mode("backup")
    ctrl.set_paths(source=str(src), destination=str(dst))
    assert ctrl.start_preview() is None
    _wait_and_drain(ctrl)
    assert ctrl.control_states().execute_enabled

    # Start execution and verify conflicting controls disable while cancel enables.
    assert ctrl.start_execute(confirmed=True) is None
    assert started.wait(timeout=3.0)
    busy_controls = ctrl.control_states()
    assert not busy_controls.inputs_enabled
    assert not busy_controls.preview_enabled
    assert not busy_controls.execute_enabled
    assert not busy_controls.mode_switch_enabled
    assert busy_controls.cancel_enabled

    assert ctrl.request_cancel()
    proceed.set()
    _wait_and_drain(ctrl)

    assert not ctrl.state.is_busy
    assert "cancelled" in ctrl.state.status_text.lower()
    assert not ctrl.control_states().cancel_enabled
    assert ctrl.control_states().inputs_enabled


def test_worker_error_hygiene_never_leaks_tracebacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "err_root"
    root.mkdir()

    def exploding_preview(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("disk controller offline")

    monkeypatch.setattr("orderly_gui.gui.preview_organize", exploding_preview)

    ctrl = GuiController()
    ctrl.set_paths(source=str(root))
    assert ctrl.start_preview() is None
    _wait_and_drain(ctrl)

    assert not ctrl.state.is_busy
    assert ctrl.state.last_error == "disk controller offline"
    assert "Traceback" not in ctrl.state.summary_text
    assert "disk controller offline" in ctrl.state.summary_text


def test_gui_default_backup_executor_runs_real_versioned_vault(tmp_path: Path) -> None:
    from orderly_gui.gui import _default_backup_executor

    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    (src / "report.txt").write_text("gui-backup-v1", encoding="utf-8")

    executor = _default_backup_executor()
    assert executor is not None

    ctrl = GuiController(backup_executor=executor)
    ctrl.set_mode("backup")
    ctrl.set_paths(source=str(src), destination=str(dst))
    assert ctrl.start_preview() is None
    _wait_and_drain(ctrl)
    assert ctrl.control_states().execute_enabled
    assert not dst.exists()

    assert ctrl.start_execute(confirmed=True) is None
    _wait_and_drain(ctrl)
    assert (dst / "report.txt").read_text(encoding="utf-8") == "gui-backup-v1"
    assert (src / "report.txt").read_text(encoding="utf-8") == "gui-backup-v1"
    assert "Copied: 1" in ctrl.state.summary_text


def test_gui_preview_filtering_sorting_stats_and_run_labels() -> None:
    rows = (
        PreviewRow(
            "z_song.mp3", "Audio", "Audio/z_song.mp3", "5.00 KB", "Planned", 5000
        ),
        PreviewRow(
            "a_doc.pdf", "Documents", "Documents/a_doc.pdf", "200 B", "Planned", 200
        ),
        PreviewRow(
            "m_pic.png", "Images", "Images/m_pic.png", "1.20 MB", "Planned", 1_200_000
        ),
    )

    assert available_categories(rows) == ("All", "Audio", "Documents", "Images")

    by_size_desc = filter_and_sort_rows(rows, sort_column="size", descending=True)
    assert [r.source for r in by_size_desc] == ["m_pic.png", "z_song.mp3", "a_doc.pdf"]

    only_docs = filter_and_sort_rows(rows, category="Documents")
    assert [r.source for r in only_docs] == ["a_doc.pdf"]
    assert "Showing 1 of 3 files" in format_preview_stats(rows, only_docs)
    assert "3 files" in format_preview_stats(rows, rows)

    by_query = filter_and_sort_rows(rows, query="song")
    assert [r.source for r in by_query] == ["z_song.mp3"]

    corrupted_label = format_run_label(
        RunRecord(
            run_id="4fb8af30c9aa4c42910a2d4f06d4375e",
            status="corrupted",
            file_count=0,
            moved_files=0,
            restored_files=0,
            size_bytes=0,
            needs_recovery=True,
            error="The root changed since planning",
        )
    )
    assert corrupted_label == "4fb8af30… — corrupted (needs recovery)"

    complete_label = format_run_label(
        RunRecord(
            run_id="11112222333344445555666677778888",
            status="complete",
            file_count=12,
            moved_files=12,
            restored_files=0,
            size_bytes=1024,
            needs_recovery=False,
        )
    )
    assert complete_label == "11112222… — complete (12 files)"


def test_gui_controller_stale_history_banner_and_archive_recovery(
    tmp_path: Path,
) -> None:
    import shutil

    orig = tmp_path / "orig"
    orig.mkdir()
    (orig / "a.txt").write_text("alpha", encoding="utf-8")
    p = preview_organize(orig)
    assert execute_organize(p, execute=True).ok

    copied = tmp_path / "copied_desktop_messy"
    shutil.copytree(orig, copied)
    (copied / "new_photo.png").write_text("png-bytes", encoding="utf-8")

    ctrl = GuiController()
    ctrl.set_paths(source=str(copied))
    assert ctrl.start_preview() is None
    _wait_and_drain(ctrl)

    # Blocked with plain-English warning banner + Archive button enabled
    assert ctrl.state.warning_banner_text
    assert "copied or moved" in ctrl.state.warning_banner_text.lower()
    assert ctrl.state.can_archive_stale_history
    assert ctrl.control_states().archive_history_enabled
    assert not ctrl.control_states().execute_enabled

    # Unconfirmed archive is rejected
    assert ctrl.start_archive_stale_history(confirmed=False) is not None
    assert ctrl.build_archive_history_confirmation_message() is not None

    # Confirmed archive moves stale journal and auto-refreshes Preview cleanly
    assert ctrl.start_archive_stale_history(confirmed=True) is None
    _wait_and_drain(ctrl)

    assert not ctrl.state.warning_banner_text
    assert not ctrl.state.can_archive_stale_history
    assert ctrl.control_states().execute_enabled
    assert ctrl.state.organize_plan is not None
    assert ctrl.state.organize_plan.can_execute
    assert len(ctrl.state.preview_rows) == 1
    assert ctrl.state.preview_rows[0].source == "new_photo.png"
