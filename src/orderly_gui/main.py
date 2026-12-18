"""CLI and desktop GUI entry point for orderly-gui & Watchtower."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .gui import launch_gui
from .models import BackupRecord, BackupRunResult, OrderlyGuiError
from .watcher import WatchtowerService, load_watchtower_config

__version__ = "0.1.0"

logger = logging.getLogger("orderly_gui")


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser supporting GUI and Watchtower CLI."""
    parser = argparse.ArgumentParser(
        prog="orderly-gui",
        description=(
            "Safe desktop GUI for orderly and Watchtower versioned backup pipeline. "
            "Defaults to launching the GUI when called with no arguments, and "
            "defaults to read-only dry-run mode in Watchtower CLI mode unless "
            "--execute is passed."
        ),
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Launch the CustomTkinter desktop GUI.",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Source directory to watch/back up (or initial GUI folder).",
    )
    parser.add_argument(
        "--destination",
        type=Path,
        default=None,
        help="Destination vault directory (must not overlap with --source).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to a JSON configuration file (CLI flags override config values).",
    )
    parser.add_argument(
        "--recursive",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Scan and watch subdirectories recursively (default: true).",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        default=None,
        help="Perform real non-destructive backup copies (default: dry-run).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        default=None,
        help="Run a single startup reconciliation pass and exit.",
    )
    parser.add_argument(
        "--no-sha256",
        action="store_true",
        help="Skip SHA-256 verification after copying (size is still verified).",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="Optional rotating log file path for Watchtower runs.",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    verbosity.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress non-error console output.",
    )
    return parser


def _configure_cli_logging(
    *,
    verbose: bool = False,
    quiet: bool = False,
    log_file: Path | None = None,
) -> list[logging.Handler]:
    """Attach CLI logging handlers only to the orderly_gui logger (never orderly)."""
    level = logging.DEBUG if verbose else (logging.ERROR if quiet else logging.INFO)
    logger.setLevel(level)
    added: list[logging.Handler] = []
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=5_000_000,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
        added.append(file_handler)

    return added


def _print_record(record: BackupRecord, *, quiet: bool) -> None:
    if quiet:
        return
    tag = record.status.upper()
    if record.status == "failed":
        print(
            f"[{tag}] {record.source_relative}: {record.error}",
            file=sys.stderr,
        )
    else:
        suffix = " (versioned)" if record.versioned else ""
        print(f"[{tag}] {record.source_relative} -> {record.destination_path}{suffix}")


def _print_summary(result: BackupRunResult, *, quiet: bool) -> None:
    if not quiet:
        mode = "EXECUTE" if result.executed else "DRY-RUN"
        print(
            f"Watchtower {mode} finished ({result.status}): "
            f"{result.copied_count} copied, {result.planned_count} planned, "
            f"{result.skipped_count} skipped, {result.failed_count} failed."
        )
    for err in result.errors:
        loc = f" ({err.path})" if err.path else ""
        print(f"Error [{err.code}]{loc}: {err.message}", file=sys.stderr)


def _should_launch_gui(args: argparse.Namespace) -> bool:
    if args.gui:
        return True
    has_cli_flags = any(
        value is not None
        for value in (
            args.source,
            args.destination,
            args.config,
            args.recursive,
            args.execute,
            args.once,
            args.log_file,
        )
    ) or bool(args.no_sha256)
    return not has_cli_flags


def main(argv: Sequence[str] | None = None) -> int:
    """Run orderly-gui desktop GUI or Watchtower CLI."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if _should_launch_gui(args):
        return launch_gui(
            initial_source=args.source,
            initial_destination=args.destination,
            initial_config=args.config,
        )

    try:
        config = load_watchtower_config(
            config_path=args.config,
            source=args.source,
            destination=args.destination,
            recursive=args.recursive,
            execute=True if args.execute else None,
            once=True if args.once else None,
            verify_sha256=False if args.no_sha256 else None,
            log_file=args.log_file,
        )
    except OrderlyGuiError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    handlers: list[logging.Handler] = []
    try:
        handlers = _configure_cli_logging(
            verbose=args.verbose,
            quiet=args.quiet,
            log_file=config.log_file,
        )
    except OSError as exc:
        print(f"Logging error: {exc}", file=sys.stderr)
        return 1

    try:
        if not args.quiet:
            mode_label = "EXECUTE" if config.execute else "DRY-RUN"
            run_kind = "single pass (--once)" if config.once else "continuous watch"
            print(
                f"Starting Watchtower [{mode_label}, {run_kind}]: "
                f"{config.source} -> {config.destination}"
            )

        service = WatchtowerService(
            config,
            on_record=lambda rec: _print_record(rec, quiet=args.quiet),
        )
        result = service.run_once() if config.once else service.run_forever()
        _print_summary(result, quiet=args.quiet)
        return 0 if result.ok else 1
    except OrderlyGuiError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"I/O error: {exc}", file=sys.stderr)
        return 1
    finally:
        for handler in handlers:
            logger.removeHandler(handler)
            handler.close()
