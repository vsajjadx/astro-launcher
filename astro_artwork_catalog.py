"""Offline-first artwork catalog; no image-search requests from paint/selection code."""
from __future__ import annotations

from contextlib import closing
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import threading
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from PIL import Image, ImageOps
from astro_music_catalog import atomic_write, fetch_bytes, https_url, title_key as music_title_key

KINDS = ("icon", "name_logo", "background")
SUFFIX = {"icon": "_icon.png", "name_logo": "_logo.png", "background": "_16x9.jpg"}
MAX_IMAGE = 32 * 1024 * 1024
MAX_PIXELS = 32_000_000
UPDATE = 7 * 86400
RETRY = 6 * 3600
STEAM_ROOT = "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/"
ALIASES = {
    "gta vi": "grand theft auto vi",
    "gta 6": "grand theft auto vi",
    "hellblade2": "senua s saga hellblade ii",
    "the order 1886": "the order 1886",
    "euro trucks 2": "euro truck simulator 2",
    "thesinkingcity2": "the sinking city 2",
}
OFFICIAL_HOSTS = ("steamstatic.com", "steamusercontent.com", "images.igdb.com",
                  "steamgriddb.com", "assets.2k.com", "4kwallpapers.com",
                  "playstation.com", "playstation.net", "pbz.s-game.com")

# Publisher's English wordmark, referenced by the official site's PBZ Logo
# image. Steam's legacy unversioned logo URLs returned 404 for this title.
PUBLISHER_SOURCES = {
    ("phantom blade zero", "name_logo"): (
        "https://pbz.s-game.com/assets/icons/logo-en.svg",
        "https://pbz.s-game.com/en-US/",
        "4f2157da4ae14d4bd270177968d67381cb4f8b37778cef1e828a9b40ed480141"),
}


def title_key(title):
    s = str(title or "").translate(str.maketrans("", "", "™®©"))
    s = unicodedata.normalize("NFKC", s).casefold()
    s = " ".join("".join(c if c.isalnum() else " " for c in s).split())
    return ALIASES.get(s, s)


def game_title(app):
    return str(app.get("title") or app.get("name") or "").strip()


def identity(app):
    basis = str(app.get("exe") or app.get("folder") or game_title(app))
    return hashlib.sha256(basis.encode("utf-8", "ignore")).hexdigest()


def legacy_identity(app):
    return hashlib.md5(str(app.get("exe") or app.get("folder") or app.get("title") or "").encode("utf-8", "ignore")).hexdigest()[:10]


def public_url(url):
    if not https_url(url):
        return False
    host = urllib.parse.urlsplit(url).hostname.lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return "." in host and not host.endswith((".local", ".localhost", ".internal"))


def provider_url(url):
    if not public_url(url):
        return False
    host = urllib.parse.urlsplit(url).hostname.lower().rstrip(".")
    return any(host == x or host.endswith("." + x) for x in OFFICIAL_HOSTS)


