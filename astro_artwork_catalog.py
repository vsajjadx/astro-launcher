"""Offline-first artwork catalog for Astro Launcher.

LaunchBox supplies platform-specific game IDs and community image references.
Steam provides publisher library assets when an exact game matches. Neither
provider is bundled with its copyrighted media; all files are cached locally.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib

from PIL import Image, ImageOps

SOURCE = "https://gamesdb.launchbox-app.com/Metadata.zip"
MEDIA = "https://images.launchbox-app.com/"
ATTRIBUTION = "LaunchBox Games Database (gamesdb.launchbox-app.com)"
KINDS = ("icon", "name_logo", "background")
TYPE_MAP = {
    "Icon": ("icon", 0), "Square": ("icon", 1), "Box - Front": ("icon", 9),
    "Clear Logo": ("name_logo", 0),
    "Fanart - Background": ("background", 0),
    "Screenshot - Game Title": ("background", 5),
    "Screenshot - Gameplay": ("background", 6),
}
ALIASES = {
    "gta vi": "grand theft auto vi", "gta 6": "grand theft auto vi",
    "hellblade": "hellblade senua s sacrifice",
    "hellblade2": "senua s saga hellblade ii",
    "euro trucks 2": "euro truck simulator 2",
    "thesinkingcity2": "the sinking city 2",
    "ea sports ufc 6": "ufc 6",
}
WEEK = 7 * 86400
RETRY = 6 * 3600
MAX_ARCHIVE = 256 * 1024 * 1024
MAX_XML = 1024 * 1024 * 1024
MAX_IMAGE = 32 * 1024 * 1024
MAX_PIXELS = 40_000_000
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".ico", ".bmp", ".gif", ".avif"}
FILENAME = re.compile(r"(?:r[0-9]+_)?[0-9a-fA-F-]{36}\.(?:png|jpg|jpeg|webp|ico|bmp|gif|avif)", re.I)


def title_key(title):
    text = unicodedata.normalize("NFKC", str(title or "").translate(str.maketrans("", "", "™®©"))).casefold()
    return " ".join("".join(c if c.isalnum() else " " for c in text).split())


def alias_key(title):
    key = title_key(title)
    return ALIASES.get(key, key)


def platform_key(platform):
    return title_key(platform)


def infer_platform(app):
    explicit = str(app.get("artwork_platform") or app.get("platform") or "").strip()
    if explicit:
        return explicit
    exe = str(app.get("exe") or "")
    text = exe.replace("\\", "/").lower()
    if re.search(r"(?:^|/)(?:ps5|playstation 5|pps[a-z]\d{5})(?:/|$)", text):
        return "Sony Playstation 5"
    if re.search(r"(?:^|/)(?:ps4|playstation 4|cusa\d{5})(?:/|$)", text):
        return "Sony Playstation 4"
    if "gta6.xbox" in text or re.search(r"(?:^|/)(?:xbox series x|xbox series s|xbox series)(?:/|$)", text):
        return "Microsoft Xbox Series X/S"
    if not app.get("emulator") and Path(exe).suffix.lower() in (".exe", ".lnk"):
        return "Windows"
    return ""


def legacy_key(app):
    basis = app.get("exe") or app.get("folder") or app.get("title") or ""
    return hashlib.md5(str(basis).encode("utf-8", "ignore")).hexdigest()[:10]


def app_key(app):
    # Shared emulator executables must not share pins across different games.
    value = json.dumps([str(app.get("exe") or ""),str(app.get("game_root") or ""),
        title_key(app.get("title") or app.get("name"))],ensure_ascii=False)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def file_digest(path, algorithm="sha256"):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, algorithm).hexdigest()


def trusted_url(url, hosts):
    try:
        p = urllib.parse.urlsplit(str(url))
        return p.scheme == "https" and p.hostname in hosts and not p.username and not p.password
    except ValueError:
        return False


STEAM_HOSTS = {
    "store.steampowered.com", "steamcommunity.com", "shared.fastly.steamstatic.com",
    "shared.akamai.steamstatic.com", "cdn.cloudflare.steamstatic.com",
    "cdn.akamai.steamstatic.com", "store.akamai.steamstatic.com",
    "cdn.fastly.steamstatic.com", "steamcdn-a.akamaihd.net",
}
MEDIA_HOSTS = STEAM_HOSTS | {"images.launchbox-app.com", "gamesdb.launchbox-app.com", "cdn.steamgriddb.com"}
# Restrict automatic providers to their documented public endpoints. User
# manifests are deliberately not executable or a way to fetch private hosts.
class _Redirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not trusted_url(newurl, self.hosts):
            raise ValueError("Untrusted redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _request(url, hosts, headers=None, timeout=12):
    if not trusted_url(url, hosts):
        raise ValueError("Untrusted source URL")
    request = urllib.request.Request(url, headers={"User-Agent": "AstroLauncher-Artwork/1.0", **(headers or {})})
    return urllib.request.build_opener(_Redirect(hosts)).open(request, timeout=timeout)


def get_bytes(url, hosts=MEDIA_HOSTS, limit=MAX_IMAGE):
    with _request(url, hosts) as response:
        if not trusted_url(response.geturl(), hosts):
            raise ValueError("Unexpected response host")
        size = int(response.headers.get("Content-Length", "0") or "0")
        if size > limit:
            raise ValueError("Response exceeds size limit")
        data = bytearray()
        deadline = time.monotonic() + 40
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("Artwork download deadline")
            part = response.read(min(128 * 1024, limit + 1 - len(data)))
            if not part:
                break
            data.extend(part)
            if len(data) > limit:
                raise ValueError("Response exceeds size limit")
        if size and size != len(data):
            raise IOError("Incomplete response")
        return bytes(data)


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, pending = tempfile.mkstemp(prefix=".art-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(pending, path)
    finally:
        if os.path.exists(pending):
            os.remove(pending)


def _open_image(data):
    if isinstance(data, (bytes, bytearray)):
        if not data or len(data) > MAX_IMAGE:
            raise ValueError("Invalid image size")
        data = io.BytesIO(data)
    image = Image.open(data)
    try:
        if image.width * image.height > MAX_PIXELS or min(image.size) < 16:
            raise ValueError("Image dimensions outside bounds")
        if image.format not in {"PNG", "JPEG", "WEBP", "ICO", "BMP", "GIF", "AVIF"}:
            raise ValueError("Unsupported image format")
        image.load()
        return ImageOps.exif_transpose(image).convert("RGBA")
    finally:
        image.close()


def image_info(path, kind=None, strict=False):
    try:
        path = Path(path)
        if path.stat().st_size > MAX_IMAGE:
            return None
        image = _open_image(path)
        try:
            if not _valid(image, kind, strict=strict):
                return None
            return {"width": image.width, "height": image.height,
                    "sha256": file_digest(path), "md5": file_digest(path,"md5"),
                    "bytes": path.stat().st_size}
        finally:
            image.close()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def _valid(image, kind, strict=True):
    w, h = image.size
    alpha = image.getchannel("A")
    if alpha.getextrema()[1] == 0:
        return False
    if not strict:
        return True
    if kind == "name_logo":
        if w < 120 or h < 24 or w / h < 1:
            return False
        histogram = alpha.histogram()
        return sum(histogram[:24]) >= w * h * .03 and sum(histogram[32:]) >= w * h * .02
    if kind == "background":
        return w >= 640 and h >= 360 and 1.4 <= w / h <= 3.5
    if kind == "icon":
        return min(w,h) >= 64 and .80 <= w / h <= 1.25
    return False


def encode_image(raw, kind, derived_cover=False):
    image = _open_image(raw)
    try:
        if derived_cover:
            # Cover-derived square is explicitly labelled, never presented as
            # an official application icon. Preserve the whole cover.
            image.thumbnail((512,512), Image.Resampling.LANCZOS)
            square = Image.new("RGBA", (512,512))
            square.alpha_composite(image, ((512-image.width)//2,(512-image.height)//2))
            image.close()
            image = square
        if not _valid(image,kind):
            raise ValueError("Image does not satisfy requested artwork type")
        if kind == "background":
            image.thumbnail((3840,2160), Image.Resampling.LANCZOS)
            image = image.convert("RGB")
            ext = ".jpg"
        else:
            image.thumbnail((2048,2048) if kind=="name_logo" else (1024,1024), Image.Resampling.LANCZOS)
            ext = ".png"
        result = io.BytesIO()
        if ext == ".jpg":
            image.save(result, "JPEG", quality=94, subsampling=0)
        else:
            image.save(result,"PNG")
        data = result.getvalue()
        if len(data)>MAX_IMAGE:
            raise ValueError("Encoded artwork too large")
        return data, ext, image.size
    finally:
        image.close()


def extract_executable_icon(path):
    if os.name!="nt" or not os.path.isfile(path):return None
    import ctypes
    from ctypes import wintypes
    k=ctypes.WinDLL("kernel32",use_last_error=True)
    pointer=ctypes.c_void_p
    callback_type=ctypes.WINFUNCTYPE(wintypes.BOOL,wintypes.HMODULE,pointer,pointer,ctypes.c_ssize_t)
    signatures={
        "LoadLibraryExW":([wintypes.LPCWSTR,wintypes.HANDLE,wintypes.DWORD],wintypes.HMODULE),
        "FreeLibrary":([wintypes.HMODULE],wintypes.BOOL),
        "EnumResourceNamesW":([wintypes.HMODULE,pointer,callback_type,ctypes.c_ssize_t],wintypes.BOOL),
        "FindResourceW":([wintypes.HMODULE,pointer,pointer],pointer),
        "SizeofResource":([wintypes.HMODULE,pointer],wintypes.DWORD),
        "LoadResource":([wintypes.HMODULE,pointer],pointer),
        "LockResource":([pointer],pointer),
    }
    for name,(args,result) in signatures.items():
        fn=getattr(k,name);fn.argtypes=args;fn.restype=result
    module=k.LoadLibraryExW(str(Path(path).resolve()),None,0x2|0x20)
    if not module:return None
    best=[]
    def read(name,kind):
        handle=k.FindResourceW(module,name,kind)
        if not handle:return b""
        size=k.SizeofResource(module,handle)
        if not 0<size<=MAX_IMAGE:return b""
        loaded=k.LoadResource(module,handle)
        address=k.LockResource(loaded) if loaded else None
        return ctypes.string_at(address,size) if address else b""
    def visit(mod,typ,name,param):
        try:
            group=read(name,14)
            if len(group)<6:return True
            reserved,kind,count=struct.unpack_from("<HHH",group)
            if reserved or kind!=1 or not 1<=count<=128 or len(group)<6+14*count:return True
            for i in range(count):
                w,h,colors,res,planes,bits,size,ident=struct.unpack_from("<BBBBHHIH",group,6+14*i)
                actual_w=w or 256;actual_h=h or 256
                if min(actual_w,actual_h)<64:continue
                data=read(ident,3)
                if not data or len(data)!=size:continue
                ico=struct.pack("<HHH",0,1,1)+struct.pack("<BBBBHHII",w,h,colors,res,planes,bits,len(data),22)+data
                score=actual_w*actual_h
                if not best or score>best[0]:best[:]=[score,ico]
        except (ValueError,struct.error,OSError):
            pass
        return True
    try:
        callback=callback_type(visit)
        k.EnumResourceNamesW(module,14,callback,0)
        return best[1] if best else None
    finally:
        k.FreeLibrary(module)


def _records(archive):
    # Stream only the metadata member. Never extract paths from the archive.
    with zipfile.ZipFile(archive) as z:
        info = z.getinfo("Metadata.xml")
        if not 0 < info.file_size <= MAX_XML:
            raise ValueError("Metadata archive outside size limit")
        with z.open(info) as f:
            it = ET.iterparse(f, events=("start","end"))
            event, root = next(it)
            if root.tag != "LaunchBox":
                raise ValueError("Unexpected LaunchBox root")
            depth = 1
            for event, elem in it:
                if event=="start":
                    depth += 1
                    continue
                if depth == 2:
                    if elem.tag in ("Game","GameAlternateName","GameImage"):
                        yield elem.tag, {child.tag: child.text or "" for child in elem}
                    root.remove(elem)
                    elem.clear()
                depth -= 1


class ArtworkCatalog:
    def __init__(self, directory):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "artwork-catalog.sqlite3"
        self._lock = threading.RLock()
        with closing(self.connect()) as db, db:
            db.executescript("""
              PRAGMA journal_mode=WAL;
              CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS games(id INTEGER PRIMARY KEY,title TEXT NOT NULL,
                title_key TEXT NOT NULL,platform TEXT NOT NULL,platform_key TEXT NOT NULL,year TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS game_title ON games(title_key,platform_key);
              CREATE TABLE IF NOT EXISTS aliases(game_id INTEGER NOT NULL,title_key TEXT NOT NULL,
                PRIMARY KEY(game_id,title_key));
              CREATE INDEX IF NOT EXISTS alias_title ON aliases(title_key);
              CREATE TABLE IF NOT EXISTS images(game_id INTEGER NOT NULL,kind TEXT NOT NULL,
                filename TEXT NOT NULL,source_type TEXT NOT NULL,region TEXT NOT NULL,crc INTEGER NOT NULL,
                priority INTEGER NOT NULL,PRIMARY KEY(game_id,kind,filename));
              CREATE INDEX IF NOT EXISTS image_lookup ON images(game_id,kind,priority);
              CREATE TABLE IF NOT EXISTS local_assets(app_key TEXT NOT NULL,kind TEXT NOT NULL,path TEXT NOT NULL,
                title_key TEXT NOT NULL,sha256 TEXT NOT NULL,md5 TEXT NOT NULL,width INTEGER,height INTEGER,
                bytes INTEGER,source TEXT NOT NULL,PRIMARY KEY(app_key,kind,path));
              CREATE TABLE IF NOT EXISTS pins(app_key TEXT NOT NULL,kind TEXT NOT NULL,path TEXT NOT NULL,
                title_key TEXT NOT NULL,sha256 TEXT NOT NULL,PRIMARY KEY(app_key,kind));
              CREATE TABLE IF NOT EXISTS downloads(url TEXT NOT NULL,kind TEXT NOT NULL,path TEXT NOT NULL,
                sha256 TEXT NOT NULL,raw_sha256 TEXT NOT NULL,raw_md5 TEXT NOT NULL,crc_match INTEGER,
                width INTEGER,height INTEGER,PRIMARY KEY(url,kind));
              CREATE TABLE IF NOT EXISTS failures(url TEXT PRIMARY KEY,retry_after REAL,error TEXT);
              CREATE TABLE IF NOT EXISTS steam_games(title_key TEXT PRIMARY KEY,appid INTEGER,
                matched_name TEXT NOT NULL,refs TEXT NOT NULL,checked REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS custom_sources(title_key TEXT NOT NULL,kind TEXT NOT NULL,url TEXT NOT NULL,
                sha256 TEXT NOT NULL,label TEXT NOT NULL,PRIMARY KEY(title_key,kind,url));
            """)
            columns={row[1] for row in db.execute("PRAGMA table_info(downloads)")}
            if "raw_crc" not in columns:
                db.execute("ALTER TABLE downloads ADD COLUMN raw_crc INTEGER")

    def connect(self):
        db = sqlite3.connect(self.path,timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def meta(self,key,default=""):
        with closing(self.connect()) as db:
            row=db.execute("SELECT value FROM meta WHERE key=?",(key,)).fetchone()
            return row[0] if row else default

    def set_meta(self,key,value):
        with closing(self.connect()) as db,db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",(key,str(value)))

    def stats(self):
        with closing(self.connect()) as db:
            stats=json.loads(self.meta("counts","{}"))
            stats["true_icon_references"]=db.execute("SELECT COUNT(*) FROM images WHERE kind='icon' AND source_type IN ('Icon','Square')").fetchone()[0]
            stats["cover_fallback_references"]=db.execute("SELECT COUNT(*) FROM images WHERE kind='icon' AND source_type='Box - Front'").fetchone()[0]
            stats.update(local_assets=db.execute("SELECT COUNT(*) FROM local_assets").fetchone()[0],
                pins=db.execute("SELECT COUNT(*) FROM pins").fetchone()[0],
                verified_downloads=db.execute("SELECT COUNT(*) FROM downloads").fetchone()[0],
                custom_sources=db.execute("SELECT COUNT(*) FROM custom_sources").fetchone()[0],
                source_sha256=self.meta("source_sha256"), last_success=self.meta("last_success"))
            return stats

    def import_archive(self,archive,minimum_games=1,etag="",modified=""):
        archive=Path(archive)
        if archive.stat().st_size>MAX_ARCHIVE:
            raise ValueError("Archive exceeds limit")
        sha=file_digest(archive)
        if sha==self.meta("source_sha256"):
            self.set_meta("last_success",time.time())
            return self.stats()
        with self._lock,closing(self.connect()) as db,db:
            db.execute("DELETE FROM games")
            db.execute("DELETE FROM aliases")
            db.execute("DELETE FROM images")
            batches={"Game":[],"GameAlternateName":[],"GameImage":[]}
            sql={"Game":"INSERT OR REPLACE INTO games VALUES (?,?,?,?,?,?)",
                 "GameAlternateName":"INSERT OR IGNORE INTO aliases VALUES (?,?)",
                 "GameImage":"INSERT OR IGNORE INTO images VALUES (?,?,?,?,?,?,?)"}
            for tag,item in _records(archive):
                ident=int(item.get("DatabaseID") or 0)
                if ident<=0:
                    continue
                if tag=="Game":
                    title=item.get("Name","").strip(); platform=item.get("Platform","").strip()
                    if not title or not platform:
                        continue
                    row=(ident,title,title_key(title),platform,platform_key(platform),
                         item.get("ReleaseYear") or item.get("ReleaseDate","")[:4])
                elif tag=="GameAlternateName":
                    name=title_key(item.get("AlternateName"))
                    if not name:continue
                    row=(ident,name)
                else:
                    typ=item.get("Type")
                    filename=item.get("FileName","")
                    if typ not in TYPE_MAP or not FILENAME.fullmatch(filename):
                        continue
                    kind,priority=TYPE_MAP[typ]
                    crc=int(item.get("CRC32") or 0)
                    if not 0<=crc<=0xffffffff:crc=0
                    row=(ident,kind,filename,typ,item.get("Region",""),crc,priority)
                batch=batches[tag]; batch.append(row)
                if len(batch)>=4000:
                    db.executemany(sql[tag],batch);batch.clear()
            for tag,batch in batches.items():
                if batch:db.executemany(sql[tag],batch)
            db.execute("DELETE FROM images WHERE NOT EXISTS (SELECT 1 FROM games WHERE id=images.game_id)")
            db.execute("DELETE FROM aliases WHERE NOT EXISTS (SELECT 1 FROM games WHERE id=aliases.game_id)")
            games=db.execute("SELECT COUNT(*) FROM games").fetchone()[0]
            prev=json.loads(self.meta("counts","{}")).get("games",0)
            if games < max(minimum_games,int(prev*.9)):
                raise ValueError("Incomplete metadata snapshot")
            counts={"games":games,"platforms":db.execute("SELECT COUNT(DISTINCT platform) FROM games").fetchone()[0],
                    "aliases":db.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]}
            for row in db.execute("SELECT kind,COUNT(*),COUNT(DISTINCT game_id) FROM images GROUP BY kind"):
                counts[row[0]+"_references"]=row[1]
                counts[row[0]+"_games"]=row[2]
            counts["media_references"]=sum(counts.get(k+"_references",0) for k in KINDS)
            if not all(counts.get(k+"_references",0)>0 for k in KINDS):
                raise ValueError("Snapshot missing an artwork category")
            now=str(time.time())
            db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)",[
                ("counts",json.dumps(counts)),("source_sha256",sha),("etag",etag),("modified",modified),
                ("last_success",now),("last_attempt",now),("last_error",""),("enabled","1")])
        return self.stats()

    def refresh(self,force=False):
        now=time.time()
        if not force and (self.meta("enabled")!="1" or
                now-float(self.meta("last_success","0"))<WEEK or
                now-float(self.meta("last_attempt","0"))<RETRY):
            return self.stats()
        self.set_meta("last_attempt",now)
        headers={}
        if self.meta("etag"):headers["If-None-Match"]=self.meta("etag")
        if self.meta("modified"):headers["If-Modified-Since"]=self.meta("modified")
        fd,temporary=tempfile.mkstemp(prefix="metadata-",suffix=".zip",dir=self.root)
        os.close(fd)
        try:
            try:
                response=_request(SOURCE,{"gamesdb.launchbox-app.com"},headers,timeout=25)
            except urllib.error.HTTPError as error:
                if error.code==304:
                    self.set_meta("last_success",time.time());self.set_meta("last_error","")
                    return self.stats()
                raise
            with response,open(temporary,"wb") as f:
                length=int(response.headers.get("Content-Length","0") or "0")
                if length>MAX_ARCHIVE:raise ValueError("Metadata archive too large")
                n=0; deadline=time.monotonic()+900
                while True:
                    if time.monotonic()>deadline:raise TimeoutError("Metadata download deadline")
                    block=response.read(256*1024)
                    if not block:break
                    n+=len(block)
                    if n>MAX_ARCHIVE:raise ValueError("Metadata archive too large")
                    f.write(block)
                if length and n!=length:raise IOError("Incomplete archive")
                etag=response.headers.get("ETag","");modified=response.headers.get("Last-Modified","")
            return self.import_archive(temporary,minimum_games=10000,etag=etag,modified=modified)
        except Exception as exc:
            self.set_meta("last_error",f"{type(exc).__name__}: {exc}"[:500])
            raise
        finally:
            if os.path.exists(temporary):os.remove(temporary)

    def matches(self,title):
        keys=list(dict.fromkeys((title_key(title),alias_key(title))))
        placeholders=",".join("?" for _ in keys)
        with closing(self.connect()) as db:
            rows=db.execute(f"""SELECT DISTINCT * FROM games WHERE title_key IN ({placeholders})
                OR id IN (SELECT game_id FROM aliases WHERE title_key IN ({placeholders}))
                ORDER BY title,platform,year,id LIMIT 80""",keys+keys).fetchall()
        return [dict(row) for row in rows]

    def match(self,app):
        rows=self.matches(app.get("title") or app.get("name"))
        pinned=app.get("artwork_catalog_id")
        if pinned:
            return next((row for row in rows if str(row["id"])==str(pinned)),None)
        platform=platform_key(infer_platform(app))
        if platform:
            same=[row for row in rows if row["platform_key"]==platform]
            if len(same)==1:return same[0]
            if same:return None
            # An explicitly selected platform is never silently changed.
            if app.get("platform") or app.get("artwork_platform"):return None
        return rows[0] if len(rows)==1 else None

    def references(self,game_id,kind,limit=20):
        with closing(self.connect()) as db:
            rows=db.execute("""SELECT * FROM images WHERE game_id=? AND kind=?
              ORDER BY priority,CASE WHEN region='World' THEN 0 WHEN region='' THEN 1
                WHEN region='North America' THEN 2 WHEN region='Europe' THEN 3 ELSE 4 END,filename LIMIT ?""",
              (game_id,kind,limit)).fetchall()
        return [{"url":MEDIA+urllib.parse.quote(row["filename"],safe=""),
                 "source":"LaunchBox / "+row["source_type"]+(" (cover-derived icon)" if row["source_type"]=="Box - Front" else ""),"crc":row["crc"],"kind":kind,
                 "region":row["region"],"game_id":game_id,"derived_cover":row["source_type"]=="Box - Front",
                 "community":True} for row in rows]

    def steam_refs(self,title,force=False):
        key=alias_key(title)
        with closing(self.connect()) as db:
            row=db.execute("SELECT * FROM steam_games WHERE title_key=?",(key,)).fetchone()
        if row and not force and time.time()-row["checked"]<WEEK:
            return json.loads(row["refs"])
        query=urllib.parse.quote(title)
        if key!=title_key(title):query=urllib.parse.quote(key)
        result=json.loads(get_bytes("https://store.steampowered.com/api/storesearch/?term="+query+"&cc=us&l=english",
                                   STEAM_HOSTS,2*1024*1024))
        exact=[i for i in result.get("items",[]) if alias_key(i.get("name"))==key and isinstance(i.get("id"),int)]
        refs={k:[] for k in KINDS}; appid=0; name=""
        if len(exact)==1:
            appid=exact[0]["id"]
            details=json.loads(get_bytes(f"https://store.steampowered.com/api/appdetails?appids={appid}&l=english",STEAM_HOSTS,4*1024*1024))
            entry=details.get(str(appid),{}).get("data") or {}
            if entry.get("type")=="game" and alias_key(entry.get("name"))==key:
                name=entry["name"]
                root=f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/"
                def add(kind,url,label):
                    if trusted_url(url,STEAM_HOSTS):
                        refs[kind].append({"url":url,"source":"Steam publisher / "+label,"kind":kind,"appid":appid,"community":False})
                add("name_logo",root+"logo.png","library logo")
                add("background",root+"library_hero.jpg","library hero")
                add("background",root+"library_hero_2x.jpg","library hero 2x")
                # The store page identifies the official community app icon.
                try:
                    html=get_bytes(f"https://store.steampowered.com/app/{appid}/?l=english",STEAM_HOSTS,5*1024*1024).decode("utf-8","replace")
                    pattern=rf"https://[^\s\"<>]+/community_assets/images/apps/{appid}/[a-fA-F0-9]{{40}}\.(?:jpg|png)"
                    match=re.search(pattern,html)
                    if match:add("icon",match.group(0),"application icon")
                except Exception:
                    pass
        with closing(self.connect()) as db,db:
            db.execute("INSERT OR REPLACE INTO steam_games VALUES (?,?,?,?,?)",
                       (key,appid,name,json.dumps(refs),time.time()))
        return refs

    def import_sources(self,manifest):
        if not isinstance(manifest,dict) or manifest.get("schema")!=1 or not isinstance(manifest.get("sources"),list):
            raise ValueError("Expected artwork manifest schema 1")
        if not 1<=len(manifest["sources"])<=10000:raise ValueError("Invalid source count")
        rows=[]
        for item in manifest["sources"]:
            title=str(item.get("game","")).strip();kind=item.get("kind");url=item.get("url")
            sha=str(item.get("sha256",""));label=str(item.get("source","")).strip()
            if not title or kind not in KINDS or not trusted_url(url,MEDIA_HOSTS) or not re.fullmatch(r"[a-f0-9]{64}",sha) or not label:
                raise ValueError("Invalid artwork manifest record")
            rows.append((title_key(title),kind,url,sha,label))
        with closing(self.connect()) as db,db:
            db.executemany("INSERT OR REPLACE INTO custom_sources VALUES (?,?,?,?,?)",rows)

    def custom_refs(self,title,kind):
        with closing(self.connect()) as db:
            rows=db.execute("SELECT * FROM custom_sources WHERE title_key=? AND kind=?",(title_key(title),kind)).fetchall()
        return [{"url":r["url"],"kind":kind,"source":r["label"],"sha256":r["sha256"],"community":False} for r in rows]

    def local_record(self,app,kind,path,pin=False,source="local library"):
        info=image_info(path)
        if not info:return None
        title=title_key(app.get("title") or app.get("name"))
        identity=app_key(app); path=str(Path(path).resolve())
        provenance = (app.get("artwork_catalog_assets") or {}).get(kind) or {}
        if source=="local library" and provenance.get("sha256")==info["sha256"]:
            source=str(provenance.get("source") or source)
        with closing(self.connect()) as db,db:
            db.execute("INSERT OR REPLACE INTO local_assets VALUES (?,?,?,?,?,?,?,?,?,?)",
                (identity,kind,path,title,info["sha256"],info["md5"],info["width"],info["height"],info["bytes"],source))
            if pin:
                db.execute("INSERT OR REPLACE INTO pins VALUES (?,?,?,?,?)",(identity,kind,path,title,info["sha256"]))
        return {"path":path,**info,"source":source}

    def recover(self,app,kind,cache_dir):
        title=title_key(app.get("title") or app.get("name"))
        identity=app_key(app)
        current=str(app.get(kind) or "")
        if current:
            info=self.local_record(app,kind,current,pin=True)
            if info:return info
        rejects=set(app.get(kind+"_rejected_hashes") or ())
        with closing(self.connect()) as db:
            pin=db.execute("SELECT * FROM pins WHERE app_key=? AND kind=?",(identity,kind)).fetchone()
            known=db.execute("SELECT * FROM local_assets WHERE app_key=? AND kind=? AND title_key=?",(identity,kind,title)).fetchall()
        if pin and pin["title_key"]==title:
            info=image_info(pin["path"])
            if info and info["sha256"]==pin["sha256"] and info["md5"] not in rejects:
                return {"path":pin["path"],**info,"source":"saved pin"}
        candidates=set(row["path"] for row in known)
        suffix={"icon":"_icon.png","name_logo":"_logo.png","background":"_16x9.jpg"}[kind]
        expected=legacy_key(app)+suffix
        folder=Path(cache_dir)
        if folder.is_dir():
            for path in folder.glob("*"+expected):
                if path.name==expected or path.name.endswith("_"+expected):
                    candidates.add(str(path))
            # The saved path may be the title-prefixed name from before
            # migration, even when the executable was changed later.
            basename=Path(current).name if current else ""
            match=re.search(r"([0-9a-f]{10})"+re.escape(suffix)+r"$",basename,re.I)
            if match:
                for path in folder.glob("*"+match.group(0)):
                    candidates.add(str(path))
        unique={}
        for path in sorted(candidates):
            info=image_info(path,kind,strict=True)
            if not info or info["md5"] in rejects:continue
            try:
                sidecar=Path(path+".meta.json")
                if not sidecar.exists() and app.get("_artwork_shared_entry") and not current:
                    continue
                if sidecar.exists():
                    meta=json.loads(sidecar.read_bytes())
                    if meta.get("title") and title_key(meta["title"])!=title and alias_key(meta["title"])!=alias_key(app.get("title")):
                        continue
                    if meta.get("raw_md5") in rejects:continue
            except (OSError,ValueError,TypeError):
                continue
            unique.setdefault(info["sha256"],path)
        if len(unique)!=1:return None
        return self.local_record(app,kind,next(iter(unique.values())),pin=False,source="recovered local cache")

    def prepare(self,ref,kind,rejected=(),force=False,allow_crc_mismatch=False):
        url=ref["url"]; rejected=set(rejected or ())
        with self._lock:
            with closing(self.connect()) as db:
                row=db.execute("SELECT * FROM downloads WHERE url=? AND kind=?",(url,kind)).fetchone()
                failure=db.execute("SELECT * FROM failures WHERE url=?",(url,)).fetchone()
            if row:
                info=image_info(row["path"],kind,strict=True)
                if info and info["sha256"]==row["sha256"]:
                    if row["raw_md5"] in rejected or info["md5"] in rejected:raise ValueError("Rejected artwork")
                    if ref.get("sha256") and row["raw_sha256"]!=ref["sha256"]:raise ValueError("Expected source hash changed")
                    actual_crc_match = int(row["raw_crc"]==ref["crc"]) if ref.get("crc") else None
                    if actual_crc_match==0 and not allow_crc_mismatch:raise ValueError("Source CRC differs from catalog")
                    return {**dict(row),**info,"crc_match":actual_crc_match,"source":ref["source"],"region":ref.get("region","")}
            if failure and failure["retry_after"]>time.time() and not force:
                raise RuntimeError("Artwork source is temporarily unavailable")
            try:
                raw=get_bytes(url)
                raw_sha=hashlib.sha256(raw).hexdigest();raw_md5=hashlib.md5(raw).hexdigest()
                if raw_md5 in rejected:raise ValueError("Rejected artwork")
                if ref.get("sha256") and raw_sha!=ref["sha256"]:raise ValueError("Source SHA-256 mismatch")
                expected=ref.get("crc",0)
                raw_crc=zlib.crc32(raw)&0xffffffff
                crc_match=int(raw_crc==expected) if expected else None
                if crc_match==0 and not allow_crc_mismatch:raise ValueError("Source CRC differs from catalog")
                data,ext,(w,h)=encode_image(raw,kind,ref.get("derived_cover",False))
                sha=hashlib.sha256(data).hexdigest()
                if hashlib.md5(data).hexdigest() in rejected:raise ValueError("Rejected artwork")
                dest=self.root/"cache"/(sha+ext)
                if not dest.is_file() or file_digest(dest)!=sha:atomic_write(dest,data)
                metadata={"url":url,"kind":kind,"path":str(dest),"sha256":sha,"raw_sha256":raw_sha,
                         "raw_md5":raw_md5,"crc_match":crc_match,"width":w,"height":h,"raw_crc":raw_crc}
                with closing(self.connect()) as db,db:
                    db.execute("INSERT OR REPLACE INTO downloads(url,kind,path,sha256,raw_sha256,raw_md5,crc_match,width,height,raw_crc) VALUES (?,?,?,?,?,?,?,?,?,?)",tuple(metadata.values()))
                    db.execute("DELETE FROM failures WHERE url=?",(url,))
                return {**metadata,"source":ref["source"],"region":ref.get("region","")}
            except Exception as exc:
                with closing(self.connect()) as db,db:
                    db.execute("INSERT OR REPLACE INTO failures VALUES (?,?,?)",(url,time.time()+RETRY,str(exc)[:300]))
                raise

    def candidates(self,app,kind,manual=False):
        title=str(app.get("title") or app.get("name") or "")
        out=self.custom_refs(title,kind)
        game=self.match(app)
        if game:out.extend(self.references(game["id"],kind,limit=20))
        # Prefer publisher assets for Windows, but don't apply them to an
        # explicitly different console edition. Lookup only on a worker.
        if platform_key(infer_platform(app))=="windows":
            try:
                official=self.steam_refs(title).get(kind,[])
                out=self.custom_refs(title,kind)+official+([r for r in out if r not in self.custom_refs(title,kind)])
            except Exception:
                pass
        seen=set(); result=[]
        for ref in out:
            if ref["url"] in seen:continue
            seen.add(ref["url"]); result.append(ref)
        return result

    def native_icon(self,app,rejected=()):
        exe=str(app.get("exe") or "")
        if platform_key(infer_platform(app))!="windows" or app.get("emulator") or Path(exe).suffix.lower()!=".exe":
            return None
        raw=extract_executable_icon(exe)
        if not raw:return None
        try:
            # Some executables carry a rectangular native icon; pad it rather than crop.
            image=_open_image(raw)
            try:
                pad=not .80<=image.width/image.height<=1.25
            finally:image.close()
            data,ext,(w,h)=encode_image(raw,"icon",derived_cover=pad)
            raw_md5=hashlib.md5(raw).hexdigest()
            if raw_md5 in rejected or hashlib.md5(data).hexdigest() in rejected:return None
            sha=hashlib.sha256(data).hexdigest()
            dest=self.root/"cache"/(sha+ext)
            if not dest.is_file() or file_digest(dest)!=sha:atomic_write(dest,data)
            return {"path":str(dest),"source":"Native executable icon","sha256":sha,
                    "raw_sha256":hashlib.sha256(raw).hexdigest(),"raw_md5":raw_md5,"width":w,"height":h}
        except (OSError,ValueError):
            return None

    def find(self,app,kind,cache_dir,manual=False,limit=4):
        if not manual:
            local=self.recover(app,kind,cache_dir)
            if local:return [local]
        rejects=app.get(kind+"_rejected_hashes") or ()
        found=[];errors=[]
        if kind=="icon":
            native=self.native_icon(app,rejects)
            if native:
                if not manual:return [native]
                found.append(native)
        refs=self.candidates(app,kind,manual=manual)
        for ref in refs[:max(limit*3,6)]:
            if len(found)>=(limit if manual else 1):break
            try:
                found.append(self.prepare(ref,kind,rejects,force=manual,allow_crc_mismatch=manual))
                if len(found)>=(limit if manual else 1):break
            except Exception as exc:
                errors.append(str(exc))
        return found
