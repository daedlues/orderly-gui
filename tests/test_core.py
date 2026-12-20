"""Phase 1 tests for inventory, snapshot diffing, path guards, and orderly adapter."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from orderly_gui.core import (
    analyze_folder,
    archive_stale_history,
    diff_snapshots,
    example_orderly_config_dict,
    example_watchtower_config_dict,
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
from orderly_gui.models import PathValidationError


def _make_symlink(link: Path, target: Path, *, is_dir: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"Symlinks unavailable on this platform: {exc}")


# ---------------------------------------------------------------------------
# Path Validation & Overlap Guard
# ---------------------------------------------------------------------------


def test_validate_directory_root_accepts_real_directory(tmp_path: Path) -> None:
    folder = tmp_path / "inbox"
    folder.mkdir()
    assert validate_directory_root(folder) == folder.resolve()


def test_validate_directory_root_rejects_invalid_paths(tmp_path: Path) -> None:
    with pytest.raises(PathValidationError, match="empty"):
        validate_directory_root("   ")

    with pytest.raises(PathValidationError, match="does not exist"):
        validate_directory_root(tmp_path / "missing")

    regular_file = tmp_path / "note.txt"
    regular_file.write_text("hello", encoding="utf-8")
    with pytest.raises(PathValidationError, match="not a directory"):
        validate_directory_root(regular_file)

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    _make_symlink(link_dir, real_dir, is_dir=True)
    with pytest.raises(PathValidationError, match="symbolic link"):
        validate_directory_root(link_dir)


def test_validate_source_destination_accepts_disjoint_existing_and_new(
    tmp_path: Path,
) -> None:
    src = tmp_path / "inbox"
    src.mkdir()

    existing_dst = tmp_path / "backups_existing"
    existing_dst.mkdir()
    assert validate_source_destination(src, existing_dst) == (
        src.resolve(),
        existing_dst.resolve(),
    )

    new_dst = tmp_path / "backups_new" / "nested"
    resolved_src, resolved_dst = validate_source_destination(src, new_dst)
    assert resolved_src == src.resolve()
    assert resolved_dst == new_dst.resolve(strict=False)
    assert not new_dst.exists()  # Dry-run safety: validation never creates dst.


def test_validate_source_destination_rejects_overlaps_and_bad_targets(
    tmp_path: Path,
) -> None:
    src = tmp_path / "inbox"
    src.mkdir()

    with pytest.raises(PathValidationError, match="same directory"):
        validate_source_destination(src, src)

    nested_existing = src / "sub"
    nested_existing.mkdir()
    with pytest.raises(PathValidationError, match="nested inside source"):
        validate_source_destination(src, nested_existing)

    nested_new = src / "future_backup" / "v1"
    with pytest.raises(PathValidationError, match="nested inside source"):
        validate_source_destination(src, nested_new)

    with pytest.raises(PathValidationError, match="nested inside destination"):
        validate_source_destination(src, tmp_path)

    file_dst = tmp_path / "not_a_dir.txt"
    file_dst.write_text("x", encoding="utf-8")
    with pytest.raises(PathValidationError, match="not a directory"):
        validate_source_destination(src, file_dst)

    with pytest.raises(PathValidationError, match="Invalid destination"):
        validate_source_destination(src, file_dst / "child")

    real_dst = tmp_path / "real_dst"
    real_dst.mkdir()
    link_dst = tmp_path / "link_dst"
    _make_symlink(link_dst, real_dst, is_dir=True)
    with pytest.raises(PathValidationError, match="symbolic link"):
        validate_source_destination(src, link_dst)

    broken_link = tmp_path / "broken_dst"
    _make_symlink(broken_link, tmp_path / "ghost")
    with pytest.raises(PathValidationError, match="symbolic link"):
        validate_source_destination(src, broken_link)


def test_validate_source_destination_case_insensitive_windows_convention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify overlap guard handles Windows-style case-insensitive path comparisons."""
    src = tmp_path / "Inbox"
    src.mkdir()
    monkeypatch.setattr(os.path, "normcase", lambda p: str(p).lower())

    # Simulate case-variant nested destination under source.
    case_nested = Path(str(src).lower()) / "backups"
    with pytest.raises(PathValidationError, match="nested inside source"):
        validate_source_destination(src, case_nested)


