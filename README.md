# orderly-gui

A desktop app and background folder watcher built on `orderly`. Preview and organize messy folders safely with built-in undo, or watch an intake folder to keep automatic, versioned backup copies without overwriting existing files.

## Features

- **Preview before changing anything:** Both the desktop app and command-line watcher start in read-only dry-run mode. Nothing is moved or copied until you confirm in the app or pass `--execute`.
- **Safe in-place organization:** Sort files into category folders with `orderly`, review every planned move first, inspect past runs, and undo a run with checksum verification.
- **Versioned automatic backups:** Watch a source folder, wait until incoming writes settle, verify copied file sizes and checksums, and save non-overwriting versions (`name__vYYYYMMDDTHHMMSSZ.ext`) while leaving originals untouched.
- **Catches missed files on restart:** Checks for files added or edited while the watcher was not running, without duplicating files that were already backed up.
- **Loop prevention:** Refuses identical or nested source and destination folders so backups never trigger recursive loops.

## Requirements

- Python 3.12 or newer (with Tk support for the desktop GUI)
- [uv](https://docs.astral.sh/uv/)
- Git (used by `uv` to fetch `orderly`)

## Installation

Clone the `orderly-gui` repository and install its dependencies:

```bash
git clone https://github.com/daedlues/orderly-gui.git
cd orderly-gui
uv sync
```

## Quick Start

### Desktop App

Start the desktop interface with:

```bash
uv run orderly-gui
```

- **Organize In-Place mode:** Pick a folder, optionally load a custom category JSON (or click **Save Example JSON...** to create one), click **Preview (Dry-Run)**, then click **Execute...** and confirm. Use **Undo Run...** to restore a previous run.
- **Backup to Vault mode:** Pick separate source and destination folders, click **Preview (Dry-Run)** to check planned copies and collisions, then click **Execute...** and confirm.

### Command-Line Watcher (Dry-Run First, Then Execute)

Try the watcher on a disposable test folder before using it on real files:

```bash
# Create a disposable test folder
mkdir -p ./sandbox/inbox
printf "hello\n" > ./sandbox/inbox/sample.txt

# 1. Dry-run: preview planned backups without creating or changing destination files
uv run orderly-gui --source ./sandbox/inbox --destination ./sandbox/backups --once

# 2. Run a single real backup pass
uv run orderly-gui --source ./sandbox/inbox --destination ./sandbox/backups --once --execute

# 3. Watch continuously until you press Ctrl+C
uv run orderly-gui --source ./sandbox/inbox --destination ./sandbox/backups --execute
```

Run `uv run orderly-gui --help` to see all available options.

## Examples

### OS Path Examples

**Linux / macOS:**

```bash
uv run orderly-gui --source "$HOME/Downloads/inbox" --destination "$HOME/Backups/inbox-vault" --once
```

**Windows (PowerShell):**

```powershell
uv run orderly-gui --source "C:\Users\Alex\Downloads\inbox" --destination "D:\Backups\inbox-vault" --once
```

### Using a JSON Config File

Starter config templates are included in `examples/` (`examples/orderly-config.example.json` for category rules and `examples/watchtower-config.example.json` for the watcher). You can also generate either file directly from the desktop app via **Save Example JSON...**. Command-line flags override values from a Watchtower JSON file:

```bash
uv run orderly-gui --config ./examples/watchtower-config.example.json --once
uv run orderly-gui --config ./examples/watchtower-config.example.json --execute
```

## Safety Warnings & Limitations

- **Test on disposable folders first** before running against personal or irreplaceable files.
- **Not a complete backup strategy:** Local copies protect against accidental edits, not drive failure, theft, or ransomware. Keep an independent off-site backup for critical data.
- **Write-stability detection is a heuristic:** Waiting for unchanged size and modification time prevents most partial copies, but an app holding a file open without flushing may still write later.
- **Skipped entries:** Symbolic links and special files are ignored and never followed.
- **No automatic deletion:** Deleting a file from the source folder never deletes its copies from the destination backup folder.
