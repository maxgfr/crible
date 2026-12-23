"""The dataset archive in several assets, once it is too big for one.

GitHub refuses a release asset of 2 GiB (2.147 GB) or more. As long as
``crible-data.tar.gz`` fits in one asset with some margin, it is published
whole: every installed version reads it. Past that, the release has

    crible-data.tar.gz.part-01-<id>    its bytes, cut in order
    crible-data.tar.gz.part-02-<id>
    crible-data.tar.gz.parts.json      their names in order, sizes and SHA-256

and no ``crible-data.tar.gz``. A part is named after its content: a reader that
is in the middle of a download when a new archive is published finds a part
missing, and never mixes two archives.

    python3 src/crible/archive_parts.py split ARCHIVE            # publisher
    python3 src/crible/archive_parts.py list INDEX               # readers
    python3 src/crible/archive_parts.py append INDEX NAME PART ARCHIVE

Standard library only: the release runners call it with their own python3.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path

ARCHIVE = "crible-data.tar.gz"
INDEX = f"{ARCHIVE}.parts.json"
PART = re.compile(re.escape(ARCHIVE) + r"\.part-\d\d-[0-9a-f]{12}")
WHOLE_BYTES = 2_000_000_000  # up to here in one asset
PART_BYTES = 1_000_000_000
MAX_INDEX_BYTES = 1 << 20
BLOCK = 1 << 20


def read_index(text: str | bytes) -> list[dict]:
    """The parts in order. Raises ValueError on anything else than an index: a
    name goes in a URL and in a path."""
    try:
        parts = json.loads(text)["parts"]
        good = bool(parts) and all(
            PART.fullmatch(part["name"])
            and type(part["size"]) is int
            and part["size"] > 0
            and re.fullmatch(r"[0-9a-f]{64}", part["sha256"])
            for part in parts
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"{INDEX} is not a list of parts") from exc
    if not good:
        raise ValueError(f"{INDEX} is not a list of parts")
    return parts


def _blocks(handle, size: int) -> Iterator[bytes]:
    while size > 0 and (block := handle.read(min(BLOCK, size))):
        size -= len(block)
        yield block


def split(archive: Path, whole_bytes: int = WHOLE_BYTES, part_bytes: int = PART_BYTES) -> list[Path]:
    """The files to publish: the archive itself while it is small enough, else
    its parts and their index next to it. It is cut from its end and gets
    shorter on the way: the disk needs room for one part more, not for a
    second archive."""
    size = archive.stat().st_size
    if size <= whole_bytes:
        return [archive]
    count = -(-size // part_bytes)
    if count > 99:
        raise ValueError(f"{archive.name} would take {count} parts")
    parts = []
    with open(archive, "r+b") as source:
        for number in range(count, 0, -1):
            start = (number - 1) * part_bytes
            source.seek(start)
            digest, written, cut = hashlib.sha256(), 0, archive.with_name(f"{archive.name}.cut")
            with open(cut, "wb") as target:
                for block in _blocks(source, part_bytes):
                    digest.update(block)
                    written += target.write(block)
            name = f"{ARCHIVE}.part-{number:02d}-{digest.hexdigest()[:12]}"
            os.replace(cut, archive.with_name(name))
            source.truncate(start)
            parts.insert(0, {"name": name, "size": written, "sha256": digest.hexdigest()})
    archive.unlink()
    index = archive.with_name(INDEX)
    index.write_text(json.dumps({"archive": ARCHIVE, "size": size, "parts": parts}, indent=2))
    return [*(archive.with_name(part["name"]) for part in parts), index]


def append(part: dict, file: Path, archive: Path) -> None:
    """Add a downloaded part to the archive, if it is what was published."""
    digest, size = hashlib.sha256(), 0
    with open(file, "rb") as source, open(archive, "ab") as target:
        while block := source.read(BLOCK):
            digest.update(block)
            size += target.write(block)
    check(part, size, digest.hexdigest())


def check(part: dict, size: int, digest: str) -> None:
    if (size, digest) != (part["size"], part["sha256"]):
        raise ValueError(
            f"{part['name']} arrived damaged or incomplete ({size} bytes, {part['size']} published)"
        )


def _main(command: str, *paths: str) -> int:
    try:
        if command == "split":
            limits = (("RELEASE_WHOLE_BYTES", WHOLE_BYTES), ("RELEASE_PART_BYTES", PART_BYTES))
            whole, part = (int(os.environ.get(name, default)) for name, default in limits)
            print("\n".join(map(str, split(Path(paths[0]), whole, part))))
            return 0
        parts = read_index(Path(paths[0]).read_bytes())
        if command == "list":
            print("\n".join(part["name"] for part in parts))
        else:
            _, name, file, archive = paths
            append(next(part for part in parts if part["name"] == name), Path(file), Path(archive))
    except ValueError as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main(*sys.argv[1:]))
