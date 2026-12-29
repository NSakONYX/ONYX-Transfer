"""Exactly which files somebody has agreed to send, and whether they are still the same ones.

A module of ONYX can prepare a transfer, and the user agrees to it later. In the meantime a file can be replaced, or a
folder can get another file. So what the user has seen is remembered as a *seal* for each path, and the engine only starts
if a new look at the path gives the same one. This happens just before the start, which can be hours after the answer if
the other device was away.
"""

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

# Up to this size of a whole selection, a seal covers the contents. For more, it covers size, times and the identity of
# each file, because reading everything twice would take minutes.
MAX_CONTENTS = 256 * 1024 * 1024
# A folder with more than this cannot be shown to anybody. The user sends it directly in Transfer.
MAX_ENTRIES = 20_000
MAX_SCAN_SECONDS = 20
BLOCK = 1024 * 1024
CHANGED = "The files have changed since you have agreed. Nothing was sent."


class Unusable(ValueError):
    """This selection cannot be sent. The text is for the user, never for the module that has asked."""


@dataclass(frozen=True)
class Item:
    """One file as the user sees it. In a folder, the name contains the way to it."""

    name: str
    size: int


@dataclass(frozen=True)
class Source:
    path: str
    is_folder: bool
    items: tuple[Item, ...]
    seal: str

    @property
    def size(self):
        return sum(item.size for item in self.items)


def look(paths, folder):
    """Resolve links and list everything that would be sent."""
    found = {}
    deadline = time.monotonic() + MAX_SCAN_SECONDS
    for text in paths:
        try:
            path = Path(text).resolve(strict=True)
            is_folder = path.is_dir()
            if folder != is_folder or not (is_folder or path.is_file()):
                raise Unusable(f"This is not a {'folder' if folder else 'file'}: {text}")
            if str(path) not in found:
                found[str(path)] = entries_of(path, deadline)
        except (OSError, RuntimeError) as error:
            raise Unusable(f"This does not exist, or it cannot be read: {text}") from error
    total = sum(state.st_size for entries in found.values() for _, _, state in entries if state)
    contents = total <= MAX_CONTENTS
    sources = []
    for path, entries in found.items():
        items = tuple(Item(name, state.st_size) for name, _, state in entries if state)
        try:
            sources.append(Source(path, folder, items, seal(entries, contents)))
        except OSError as error:
            raise Unusable(f"This cannot be read: {path}") from error
    return sources


def entries_of(path, deadline=None):
    """The name, the place and the state of every file, in a fixed order. A folder or a link has no state."""
    if not path.is_dir():
        return [(path.name, path, path.stat())]
    entries, pending = [], [path]
    while pending:
        for entry in os.scandir(pending.pop()):
            name = Path(entry.path).relative_to(path).as_posix()
            if entry.is_symlink() or entry.is_junction():
                # The engine does not follow it either.
                entries.append((name, None, None))
            elif entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
                entries.append((f"{name}/", None, None))
            else:
                entries.append((name, Path(entry.path), os.stat(entry.path, follow_symlinks=False)))
            if len(entries) > MAX_ENTRIES:
                raise Unusable(
                    f"This folder has more than {MAX_ENTRIES:,} entries, so nobody could check it: {path}"
                )
            if deadline is not None and time.monotonic() > deadline:
                raise Unusable(f"Looking into this folder takes too long: {path}")
    return sorted(entries, key=lambda entry: entry[0])


def seal(entries, contents):
    digest = hashlib.sha256()
    for name, path, state in entries:
        known = [name]
        if state is not None:
            known += [state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns]
            if os.name == "posix":
                # Nobody can set this time. On Windows it is the one of the creation.
                known.append(state.st_ctime_ns)
            if contents:
                known.append(contents_of(path))
        digest.update(json.dumps(known).encode() + b"\n")
    return f"{'contents' if contents else 'state'}:{digest.hexdigest()}"


def contents_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        while block := file.read(BLOCK):
            digest.update(block)
    return digest.hexdigest()


def is_unchanged(path, expected):
    """Look again. What cannot be read any more has changed."""
    try:
        real = Path(path)
        if real.resolve(strict=True) != real:
            return False
        return seal(entries_of(real), expected.startswith("contents:")) == expected
    except (OSError, RuntimeError, ValueError):
        return False


def require_unchanged(paths, seals):
    if len(paths) != len(seals) or not all(map(is_unchanged, paths, seals)):
        raise ValueError(CHANGED)


def visible(text):
    """Show characters that a person cannot see, or that turn the text around, as what they are."""
    return "".join(
        character if character.isprintable() else f"\\u{ord(character):04x}" for character in text
    )
