"""Offline-first game music index.

OSTDB entries are album references, not permission to download or proof of a
menu track. Keep that external non-commercial dataset separate from source,
locally imported audio, and individually verified downloadable menu tracks.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import wave

ATTRIBUTION = "Data from OSTDB (ostdb.net)"
LICENSE = "CC-BY-NC-SA-4.0"
LICENSE_URL = "https://creativecommons.org/licenses/by-nc-sa/4.0/"
NOTICE = "https://github.com/OSTDB/soundtracks/blob/main/NOTICE.md"
REPOSITORY = "https://raw.githubusercontent.com/OSTDB/soundtracks/"
REVISION_URL = "https://api.github.com/repos/OSTDB/soundtracks/commits/main"
UPDATE_INTERVAL = 7 * 86400
RETRY_INTERVAL = 6 * 3600
MAX_SNAPSHOT = 128 * 1024 * 1024
MAX_AUDIO = 64 * 1024 * 1024

# Only titles whose identity is unambiguous. Never remove edition/sequence numbers.
ALIASES = {
    "gta vi": "grand theft auto vi",
    "gta 6": "grand theft auto vi",
    "hellblade2": "senua s saga hellblade ii",
    "wesnoth": "the battle for wesnoth",
}

# References checked against the publisher/official storefront. Not download URLs.
OFFICIAL_REFERENCES = [
    {"game": "UFC 6", "name": "EA SPORTS UFC 6 official soundtrack", "kind": "tracklist",
     "url": "https://www.ea.com/games/ufc/news/ufc-6-soundtrack"},
    {"game": "NHL 27", "name": "EA SPORTS NHL 27 official soundtrack", "kind": "tracklist",
     "url": "https://www.ea.com/de/games/nhl/news/nhl-27-soundtrack"},
    {"game": "Onimusha: Way of the Sword", "name": "The Oni Gate - Main Menu (disc 1, track 2)", "kind": "menu track / purchased OST",
     "url": "https://store.steampowered.com/app/5165870/Onimusha_Way_of_the_Sword_Original_Sound_Track/"},
    {"game": "Phantom Blade Zero", "name": "Official digital soundtrack (Deluxe Edition)", "kind": "official product",
     "url": "https://pbz.s-game.com/en-US/"},
]

BUILTIN_TRACKS = [
    {"game": "The Battle for Wesnoth", "name": "Main menu (main_menu.ogg)", "role": "menu",
     "url": "https://raw.githubusercontent.com/wesnoth/wesnoth/d1c6037f9c3dd16a407fd2a08badd43d668b8c04/data/core/music/main_menu.ogg",
     "source": "https://github.com/wesnoth/wesnoth/blob/d1c6037f9c3dd16a407fd2a08badd43d668b8c04/data/core/_main.cfg",
     "license": "GPL-2.0-or-later", "credit": "Aleksi Aubry-Carlson / The Battle for Wesnoth",
     "license_url": "https://github.com/wesnoth/wesnoth/blob/d1c6037f9c3dd16a407fd2a08badd43d668b8c04/copyrights.csv",
     "sha256": "d15fd44129b358363639da1e95a56da3d8477ee3c15bd4de9580d611717f8aa9"},
    {"game": "0 A.D. Alpha 6", "name": "0 A.D. Main Theme (Alpha 6 title menu)", "role": "menu",
     "url": "https://upload.wikimedia.org/wikipedia/commons/4/45/0_A.D._Main_Theme.ogg",
     "source": "https://commons.wikimedia.org/wiki/File:0_A.D._Main_Theme.ogg",
     "license": "CC-BY-SA-3.0", "credit": "Wildfire Games; Boris Hansen (composer), Maggie Li (vocals)",
     "license_url": "https://creativecommons.org/licenses/by-sa/3.0/",
     "sha256": "5a75cef8124aad6b985e357c2146cee6e6d67397cc763b6756eb5787f4a003b0"},
]


def title_key(title):
    text = unicodedata.normalize("NFKC", str(title or "")).casefold()
    text = "".join(c if c.isalnum() else " " for c in text)
    return " ".join(text.split())


def lookup_key(title):
    key = title_key(title)
    return ALIASES.get(key, key)


def https_url(url):
    try:
        p = urllib.parse.urlsplit(str(url or ""))
        return bool(p.scheme == "https" and p.hostname and not p.username and not p.password
                    and not any(c in str(url) for c in "\r\n\x00"))
    except ValueError:
        return False


def direct_url(url):
    if not https_url(url):
        return False
    host = urllib.parse.urlsplit(url).hostname.lower().rstrip(".")
    blocked = ("youtube.com", "youtu.be", "googlevideo.com", "spotify.com", "scdn.co",
               "apple.com", "itunes.apple.com", "album.link", "song.link", "music.amazon.com")
    return not any(host == x or host.endswith("." + x) for x in blocked)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, check):
        self.check = check
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.check(newurl):
            raise ValueError("Unsafe or non-downloadable redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_bytes(url, limit, timeout=15, deadline_seconds=90, check=https_url):
    if not check(url):
        raise ValueError("Not an approved HTTPS URL")
    request = urllib.request.Request(url, headers={"User-Agent": "AstroLauncher-MusicCatalog/1.0"})
    opener = urllib.request.build_opener(_SafeRedirect(check))
    deadline = time.monotonic() + deadline_seconds
    data = bytearray()
    with opener.open(request, timeout=timeout) as response:
        if not check(response.geturl()):
            raise ValueError("Unapproved response URL")
        declared = int(response.headers.get("Content-Length", "0") or "0")
        if declared > limit:
            raise ValueError("Response exceeds size limit")
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("Download deadline exceeded")
            part = response.read(min(256 * 1024, limit + 1 - len(data)))
            if not part:
                break
            data.extend(part)
            if len(data) > limit:
                raise ValueError("Response exceeds size limit")
        if declared and len(data) != declared:
            raise IOError("Incomplete response")
    return bytes(data)


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, pending = tempfile.mkstemp(prefix=".music-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(pending, path)
    finally:
        if os.path.exists(pending):
            os.remove(pending)


def wav_duration(path):
    try:
        if not 44 <= os.path.getsize(path) <= MAX_AUDIO:
            return 0
        with wave.open(str(path), "rb") as wav:
            rate, frames = wav.getframerate(), wav.getnframes()
            if not 8000 <= rate <= 192000 or wav.getnchannels() not in (1, 2) or wav.getsampwidth() != 2:
                return 0
            duration = frames / rate
            if not 0.2 <= duration <= 300:
                return 0
            # Verify actual last frame, not just the length declared in a header.
            wav.setpos(frames - 1)
            if len(wav.readframes(1)) != wav.getnchannels() * 2:
                return 0
            return duration
    except (OSError, EOFError, ValueError, wave.Error):
        return 0


def source_video_id(url):
    try:
        p = urllib.parse.urlsplit(str(url or ""))
        host = (p.hostname or "").lower()
        if host == "youtu.be":
            return p.path.strip("/").split("/")[0]
        if host == "youtube.com" or host.endswith(".youtube.com"):
            return urllib.parse.parse_qs(p.query).get("v", [""])[0] or (
                p.path.split("/")[2] if p.path.startswith(("/shorts/", "/embed/")) and len(p.path.split("/")) > 2 else "")
    except ValueError:
        pass
    return ""


def same_source(a, b):
    aid, bid = source_video_id(a), source_video_id(b)
    return (aid and bid and aid == bid) or str(a or "") == str(b or "")


def snapshot_rows(doc, has_albums):
    if not isinstance(doc, dict) or doc.get("license") != LICENSE or not isinstance(doc.get("games"), list):
        raise ValueError("Unexpected OSTDB snapshot schema or license")
    rows = doc["games"]
    count = doc.get("total_soundtracks" if has_albums else "total_missing")
    if not rows or not isinstance(count, int) or count <= 0:
        raise ValueError("Empty OSTDB snapshot")
    if not has_albums and count != len(rows):
        raise ValueError("Incomplete missing-games snapshot")
    seen = set()
    for item in rows:
        ident = item.get("igdb_id")
        name = item.get("game_name")
        if not isinstance(ident, int) or ident <= 0 or not isinstance(name, str) or not name.strip():
            raise ValueError("Malformed game record")
        if ident in seen:
            raise ValueError("Duplicate IGDB ID within snapshot")
        seen.add(ident)
        albums = []
        if has_albums:
            for album in item.get("albums", []):
                title = album.get("album_name")
                links = {k: album[k] for k in ("spotify_url", "apple_music_url", "album_link_url")
                         if https_url(album.get(k))}
                if title and links:
                    albums.append({"name": str(title), **links})
            if not albums:
                # A record may have no remaining valid external link.
                pass
        yield (ident, name, title_key(name), json.dumps(albums, ensure_ascii=False), len(albums),
               item.get("game_url", "") if https_url(item.get("game_url")) else "")


class MusicCatalog:
    def __init__(self, directory):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "music-catalog.sqlite3"
        self._lock = threading.RLock()
        with closing(self.connect()) as db, db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS games(
                    igdb_id INTEGER PRIMARY KEY, title TEXT NOT NULL, title_key TEXT NOT NULL,
                    albums TEXT NOT NULL, album_count INTEGER NOT NULL, page TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS games_title ON games(title_key);
                CREATE TABLE IF NOT EXISTS local_audio(
                    path TEXT PRIMARY KEY, title_key TEXT NOT NULL, source_url TEXT NOT NULL,
                    duration REAL NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS local_title ON local_audio(title_key);
                CREATE TABLE IF NOT EXISTS direct_tracks(
                    sha256 TEXT NOT NULL, title_key TEXT NOT NULL, track TEXT NOT NULL,
                    PRIMARY KEY(sha256,title_key));
                CREATE TABLE IF NOT EXISTS source_failures(
                    sha256 TEXT PRIMARY KEY, retry_after REAL NOT NULL, error TEXT NOT NULL);
            """)
        for track in BUILTIN_TRACKS:
            self.add_track(track)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=4)
        db.row_factory = sqlite3.Row
        return db

    def meta(self, key, default=""):
        with closing(self.connect()) as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row[0] if row else default

    def set_meta(self, key, value):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))

    def stats(self):
        with closing(self.connect()) as db:
            games, with_albums, albums = db.execute(
                "SELECT COUNT(*),COALESCE(SUM(album_count>0),0),COALESCE(SUM(album_count),0) FROM games").fetchone()
            return {"games": games, "with_albums": with_albums, "albums": albums,
                    "local_audio": db.execute("SELECT COUNT(*) FROM local_audio").fetchone()[0],
                    "direct_tracks": db.execute("SELECT COUNT(*) FROM direct_tracks").fetchone()[0],
                    "revision": self.meta("revision"), "generated_at": self.meta("generated_at"),
                    "missing_generated_at": self.meta("missing_generated_at")}

    def import_snapshot(self, albums, missing, revision):
        if not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise ValueError("Invalid snapshot revision")
        # Validate/insert in a single transaction. A broken or partial update
        # never erases the previous usable catalog. The newer albums list wins.
        with self._lock, closing(self.connect()) as db, db:
            db.execute("DELETE FROM games")
            db.executemany("INSERT INTO games VALUES (?,?,?,?,?,?)", snapshot_rows(missing, False))
            db.executemany("INSERT OR REPLACE INTO games VALUES (?,?,?,?,?,?)", snapshot_rows(albums, True))
            actual = db.execute("SELECT COUNT(*) FROM games").fetchone()[0]
            if actual < max(len(albums["games"]), len(missing["games"])):
                raise ValueError("Incomplete catalog")
            db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [
                ("revision", revision), ("generated_at", str(albums.get("generated_at", ""))),
                ("missing_generated_at", str(missing.get("generated_at", ""))),
                ("last_success", str(time.time())), ("last_attempt", str(time.time())),
                ("last_error", ""), ("enabled", "1")])
        return self.stats()

    def refresh(self, force=False):
        with self._lock:
            now = time.time()
            if not force:
                if self.meta("enabled") != "1":
                    return self.stats()
                if now - float(self.meta("last_success", "0")) < UPDATE_INTERVAL:
                    return self.stats()
                if now - float(self.meta("last_attempt", "0")) < RETRY_INTERVAL:
                    return self.stats()
            self.set_meta("last_attempt", now)
            try:
                revision = json.loads(fetch_bytes(REVISION_URL, 1024 * 1024))["sha"]
                if not re.fullmatch(r"[a-f0-9]{40}", revision):
                    raise ValueError("Invalid source revision")
                if revision == self.meta("revision"):
                    self.set_meta("last_success", now)
                    self.set_meta("last_error", "")
                    return self.stats()
                albums = json.loads(fetch_bytes(REPOSITORY + revision + "/all-games.json", MAX_SNAPSHOT))
                missing = json.loads(fetch_bytes(REPOSITORY + revision + "/missing.json", MAX_SNAPSHOT))
                return self.import_snapshot(albums, missing, revision)
            except Exception as exc:
                self.set_meta("last_error", f"{type(exc).__name__}: {exc}"[:500])
                raise

    def lookup(self, title, igdb_id=None):
        with closing(self.connect()) as db:
            if isinstance(igdb_id, int) and igdb_id > 0:
                rows = db.execute("SELECT * FROM games WHERE igdb_id=?", (igdb_id,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM games WHERE title_key=? ORDER BY album_count DESC,igdb_id LIMIT 20",
                                  (lookup_key(title),)).fetchall()
            return [{**dict(row), "albums": json.loads(row["albums"])} for row in rows]

    def official_references(self, title):
        return [r for r in OFFICIAL_REFERENCES if lookup_key(r["game"]) == lookup_key(title)]

    def add_track(self, track):
        required = ("game", "name", "role", "url", "source", "license", "credit", "license_url", "sha256")
        if not isinstance(track, dict) or any(not isinstance(track.get(k), str) or not track[k].strip() for k in required):
            raise ValueError("Missing menu-track identity, rights, source, or checksum")
        if track["role"] != "menu" or not direct_url(track["url"]) or not https_url(track["source"]) or not https_url(track["license_url"]):
            raise ValueError("A menu track requires a direct HTTPS audio source and license information")
        if not re.fullmatch(r"[a-f0-9]{64}", track["sha256"]):
            raise ValueError("Invalid SHA-256")
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO direct_tracks VALUES (?,?,?)",
                       (track["sha256"], lookup_key(track["game"]), json.dumps({k: track[k] for k in required}, ensure_ascii=False)))

    def import_tracks(self, manifest):
        if not isinstance(manifest, dict) or manifest.get("schema") != 1 or not isinstance(manifest.get("tracks"), list):
            raise ValueError("Expected a version 1 menu-track manifest")
        if not 1 <= len(manifest["tracks"]) <= 10000:
            raise ValueError("Invalid track count")
        # Validate all rows before committing any of them.
        rows = []
        for track in manifest["tracks"]:
            required = ("game", "name", "role", "url", "source", "license", "credit", "license_url", "sha256")
            if not isinstance(track, dict) or any(not isinstance(track.get(k), str) or not track[k].strip() for k in required):
                raise ValueError("Incomplete track manifest")
            if track["role"] != "menu" or not direct_url(track["url"]) or not https_url(track["source"]) or not https_url(track["license_url"]) or not re.fullmatch(r"[a-f0-9]{64}",track["sha256"]):
                raise ValueError("Unapproved track source")
            rows.append((track["sha256"],lookup_key(track["game"]),json.dumps({k:track[k] for k in required},ensure_ascii=False)))
        with self._lock, closing(self.connect()) as db, db:
            db.executemany("INSERT OR REPLACE INTO direct_tracks VALUES (?,?,?)", rows)

    def tracks(self, title):
        with closing(self.connect()) as db:
            return [json.loads(r[0]) for r in db.execute(
                "SELECT track FROM direct_tracks WHERE title_key=? ORDER BY sha256", (lookup_key(title),))]

    def index_local(self, audio_directory):
        rows = []
        for sidecar in Path(audio_directory).glob("*.wav.meta.json"):
            try:
                if sidecar.stat().st_size > 64 * 1024:
                    continue
                meta = json.loads(sidecar.read_bytes())
                title = meta.get("title")
                path = Path(str(sidecar)[:-10])
                duration = wav_duration(path)
                if title and duration:
                    stat = path.stat()
                    rows.append((str(path.resolve()), title_key(title), str(meta.get("source_url") or ""), duration,
                                 stat.st_size, stat.st_mtime_ns))
            except (OSError, ValueError, TypeError):
                continue
        with self._lock, closing(self.connect()) as db, db:
            db.execute("DELETE FROM local_audio")
            db.executemany("INSERT OR REPLACE INTO local_audio VALUES (?,?,?,?,?,?)", rows)
        return len(rows)

    def cached(self, title, pin="", rejected_hashes=(), rejected_ids=()):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT * FROM local_audio WHERE title_key=?", (title_key(title),)).fetchall()
        found = {}
        for row in rows:
            path, source = row["path"], row["source_url"]
            if pin and not same_source(pin, source):
                continue
            if source_video_id(source) in rejected_ids:
                continue
            try:
                stat = os.stat(path)
                if stat.st_size != row["size"] or stat.st_mtime_ns != row["mtime_ns"] or not wav_duration(path):
                    continue
                with open(path, "rb") as stream:
                    digest = hashlib.file_digest(stream, "md5").hexdigest()
                if digest not in rejected_hashes:
                    found.setdefault(digest, dict(row))
            except OSError:
                continue
        # Never choose between different recordings without confirmation.
        return next(iter(found.values())) if len(found) == 1 else None

    def prepare_track(self, track, title, audio_directory, decoder, force=False, rejected_hashes=()):
        sha = track["sha256"]
        if lookup_key(track["game"]) != lookup_key(title):
            raise ValueError("Track belongs to a different game")
        key = hashlib.sha256((title_key(title) + ":" + sha).encode()).hexdigest()[:32]
        dest = Path(audio_directory) / ("catalog-" + key + "_theme.wav")
        sidecar = Path(str(dest) + ".meta.json")
        with self._lock:
            try:
                if wav_duration(dest):
                    meta = json.loads(sidecar.read_bytes())
                    with dest.open("rb") as stream:
                        md5 = hashlib.file_digest(stream, "md5").hexdigest()
                    with dest.open("rb") as stream:
                        wav_hash = hashlib.file_digest(stream, "sha256").hexdigest()
                    if meta.get("source_sha256") == sha and meta.get("cached_wav_sha256") == wav_hash and title_key(meta.get("title")) == title_key(title):
                        if md5 in rejected_hashes:
                            raise ValueError("Previously rejected menu track")
                        return str(dest)
            except (OSError, json.JSONDecodeError):
                pass
            with closing(self.connect()) as db:
                row = db.execute("SELECT retry_after,error FROM source_failures WHERE sha256=?", (sha,)).fetchone()
                if row and row["retry_after"] > time.time() and not force:
                    raise RuntimeError("Source temporarily unavailable; cached retry is scheduled")
            try:
                # Stable source and its expected digest are recorded before download.
                original = self.root / "original_audio" / (sha + ".audio")
                raw = original.read_bytes() if original.is_file() and original.stat().st_size <= MAX_AUDIO else b""
                if hashlib.sha256(raw).hexdigest() != sha:
                    raw = fetch_bytes(track["url"], MAX_AUDIO, deadline_seconds=45, check=direct_url)
                if hashlib.sha256(raw).hexdigest() != sha:
                    raise ValueError("Source audio checksum mismatch")
                if not original.is_file() or original.stat().st_size != len(raw):
                    atomic_write(original, raw)
                decoded = decoder(raw, track["url"])
                if not decoded or len(decoded[0]) > MAX_AUDIO:
                    raise ValueError("Could not decode the approved audio source")
                if hashlib.md5(decoded[0]).hexdigest() in rejected_hashes:
                    raise ValueError("Previously rejected menu track")
                # Validate before replacing a playable copy.
                dest.parent.mkdir(parents=True, exist_ok=True)
                fd, pending = tempfile.mkstemp(prefix=".catalog-", suffix=".wav", dir=dest.parent)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(decoded[0])
                    duration = wav_duration(pending)
                    if not duration:
                        raise ValueError("Invalid decoded audio")
                    os.replace(pending, dest)
                finally:
                    if os.path.exists(pending):
                        os.remove(pending)
                atomic_write(sidecar, json.dumps({"title": title, "source_url": track["url"],
                    "source_page": track["source"], "source_sha256": sha, "duration": duration,
                    "format": "WAV/PCM", "license": track["license"], "license_url": track["license_url"],
                    "credit": track["credit"], "track_name": track["name"], "cached_wav_sha256": hashlib.sha256(decoded[0]).hexdigest()}, ensure_ascii=False).encode("utf-8"))
                with closing(self.connect()) as db, db:
                    db.execute("DELETE FROM source_failures WHERE sha256=?", (sha,))
                return str(dest)
            except Exception as exc:
                with closing(self.connect()) as db, db:
                    db.execute("INSERT OR REPLACE INTO source_failures VALUES (?,?,?)",
                               (sha, time.time()+RETRY_INTERVAL, str(exc)[:500]))
                raise
