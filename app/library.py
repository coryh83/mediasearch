import os
import re
import shutil
from pathlib import Path

# A name-like segment: 1-5 words, each starting with a capital, letters/dots/apostrophes/hyphens only.
_NAME_WORD = re.compile(r"^[A-Z][A-Za-z.'\-]*$")

# File types that count as books. Covers, .nfo, checksums and the like are left where they are.
BOOK_EXTENSIONS = {".m4b", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav",
                   ".epub", ".pdf", ".mobi", ".azw", ".azw3", ".cbz", ".cbr"}


def _safe_name(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError(f"unsafe name: {name!r}")
    return name


# ---------- author guessing (used only to label search results) ----------

_NOT_NAMES = {"unabridged", "abridged", "audiobook", "audio", "complete", "saga", "collection",
              "series", "edition", "books", "ebook", "epub", "pdf", "variable", "volume", "vol"}


def guess_author(torrent_name: str) -> str:
    """Best guess at the author from a torrent name. Returns '' if nothing looks like a name."""
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", torrent_name)  # drop [M4B], (Unabridged), etc.
    text = re.sub(r"\s+", " ", text).strip()

    # "Dune by Frank Herbert"
    if " by " in text:
        candidate = text.rsplit(" by ", 1)[1]
        candidate = candidate.split(" - ")[0].split(",")[0].strip()
        if _looks_like_name(candidate):
            return candidate

    # "Title - Author" or "Title - Author, Co-author" (last matching segment wins).
    # With no " - " there is nothing to split on, so no guess.
    segments = text.split(" - ")
    if len(segments) < 2:
        return ""
    for segment in reversed(segments[1:]):
        candidate = segment.split(",")[0].strip()
        if _looks_like_name(candidate):
            return candidate
    return ""


def _looks_like_name(text: str) -> bool:
    words = text.split()
    if not (1 <= len(words) <= 5) or not all(_NAME_WORD.match(w) for w in words):
        return False
    return not any(w.lower().strip(".") in _NOT_NAMES for w in words)


# ---------- saving finished downloads ----------

def _book_files(folder: Path) -> list[Path]:
    return sorted(
        (p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in BOOK_EXTENSIONS),
        key=lambda p: p.name.lower(),
    )


# ---------- saving finished downloads into the book library ----------

_BAD_CHARS = re.compile(r'[\x00-\x1f"<>|:*?\\/]')


def _segment(text: str, fallback: str) -> str:
    """A string made safe to use as one folder name."""
    clean = re.sub(r"\s+", " ", _BAD_CHARS.sub(" ", text)).strip(" .")[:150].strip(" .")
    return clean or fallback


def send_to_dock(complete_dir: str, dock_dir: str, name: str) -> tuple[list[Path], Path]:
    """Move the book file(s) of a finished download into BookOrbit's Book Dock as <dock>/<name>/.

    BookOrbit names and files the books itself. Parts of a multi-part book stay together in the
    one folder. Covers and other non-book files are left in the complete folder. The moved files
    get the same owner as the dock folder, so BookOrbit can move them out of the dock.
    Returns (moved files, folder in the dock).
    """
    src = Path(complete_dir) / _safe_name(name)
    if not src.exists():
        raise FileNotFoundError(f"not found in the complete folder: {src}")
    if not dock_dir or not Path(dock_dir).is_absolute():
        raise RuntimeError("set the Book Dock folder on the Config page (a full path such as /media/book-dock)")
    dock = Path(dock_dir)
    if not dock.is_dir():
        raise FileNotFoundError(f"the Book Dock folder does not exist: {dock_dir}")

    if src.is_file():
        if src.suffix.lower() not in BOOK_EXTENSIONS:
            raise RuntimeError(f"not a book file: {src.name}")
        files = [src]
    else:
        files = _book_files(src)
    if not files:
        raise RuntimeError("no book files found in that download")

    # A new folder per download; "(2)", "(3)" if that name is already in the dock.
    base = _segment(src.stem if src.is_file() else src.name, "download")
    target = dock / base
    n = 2
    while target.exists():
        target = dock / f"{base} ({n})"
        n += 1

    # Repeated file names get their subfolder names in front, so nothing is overwritten.
    counts: dict[str, int] = {}
    for f in files:
        counts[f.name.lower()] = counts.get(f.name.lower(), 0) + 1
    plan = []
    for f in files:
        new_name = f.name
        if counts[f.name.lower()] > 1:
            new_name = " - ".join(list(f.relative_to(src).parts[:-1]) + [f.name])
        plan.append((f, target / new_name))

    target.mkdir()
    moved = []
    for src_file, dst in plan:
        shutil.move(str(src_file), str(dst))
        moved.append(dst)
    _match_owner(dock, [target, *moved])

    # Remove the download's folders if moving the books left them empty.
    if src.is_dir():
        for d in sorted((p for p in src.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()
        if not any(src.iterdir()):
            src.rmdir()
    return moved, target


def _match_owner(folder: Path, paths: list[Path]) -> None:
    """Give paths the owner and group of folder. Skipped where not allowed."""
    st = folder.stat()
    for p in paths:
        try:
            os.chown(p, st.st_uid, st.st_gid)
        except (PermissionError, OSError):
            pass
