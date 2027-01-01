#!/usr/bin/env python3
"""Recover the original TypeScript sources of the KALO Smart app.

The app is an Ionic/Angular app wrapped in Capacitor and ships source maps with
`sourcesContent`, so the original sources can be read straight out of the APK.

    pip install nothing  # stdlib only
    python3 docs/recover-sources.py path/to/de.kalo.smart.apk -o ./kalo-src

An .xapk is a zip of split APKs; extract `de.kalo.smart.apk` from it first.
"""

from __future__ import annotations

import argparse
import json
import re
import zipfile
from pathlib import Path

WEB_ROOT = "assets/public/"


def safe_destination(out: Path, source: str) -> Path | None:
    """Map a source-map path to a file under `out`, or None if it would escape.

    Source maps come from an untrusted APK. String-stripping `../` is not
    enough (`....//` collapses back into `../`), so the path is split into
    parts, anything that is not a plain name is dropped, and the result is
    checked against `out` once more after resolving.
    """
    # webpack:///./src/app.ts and similar carry a scheme-like prefix.
    path = re.sub(r"^[A-Za-z][\w+.-]*://", "", source).replace("\\", "/")
    parts = [p for p in path.split("/") if p not in ("", ".", "..")]
    if not parts or ":" in parts[0]:  # nothing left, or a Windows drive letter
        return None
    root = out.resolve()
    dest = root.joinpath(*parts).resolve()
    return dest if dest.is_relative_to(root) and dest != root else None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path, help="base APK (de.kalo.smart.apk)")
    parser.add_argument("-o", "--out", type=Path, default=Path("kalo-src"))
    args = parser.parse_args()

    written = 0
    with zipfile.ZipFile(args.apk) as zf:
        maps = [n for n in zf.namelist() if n.startswith(WEB_ROOT) and n.endswith(".js.map")]
        print(f"{len(maps)} source maps in {args.apk.name}")

        for name in maps:
            try:
                sourcemap = json.loads(zf.read(name))
            except (json.JSONDecodeError, KeyError):
                continue

            sources = sourcemap.get("sources") or []
            contents = sourcemap.get("sourcesContent") or []

            for source, content in zip(sources, contents, strict=False):
                if not content:
                    continue

                dest = safe_destination(args.out, source)
                if dest is None:
                    print(f"skipping unsafe path {source!r}")
                    continue
                if "node_modules" in dest.relative_to(args.out.resolve()).parts:
                    continue  # third-party; only the app's own code is interesting

                dest.parent.mkdir(parents=True, exist_ok=True)
                # Several chunks embed the same file; keep the longest copy.
                if dest.exists() and dest.stat().st_size >= len(content):
                    continue
                dest.write_text(content)
                written += 1

    print(f"wrote {written} files to {args.out}")


if __name__ == "__main__":
    main()