# ---------------------------------------------------------------------------
# Recursive Read-Only Inventory & Diffing (06.01)
# ---------------------------------------------------------------------------


def test_scan_inventory_and_diff_empty_directory(tmp_path: Path) -> None:
    inbox = tmp_path / "empty_inbox"
    inbox.mkdir()

    snap1 = scan_inventory(inbox)
    assert snap1.root == inbox.resolve()
    assert snap1.is_empty
    assert snap1.file_count == 0
    assert snap1.empty_dirs == ()
    assert snap1.complete
    assert dict(snap1.entries) == {}

    snap2 = scan_inventory(inbox)
    diff = diff_snapshots(snap1, snap2)
    assert not diff.has_changes
    assert diff.added == ()
    assert diff.changed == ()
    assert diff.missing == ()
    assert diff.summary() == "No changes detected."


def test_scan_inventory_lifecycle_add_modify_delete_and_empty_subdirs(
    tmp_path: Path,
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "empty_sub").mkdir()
    (inbox / "nested").mkdir()

    baseline = scan_inventory(inbox)
    assert baseline.is_empty
    assert baseline.empty_dirs == ("empty_sub", "nested")

    # 1. Add files
    sample = inbox / "sample.txt"
    sample.write_text("hello", encoding="utf-8")
    nested_file = inbox / "nested" / "report.csv"
    nested_file.write_text("a,b\n1,2\n", encoding="utf-8")

    after_add = scan_inventory(inbox)
    assert after_add.file_count == 2
    assert not after_add.is_empty
    assert after_add.empty_dirs == ("empty_sub",)
    assert set(after_add.entries) == {"nested/report.csv", "sample.txt"}

    add_diff = diff_snapshots(baseline, after_add)
    assert add_diff.has_changes
    assert add_diff.added == ("nested/report.csv", "sample.txt")
    assert add_diff.changed == ()
    assert add_diff.missing == ()
    assert add_diff.summary() == "2 added, 0 changed, 0 missing"

    # Entries mapping must be immutable.
    with pytest.raises(TypeError):
        after_add.entries["injected.txt"] = (0, 0)  # type: ignore[index]

    # 2. Modify size on sample.txt and mtime-only (same size) on nested_file
    sample.write_text("hello world!", encoding="utf-8")
    orig_stat = nested_file.stat()
    os.utime(
        nested_file,
        ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns + 5_000_000_000),
    )

    after_mod = scan_inventory(inbox)
    mod_diff = diff_snapshots(after_add, after_mod)
    assert mod_diff.added == ()
    assert mod_diff.changed == ("nested/report.csv", "sample.txt")
    assert mod_diff.missing == ()

    # 3. Delete sample.txt -> reported as missing without touching remaining files
    sample.unlink()
    after_del = scan_inventory(inbox)
    del_diff = diff_snapshots(after_mod, after_del)
    assert del_diff.added == ()
    assert del_diff.changed == ()
    assert del_diff.missing == ("sample.txt",)
    assert nested_file.exists()

    # diff_snapshots also accepts raw Mapping[str, tuple[int, int]]
    raw_diff = diff_snapshots(dict(after_mod.entries), dict(after_del.entries))
    assert raw_diff == del_diff


def test_scan_inventory_filters_non_recursive_suffixes_and_orderly_dir(
    tmp_path: Path,
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "keep.txt").write_text("ok", encoding="utf-8")
    (inbox / "draft.TMP").write_text("temp", encoding="utf-8")
    (inbox / "backup~").write_text("tilde", encoding="utf-8")
    (inbox / ".orderly").mkdir()
    (inbox / ".orderly" / "state.jsonl").write_text("{}\n", encoding="utf-8")
    (inbox / "sub").mkdir()
    (inbox / "sub" / "deep.txt").write_text("deep", encoding="utf-8")

    recursive_snap = scan_inventory(inbox, ignore_suffixes=(".tmp", "~"))
    assert list(recursive_snap.entries) == ["keep.txt", "sub/deep.txt"]

    shallow_snap = scan_inventory(inbox, recursive=False, ignore_suffixes=(".tmp", "~"))
    assert list(shallow_snap.entries) == ["keep.txt"]


