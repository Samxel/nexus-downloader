import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import py7zr
from curl_cffi import requests
from rich.console import Group
from rich.live import Live
from rich.text import Text

from auth import get_token
from config import (
    ARCHIVE_EXTENSIONS, CHUNK_SIZE, CONFIG_FILE, NEXUS_SESSION_COOKIE, CONNECT_TIMEOUT_S, DELETE_ARCHIVE_AFTER_EXTRACT, DOWNLOAD_DIR, DOWNLOAD_RETRIES,
    EXTRACT, FILE_CATEGORIES, INCLUDE_OPTIONAL, LOG_DIR, MAX_PARALLEL_DOWNLOADS, MAX_QUEUED_LINKS, MOD_LIST, READ_TIMEOUT_S,
    REQUEST_DELAY_S, SCAN_DELAY_S, SEVEN_ZIP, VORTEX_DOWNLOADS,
)
from nexus import collection, generate_download_url, mod_files, mod_info
from ui import (
    console, finish, fit, hms, log, open_log, progress, record_failure, short, size_str, stats, stats_lock, view,
)

try:  # fcntl only exists on posix, reflink is a Linux ioctl
    import fcntl
except ImportError:
    fcntl = None

stop_event = threading.Event()
thread_local = threading.local()


class Stopped(Exception):
    pass


FICLONE = 0x40049409  # Linux _IOW(0x94, 9, int): clone (reflink) the blocks of a file
# Vortex ignores files with this prefix in its downloads folder (it's what it calls
# an in-progress download), so a half copied archive can never be registered.
VORTEX_TEMP_PREFIX = "__vortex_tmp_"
_vortex_method = None  # logged once per run


def clone_file(src, dst):
    """Copy src to dst, cloning the blocks first (like `cp --reflink=auto`).

    Returns True when the file was reflinked and False when it had to be copied for real
    (the filesystem doesn't support it, e.g. ZFS or tmpfs).
    """
    if fcntl is not None:
        try:
            with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
                fcntl.ioctl(fdst.fileno(), FICLONE, fsrc.fileno())
            shutil.copystat(src, dst)
            return True
        except OSError:
            Path(dst).unlink(missing_ok=True)
    shutil.copy2(src, dst)
    return False


def vortex_copy(archive, domain, mod_name):
    """Mirror a finished archive into Vortex's flat downloads folder.

    Vortex expects <downloads>/<game>/<file name> with no subdirectories; it registers
    unknown archives it finds there and reuses them for collection installs.
    """
    global _vortex_method
    if VORTEX_DOWNLOADS is None:
        return
    tmp = None
    try:
        dest = VORTEX_DOWNLOADS / domain / archive.name
        if dest.exists() and dest.stat().st_size == archive.stat().st_size:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{VORTEX_TEMP_PREFIX}{dest.name}")
        cloned = clone_file(archive, tmp)
        os.replace(tmp, dest)
        tmp = None
        if cloned != _vortex_method:
            _vortex_method = cloned
            how = "reflinked" if cloned else "copied, this filesystem has no reflink support"
            log("INFO", f"vortex downloads: archives {how} into {VORTEX_DOWNLOADS}")
    except Exception as e:
        record_failure(mod_name, archive.name, f"vortex downloads copy failed: {e}")
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


class Entry(NamedTuple):
    """One thing to download: a mod, or a member of a collection."""

    domain: str
    mod_id: int
    file_id: int | None = None  # pinned by a collection (or a ?file_id= link)
    link: str = ""              # the mods.txt line, used in failure reports
    origin: str | None = None   # collection label, when this came from one


def safe_name(name):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")


def mod_folder(domain, mod_id, mod_name):
    base = DOWNLOAD_DIR / domain
    if base.exists():
        existing = next(base.glob(f"* ({mod_id})"), None)
        if existing:
            return existing
    folder = base / f"{safe_name(mod_name)[:80]} ({mod_id})"
    legacy = next(DOWNLOAD_DIR.glob(f"*_{domain}_{mod_id}"), None)
    if legacy:
        base.mkdir(parents=True, exist_ok=True)
        legacy.rename(folder)
    return folder


def is_archive(path):
    return path.suffix.lower() in ARCHIVE_EXTENSIONS


def extract_dir(folder, f):
    name = f["name"]
    if f.get("version") and f["version"] not in name:
        name = f"{name} {f['version']}"
    return folder / safe_name(name)


def is_extracted(out):
    return out.is_dir() and any(out.iterdir())