def decode_svg(raw):
    # Rasterize simple, self-contained SVGs only; no external resources or scripts.
    if len(raw) > 2 * 1024 * 1024 or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("Unsafe SVG")
    tree = ET.fromstring(raw)
    if tree.tag.split("}")[-1].lower() != "svg":
        raise ValueError("Not SVG")
    for node in tree.iter():
        if node.tag.split("}")[-1].lower() in ("script", "foreignobject", "image", "iframe"):
            raise ValueError("External SVG content is not supported")
        for key, value in node.attrib.items():
            if key.split("}")[-1].lower().startswith("on"):
                raise ValueError("SVG event handlers are not supported")
            if key.split("}")[-1].lower() == "href" and not value.startswith("#"):
                raise ValueError("External SVG reference")
            if re.search(r"url\(\s*['\"]?(?!#)", value, re.I):
                # allow internal paint-server references
                if any(not v.strip(" '\"").startswith("#") for v in re.findall(r"url\((.*?)\)", value, re.I)):
                    raise ValueError("External SVG URL")
        if node.tag.split("}")[-1].lower() == "style" and node.text and ("@import" in node.text.lower() or any(not v.strip(" '\"").startswith("#") for v in re.findall(r"url\((.*?)\)", node.text, re.I))):
            raise ValueError("External SVG style")
    # QtSvg does not resolve CSS custom-property fallbacks or percentage
    # root dimensions consistently. Use the SVG's own explicit default
    # colour and viewBox, not a guessed recolour or a substitute logo.
    for node in tree.iter():
        for attr in ("fill", "stroke", "stop-color"):
            value = node.get(attr, "")
            match = re.fullmatch(r"var\(--[\w-]+,\s*([#a-zA-Z0-9]+)\s*\)", value)
            if match:
                node.set(attr, match.group(1))
    if tree.get("width","").endswith("%") or tree.get("height","").endswith("%"):
        view = re.split(r"[ ,]+",tree.get("viewBox","").strip())
        if len(view)!=4:
            raise ValueError("Percentage SVG size without viewBox")
        width,height=float(view[2]),float(view[3])
        if not 0<width<=8192 or not 0<height<=8192:
            raise ValueError("SVG viewBox out of bounds")
        scale=min(2.0,2048/max(width,height))
        tree.set("width",str(max(1,round(width*scale))))
        tree.set("height",str(max(1,round(height*scale))))
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    raw=ET.tostring(tree,encoding="utf-8")
    from PyQt6.QtCore import QByteArray, QBuffer, QIODevice
    from PyQt6.QtGui import QImage, QPainter
    from PyQt6.QtSvg import QSvgRenderer
    renderer = QSvgRenderer(QByteArray(raw))
    size = renderer.defaultSize()
    if not renderer.isValid() or size.width() <= 0 or size.height() <= 0:
        raise ValueError("Invalid SVG")
    scale = min(1.0, 2048 / max(size.width(), size.height()))
    img = QImage(max(1, int(size.width()*scale)), max(1, int(size.height()*scale)), QImage.Format.Format_ARGB32)
    img.fill(0)
    painter = QPainter(img)
    try:
        renderer.render(painter)
    finally:
        painter.end()
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not img.save(buf, "PNG"):
        raise ValueError("SVG conversion failed")
    return bytes(buf.data())


def decode_image(raw, kind, strict=True):
    if kind not in KINDS or not raw or len(raw) > MAX_IMAGE:
        raise ValueError("Invalid image kind or size")
    if raw.lstrip().startswith((b"<svg", b"<?xml")):
        raw = decode_svg(raw)
    with Image.open(io.BytesIO(raw)) as probe:
        w,h=probe.size
        if w<=0 or h<=0 or w*h>MAX_PIXELS or max(w,h)>8192:
            raise ValueError("Image dimensions exceed limits")
        probe.verify()
    with Image.open(io.BytesIO(raw)) as im:
        w, h = im.size
        if w <= 0 or h <= 0 or w*h > MAX_PIXELS or max(w,h)>8192:
            raise ValueError("Image dimensions exceed limits")
        if getattr(im, "is_animated", False):
            raise ValueError("Animated artwork is not supported")
        im.load()  # reject truncated files
        img = ImageOps.exif_transpose(im).convert("RGBA")
    w,h = img.size
    alpha = img.getchannel("A")
    amin,amax=alpha.getextrema()
    if amax == 0:
        raise ValueError("Empty transparent image")
    if strict:
        if kind == "name_logo" and (w < 160 or h < 30 or amin == 255 or not alpha.getbbox()):
            raise ValueError("Name logo requires visible content and transparency")
        if kind == "icon" and (min(w,h)<64 or not .50 <= w/h <= 1.65):
            raise ValueError("Expected a square icon or portrait cover")
        if kind == "background" and (w<800 or h<450 or not 1.30<=w/h<=3.60):
            raise ValueError("Expected wide background art")
    return img


