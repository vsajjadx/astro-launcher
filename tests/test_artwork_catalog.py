import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile
import zlib

from PIL import Image, ImageDraw
import astro_artwork_catalog as art


def png(size, transparent=False):
    image = Image.new("RGBA", size, (0,0,0,0) if transparent else (34,94,164,255))
    if transparent:
        ImageDraw.Draw(image).rectangle((size[0]//4,size[1]//4,size[0]*3//4,size[1]*3//4), fill=(40,100,200,255))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


class ArtworkCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = art.ArtworkCatalog(self.root / "catalog")

    def tearDown(self):
        self.temp.cleanup()

    def archive(self, complete=True):
        games = [(1,"Fixture II","Windows"),(2,"Fixture II","Sony Playstation 4"),(3,"Fixture III","Windows")]
        xml = "<LaunchBox>"
        for ident,title,platform in games:
            xml += f"<Game><DatabaseID>{ident}</DatabaseID><Name>{title}</Name><Platform>{platform}</Platform></Game>"
        xml += "<GameAlternateName><DatabaseID>2</DatabaseID><AlternateName>Fixture Two</AlternateName></GameAlternateName>"
        for i,typ in enumerate(("Square","Clear Logo","Fanart - Background") if complete else ("Square",),1):
            xml += f"<GameImage><DatabaseID>2</DatabaseID><FileName>00000000-0000-0000-0000-{i:012d}.png</FileName><Type>{typ}</Type><CRC32>12</CRC32></GameImage>"
        path = self.root / ("full.zip" if complete else "bad.zip")
        with zipfile.ZipFile(path,"w") as archive:
            archive.writestr("Metadata.xml",xml+"</LaunchBox>")
        return path

    def test_exact_platform_and_alias(self):
        stats = self.db.import_archive(self.archive())
        self.assertEqual(stats["games"],3)
        self.assertEqual(stats["media_references"],3)
        self.assertIsNone(self.db.match({"title":"Fixture II"}))
        self.assertEqual(self.db.match({"title":"Fixture II","platform":"Windows"})["id"],1)
        self.assertEqual(self.db.match({"title":"Fixture Two"})["id"],2)
        self.assertIsNone(self.db.match({"title":"Fixture IV"}))
        self.assertIsNone(self.db.match({"title":"Fixture II","platform":"Other"}))

    def test_snapshot_rollback_and_ttl(self):
        self.db.import_archive(self.archive())
        before = self.db.stats()
        with self.assertRaises(ValueError):
            self.db.import_archive(self.archive(False))
        self.assertEqual(self.db.stats()["source_sha256"],before["source_sha256"])
        self.assertEqual(self.db.stats()["media_references"],3)
        with patch.object(art,"_request",side_effect=AssertionError("network")):
            self.assertEqual(self.db.refresh()["games"],3)

    def test_type_validation(self):
        art.encode_image(png((300,100),True),"name_logo")
        art.encode_image(png((640,360)),"background")
        art.encode_image(png((128,128)),"icon")
        for raw,kind in [(b"bad","icon"),(png((300,100)),"name_logo"),(png((128,128)),"background")]:
            with self.assertRaises((OSError,ValueError)):
                art.encode_image(raw,kind)
        _,_,size = art.encode_image(png((120,220)),"icon",derived_cover=True)
        self.assertEqual(size[0],size[1])

    def test_offline_cache_and_changed_crc(self):
        raw=png((128,128))
        ref={"url":art.MEDIA+"fixture.png","source":"fixture","crc":zlib.crc32(raw)&0xffffffff}
        with patch.object(art,"get_bytes",return_value=raw):
            first=self.db.prepare(ref,"icon")
        with patch.object(art,"get_bytes",side_effect=AssertionError("network")):
            self.assertEqual(self.db.prepare(ref,"icon")["path"],first["path"])
            changed={**ref,"crc":ref["crc"]^1}
            with self.assertRaises(ValueError):
                self.db.prepare(changed,"icon")
            self.assertEqual(self.db.prepare(changed,"icon",allow_crc_mismatch=True)["crc_match"],0)

    def test_source_hash_mismatch(self):
        ref={"url":art.MEDIA+"bad.png","source":"fixture","sha256":"0"*64}
        with patch.object(art,"get_bytes",return_value=png((128,128))):
            with self.assertRaises(ValueError):
                self.db.prepare(ref,"icon")
        self.assertEqual(self.db.stats()["verified_downloads"],0)

    def test_current_selection_preserved_and_pin(self):
        app={"title":"Fixture II","exe":"fixture.exe"}
        original=self.root/"chosen.png"
        original.write_bytes(png((128,128)))
        self.assertEqual(self.db.recover({**app,"icon":str(original)},"icon",self.root)["path"],str(original.resolve()))
        self.assertEqual(self.db.recover(app,"icon",self.root)["path"],str(original.resolve()))

    def test_legacy_recovery_and_shared_emulator(self):
        app={"title":"Fixture II","exe":"emulator.exe"}
        path=self.root/(art.legacy_key(app)+"_logo.png")
        path.write_bytes(png((300,100),True))
        self.assertIsNone(self.db.recover({**app,"_artwork_shared_entry":True},"name_logo",self.root))
        self.assertIsNotNone(self.db.recover(app,"name_logo",self.root))
        other={**app,"title":"Fixture III","_artwork_shared_entry":True}
        self.assertNotEqual(art.app_key(app),art.app_key(other))
        self.assertIsNone(self.db.recover(other,"name_logo",self.root))

    def test_manifest_validation(self):
        raw=png((128,128))
        source={"game":"Fixture","kind":"icon","url":art.MEDIA+"fixture.png",
                "sha256":hashlib.sha256(raw).hexdigest(),"source":"fixture"}
        self.db.import_sources({"schema":1,"sources":[source]})
        self.assertEqual(len(self.db.custom_refs("Fixture","icon")),1)
        with self.assertRaises(ValueError):
            self.db.import_sources({"schema":1,"sources":[{**source,"url":"http://127.0.0.1/x"}]})


if __name__=="__main__":
    unittest.main()