def extract_python(archive, out):
    suffix = archive.suffix.lower()
    if suffix == ".zip":
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(out)
    elif suffix == ".7z":
        with py7zr.SevenZipFile(archive) as sz:
            sz.extractall(out)
    else:
        raise RuntimeError(f"no python extractor for {suffix}")


def extract_7zip(archive, out):
    if not Path(SEVEN_ZIP).exists():
        raise RuntimeError(f"7-Zip not found at {SEVEN_ZIP}")
    result = subprocess.run(
        [SEVEN_ZIP, "x", "-y", "-bso0", "-bsp0", f"-o{out}", str(archive)],
        capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        lines = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(lines[-1] if lines else f"7-Zip exit code {result.returncode}")


def extract(archive, out, mod_name, task=None):
    if task is not None:
        progress.update(task, status="[magenta]extracting…[/]")
    try:
        try:
            extract_python(archive, out)
        except Exception:
            shutil.rmtree(out, ignore_errors=True)
            extract_7zip(archive, out)
    except Exception as e:
        shutil.rmtree(out, ignore_errors=True)
        record_failure(mod_name, archive.name, f"extract failed: {e}")
        return
    if DELETE_ARCHIVE_AFTER_EXTRACT:
        archive.unlink()
    log("OK", f"{mod_name} | extracted")


def already_downloaded(target, out):
    return target.exists() or (EXTRACT and is_archive(target) and is_extracted(out))


def http_session():
    if not hasattr(thread_local, "session"):
        thread_local.session = requests.Session(impersonate="chrome")
    return thread_local.session


def download(url, target, out, size, mod_name, domain):
    part = target.with_name(target.name + ".part")
    task = progress.add_task(short(target.name), total=size, status="")
    error = None
    try:
        for attempt in range(1, DOWNLOAD_RETRIES + 1):
            written = 0
            resp = None
            attempt_started = time.time()
            try:
                resp = http_session().get(url, stream=True, timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S))
                if not resp.ok:
                    raise RuntimeError(f"CDN returned HTTP {resp.status_code}")
                expected = int(resp.headers.get("content-length") or 0)
                progress.reset(task, total=expected or size, status="")
                with open(part, "wb") as fh:
                    for chunk in resp.iter_content(CHUNK_SIZE):
                        if stop_event.is_set():
                            raise Stopped
                        fh.write(chunk)
                        written += len(chunk)
                        progress.advance(task, len(chunk))
                        with stats_lock:
                            stats["bytes"] += len(chunk)
                if expected and written != expected:
                    raise RuntimeError(f"incomplete download, got {written} of {expected} bytes")
                part.replace(target)
                with stats_lock:
                    stats["downloaded"] += 1
                vortex_copy(target, domain, mod_name)
                took = max(time.time() - attempt_started, 0.001)
                log("OK", f"{mod_name} | {size_str(written)} in {hms(took)} ({size_str(written / took)}/s)")
                if EXTRACT and is_archive(target):
                    extract(target, out, mod_name, task)
                return
            except Stopped:
                return
            except Exception as e:
                error = str(e) or type(e).__name__
                with stats_lock:
                    stats["bytes"] -= written
                progress.update(task, status=f"[yellow]retry {attempt}/{DOWNLOAD_RETRIES}: {error[:60]}[/]")
                log("RETRY", f"{mod_name} | attempt {attempt}/{DOWNLOAD_RETRIES} failed: {error}")
                if stop_event.wait(5 * attempt):
                    return
            finally:
                if resp is not None:
                    resp.close()
        with stats_lock:
            stats["todo_bytes"] -= size
        record_failure(mod_name, target.name, f"{error} (after {DOWNLOAD_RETRIES} attempts)")
    finally:
        part.unlink(missing_ok=True)
        progress.remove_task(task)


def acquire(slots):
    while not slots.acquire(timeout=0.25):
        if stop_event.is_set():
            raise Stopped


class ModError(Exception):
    def __init__(self, label, reason):
        super().__init__(reason)
        self.label = label


def file_size(f):
    return f.get("size_in_bytes") or f["size_kb"] * 1024


def scan_mod(entry):
    domain, mod_id = entry.domain, entry.mod_id
    label = f"mod ({mod_id})"
    try:
        info = mod_info(domain, mod_id)
        name = info.get("name") or "unknown mod"
        label = f"{name} ({mod_id})"
        if not info.get("available", True):
            raise RuntimeError(f"mod is {info.get('status', 'unavailable')} on Nexus, cannot be downloaded")
        files = mod_files(domain, mod_id, entry.file_id)
        if not files:
            raise RuntimeError(f"no file in categories {sorted(FILE_CATEGORIES)}")
    except Exception as e:
        raise ModError(label, str(e)) from e
    folder = mod_folder(domain, mod_id, name)
    items = []
    for f in files:
        target = folder / safe_name(f["file_name"])
        out = extract_dir(folder, f)
        items.append((f, target, out, already_downloaded(target, out)))
    return label, folder, items


