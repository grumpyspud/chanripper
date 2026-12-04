"""The engine: turn a thread URL into files on disk, and keep them in sync."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import dedupe, naming, writer
from .api import BoardAdapter, Chan4, Client, parse_thread_url
from .config import Settings, clamp_delay
from .store import Store


@dataclass
class SyncResult:
    board: str
    no: int
    status: str = "idle"          # ok | unchanged | dead | error
    new_posts: int = 0
    new_media: int = 0
    dup_skipped: int = 0
    bytes_downloaded: int = 0
    folder: Path | None = None
    error: str = ""
    messages: list[str] = field(default_factory=list)


class Engine:
    """Headless. No GUI imports anywhere below this line."""

    def __init__(self, settings: Settings, store: Store,
                 adapter: BoardAdapter | None = None, client: Client | None = None):
        self.settings = settings
        self.store = store
        self.adapter = adapter or Chan4()
        self.client = client or Client(self.adapter,
                                       interval=settings.request_interval)
        self._hashes = dedupe.HashCache()

    # -- helpers -------------------------------------------------------------
    def apply_settings(self, settings: Settings) -> None:
        """Swap in new settings and propagate what the client caches."""
        self.settings = settings
        limiter = getattr(self.client, "limiter", None)
        if limiter is not None:
            limiter.interval = settings.request_interval

    def _media_limit(self, board: str) -> int | None:
        """4chan's per-board attachment cap, or None if it can't be learned."""
        lookup = getattr(self.client, "image_limit", None)
        if not callable(lookup):
            return None
        try:
            return lookup(board)
        except Exception:                 # never let a lookup break a sync
            return None

    def _existing_copy(self, board: str, no: int, folder: Path, md5: str,
                       fsize: int = 0) -> Path | None:
        """A file already on disk whose content is `md5`, or None.

        The ledger says where a match should be; the file itself is then
        re-hashed, so a deleted, truncated or replaced file never counts.
        Scope is this thread, or every thread when dup_scope is "all".
        """
        if not md5:
            return None
        here = self.settings.dup_scope != "all"
        for row in self.store.media_by_md5(
                md5, board if here else None, no if here else None):
            base = (folder if (row["board"], row["thread"]) == (board, no)
                    else Path(row["folder"] or ""))
            if not row["folder"] and base != folder:
                continue
            path = base / row["saved_as"]
            try:
                if not path.is_file():
                    continue
                if fsize and path.stat().st_size != fsize:
                    continue
                if self._hashes.md5(path) == md5:
                    return path
            except OSError:
                continue
        return None

    def thread_dir(self, board: str, no: int, subject: str = "",
                   semantic_url: str = "") -> Path:
        s = self.settings
        return naming.thread_folder(
            s.root, self.adapter.site, board, no, subject, semantic_url,
            folder_mode=s.folder_mode, board_dir=s.board_dir)

    def add(self, url: str, *, monitor: bool | None = None,
            comments: bool | None = None, delay: float | None = None) -> SyncResult:
        """Register a thread and immediately do the first download pass."""
        parsed = parse_thread_url(url)
        if not parsed:
            return SyncResult("", 0, "error", error=f"unrecognised URL: {url!r}")
        board, no = parsed
        s = self.settings
        self.store.add_thread(
            board, no, url=self.adapter.thread_url(board, no),
            monitor=bool(monitor),
            comments=s.default_comments if comments is None else bool(comments),
            delay=clamp_delay(s.default_delay if delay is None else delay))
        return self.sync(board, no)

    def sync(self, board: str, no: int, *, force: bool = False) -> SyncResult:
        rec = self.store.get_thread(board, no)
        if rec is None:
            return SyncResult(board, no, "error", error="thread not registered")

        result = SyncResult(board, no)
        lm = None if force else (rec.get("last_modified") or None)
        fetch = self.client.fetch_thread(board, no, lm)

        self.store.update_thread(board, no, last_check=time.time())

        if fetch.status == 304:
            result.status = "unchanged"
            result.messages.append("no new posts (304)")
            return result
        if fetch.status == 404:
            self.store.update_thread(board, no, status="dead", monitor=0,
                                     error=fetch.error)
            result.status = "dead"
            result.error = fetch.error
            return result
        if fetch.status != 200:
            self.store.update_thread(board, no, status="error", error=fetch.error)
            result.status = "error"
            result.error = fetch.error
            return result

        posts = fetch.posts
        if not posts:
            result.status = "error"
            result.error = "empty thread"
            return result

        op = posts[0]
        # A thread's folder is sticky once created: changing the naming
        # settings must not relocate a thread and orphan the files already in
        # it. New threads pick up whatever the current settings say.
        existing = rec.get("folder")
        if existing and Path(existing).is_dir():
            folder = Path(existing)
        else:
            folder = self.thread_dir(board, no, op.get("sub", ""),
                                     op.get("semantic_url", ""))
        folder.mkdir(parents=True, exist_ok=True)
        result.folder = folder

        known_posts = self.store.known_posts(board, no)
        new_posts = [p for p in posts if p.get("no") not in known_posts]

        # --- media ----------------------------------------------------------
        # Filenames are assigned serially so collision resolution stays
        # deterministic; the transfers themselves run in parallel.
        known_media = self.store.known_media(board, no)
        used = self.store.media_saved_names(board, no)
        skip_dupes = self.settings.skip_duplicates
        pending: list[tuple[dict, int, str]] = []
        batch: dict[str, str] = {}          # md5 -> name, for this pass
        skipped: list[tuple[dict, int, str]] = []
        for post in posts:
            tim = post.get("tim")
            if not tim or tim in known_media:
                continue
            md5 = post.get("md5") or ""
            if skip_dupes and md5:
                twin = batch.get(md5)
                twin = None if twin is None else str(folder / twin)
                if twin is None:
                    found = self._existing_copy(board, no, folder, md5,
                                                post.get("fsize") or 0)
                    twin = None if found is None else str(found)
                if twin is not None:
                    skipped.append((post, tim, twin))
                    continue
            fname = naming.media_name(post, self.settings.name_mode, used, folder)
            if not fname:
                continue
            used.add(fname.lower())
            if md5:
                batch[md5] = fname
            pending.append((post, tim, fname))

        for post, tim, twin in skipped:
            self.store.record_media(
                board, no, tim, post=post.get("no") or 0, saved_as="",
                fsize=post.get("fsize") or 0, md5=post.get("md5") or "",
                ok=True, dup_of=twin)
            result.dup_skipped += 1
            result.messages.append(
                f"duplicate skipped: {post.get('filename') or tim}"
                f"{post.get('ext') or ''} (same as {Path(twin).name})")

        def fetch_one(item):
            post, tim, fname = item
            dest = folder / fname
            if dest.exists() and dest.stat().st_size == (post.get("fsize") or -1):
                return item, True, "", ""
            url = self.adapter.media_url(board, tim, post.get("ext", ""))
            ok, err = self.client.download(url, dest, post.get("fsize"))
            twin = ""
            if ok and skip_dupes and not post.get("md5"):
                # No hash from the site: verify from the bytes we just got.
                try:
                    got = self._hashes.md5(dest)
                    post["md5"] = got
                    match = self._existing_copy(board, no, folder, got,
                                                dest.stat().st_size)
                    if match is not None and match != dest:
                        dest.unlink()
                        twin = str(match)
                except OSError:
                    pass
            return item, ok, err, twin

        if pending:
            workers = max(1, min(self.settings.media_workers, len(pending)))
            with ThreadPoolExecutor(max_workers=workers,
                                    thread_name_prefix="media") as pool:
                for (post, tim, fname), ok, err, twin in pool.map(fetch_one, pending):
                    self.store.record_media(
                        board, no, tim, post=post.get("no") or 0,
                        saved_as="" if (twin or not ok) else fname,
                        fsize=post.get("fsize") or 0,
                        md5=post.get("md5") or "", ok=ok, dup_of=twin)
                    if twin:
                        result.dup_skipped += 1
                        result.messages.append(
                            f"duplicate skipped: {fname} (same as {Path(twin).name})")
                    elif ok:
                        result.new_media += 1
                        result.bytes_downloaded += post.get("fsize") or 0
                    else:
                        result.messages.append(f"media {tim}: {err}")

        # --- posts + comments ----------------------------------------------
        result.new_posts = self.store.record_posts(board, no, posts)

        if rec.get("comments"):
            writer.write_thread_json(folder / "thread.json", posts)
            writer.write_thread_text(folder / "thread.txt", board, no, posts,
                                     self.adapter.thread_url(board, no))

        media_rows = [p for p in posts if p.get("tim")]

        # A thread stops accepting new attachments at its board's image_limit.
        # 4chan does not count the OP's own file against that limit, so a
        # thread is genuinely full once it holds limit+1 files. If we are not
        # following the text replies there is nothing left to watch: polling it
        # forever just burns checks and rate budget.
        limit = self._media_limit(board)
        full = (limit is not None and not rec.get("comments")
                and len(media_rows) > limit)
        self.store.update_thread(
            board, no,
            subject=op.get("sub", "") or "",
            semantic_url=op.get("semantic_url", "") or "",
            folder=str(folder),
            url=self.adapter.thread_url(board, no),
            last_modified=fetch.last_modified,
            post_count=len(posts),
            media_count=len(media_rows),
            media_bytes=sum(p.get("fsize") or 0 for p in media_rows),
            status="full" if full else "ok", error="",
            **({"monitor": 0} if full else {}))
        if full:
            result.messages.append(
                f"media full ({len(media_rows)} files, limit {limit}+1) — "
                "monitoring stopped")

        result.status = "ok"
        return result