def test_scan_inventory_records_io_errors_without_crashing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "good.txt").write_text("ok", encoding="utf-8")

    # Simulate an unreadable subdirectory without relying on root/chmod quirks.
    blocked_dir = inbox / "restricted"
    blocked_dir.mkdir()
    real_scandir = os.scandir

    def fake_scandir(path: os.PathLike[str] | str):
        if Path(path) == blocked_dir.resolve():
            raise PermissionError("access denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", fake_scandir)
    partial_snap = scan_inventory(inbox)
    assert not partial_snap.complete
    assert list(partial_snap.entries) == ["good.txt"]
    assert len(partial_snap.errors) == 1
    assert partial_snap.errors[0].code == "io_error"
    assert partial_snap.errors[0].path == "restricted"


def test_scan_inventory_skips_symlinks_and_special_files(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("do not traverse", encoding="utf-8")

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "good.txt").write_text("ok", encoding="utf-8")
    _make_symlink(inbox / "file_link.txt", secret)
    _make_symlink(inbox / "dir_link", outside, is_dir=True)

    fifo_created = False
    mkfifo = getattr(os, "mkfifo", None)
    if mkfifo is not None:
        try:
            mkfifo(inbox / "pipe.fifo")
            fifo_created = True
        except OSError:
            fifo_created = False

    snap = scan_inventory(inbox)
    assert list(snap.entries) == ["good.txt"]
    assert snap.skipped_links == 2
    assert snap.skipped_special == (1 if fifo_created else 0)
    assert snap.complete


# ---------------------------------------------------------------------------
# Orderly Adapter Integration (analyze, preview, execute, runs, undo)
# ---------------------------------------------------------------------------


def test_analyze_folder_and_invalid_config_handling(tmp_path: Path) -> None:
    root = tmp_path / "messy"
    root.mkdir()
    (root / "report.pdf").write_bytes(b"12345")
    (root / "photo.png").write_bytes(b"1234567890")
    sub = root / "notes"
    sub.mkdir()
    (sub / "readme.txt").write_bytes(b"ab")

    analysis = analyze_folder(root)
    assert analysis.complete
    assert analysis.file_count == 3
    assert analysis.folder_count == 1
    assert analysis.total_size_bytes == 17
    assert analysis.largest_path == "photo.png"
    assert analysis.largest_size_bytes == 10
    assert analysis.smallest_path == "notes/readme.txt"
    assert analysis.smallest_size_bytes == 2
    assert analysis.extensions[".pdf"] == 1
    assert any(c.name == "Documents" and c.file_count == 2 for c in analysis.categories)

    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text("{not valid json", encoding="utf-8")
    err_analysis = analyze_folder(root, config_path=bad_cfg)
    assert not err_analysis.complete
    assert err_analysis.errors[0].code == "config_error"