class Scanner(threading.Thread):
    def __init__(self, mods):
        super().__init__(daemon=True)
        self.mods = mods
        self.results = {}
        self.ready = {mod_key(entry): threading.Event() for entry in mods}

    def run(self):
        for entry in self.mods:
            key = mod_key(entry)
            if stop_event.is_set():
                return
            try:
                result = scan_mod(entry)
                todo = sum(file_size(f) for f, _, _, done in result[2] if not done)
            except Exception as e:
                result, todo = e, 0
            with stats_lock:
                stats["scanned"] += 1
                stats["todo_bytes"] += todo
            self.results[key] = result
            self.ready[key].set()
            stop_event.wait(SCAN_DELAY_S)

    def get(self, key):
        while not self.ready[key].wait(0.25):
            if stop_event.is_set():
                raise Stopped
        result = self.results[key]
        if isinstance(result, Exception):
            raise result
        return result


class UpNext:
    STYLES = ("grey66", "grey46", "grey30")

    def __init__(self, scanner, mods):
        self.scanner = scanner
        self.mods = mods

    def __rich__(self):
        lines = []
        for entry in self.mods[stats["processed"]:]:
            if len(lines) == len(self.STYLES):
                break
            key = mod_key(entry)
            if key in submitted:
                continue
            style = self.STYLES[len(lines)]
            if not self.scanner.ready[key].is_set():
                lines.append(Text(f"{fit(f'mod ({entry.mod_id})')} scanning…", style=style))
                continue
            result = self.scanner.results[key]
            if isinstance(result, Exception):
                continue
            label, _, items = result
            todo = [file_size(f) for f, _, _, done in items if not done]
            if todo:
                lines.append(Text(f"{fit(label)} {size_str(sum(todo)):>10}  up next", style=style))
        return Group(*lines)


submitted = set()
queued_targets = set()  # the same file can be linked directly and pinned by a collection


def queue_mod(scanner, entry, pool, slots, futures):
    domain, mod_id, link = entry.domain, entry.mod_id, entry.link
    try:
        label, folder, items = scanner.get(mod_key(entry))
    except ModError as e:
        record_failure(e.label, link, str(e))
        return
    except Stopped:
        raise
    except Exception as e:
        record_failure(f"mod ({mod_id})", link, str(e))
        return
    for f, target, out, done in items:
        if target in queued_targets:
            with stats_lock:
                stats["skipped"] += 1
                if not done:
                    stats["todo_bytes"] -= file_size(f)
            log("SKIP", f"{label} | {target.name} already queued")
            continue
        queued_targets.add(target)
        if done:
            with stats_lock:
                stats["skipped"] += 1
            log("SKIP", f"{label} | already downloaded")
            if target.exists() and is_archive(target):
                # mirror downloads that were fetched before vortex_downloads was set
                vortex_copy(target, domain, label)
            if EXTRACT and target.exists() and is_archive(target) and not is_extracted(out):
                futures.append(pool.submit(extract, target, out, label))
            continue
        acquire(slots)
        try:
            url = generate_download_url(domain, mod_id, f["file_id"])
            folder.mkdir(parents=True, exist_ok=True)
            futures.append(pool.submit(worker, slots, url, target, out, file_size(f), label, domain))
            submitted.add(mod_key(entry))
        except Stopped:
            slots.release()
            raise
        except Exception as e:
            slots.release()
            with stats_lock:
                stats["todo_bytes"] -= file_size(f)
            record_failure(label, link, str(e))
        # also wait after a failed request, back to back requests get blocked by Cloudflare
        if stop_event.wait(REQUEST_DELAY_S):
            raise Stopped


def worker(slots, url, target, out, size, mod_name, domain):
    try:
        download(url, target, out, size, mod_name, domain)
    finally:
        slots.release()


MOD_LINK = re.compile(r"nexusmods\.com/(?:games/)?([\w.-]+)/mods/(\d+)(?:[^\s]*?[?&]file_id=(\d+))?")
COLLECTION_LINK = re.compile(
    r"nexusmods\.com/(?:games/)?([\w.-]+)/collections/([\w.-]+)(?:/revision/(\d+))?"
)


