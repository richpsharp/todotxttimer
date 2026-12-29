"""Open a disposable Windows desktop profile for a real two-computer trial."""

import argparse
import hashlib
import os
from pathlib import Path
import runpy
import sqlite3
import sys


def main() -> None:
    """Create a fresh trial on A or join its synced sample on B.

    The positional path is a dedicated Dropbox subfolder, never a user list.
    Each path gets its own persistent local test profile. No shell environment
    changes escape the launcher process.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("computer", choices=["A", "B"])
    parser.add_argument("folder", type=Path, help="New shared test folder, not your live task folder")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("This trial launcher is for Windows.")
    folder = args.folder.resolve()
    profile_id = hashlib.sha256(str(folder).casefold().encode()).hexdigest()[:16]
    profile = Path(os.environ["LOCALAPPDATA"]) / "TodoTimerTXT-Trials" / profile_id
    os.environ["APPDATA"] = str(profile / "settings")
    os.environ["LOCALAPPDATA"] = str(profile / "data")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from todo_core import AppConfig, ConfigStore
    from todo_sync import find_backup

    config = ConfigStore()
    todo = folder / "todo.txt"
    sample = "Trial time tid:trial_time spent:900s\nTrial description tid:trial_text\n"
    if config.path.exists():
        settings = config.load()
        if not config.loaded or settings.last_file != str(todo):
            parser.error("Unexpected trial settings. Choose a new test folder on both computers.")
    else:
        if args.computer == "A":
            if folder.exists():
                parser.error("Choose a new folder name. The trial never reuses an existing list.")
            folder.mkdir()
            with todo.open("x", encoding="utf-8") as output:
                output.write(sample)
        else:
            if not todo.is_file() or todo.read_text(encoding="utf-8") != sample:
                parser.error("Wait for the trial todo.txt from computer A in this folder.")
            try:
                find_backup(todo)
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                parser.error(f"Wait for the shared marker and backup from A, then retry. {exc}")
        config.save(AppConfig(last_file=str(todo), check_updates_on_startup=False))
    app_type = runpy.run_path(str(Path(sys.path[0]) / "todo_timer.pyw"))["TodoTimerApp"]
    app = app_type()
    app.root.title(f"SYNC TRIAL {args.computer} | {app.root.title()}")
    app.run()


if __name__ == "__main__":
    main()
