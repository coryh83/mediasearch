"""Soulseek search and downloads, through slskd's API (https://github.com/slskd/slskd).

Search results are grouped into one result per shared folder, since a book is usually a folder.
Downloads are sent as one slskd "batch" per folder with an explicit destination folder name,
so we always know where the files land: <slskd downloads folder>/<folder name>.
"""
import asyncio
import hashlib
import re
import time
import uuid
from collections import OrderedDict
from urllib.parse import quote

import httpx

from app.library import BOOK_EXTENSIONS, _looks_like_name, guess_author

AUDIO_EXTENSIONS = {".m4b", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav"}

SEARCH_SECONDS = 8        # slskd ends the search this long after the last response arrives
SEARCH_MAX_WAIT = 25      # never hold up the search page longer than this
MAX_RESULTS = 60          # folders shown per search

# The Soulseek server stops answering a client that searches too often, so repeat searches
# reuse recent results and new searches are spaced out.
CACHE_SECONDS = 600         # reuse results of the same search for 10 minutes
EMPTY_CACHE_SECONDS = 60    # a search that found nothing is retried sooner
MIN_GAP_SECONDS = 5         # at least this long between searches sent to Soulseek
_CACHE: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_search_lock = asyncio.Lock()
_last_search = 0.0

# Search results are referred to by a short key, like torrent results in search.py.
_GROUPS: "OrderedDict[str, dict]" = OrderedDict()
_GROUP_CAP = 2000

# Characters that are not allowed in folder names on Windows or Linux.
_BAD_CHARS = re.compile(r'[\x00-\x1f"<>|:*?\\/]')


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("url") and cfg.get("api_key"))


def _remember(group: dict) -> str:
    key = hashlib.sha256(f"{group['username']}|{group['directory']}".encode()).hexdigest()[:16]
    _GROUPS[key] = group
    _GROUPS.move_to_end(key)
    while len(_GROUPS) > _GROUP_CAP:
        _GROUPS.popitem(last=False)
    return key


def group_for(key: str) -> dict | None:
    return _GROUPS.get(key)


def _split(remote_path: str) -> tuple[str, str]:
    """'@@abcd\\Books\\Dune\\01.mp3' -> ('@@abcd\\Books\\Dune', '01.mp3'). Soulseek paths use backslashes."""
    path = remote_path.replace("/", "\\")
    directory, _, name = path.rpartition("\\")
    return directory, name


def folder_name(directory: str) -> str:
    """Local folder name for a download: the last part of the remote folder, made safe for a file system."""
    last = directory.replace("/", "\\").rstrip("\\").rpartition("\\")[2]
    name = _BAD_CHARS.sub("_", last).strip(" .")[:150].strip(" .")
    return name or "soulseek download"


def _ext(name: str) -> str:
    return "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""


async def _request(cfg: dict, method: str, path: str, timeout: float = 20, **kwargs) -> httpx.Response:
    url = cfg["url"].rstrip("/") + "/api/v0" + path
    async with httpx.AsyncClient(timeout=timeout, headers={"X-API-Key": cfg["api_key"]}) as client:
        resp = await client.request(method, url, **kwargs)
    if resp.status_code == 401:
        raise RuntimeError("slskd rejected the API key")
    if resp.status_code == 403:
        raise RuntimeError("the slskd API key's role is too low for this; use role: readwrite")
    resp.raise_for_status()
    return resp


# ---------- search ----------

async def search(cfg: dict, q: str) -> tuple[list[dict], list[str]]:
    """Search Soulseek. Returns (results, errors) in the same shape search.py uses for torrents."""
    if not enabled(cfg):
        return [], []
    key = (cfg["url"], " ".join(q.lower().split()))
    cached = _CACHE.get(key)
    if cached:
        age = time.monotonic() - cached[0]
        if age < (CACHE_SECONDS if cached[1] else EMPTY_CACHE_SECONDS):
            for r in cached[1]:  # make sure their download keys still work
                _GROUPS[r["key"]] = r["_group"]
            return cached[1], []

    global _last_search
    async with _search_lock:  # one Soulseek search at a time, spaced out
        wait = MIN_GAP_SECONDS - (time.monotonic() - _last_search)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_search = time.monotonic()
        results, errors = await _search_now(cfg, q)
    if not errors:
        _CACHE[key] = (time.monotonic(), results)
        for old in [k for k, (t, _) in _CACHE.items() if time.monotonic() - t > CACHE_SECONDS]:
            del _CACHE[old]
    return results, errors


