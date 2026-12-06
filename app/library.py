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


def clean_title(name: str, author: str) -> str:
    """'Dune - Frank Herbert [M4B 64kbps] (Unabridged)' -> 'Dune'. Falls back to the name as given."""
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}", " ", name)
    text = re.sub(r"\.(m4b|mp3|m4a|flac|epub|pdf|mobi|azw3?)$", "", text, flags=re.IGNORECASE)
    text = text.replace("_", " ")
    if " " not in text.strip() and text.count(".") >= 2:  # "The.Martian.2014" style names
        text = text.replace(".", " ")
    if author:
        text = re.sub(rf"\s+by\s+{re.escape(author)}.*$", "", text, flags=re.IGNORECASE)
        parts = [p for p in re.split(r"\s+-\s+", text) if p.strip().lower() != author.lower()]
        text = " - ".join(parts)
    text = re.sub(r"\s+", " ", text).strip(" -.,")
    return text or name


def save_to_library(complete_dir: str, library_dir: str, name: str, author: str = "") -> tuple[list[Path], Path]:
    """Move the book file(s) of a finished download into <library>/<Author>/<Title>/.

    Parts of a multi-part book all go into the one title folder. Nothing is moved if any file would
    overwrite another. Covers and other non-book files are left in the complete folder.
    Returns (moved files, title folder).
    """
    src = Path(complete_dir) / _safe_name(name)
    if not src.exists():
        raise FileNotFoundError(f"not found in the complete folder: {src}")
    if not library_dir or not Path(library_dir).is_absolute():
        raise RuntimeError("set the book library folder on the Config page (a full path such as /media/books)")
    if not Path(library_dir).is_dir():
        raise FileNotFoundError(f"the library folder does not exist: {library_dir}")

    author = author or guess_author(name)
    title_dir = Path(library_dir) / _segment(author, "Unknown Author") / _segment(clean_title(name, author), name)

    if src.is_file():
        if src.suffix.lower() not in BOOK_EXTENSIONS:
            raise RuntimeError(f"not a book file: {src.name}")
        files = [src]
    else:
        files = _book_files(src)
    if not files:
        raise RuntimeError("no book files found in that download")

    # Repeated file names get their subfolder names in front.
    counts: dict[str, int] = {}
    for f in files:
        counts[f.name.lower()] = counts.get(f.name.lower(), 0) + 1
    plan, seen = [], set()
    for f in files:
        new_name = f.name
        if counts[f.name.lower()] > 1:
            new_name = " - ".join(list(f.relative_to(src).parts[:-1]) + [f.name])
        dst = title_dir / new_name
        if dst.exists() or dst in seen:
            raise RuntimeError(f"would overwrite: {dst}")
        seen.add(dst)
        plan.append((f, dst))

    title_dir.mkdir(parents=True, exist_ok=True)
    moved = []
    for src_file, dst in plan:
        shutil.move(str(src_file), str(dst))
        moved.append(dst)

    # Remove the download's folders if moving the books left them empty.
    if src.is_dir():
        for d in sorted((p for p in src.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()
        if not any(src.iterdir()):
            src.rmdir()
    return moved, title_dir