def inspect_file(path, kind, strict=True):
    p=Path(path)
    if not p.is_file() or not 0<p.stat().st_size<=MAX_IMAGE:
        raise ValueError("Missing or oversized artwork")
    raw=p.read_bytes()
    try:
        img=decode_image(raw,kind,strict)
    except (OSError,SyntaxError,Image.DecompressionBombError) as exc:
        raise ValueError("Unreadable artwork") from exc
    return (img.width,img.height,hashlib.sha256(raw).hexdigest(),hashlib.md5(raw).hexdigest())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Unexpected API redirect")


def api_json(url, headers=None, data=None):
    if urllib.parse.urlsplit(url).hostname not in ("store.steampowered.com","www.steamgriddb.com","api.igdb.com"):
        raise ValueError("Unexpected provider API")
    req=urllib.request.Request(url,headers={"User-Agent":"AstroLauncher-Artwork/1.0",**(headers or {})},data=data)
    with urllib.request.build_opener(_NoRedirect()).open(req,timeout=8) as response:
        raw=response.read(4*1024*1024+1)
        if len(raw)>4*1024*1024:
            raise ValueError("Provider response too large")
    return json.loads(raw)


def exact_id(rows, title, field="id"):
    ids={int(r[field]) for r in rows if isinstance(r,dict) and isinstance(r.get(field),int) and r[field]>0
         and title_key(r.get("name"))==title_key(title)}
    return next(iter(ids)) if len(ids)==1 else None


