import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw
from astro_artwork_catalog import ArtworkCatalog, KINDS, SUFFIX, legacy_identity, title_key, exact_id, decode_image


def image(kind, color=(200, 150, 100, 255), opaque=False):
    size={"icon":(256,256),"name_logo":(640,240),"background":(1280,720)}[kind]
    img=Image.new("RGBA",size,color if opaque or kind!="name_logo" else (0,0,0,0))
    if kind=="name_logo" and not opaque:
        ImageDraw.Draw(img).rectangle((20,30,600,200),fill=color)
    out=io.BytesIO();img.save(out,"PNG")
    return out.getvalue()


class ArtworkTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.dirs={k:self.root/k for k in KINDS}
        for path in self.dirs.values():path.mkdir()
        self.catalog=ArtworkCatalog(self.root/"db",self.dirs)
        self.app={"title":"Example II","exe":str(self.root/"game.exe")}
    def put(self,kind,raw=None,prefix=""):
        path=self.dirs[kind]/(prefix+legacy_identity(self.app)+SUFFIX[kind])
        path.write_bytes(raw or image(kind));return path
    def manifest(self,kind,raw,url="https://example.org/art.png",preferred=False):
        return {"game":self.app["title"],"kind":kind,"url":url,"source":"https://example.org/game",
                "sha256":hashlib.sha256(raw).hexdigest(),"preferred":preferred}

    def test_exact_editions(self):
        self.assertNotEqual(title_key("Example II"),title_key("Example III"))
        self.assertNotEqual(title_key("Example"),title_key("Example Remastered"))
        self.assertEqual(title_key("Need for Speed™ Rivals"),"need for speed rivals")
        self.assertIsNone(exact_id([{"name":"Example III","id":3}],"Example II"))
        self.assertIsNone(exact_id([{"name":"Example II","id":1},{"name":"Example II","id":2}],"Example II"))
    def test_three_legacy_assets_offline(self):
        for kind in KINDS:
            path=self.put(kind,prefix="old-title_")
            with patch("astro_artwork_catalog.api_json",side_effect=AssertionError("network")),patch("astro_artwork_catalog.fetch_bytes",side_effect=AssertionError("network")):
                row=self.catalog.prepare(self.app,kind)[0]
            self.assertEqual(Path(row["path"]),path.resolve())
        self.assertEqual(self.catalog.stats()["files"],3)
    def test_preserve_manual_and_repair_relative(self):
        selected=self.root/"custom.png";selected.write_bytes(image("name_logo",opaque=True))
        self.app["name_logo"]=str(selected)
        self.put("name_logo")
        self.assertEqual(self.catalog.local(self.app,"name_logo")["path"],str(selected.resolve()))
        path=self.put("icon")
        self.app["icon"]=str(Path("icon")/path.name)
        self.assertEqual(self.catalog.local(self.app,"icon")["path"],str(path.resolve()))
    def test_reject_corrupt_and_wrong_title_cache(self):
        path=self.put("name_logo",image("name_logo")[:90])
        self.assertIsNone(self.catalog.local(self.app,"name_logo"))
        path.write_bytes(image("name_logo"))
        Path(str(path)+".meta.json").write_text(json.dumps({"title":"Example III"}))
        self.assertIsNone(self.catalog.local(self.app,"name_logo"))
        Path(str(path)+".meta.json").unlink()
        self.app["name_logo_rejected_hashes"]=[hashlib.md5(path.read_bytes()).hexdigest()]
        self.assertIsNone(self.catalog.local(self.app,"name_logo"))
    def test_validation(self):
        self.assertEqual(decode_image(image("background"),"background").size,(1280,720))
        with self.assertRaises(ValueError):decode_image(image("name_logo",opaque=True),"name_logo")
        with self.assertRaises(ValueError):decode_image(image("icon"),"background")
        with self.assertRaises(ValueError):
            decode_image(b'<svg xmlns="http://www.w3.org/2000/svg" width="640" height="240"><image href="https://example.org/a.png"/></svg>',"name_logo")
    def test_svg_color_fallback(self):
        svg=b'<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%" viewBox="0 0 640 240"><rect x="20" y="30" width="600" height="180" fill="var(--logo, white)"/></svg>'
        img=decode_image(svg,"name_logo")
        self.assertEqual(img.getchannel("A").getextrema(),(0,255))
        self.assertEqual(img.getpixel((100,100)),(255,255,255,255))
    def test_import_checksum_cache_and_retry(self):
        data=image("name_logo")
        self.catalog.import_manifest({"schema":1,"artwork":[self.manifest("name_logo",data)]})
        with patch("astro_artwork_catalog.fetch_bytes",return_value=data):
            row=self.catalog.prepare(self.app,"name_logo")[0]
        self.assertEqual(row["source_sha256"],hashlib.sha256(data).hexdigest())
        with patch("astro_artwork_catalog.fetch_bytes",side_effect=AssertionError("network")):
            self.assertEqual(self.catalog.prepare(self.app,"name_logo")[0]["path"],row["path"])
        Path(row["path"]).write_bytes(image("name_logo",(1,2,3,255)))
        self.assertIsNone(self.catalog.local(self.app,"name_logo"))
        source=self.catalog.sources(self.app["title"],"name_logo")[0]
        with patch("astro_artwork_catalog.fetch_bytes",return_value=b"not the expected bytes"):
            self.assertIsNone(self.catalog.fetch(self.app,"name_logo",source))
        with patch("astro_artwork_catalog.fetch_bytes",side_effect=AssertionError("retry too soon")):
            self.assertIsNone(self.catalog.fetch(self.app,"name_logo",source))
    def test_ambiguous_manifest_requires_choice(self):
        a,b=image("icon"),image("icon",(1,2,3,255))
        self.catalog.import_manifest({"schema":1,"artwork":[self.manifest("icon",a),self.manifest("icon",b,"https://example.org/other.png")]})
        with patch("astro_artwork_catalog.fetch_bytes",side_effect=AssertionError("ambiguous")):
            self.assertEqual(self.catalog.prepare(self.app,"icon"),[])
    def test_steam_identity_and_all_three_roles(self):
        def api(url,*args,**kwargs):
            if "storesearch" in url:return {"items":[{"name":"Example III","id":30},{"name":"Example II","id":20}]}
            return {"20":{"data":{"type":"game","name":"Example II","screenshots":[]}}}
        with patch("astro_artwork_catalog.api_json",side_effect=api) as mocked:
            for kind in KINDS:
                with patch("astro_artwork_catalog.fetch_bytes",return_value=image(kind)):
                    result=self.catalog.prepare(self.app,kind)
                    self.assertEqual(len(result),1)
                    self.assertIn("/20/",result[0]["source_url"])
            self.assertEqual(mocked.call_count,2)
        self.assertEqual(self.catalog.stats()["verified_links"],3)
    def test_concurrent_catalog_transactions(self):
        from concurrent.futures import ThreadPoolExecutor
        def worker(n):
            for i in range(20):
                title=f"Concurrent {n} {i}"
                self.catalog.save_id(title,"steam",n*20+i+1)
                self.catalog.add_source(title,"icon",f"https://cdn.cloudflare.steamstatic.com/steam/apps/{n*20+i+1}/library_600x900.jpg","Steam")
                self.assertEqual(self.catalog.get_id(title,"steam"),n*20+i+1)
                self.assertEqual(len(self.catalog.sources(title,"icon")),1)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(worker,range(4)))

    def test_console_local_art(self):
        folder=self.root/"console";(folder/"sce_sys").mkdir(parents=True)
        (folder/"sce_sys/icon0.png").write_bytes(image("icon"))
        (folder/"sce_sys/pic1.png").write_bytes(image("background"))
        self.app["exe"]=str(folder/"eboot.bin")
        with patch("astro_artwork_catalog.api_json",side_effect=AssertionError("network")):
            for kind in ("icon","background"):
                self.assertEqual(self.catalog.prepare(self.app,kind,allow_network=False)[0]["provider"],"Installed console artwork")

if __name__=="__main__":
    unittest.main()
