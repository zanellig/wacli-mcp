"""Fail when a tracked source file is longer than MAX_LINES. Split such a file by the decisions it hides."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_LINES = 500
SOURCE_SUFFIXES = {".py", ".js", ".mjs"}


def main() -> int:
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True, text=True
    ).stdout.split("\0")
    too_long = 0
    for name in tracked:
        path = ROOT / name
        if path.suffix not in SOURCE_SUFFIXES or not path.is_file():
            continue
        lines = len(path.read_text("utf-8").splitlines())
        if lines > MAX_LINES:
            print(f"{name}: {lines} lines, over the limit of {MAX_LINES}")
            too_long += 1
    print(f"Files over {MAX_LINES} lines: {too_long}")
    return 1 if too_long else 0


if __name__ == "__main__":
    sys.exit(main())