def test_organize_preview_dry_run_execute_and_undo_roundtrip(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "invoice.pdf").write_text("pdf-data", encoding="utf-8")
    nested = root / "sub"
    nested.mkdir()
    (nested / "pic.jpg").write_text("jpg-data", encoding="utf-8")

    before_snap = scan_inventory(root)

    # Preview must make zero filesystem mutations (no .orderly directory either).
    plan = preview_organize(root, prune_empty_dirs=True)
    assert not plan.has_errors
    assert plan.can_execute
    assert plan.status == "preview"
    assert len(plan.actions) == 2
    assert not (root / ".orderly").exists()
    assert scan_inventory(root).entries == before_snap.entries

    # Default execute_organize(plan) is dry-run (execute=False) -> zero mutations.
    dry_result = execute_organize(plan)
    assert dry_result.ok
    assert not dry_result.executed
    assert dry_result.status == "dry_run"
    assert dry_result.run_id is None
    assert not (root / ".orderly").exists()
    assert scan_inventory(root).entries == before_snap.entries

    # Before any executed run, list_runs returns empty cleanly.
    empty_runs = list_runs(root)
    assert empty_runs.ok
    assert empty_runs.runs == ()

    # Confirmed execute_organize(plan, execute=True) performs journaled in-place moves.
    exec_result = execute_organize(plan, execute=True)
    assert exec_result.ok
    assert exec_result.executed
    assert exec_result.status == "complete"
    assert exec_result.run_id is not None
    assert len(exec_result.run_id) == 32
    assert (root / "Documents" / "invoice.pdf").read_text(
        encoding="utf-8"
    ) == "pdf-data"
    assert (root / "Images" / "sub" / "pic.jpg").read_text(
        encoding="utf-8"
    ) == "jpg-data"
    assert not (root / "invoice.pdf").exists()
    assert not nested.exists()  # Pruned because prune_empty_dirs=True
    assert "sub" in exec_result.pruned_directories
    assert not plan.can_execute

    # Re-executing the same plan is safely blocked.
    repeat_result = execute_organize(plan, execute=True)
    assert not repeat_result.ok
    assert not repeat_result.executed
    assert repeat_result.status == "blocked"
    assert repeat_result.errors[0].code == "not_executable"

    # list_runs reports the completed run.
    runs = list_runs(root)
    assert runs.ok
    assert len(runs.runs) == 1
    assert runs.runs[0].run_id == exec_result.run_id
    assert runs.runs[0].status == "complete"
    assert runs.runs[0].moved_files == 2
    assert not runs.runs[0].needs_recovery

    # Undo preview + default dry-run make zero mutations.
    undo_plan = preview_undo(root, exec_result.run_id)
    assert not undo_plan.has_errors
    assert undo_plan.can_execute
    assert undo_plan.status == "complete"

    undo_dry = execute_undo(undo_plan)
    assert undo_dry.ok
    assert not undo_dry.executed
    assert undo_dry.status == "dry_run"
    assert (root / "Documents" / "invoice.pdf").exists()

    # Confirmed execute_undo restores files and pruned directories.
    undo_exec = execute_undo(undo_plan, execute=True)
    assert undo_exec.ok
    assert undo_exec.executed
    assert undo_exec.status == "undone"
    assert (root / "invoice.pdf").read_text(encoding="utf-8") == "pdf-data"
    assert (root / "sub" / "pic.jpg").read_text(encoding="utf-8") == "jpg-data"
    assert not (root / "Documents").exists()
    assert not (root / "Images").exists()
    assert not undo_plan.can_execute

    # Re-executing an already-undone plan is a clean no-op.
    undo_repeat = execute_undo(undo_plan, execute=True)
    assert undo_repeat.ok
    assert not undo_repeat.executed
    assert undo_repeat.status == "no_op"