class ArtworkCatalog:
    def __init__(self, directory, cache_dirs, music_database=None):
        self.root=Path(directory)
        self.root.mkdir(parents=True,exist_ok=True)
        self.path=self.root/"artwork-catalog.sqlite3"
        self._db_lock=threading.RLock()
        self.cache_dirs={k:Path(v).resolve() for k,v in cache_dirs.items()}
        self.music_database=Path(music_database) if music_database else None
        with self._db_lock, closing(self.connect()) as db,db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS art(
                game TEXT, kind TEXT, path TEXT, title TEXT, width INTEGER,height INTEGER,
                sha256 TEXT,md5 TEXT,source_md5 TEXT,source_sha256 TEXT,source_url TEXT,provider TEXT,
                size INTEGER,mtime_ns INTEGER,strict INTEGER NOT NULL,PRIMARY KEY(game,kind,path));
            CREATE INDEX IF NOT EXISTS art_title ON art(title,kind);
            CREATE TABLE IF NOT EXISTS provider_ids(
                title TEXT,provider TEXT,ident INTEGER,expires REAL,PRIMARY KEY(title,provider));
            CREATE TABLE IF NOT EXISTS sources(
                title TEXT,kind TEXT,url TEXT,provider TEXT,priority INTEGER,expected TEXT,page TEXT,
                preferred INTEGER DEFAULT 0,PRIMARY KEY(title,kind,url));
            CREATE TABLE IF NOT EXISTS retry(
                key TEXT PRIMARY KEY,expires REAL,reason TEXT);
            """)
    def connect(self):
        db=sqlite3.connect(self.path,timeout=20)
        db.row_factory=sqlite3.Row
        return db

    def stats(self):
        with self._db_lock, closing(self.connect()) as db:
            stats={"files":db.execute("SELECT COUNT(DISTINCT path) FROM art").fetchone()[0],
                "links":db.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
                "provider_ids":db.execute("SELECT COUNT(*) FROM provider_ids WHERE ident>0").fetchone()[0],
                "verified_links":db.execute("SELECT COUNT(DISTINCT source_url) FROM art WHERE source_url<>'' AND source_sha256<>''").fetchone()[0],
                "identities":0}
            for kind in KINDS:
                stats[kind]=db.execute("SELECT COUNT(DISTINCT path) FROM art WHERE kind=?",(kind,)).fetchone()[0]
        if self.music_database and self.music_database.is_file():
            try:
                with closing(sqlite3.connect(self.music_database.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
                    stats["identities"]=db.execute("SELECT COUNT(*) FROM games").fetchone()[0]
            except sqlite3.Error:
                pass
        return stats

    def game_records(self,title):
        if not self.music_database or not self.music_database.is_file():
            return []
        try:
            with closing(sqlite3.connect(self.music_database.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
                keys=list({music_title_key(title),music_title_key(title_key(title))})
                return db.execute("SELECT igdb_id,title FROM games WHERE title_key IN ("+
                    ",".join("?" for _ in keys)+") LIMIT 20",keys).fetchall()
        except sqlite3.Error:
            return []

    def _record(self,app,kind,path,strict=True,source=None):
        p=Path(path).resolve(); st=p.stat()
        game=identity(app);title=title_key(game_title(app))
        with self._db_lock, closing(self.connect()) as db:
            prev=db.execute("SELECT * FROM art WHERE game=? AND kind=? AND path=?",(game,kind,str(p))).fetchone()
            if prev and prev["title"]==title and prev["size"]==st.st_size and prev["mtime_ns"]==st.st_mtime_ns and source is None:
                # A non-strict selected image must still pass stricter recovery checks.
                if not strict or prev["strict"]:
                    return dict(prev)
        w,h,sha,md5=inspect_file(p,kind,strict)
        if p.parent == (self.root/"images").resolve() and p.name != sha+SUFFIX[kind]:
            raise ValueError("Catalog image checksum changed")
        meta=source or {}
        if source is None:
            try:
                side=Path(str(p)+".meta.json")
                if side.is_file() and side.stat().st_size<65536:
                    meta=json.loads(side.read_bytes())
                    if not isinstance(meta,dict):meta={}
            except (OSError,ValueError,TypeError):
                meta={}
        if prev and prev["sha256"]==sha and source is None:
            meta={**dict(prev),**meta}
        row=(game,kind,str(p),title,w,h,sha,md5,str(meta.get("source_md5") or ""),
             str(meta.get("source_sha256") or ""),str(meta.get("source_url") or ""),
             str(meta.get("provider") or ("Legacy cache" if strict else "Existing selection")),
             st.st_size,st.st_mtime_ns,int(strict))
        with self._db_lock, closing(self.connect()) as db,db:
            db.execute("INSERT OR REPLACE INTO art VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",row)
            return dict(db.execute("SELECT * FROM art WHERE game=? AND kind=? AND path=?",(game,kind,str(p))).fetchone())

    def _accepted(self,row,rejected):
        return not any(row.get(k) in rejected for k in ("sha256","md5","source_md5") if row.get(k))

    def local(self,app,kind):
        """Keep explicit selections. Recover only this installation's cache; never a reject backup."""
        current=str(app.get(kind) or "").strip()
        cache=self.cache_dirs[kind]
        candidates=[]
        if current:
            p=Path(current)
            if p.is_absolute():
                candidates.append(p)
            else:
                candidates.extend((cache.parent/p,cache/p.name))
        for p in candidates:
            try:
                if p.is_file() and not p.name.endswith(".reject_backup"):
                    return self._record(app,kind,p,strict=False)
            except (OSError,ValueError):
                pass
        legacy=legacy_identity(app)+SUFFIX[kind]
        candidates=[cache/legacy]+sorted(cache.glob("*_"+legacy))
        rejected=set(app.get(kind+"_rejected_hashes") or ())
        recovered={}
        for p in candidates:
            try:
                if not p.is_file():continue
                side=Path(str(p)+".meta.json")
                if side.is_file():
                    if side.stat().st_size>65536:continue
                    meta=json.loads(side.read_bytes())
                    if not isinstance(meta,dict):continue
                    if meta.get("title") and title_key(meta["title"])!=title_key(game_title(app)):
                        continue
                row=self._record(app,kind,p)
                if self._accepted(row,rejected):
                    recovered.setdefault(row["sha256"],row)
            except (OSError,ValueError,TypeError):
                continue
        if len(recovered)==1:
            return next(iter(recovered.values()))
        # Previously downloaded catalog files retain provenance by game identity.
        known=self.cached(app,kind)
        return known[0] if len(known)==1 else None

    def cached(self,app,kind):
        game=identity(app);title=title_key(game_title(app));rejected=set(app.get(kind+"_rejected_hashes") or ())
        with self._db_lock, closing(self.connect()) as db:
            rows=db.execute("SELECT * FROM art WHERE game=? AND kind=? AND title=? ORDER BY mtime_ns DESC",(game,kind,title)).fetchall()
        found={}
        for row in rows:
            try:
                checked=self._record(app,kind,row["path"])
                if self._accepted(checked,rejected):
                    found.setdefault(checked["sha256"],checked)
            except (OSError,ValueError):
                continue
        return list(found.values())

    def retry_ok(self,key,force=False):
        if force:return True
        with self._db_lock, closing(self.connect()) as db:
            row=db.execute("SELECT expires FROM retry WHERE key=?",(key,)).fetchone()
            return not row or row[0]<=time.time()

    def fail(self,key,error):
        with self._db_lock, closing(self.connect()) as db,db:
            db.execute("INSERT OR REPLACE INTO retry VALUES (?,?,?)",(key,time.time()+RETRY,str(error)[:300]))

    def save_id(self,title,provider,ident,ttl=UPDATE):
        with self._db_lock, closing(self.connect()) as db,db:
            db.execute("INSERT OR REPLACE INTO provider_ids VALUES (?,?,?,?)",(title_key(title),provider,int(ident or 0),time.time()+ttl))

    def get_id(self,title,provider):
        with self._db_lock, closing(self.connect()) as db:
            row=db.execute("SELECT ident,expires FROM provider_ids WHERE title=? AND provider=?",(title_key(title),provider)).fetchone()
            return row[0] if row and row[1]>time.time() else None

    def add_source(self,title,kind,url,provider,priority=100,expected="",page="",preferred=False):
        if kind not in KINDS or not public_url(url) or (expected and not re.fullmatch(r"[a-f0-9]{64}",expected)):
            raise ValueError("Invalid source")
        if provider=="Imported manifest":
            if not expected or not public_url(page):raise ValueError("Manifest requires checksum and source page")
        elif not provider_url(url):
            raise ValueError("Unrecognized artwork provider")
        with self._db_lock, closing(self.connect()) as db,db:
            db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?,?,?,?)",
                (title_key(title),kind,url,provider,int(priority),expected,page,int(bool(preferred))))

    def import_manifest(self,manifest):
        if not isinstance(manifest,dict) or manifest.get("schema")!=1 or not isinstance(manifest.get("artwork"),list) or not 1<=len(manifest["artwork"])<=10000:
            raise ValueError("Expected artwork manifest schema 1")
        rows=[]
        for item in manifest["artwork"]:
            if not isinstance(item,dict) or not title_key(item.get("game")) or item.get("kind") not in KINDS or not public_url(item.get("url")) or not public_url(item.get("source")) or not re.fullmatch(r"[a-f0-9]{64}",str(item.get("sha256",""))):
                raise ValueError("Invalid artwork manifest row")
            rows.append((title_key(item["game"]),item["kind"],item["url"],"Imported manifest",0,item["sha256"],item["source"],int(item.get("preferred") is True)))
        with self._db_lock, closing(self.connect()) as db,db:
            db.executemany("INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?,?,?,?)",rows)

    def sources(self,title,kind):
        with self._db_lock, closing(self.connect()) as db:
            rows=db.execute("SELECT * FROM sources WHERE title=? AND kind=? ORDER BY priority,preferred DESC,url",(title_key(title),kind)).fetchall()
        return [dict(row) for row in rows]

    def _steam(self,title,force=False):
        ident=self.get_id(title,"Steam")
        if ident is not None and not force:return ident
        if not self.retry_ok("steam:"+title_key(title),force):return 0
        try:
            search=api_json("https://store.steampowered.com/api/storesearch/?term="+urllib.parse.quote(title)+"&cc=us&l=english")
            ident=exact_id(search.get("items",[]),title)
            if ident:
                response=api_json(f"https://store.steampowered.com/api/appdetails?appids={ident}&l=english&cc=us")
                details=response.get(str(ident),{}).get("data",{})
                if details.get("type")!="game" or title_key(details.get("name"))!=title_key(title):
                    ident=None
                else:
                    page=f"https://store.steampowered.com/app/{ident}/"
                    base=STEAM_ROOT+str(ident)+"/"
                    for kind,names in {
                        "icon":("library_600x900_2x.jpg","library_600x900.jpg"),
                        "name_logo":("logo_2x.png","logo.png"),
                        "background":("library_hero_2x.jpg","library_hero.jpg")}.items():
                        for i,name in enumerate(names):
                            self.add_source(title,kind,base+name,"Steam publisher library art",20+i,page=page)
                    for i,shot in enumerate(details.get("screenshots",[])[:4]):
                        url=shot.get("path_full","")
                        if provider_url(url):
                            self.add_source(title,"background",url,"Steam publisher screenshot",40+i,page=page)
            self.save_id(title,"Steam",ident,UPDATE if ident else RETRY)
            return ident or 0
        except Exception as exc:
            self.fail("steam:"+title_key(title),type(exc).__name__)
            return 0

    def _sgdb(self,title,kind,key,force=False):
        if not key:return
        retry="sgdb:"+title_key(title)+":"+kind
        if not self.retry_ok(retry,force):return
        headers={"Authorization":"Bearer "+key}
        try:
            ident=self.get_id(title,"SteamGridDB")
            if ident is None or force:
                result=api_json("https://www.steamgriddb.com/api/v2/search/autocomplete/"+urllib.parse.quote(title),headers)
                ident=exact_id(result.get("data",[]),title)
                self.save_id(title,"SteamGridDB",ident,UPDATE if ident else RETRY)
            if not ident:return
            category={"icon":"icons","name_logo":"logos","background":"heroes"}[kind]
            result=api_json(f"https://www.steamgriddb.com/api/v2/{category}/game/{ident}?nsfw=false&humor=false&types=static",headers)
            if not result.get("data"):
                self.fail(retry,"No matching artwork")
            for i,item in enumerate(result.get("data",[])[:8]):
                if item.get("nsfw") or item.get("humor") or not provider_url(item.get("url","")):continue
                self.add_source(title,kind,item["url"],"SteamGridDB community artwork",60+i,page=f"https://www.steamgriddb.com/game/{ident}")
        except Exception as exc:
            self.fail(retry,type(exc).__name__)

    def _igdb(self,title,kind,query,force=False):
        if query is None or kind=="name_logo":return
        retry="igdb:"+title_key(title)+":"+kind
        if not self.retry_ok(retry,force):return
        try:
            records=self.game_records(title)
            ids={r[0] for r in records if title_key(r[1])==title_key(title)}
            if len(ids)==1:
                where=f"where id = {next(iter(ids))};"
            else:
                escaped=title.replace("\\","\\\\").replace('"','\\"')
                where=f'search "{escaped}";'
            rows=query(where+" fields name,cover.image_id,artworks.image_id,artworks.width,artworks.height,screenshots.image_id; limit 10;")
            ident=exact_id(rows,title)
            self.save_id(title,"IGDB",ident,UPDATE if ident else RETRY)
            if not ident:
                self.fail(retry,"No unique exact game match")
                return
            item=next(r for r in rows if r.get("id")==ident)
            if kind=="icon":
                images=[(item.get("cover") or {},"cover_big_2x",50)]
            else:
                images=[(v,"1080p",50+i) for i,v in enumerate(item.get("artworks") or [])]
                images += [(v,"1080p",80+i) for i,v in enumerate((item.get("screenshots") or [])[:4])]
            for info,size,priority in images[:10]:
                iid=info.get("image_id","")
                if re.fullmatch(r"[a-zA-Z0-9_-]+",iid):
                    self.add_source(title,kind,f"https://images.igdb.com/igdb/image/upload/t_{size}/{iid}.jpg","IGDB referenced artwork",priority,page=f"https://www.igdb.com/")
        except Exception as exc:
            self.fail(retry,type(exc).__name__)

    def discover(self,app,kind,overrides=(),sgdb_key="",igdb_query=None,force=False):
        title=game_title(app)
        existing=self.sources(title,kind)
        imported=[s for s in existing if s["provider"]=="Imported manifest"]
        if imported:return imported
        publisher=PUBLISHER_SOURCES.get((title_key(title),kind))
        if publisher and not overrides:
            url,page,expected=publisher
            self.add_source(title,kind,url,"Publisher official wordmark",5,expected=expected,page=page)
            return [s for s in self.sources(title,kind) if s["provider"]=="Publisher official wordmark"]
        if overrides:
            for i,url in enumerate(overrides):
                if provider_url(url):self.add_source(title,kind,url,"Existing approved override",i)
            return [s for s in self.sources(title,kind) if s["provider"]=="Existing approved override"]
        if not existing or force or self.get_id(title,"Steam") is None:
            self._steam(title_key(title),force)
        existing=self.sources(title,kind)
        if not existing or force:
            self._igdb(title,kind,igdb_query,force)
            self._sgdb(title,kind,sgdb_key,force)
        return self.sources(title,kind)

    def _publish(self,app,kind,raw,source):
        original_sha=hashlib.sha256(raw).hexdigest()
        if source.get("expected") and source["expected"]!=original_sha:
            raise ValueError("Artwork source checksum mismatch")
        if hashlib.md5(raw).hexdigest() in set(app.get(kind+"_rejected_hashes") or ()):
            raise ValueError("Previously rejected artwork")
        img=decode_image(raw,kind)
        img.thumbnail((3840,2160) if kind=="background" else (1600,1200),Image.Resampling.LANCZOS)
        out=io.BytesIO()
        if kind=="background":
            img.convert("RGB").save(out,format="JPEG",quality=94)
        else:
            img.save(out,format="PNG")
        encoded=out.getvalue()
        if len(encoded)>MAX_IMAGE:raise ValueError("Decoded artwork too large")
        digest=hashlib.sha256(encoded).hexdigest()
        if digest in set(app.get(kind+"_rejected_hashes") or ()) or hashlib.md5(encoded).hexdigest() in set(app.get(kind+"_rejected_hashes") or ()):
            raise ValueError("Previously rejected artwork")
        path=self.root/"images"/(digest+SUFFIX[kind])
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
            atomic_write(path,encoded)
        meta={"title":game_title(app),"source_url":source.get("url",""),"provider":source.get("provider",""),
              "source_page":source.get("page",""),"source_sha256":original_sha,
              "source_md5":hashlib.md5(raw).hexdigest(),"sha256":digest}
        # Per-game database records keep provenance even when image bytes are identical.
        return self._record(app,kind,path,source=meta)

    def fetch(self,app,kind,source,force=False):
        url=source["url"]
        key="asset:"+title_key(game_title(app))+":"+kind+":"+url
        with self._db_lock, closing(self.connect()) as db:
            rows=db.execute("SELECT * FROM art WHERE game=? AND kind=? AND source_url=? AND title=?",(identity(app),kind,url,title_key(game_title(app)))).fetchall()
        for row in rows:
            try:
                checked=self._record(app,kind,row["path"])
                if (checked["sha256"]==row["sha256"] and
                    (not source.get("expected") or checked["source_sha256"]==source["expected"]) and
                    self._accepted(checked,set(app.get(kind+"_rejected_hashes") or ()))):
                    return checked
            except (OSError,ValueError):pass
        if not self.retry_ok(key,force):return None
        try:
            if source["provider"]=="Imported manifest":
                host=urllib.parse.urlsplit(url).hostname
                check=lambda u:public_url(u) and urllib.parse.urlsplit(u).hostname==host
            else:
                check=provider_url
            raw=fetch_bytes(url,MAX_IMAGE,timeout=8,deadline_seconds=25,check=check)
            return self._publish(app,kind,raw,source)
        except Exception as exc:
            self.fail(key,type(exc).__name__+": "+str(exc)[:180])
            return None

    def local_game_art(self,app,kind):
        # Only known game-directory layouts. Never scan arbitrary drives.
        if kind=="name_logo":return None
        exe=Path(str(app.get("exe") or ""))
        if not exe.is_absolute():return None
        root=exe if exe.is_dir() else exe.parent
        for parent in (root,root.parent):
            for filename in (("icon0.png",) if kind=="icon" else ("pic1.png","pic0.png")):
                p=parent/"sce_sys"/filename
                try:
                    if p.is_file() and p.stat().st_size<=MAX_IMAGE:
                        return self._publish(app,kind,p.read_bytes(),{"provider":"Installed console artwork","url":"","page":str(p)})
                except (OSError,ValueError):pass
        return None

    def prepare(self,app,kind,overrides=(),sgdb_key="",igdb_query=None,native_icon=None,
                manual=False,refresh=False,allow_network=True):
        existing=self.local(app,kind)
        if existing and not manual:return [existing]
        found={r["sha256"]:r for r in self.cached(app,kind)}
        if existing:found[existing["sha256"]]=existing
        if found and not refresh:
            return list(found.values()) if manual or len(found)==1 else []
        if not existing and not overrides:
            console=self.local_game_art(app,kind)
            if console:
                found[console["sha256"]]=console
                if not manual:return [console]
        if not allow_network:
            return list(found.values()) if manual or len(found)==1 else []
        title=game_title(app)
        sources=self.discover(app,kind,overrides,sgdb_key,igdb_query,force=refresh)
        imported=bool(sources) and all(s["provider"]=="Imported manifest" for s in sources)
        # Multiple releases may have the same title (remakes, different years).
        # Without a verified source selection, show candidates only on request.
        if not manual and not imported and not overrides and (title_key(title),kind) not in PUBLISHER_SOURCES and len({r[0] for r in self.game_records(title)})>1:
            sources=[]
        if not manual and imported:
            preferred=[s for s in sources if s["preferred"]]
            if len(preferred)==1:sources=preferred
            elif len(sources)!=1:return []
        attempted=set()
        def try_sources(rows):
            for source in rows[:(6 if manual else 4)]:
                if len(found)>=(4 if manual else 1):break
                if source["url"] in attempted:continue
                attempted.add(source["url"])
                row=self.fetch(app,kind,source,force=refresh)
                if row:found.setdefault(row["sha256"],row)
        try_sources(sources)
        if not found and sources and not imported and not overrides and not all(s["provider"].startswith("SteamGridDB") for s in sources):
            self._igdb(title,kind,igdb_query,refresh)
            self._sgdb(title,kind,sgdb_key,refresh)
            try_sources([s for s in self.sources(title,kind) if s["url"] not in attempted])
        if not found and native_icon is not None and kind=="icon" and not overrides and not imported:
            try:
                raw=native_icon(app)
                if raw:
                    row=self._publish(app,kind,raw,{"provider":"Embedded executable icon","url":"","page":""})
                    found[row["sha256"]]=row
            except (OSError,ValueError):
                pass
        return list(found.values()) if manual or len(found)==1 else []

    def refresh_library_links(self, apps, override_fn, sgdb_key="", igdb_query=None, cancelled=lambda:False, limit=8):
        """Refresh only stale installed-title metadata, not 300k remote image sets."""
        done=0
        for app in apps:
            if cancelled() or done>=limit:
                break
            title=game_title(app)
            if not title:
                continue
            if (self.get_id(title,"Steam") is not None
                or not self.retry_ok("steam:"+title_key(title))):
                continue
            for kind in KINDS:
                if cancelled():break
                self.discover(app,kind,override_fn(title,kind),sgdb_key,igdb_query)
            done+=1
        return done

    def forget_missing(self):
        # Remove stale metadata only. Never delete or overwrite a user's image.
        with self._db_lock, closing(self.connect()) as db,db:
            rows=db.execute("SELECT game,kind,path FROM art").fetchall()
            db.executemany("DELETE FROM art WHERE game=? AND kind=? AND path=?",
                           [(r["game"],r["kind"],r["path"]) for r in rows if not Path(r["path"]).is_file()])

    def selected_source(self,app,kind,row):
        # Persist an explicit choice without modifying its original cached bytes.
        checked=self._record(app,kind,row["path"],strict=False)
        if checked["sha256"]!=row["sha256"]:
            raise ValueError("Artwork changed since the preview")
        return checked