async def _search_now(cfg: dict, q: str) -> tuple[list[dict], list[str]]:
    search_id = str(uuid.uuid4())
    try:
        await _request(cfg, "POST", "/searches", json={
            "id": search_id, "searchText": q, "searchTimeout": SEARCH_SECONDS,
        })
        info: dict = {}
        for _ in range(SEARCH_MAX_WAIT):
            await asyncio.sleep(1)
            info = (await _request(cfg, "GET", f"/searches/{search_id}")).json()
            if "Completed" in info.get("state", ""):
                break
        else:
            # Still running: stop it so slskd stores what it has so far.
            await _request(cfg, "PUT", f"/searches/{search_id}")
        # slskd marks a search Completed slightly before it stores the responses, so wait for them.
        responses = []
        for _ in range(20):
            responses = (await _request(cfg, "GET", f"/searches/{search_id}/responses")).json()
            if responses:
                break
            info = (await _request(cfg, "GET", f"/searches/{search_id}")).json()
            if "Completed" in info.get("state", "") and not info.get("responseCount"):
                break  # finished with nothing found
            await asyncio.sleep(0.5)
    except Exception as exc:
        return [], [f"Soulseek: {exc}"]
    finally:
        try:  # searches pile up in slskd's list otherwise
            await _request(cfg, "DELETE", f"/searches/{search_id}", timeout=5)
        except Exception:
            pass
    return group_responses(responses), []


def group_responses(responses: list[dict]) -> list[dict]:
    """One result per (user, folder) holding book files. Best sources first."""
    results = []
    for resp in responses:
        folders: dict[str, list[dict]] = {}
        for f in resp.get("files") or []:
            directory, name = _split(f.get("filename", ""))
            if _ext(name) in BOOK_EXTENSIONS:
                folders.setdefault(directory, []).append(f)
        for directory, files in folders.items():
            results.append(_result(resp, directory, files))
    # Free upload slot first, then shortest queue, then fastest upload.
    results.sort(key=lambda r: (not r["_free"], r["_queue"], -r["_speed"]))
    return results[:MAX_RESULTS]


def _result(resp: dict, directory: str, files: list[dict]) -> dict:
    from app.search import human_size  # avoids a circular import

    files = sorted(files, key=lambda f: f.get("filename", "").lower())
    username = resp.get("username", "")
    size = sum(int(f.get("size") or 0) for f in files)
    exts = {_ext(_split(f.get("filename", ""))[1]) for f in files}
    bitrates = sorted({f["bitRate"] for f in files if f.get("bitRate")})
    name = folder_name(directory)

    group = {
        "username": username,
        "directory": directory,
        "name": name,
        "files": [{"filename": f["filename"], "size": int(f.get("size") or 0)} for f in files],
    }
    key = _remember(group)
    free = bool(resp.get("hasFreeUploadSlot"))
    queue = int(resp.get("queueLength") or 0)
    speed = int(resp.get("uploadSpeed") or 0)
    return {
        "key": key,
        "link": "slsk:" + key,
        "title": name,
        "size": size,
        "size_human": human_size(size),
        "seeders": 0,
        "source": "soulseek",
        "availability": "Free slot" if free else f"{queue} in queue",
        "indexer": "Soulseek",
        "kind": "audiobook" if exts & AUDIO_EXTENSIONS else "ebook",
        "author": _author_hint(directory),
        "quality": f"{bitrates[0]} kbps" if len(bitrates) == 1 else "",
        "formats": sorted(e.lstrip(".").upper() for e in exts),
        "description": "",
        "info": [
            ("User", username),
            ("Files", str(len(files))),
            ("Upload speed", f"{human_size(speed)}/s" if speed else ""),
            ("Queue", str(queue)),
            ("Remote folder", directory),
        ],
        "_free": free, "_queue": queue, "_speed": speed, "_group": group,
    }


def file_list(key: str) -> dict:
    """Same shape as search.file_list, from the files already in the search result."""
    from app.search import human_size

    group = group_for(key)
    if group is None:
        raise KeyError("unknown result")
    counts: dict[str, int] = {}
    for f in group["files"]:
        ext = _ext(_split(f["filename"])[1]).lstrip(".")
        if ext:
            counts[ext] = counts.get(ext, 0) + 1
    return {
        "files": [{"path": _split(f["filename"])[1], "size": human_size(f["size"])} for f in group["files"]],
        "total": len(group["files"]),
        "types": " · ".join(f"{e} ×{n}" for e, n in sorted(counts.items(), key=lambda kv: -kv[1])),
        "note": "",
    }


