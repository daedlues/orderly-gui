"""Tests for the orderly_gui GUI launcher and Watchtower CLI."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from orderly_gui import main as main_module


def test_main_launches_gui_by_default_and_with_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Path | None] = {}

    def fake_launch_gui(
        *,
        initial_source: Path | None = None,
        initial_destination: Path | None = None,
        initial_config: Path | None = None,
    ) -> int:
        captured["source"] = initial_source
        captured["destination"] = initial_destination
        captured["config"] = initial_config
        return 0

    monkeypatch.setattr(main_module, "launch_gui", fake_launch_gui)

    assert main_module.main([]) == 0
    assert captured["source"] is None

    exit_code = main_module.main(["--gui", "--source", str(tmp_path)])
    assert exit_code == 0
    assert captured["source"] == tmp_path
    assert captured["destination"] is None
    assert captured["config"] is None


def test_main_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main_module.main(["--version"])
    assert exc_info.value.code == 0
    assert "orderly-gui" in capsys.readouterr().out


def test_cli_once_dry_run_then_execute_and_repeat_versions(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src = tmp_path / "inbox"
    dst = tmp_path / "vault"
    src.mkdir()
    sample = src / "doc.txt"
    sample.write_text("v1", encoding="utf-8")

    # 1. Default --once is dry-run -> leaves destination untouched
    rc_dry = main_module.main(
        ["--source", str(src), "--destination", str(dst), "--once"]
    )
    assert rc_dry == 0
    assert not dst.exists()
    out_dry = capsys.readouterr().out
    assert "DRY-RUN" in out_dry
    assert "1 planned" in out_dry

    # 2. Explicit --execute creates verified backup and keeps original intact
    rc_exec = main_module.main(
        ["--source", str(src), "--destination", str(dst), "--once", "--execute"]
    )
    assert rc_exec == 0
    assert (dst / "doc.txt").read_text(encoding="utf-8") == "v1"
    assert sample.read_text(encoding="utf-8") == "v1"

    # 3. Edit original -> repeat --execute creates distinct version without overwriting
    sample.write_text("v2-edited", encoding="utf-8")
    rc_exec2 = main_module.main(
        ["--source", str(src), "--destination", str(dst), "--once", "--execute"]
    )
    assert rc_exec2 == 0
    assert (dst / "doc.txt").read_text(encoding="utf-8") == "v1"
    versions = list(dst.glob("doc__v*.txt"))
    assert len(versions) == 1
    assert versions[0].read_text(encoding="utf-8") == "v2-edited"


def test_cli_overrides_json_config_and_writes_log_without_touching_orderly_logger(
    tmp_path: Path,
) -> None:
    src = tmp_path / "inbox"
    dst_cfg = tmp_path / "vault_cfg"
    dst_cli = tmp_path / "vault_cli"
    log_path = tmp_path / "logs" / "watchtower.log"
    src.mkdir()
    (src / "top.txt").write_text("top", encoding="utf-8")
    sub = src / "sub"
    sub.mkdir()
    (sub / "deep.txt").write_text("deep", encoding="utf-8")

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "source": str(src),
                "destination": str(dst_cfg),
                "recursive": True,
                "execute": False,
                "once": True,
            }
        ),
        encoding="utf-8",
    )

    orderly_logger = logging.getLogger("orderly")
    sentinel = logging.NullHandler()
    orderly_logger.addHandler(sentinel)
    try:
        rc = main_module.main(
            [
                "--config",
                str(cfg_path),
                "--destination",
                str(dst_cli),
                "--no-recursive",
                "--execute",
                "--log-file",
                str(log_path),
            ]
        )
        assert rc == 0
        assert not dst_cfg.exists()
        assert (dst_cli / "top.txt").exists()
        assert not (dst_cli / "sub" / "deep.txt").exists()
        assert log_path.exists()
        assert sentinel in orderly_logger.handlers
    finally:
        orderly_logger.removeHandler(sentinel)


def test_cli_fails_loudly_on_invalid_paths_configs_and_io_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "inbox"
    src.mkdir()

    # Missing source
    rc_missing = main_module.main(
        [
            "--source",
            str(tmp_path / "nope"),
            "--destination",
            str(tmp_path / "dst"),
            "--once",
        ]
    )
    assert rc_missing == 2
    assert "does not exist" in capsys.readouterr().err.lower()

    # Destination nested inside source
    rc_overlap = main_module.main(
        ["--source", str(src), "--destination", str(src / "sub_vault"), "--once"]
    )
    assert rc_overlap == 2
    assert "nested inside source" in capsys.readouterr().err.lower()

    # Malformed JSON config
    bad_json = tmp_path / "broken.json"
    bad_json.write_text("{bad", encoding="utf-8")
    rc_bad_cfg = main_module.main(["--config", str(bad_json), "--once"])
    assert rc_bad_cfg == 2
    assert "malformed json" in capsys.readouterr().err.lower()

    # Simulated permission error during scan returns non-zero exit code (1)
    blocked = src / "restricted"
    blocked.mkdir()
    real_scandir = os.scandir

    def failing_scandir(path: os.PathLike[str] | str):
        if Path(path) == blocked.resolve():
            raise PermissionError("permission denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", failing_scandir)
    rc_io = main_module.main(
        ["--source", str(src), "--destination", str(tmp_path / "dst"), "--once"]
    )
    assert rc_io == 1
    assert "permission denied" in capsys.readouterr().err.lower()