def mod_key(entry):
    return entry.domain, entry.mod_id, entry.file_id


def expand_collection(domain, slug, revision, link):
    """Turn one collection link into the entries for its pinned mod files."""
    label = f"collection {slug}"
    try:
        info = collection(domain, slug, revision)
    except Exception as e:
        record_failure(label, link, str(e))
        return []
    label = f"{info['name']} ({info['slug']}) r{info['revision']}"
    mods = info["mods"]
    optional = [m for m in mods if m["optional"]]
    keep = mods if INCLUDE_OPTIONAL else [m for m in mods if not m["optional"]]
    note = ""
    if optional and not INCLUDE_OPTIONAL:
        note = f", {len(optional)} optional skipped (include_optional = true to get them)"
    log("INFO", f"collection {label}: {len(mods)} mods{note}")
    if not keep:
        log("INFO", f"collection {label}: every mod is optional, nothing to download")
        return []
    return [Entry(info["domain"], m["mod_id"], m["file_id"], link, label) for m in keep]


def read_mod_list():
    """Read mods.txt: plain mod links and collection links, in order, deduplicated."""
    entries, seen, collections_seen = [], set(), set()

    def add(entry):
        key = mod_key(entry)
        if key not in seen:
            seen.add(key)
            entries.append(entry)

    for line in MOD_LIST.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        hit = COLLECTION_LINK.search(line)
        if hit:
            domain, slug = hit[1], hit[2]
            revision = int(hit[3]) if hit[3] else None
            if (slug, revision) in collections_seen:
                continue
            collections_seen.add((slug, revision))
            for entry in expand_collection(domain, slug, revision, line):
                add(entry)
            continue
        hit = MOD_LINK.search(line)
        if hit:
            add(Entry(hit[1], int(hit[2]), int(hit[3]) if hit[3] else None, line))
    return entries


def preflight():
    if not NEXUS_SESSION_COOKIE:
        console.print(
            f"[red]No session cookie set.[/] Log in on nexusmods.com, open the browser dev tools "
            f"(Application → Cookies), copy the value of [bold]nexusmods_session[/] and paste it as "
            f"[bold]session_cookie[/] in {CONFIG_FILE}"
        )
        return False
    if not MOD_LIST.read_text(encoding="utf-8").strip():
        console.print(
            f"[red]No mods to download.[/] Add one Nexus mod or collection link per line to {MOD_LIST}"
        )
        return False
    return True


def vortex_check():
    """Warn (but carry on) when the configured folder isn't a Vortex downloads folder."""
    if VORTEX_DOWNLOADS is None:
        return
    log("INFO", f"vortex downloads: {VORTEX_DOWNLOADS}")
    if VORTEX_DOWNLOADS.is_dir() and not (VORTEX_DOWNLOADS / "__vortex_downloads_folder").exists():
        log("INFO", f"{VORTEX_DOWNLOADS} has no __vortex_downloads_folder marker, "
                    "is this really Vortex's downloads folder?")


def run():
    open_log()
    if not preflight():
        return
    get_token()
    mods = read_mod_list()
    if not mods:
        console.print(f"[red]Nothing to download.[/] No mod link in {MOD_LIST} could be resolved, see {LOG_DIR}")
        return
    stats["total"] = len(mods)
    log("INFO", f"mod list: {MOD_LIST} ({len(mods)} unique mods)")
    log("INFO", f"output: {DOWNLOAD_DIR}")
    vortex_check()
    log("INFO", f"settings: {MAX_PARALLEL_DOWNLOADS} parallel, categories {sorted(FILE_CATEGORIES)}, "
                f"extract {'on' if EXTRACT else 'off'}, request delay {REQUEST_DELAY_S}s")

    slots = threading.BoundedSemaphore(MAX_QUEUED_LINKS)
    pool = ThreadPoolExecutor(MAX_PARALLEL_DOWNLOADS)
    futures = []
    scanner = Scanner(mods)
    scanner.start()
    try:
        with Live(view(UpNext(scanner, mods)), console=console, screen=True, refresh_per_second=10):
            try:
                for entry in mods:
                    queue_mod(scanner, entry, pool, slots, futures)
                    stats["processed"] += 1
                while not all(f.done() for f in futures):
                    time.sleep(0.25)
            except (KeyboardInterrupt, Stopped):
                stop_event.set()
                stats["stopping"] = True
                log("INFO", "stopping, removing partial downloads")
            pool.shutdown(wait=True, cancel_futures=True)
    finally:
        finish()