# ---------- downloads ----------

async def download(cfg: dict, key: str) -> str:
    """Queue every book file of a search result in slskd. Returns the batch id."""
    group = group_for(key)
    if group is None:
        raise RuntimeError("that result has expired; search again")
    batch_id = str(uuid.uuid4())
    resp = await _request(cfg, "POST", "/transfers/downloads/batches", timeout=60, json={
        "id": batch_id,
        "username": group["username"],
        "files": group["files"],
        "options": {"destination": group["name"]},
    })
    failures = ((resp.json() or {}).get("failures") or []) if resp.content else []
    if failures and len(failures) == len(group["files"]):
        raise RuntimeError(f"slskd could not queue the files: {failures[0].get('message', '')}")
    return batch_id


def _author_hint(directory: str) -> str:
    """Shared folders are often '...\\Author\\Title', so the parent folder is the author if it looks like a name."""
    name = folder_name(directory)
    parent = folder_name(directory.rpartition("\\")[0]) if "\\" in directory else ""
    return guess_author(name) or (parent if parent != name and _looks_like_name(parent) else "")


def _status(states: list[str]) -> tuple[str, bool, bool]:
    """(label, done, failed) for a folder from its files' slskd states, e.g. 'Completed, Succeeded'."""
    if all(s == "Completed, Succeeded" for s in states):
        return "Finished", True, False
    if all(s.startswith("Completed") for s in states):
        return "Failed", False, True
    if any(s == "InProgress" for s in states):
        return "Downloading", False, False
    if any("Queued" in s for s in states):
        return "Queued by the other user" if any("Remotely" in s for s in states) else "Queued", False, False
    return "Waiting", False, False


async def list_downloads(cfg: dict, timeout: float = 20) -> list[dict]:
    """slskd downloads, one entry per batch (one folder)."""
    users = (await _request(cfg, "GET", "/transfers/downloads", timeout=timeout)).json()
    batches: dict[str, list[dict]] = {}
    for user in users:
        for d in user.get("directories") or []:
            for t in d.get("files") or []:
                batch = t.get("batchId") or f"{user.get('username')}|{d.get('directory')}"
                batches.setdefault(batch, []).append(t)

    entries = []
    for batch_id, transfers in batches.items():
        size = sum(int(t.get("size") or 0) for t in transfers)
        got = sum(int(t.get("bytesTransferred") or 0) for t in transfers)
        label, done, failed = _status([t.get("state", "") for t in transfers])
        entries.append({
            "id": batch_id,
            "hash": batch_id,  # used for who-started-it, like a torrent hash
            "name": folder_name(_split(transfers[0].get("filename", ""))[0]),
            "author": _author_hint(_split(transfers[0].get("filename", ""))[0]),
            "username": transfers[0].get("username", ""),
            "transfer_ids": [t["id"] for t in transfers],
            "pct": round(100 * got / size, 1) if size else 0,
            "done": done,
            "failed": failed,
            "status": label,
            "rate": sum(t.get("averageSpeed") or 0 for t in transfers if t.get("state") == "InProgress"),
            "source": "soulseek",
        })
    entries.sort(key=lambda e: (e["done"], e["name"].lower()))
    return entries


async def remove_download(cfg: dict, entry: dict) -> None:
    """Take a folder off slskd's list. Files already downloaded stay on disk."""
    user = quote(entry["username"], safe="")
    for transfer_id in entry["transfer_ids"]:
        if not entry["done"] and not entry["failed"]:  # cancel first if still running
            await _request(cfg, "DELETE", f"/transfers/downloads/{user}/{transfer_id}")
        await _request(cfg, "DELETE", f"/transfers/downloads/{user}/{transfer_id}", params={"remove": "true"})


async def test_connection(cfg: dict) -> str:
    """Ask slskd whether it is logged in to Soulseek. Read-only."""
    if not enabled(cfg):
        raise ValueError("enter the slskd URL and API key")
    # /application is open to readwrite keys; /server needs an administrator key.
    server = (await _request(cfg, "GET", "/application", timeout=10)).json().get("server") or {}
    if not server.get("isLoggedIn"):
        return f"slskd responded, but it is not logged in to Soulseek ({server.get('state', 'unknown state')})"
    return "OK: slskd is logged in to Soulseek"
