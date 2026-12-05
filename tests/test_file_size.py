import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_LINES = 500
SOURCE_SUFFIXES = {".py", ".js", ".mjs"}

# Baseline of files over MAX_LINES, with their line counts today. It only shrinks.
OVERSIZED = {
    "tests/test_media.py": 639,
}


def _line_counts() -> dict[str, int]:
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True, text=True
    ).stdout.split("\0")
    return {
        name: len((ROOT / name).read_text("utf-8").splitlines())
        for name in tracked
        if Path(name).suffix in SOURCE_SUFFIXES and (ROOT / name).is_file()
    }


def test_source_files_stay_under_the_line_limit():
    counts = _line_counts()
    too_long = {name: lines for name, lines in counts.items() if lines > OVERSIZED.get(name, MAX_LINES)}
    assert not too_long, (
        f"Split these files by the decisions they hide, so each stays under {MAX_LINES} lines: {too_long}"
    )
    stale = {name: counts.get(name) for name in OVERSIZED if counts.get(name, 0) <= MAX_LINES}
    assert not stale, f"Remove these files from OVERSIZED, now that they fit in {MAX_LINES} lines: {stale}"