def test_organize_empty_folder_is_noop(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()

    plan = preview_organize(empty)
    assert not plan.has_errors
    assert not plan.can_execute
    assert plan.actions == ()

    result = execute_organize(plan, execute=True)
    assert result.ok
    assert not result.executed
    assert result.status == "no_op"
    assert not (empty / ".orderly").exists()


def test_organize_blocks_on_collision_without_overwriting(tmp_path: Path) -> None:
    root = tmp_path / "collisions"
    root.mkdir()
    (root / "report.txt").write_text("new-version", encoding="utf-8")
    docs = root / "Documents"
    docs.mkdir()
    (docs / "report.txt").write_text("existing-version", encoding="utf-8")

    plan = preview_organize(root)
    assert plan.has_errors
    assert not plan.can_execute
    assert plan.status == "blocked"
    assert any(err.code == "preflight_error" for err in plan.errors)

    result = execute_organize(plan, execute=True)
    assert not result.ok
    assert not result.executed
    assert result.status == "blocked"
    assert (root / "report.txt").read_text(encoding="utf-8") == "new-version"
    assert (docs / "report.txt").read_text(encoding="utf-8") == "existing-version"


def test_organize_blocks_on_toctou_modification_before_execute(tmp_path: Path) -> None:
    root = tmp_path / "toctou"
    root.mkdir()
    target = root / "draft.txt"
    target.write_text("v1", encoding="utf-8")

    plan = preview_organize(root)
    assert plan.can_execute

    # Modify file after planning but before execution.
    target.write_text("v2-changed-size", encoding="utf-8")
    result = execute_organize(plan, execute=True)
    assert not result.ok
    assert not result.executed
    assert result.status == "blocked"
    assert any(err.code == "execution_error" for err in result.errors)
    assert target.read_text(encoding="utf-8") == "v2-changed-size"
    assert not plan.can_execute


def test_preview_organize_surfaces_interrupted_history_error(tmp_path: Path) -> None:
    root = tmp_path / "interrupted"
    root.mkdir()
    (root / "file.txt").write_text("data", encoding="utf-8")
    state_dir = root / ".orderly"
    state_dir.mkdir()
    # Empty journal represents an interrupted run needing recovery.
    (state_dir / ("a" * 32 + ".jsonl")).write_text("", encoding="utf-8")

    plan = preview_organize(root)
    assert plan.has_errors
    assert plan.status == "blocked"
    assert not plan.can_execute
    assert any(err.code == "history_error" for err in plan.errors)


def test_preview_undo_handles_invalid_and_missing_run_id_without_raising(
    tmp_path: Path,
) -> None:
    root = tmp_path / "no_runs"
    root.mkdir()

    bad_id = preview_undo(root, "../escape")
    assert bad_id.has_errors
    assert bad_id.status == "blocked"
    assert not bad_id.can_execute
    assert bad_id.errors[0].code == "undo_error"

    missing_id = preview_undo(root, "0" * 32)
    assert missing_id.has_errors
    assert missing_id.status == "blocked"
    assert missing_id.errors[0].code == "undo_error"

    blocked_exec = execute_undo(missing_id, execute=True)
    assert not blocked_exec.ok
    assert not blocked_exec.executed
    assert blocked_exec.status == "blocked"


def test_organize_custom_config_and_logger_handler_preservation(tmp_path: Path) -> None:
    root = tmp_path / "custom"
    root.mkdir()
    (root / "data.xyz").write_text("custom-bytes", encoding="utf-8")
    cfg = tmp_path / "custom_config.json"
    cfg.write_text(
        json.dumps({"categories": {"CustomData": [".xyz"]}}),
        encoding="utf-8",
    )

    orderly_logger = logging.getLogger("orderly")
    sentinel_handler = logging.NullHandler()
    orderly_logger.addHandler(sentinel_handler)
    try:
        analysis = analyze_folder(root, config_path=cfg)
        assert analysis.complete
        assert any(
            c.name == "CustomData" and c.file_count == 1 for c in analysis.categories
        )

        plan = preview_organize(root, config_path=cfg)
        assert plan.can_execute
        assert plan.actions[0].category == "CustomData"

        exec_res = execute_organize(plan, execute=True)
        assert exec_res.ok
        assert exec_res.run_id is not None
        assert (root / "CustomData" / "data.xyz").exists()

        runs = list_runs(root, config_path=cfg)
        assert runs.ok
        assert runs.runs[0].status == "complete"

        undo_plan = preview_undo(root, exec_res.run_id, config_path=cfg)
        assert undo_plan.can_execute
        undo_res = execute_undo(undo_plan, execute=True)
        assert undo_res.ok
        assert (root / "data.xyz").exists()

        assert sentinel_handler in orderly_logger.handlers
    finally:
        orderly_logger.removeHandler(sentinel_handler)


def test_archive_stale_history_unblocks_copied_folder_and_preserves_config(
    tmp_path: Path,
) -> None:
    import shutil

    # 1. Organize folder A so it creates a real .orderly/<run_id>.jsonl journal
    folder_a = tmp_path / "original_messy"
    folder_a.mkdir()
    (folder_a / "song.mp3").write_text("audio", encoding="utf-8")
    plan_a = preview_organize(folder_a)
    res_a = execute_organize(plan_a, execute=True)
    assert res_a.ok
    assert res_a.run_id is not None

    # Add a custom .orderly/config.json to verify archiving preserves it
    (folder_a / ".orderly" / "config.json").write_text(
        json.dumps({"categories": {"Custom": [".xyz"]}}),
        encoding="utf-8",
    )

    # 2. Copy folder A (including .orderly/) to folder B -> different inode!
    folder_b = tmp_path / "copied_messy"
    shutil.copytree(folder_a, folder_b)
    (folder_b / "fresh.txt").write_text("new-doc", encoding="utf-8")

    # Preview on copied folder B is blocked by "The root changed since planning"
    blocked_plan = preview_organize(folder_b)
    assert blocked_plan.has_errors
    assert blocked_plan.status == "blocked"
    assert not blocked_plan.can_execute
    assert blocked_plan.errors[0].code == "history_error"
    assert "root changed since planning" in blocked_plan.errors[0].message.lower()
    hint = explain_history_error(blocked_plan.errors[0].message)
    assert "copied or moved" in hint.lower()

    # Dry-run archive does not touch disk
    dry = archive_stale_history(folder_b, execute=False)
    assert dry.ok
    assert not dry.executed
    assert f"{res_a.run_id}.jsonl" in dry.archived_files
    assert (folder_b / ".orderly" / f"{res_a.run_id}.jsonl").exists()

    # Real archive moves stale journal + log into .orderly/archived_history/<ts>/
    archived = archive_stale_history(folder_b, execute=True)
    assert archived.ok
    assert archived.executed
    assert archived.archive_dir is not None
    assert (archived.archive_dir / f"{res_a.run_id}.jsonl").exists()
    assert not (folder_b / ".orderly" / f"{res_a.run_id}.jsonl").exists()
    # User config and files remain intact
    assert (folder_b / ".orderly" / "config.json").exists()
    assert (folder_b / "fresh.txt").exists()

    # Preview on folder B is now unblocked and ready to execute!
    unblocked = preview_organize(folder_b)
    assert not unblocked.has_errors
    assert unblocked.can_execute
    assert len(unblocked.actions) == 1
    assert unblocked.actions[0].source == "fresh.txt"


def test_shipped_and_generated_example_configs_are_valid(tmp_path: Path) -> None:
    from orderly.config import load_config

    from orderly_gui.watcher import load_watchtower_config

    repo_root = Path(__file__).resolve().parent.parent
    orderly_example = repo_root / "examples" / "orderly-config.example.json"
    watchtower_example = repo_root / "examples" / "watchtower-config.example.json"

    assert orderly_example.is_file()
    assert watchtower_example.is_file()

    # Shipped files stay in sync with bundled template builders
    assert json.loads(orderly_example.read_text(encoding="utf-8")) == (
        example_orderly_config_dict()
    )
    assert json.loads(watchtower_example.read_text(encoding="utf-8")) == (
        example_watchtower_config_dict()
    )

    # Orderly example parses cleanly with orderly.config.load_config
    parsed_orderly = load_config(orderly_example)
    assert "Spreadsheets" in parsed_orderly.categories
    assert "Code" in parsed_orderly.categories
    assert parsed_orderly.filename_categories["dockerfile"] == "Code"

    # Watchtower example parses cleanly with load_watchtower_config
    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    parsed_watchtower = load_watchtower_config(
        config_path=watchtower_example,
        source=src,
        destination=dst,
    )
    assert parsed_watchtower.execute is False
    assert parsed_watchtower.verify_sha256 is True

    # write_example_config writes both kinds cleanly
    out_ord = write_example_config(tmp_path / "out_ord.json", kind="orderly")
    out_wt = write_example_config(tmp_path / "out_wt.json", kind="watchtower")
    assert load_config(out_ord).categories == parsed_orderly.categories
    assert (
        load_watchtower_config(
            config_path=out_wt, source=src, destination=dst
        ).verify_sha256
        is True
    )
