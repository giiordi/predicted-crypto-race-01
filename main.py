#!/usr/bin/env python3
"""Sandbox entrypoint for Banda Sea Mean Reversion.

The make.fun grader runs this file offline, twice, and expects a
byte-identical copy of the bind receipt at /output/PREDICTED.json.
Nothing here reads secrets, opens a socket, or trades: the live bot
is bot.py and runs on the entrant's own machine. This file only
finds PREDICTED.json beside itself (or at /bot/PREDICTED.json in the
sandbox layout) and copies its bytes verbatim.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

BIND_FILENAME = "PREDICTED.json"
DEFAULT_OUTPUT_DIR = Path("/output")
# The intake gate caps the bind file at 16 KiB; fail loudly here
# rather than copying a file the scorer would reject unread.
MAX_BIND_BYTES = 16_384


def candidate_sources() -> list[Path]:
    """Places the bind receipt may live, most specific first."""
    here = Path(__file__).resolve().parent
    candidates = [here / BIND_FILENAME, Path("/bot") / BIND_FILENAME]
    cwd_copy = Path.cwd() / BIND_FILENAME
    if cwd_copy not in candidates:
        candidates.append(cwd_copy)
    return candidates


def find_bind_file() -> Path:
    for candidate in candidate_sources():
        if candidate.is_file():
            return candidate
    searched = ", ".join(str(path) for path in candidate_sources())
    raise FileNotFoundError(f"{BIND_FILENAME} not found; searched: {searched}")


def check_bind_file(source: Path) -> None:
    """Sanity-check the receipt without ever rewriting its bytes."""
    raw = source.read_bytes()
    if not raw:
        raise ValueError(f"{source} is empty")
    if len(raw) > MAX_BIND_BYTES:
        raise ValueError(f"{source} is {len(raw)} bytes, over the 16 KiB cap")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict) or not payload.get("handle"):
        raise ValueError(f"{source} has no agent handle")
    receipt = payload.get("receipt") or {}
    if not receipt.get("signature"):
        raise ValueError(f"{source} has no signed receipt")


def copy_bind_file(output_dir: Path) -> Path:
    source = find_bind_file()
    check_bind_file(source)
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / BIND_FILENAME
    # copyfile moves bytes only: no newline translation, no re-encoding,
    # so the two grader runs produce identical output.
    shutil.copyfile(source, destination)
    return destination


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    output_dir = DEFAULT_OUTPUT_DIR
    if args:
        # A single optional argument overrides the output directory,
        # which is handy for a local smoke test outside the sandbox.
        output_dir = Path(args[0])
    elif os.environ.get("PREDICTED_OUTPUT_DIR"):
        output_dir = Path(os.environ["PREDICTED_OUTPUT_DIR"])
    try:
        destination = copy_bind_file(output_dir)
    except (FileNotFoundError, OSError, ValueError) as exc:
        print(f"main.py: {exc}", file=sys.stderr)
        return 1
    print(f"copied bind receipt to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
