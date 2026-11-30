#!/usr/bin/env python3
"""The lite install's scrape config, exactly as docs/OPERATIONS.md shows it.

    python3 scripts/lite_scrape_config.py --address 10.1.0.4 --dir /etc/prometheus/vantage

Prints the YAML block between the ``lite-scrape-config`` markers in the "Bring your own
Prometheus" section, with the example address (192.0.2.10) and the example folder for the
token and certificate (/etc/prometheus/vantage) replaced. The CI job "lite" configures a
separate Prometheus with it, so the snippet people copy is the one that is tested.

Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

DOC = Path(__file__).resolve().parent.parent / "docs" / "OPERATIONS.md"
EXAMPLE_ADDRESS = "192.0.2.10"
EXAMPLE_DIR = "/etc/prometheus/vantage"
BLOCK_RE = re.compile(
    r"<!-- lite-scrape-config:start -->\n```yaml\n(?P<yaml>.*?)```\n"
    r"<!-- lite-scrape-config:end -->",
    re.DOTALL,
)
ADDRESS_RE = re.compile(r"[0-9A-Za-z.:\[\]-]{1,253}")
DIR_RE = re.compile(r"/[0-9A-Za-z._/-]{0,255}")


def snippet(doc: str | None = None) -> str:
    """The documented scrape config, unchanged."""
    matches = BLOCK_RE.findall(DOC.read_text() if doc is None else doc)
    if len(matches) != 1:
        raise ValueError(
            f"expected one lite-scrape-config block in {DOC.name}, found {len(matches)}"
        )
    return str(matches[0])


def render(address: str, folder: str, doc: str | None = None) -> str:
    if not ADDRESS_RE.fullmatch(address):
        raise ValueError(f"not an address: {address!r}")
    if not DIR_RE.fullmatch(folder):
        raise ValueError(f"not an absolute folder: {folder!r}")
    return snippet(doc).replace(EXAMPLE_ADDRESS, address).replace(EXAMPLE_DIR, folder.rstrip("/"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--address", default=EXAMPLE_ADDRESS)
    parser.add_argument("--dir", default=EXAMPLE_DIR)
    args = parser.parse_args()
    try:
        sys.stdout.write(render(args.address, args.dir))
    except ValueError as exc:
        sys.exit(f"error: {exc}")
