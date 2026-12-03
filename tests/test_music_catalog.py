import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

from astro_music_catalog import MusicCatalog, LICENSE, direct_url, wav_duration


def wav_bytes(value):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(int(value).to_bytes(2, "little", signed=True) * 8000)
    return out.getvalue()


class MusicCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.catalog = MusicCatalog(self.root / "catalog")
        self.audio = self.root / "themes"
        self.audio.mkdir()

    def snapshot(self):
        albums = {"license": LICENSE, "total_soundtracks": 1, "games": [
            {"igdb_id": 1, "game_name": "Example II", "albums": [
                {"album_name": "Official soundtrack", "spotify_url": "https://open.spotify.com/album/example"}]}]}
        missing = {"license": LICENSE, "total_missing": 2, "games": [
            {"igdb_id": 1, "game_name": "Example II"}, {"igdb_id": 2, "game_name": "Example III"}]}
        return albums, missing

    def test_exact_identity_and_transaction(self):
        a,b = self.snapshot()
        stats = self.catalog.import_snapshot(a,b,"a"*40)
        self.assertEqual(stats["games"],2)
        self.assertEqual(stats["with_albums"],1)
        self.assertEqual(self.catalog.lookup("example ii")[0]["album_count"],1)
        self.assertEqual(self.catalog.lookup("example iii")[0]["album_count"],0)
        self.assertEqual(self.catalog.lookup("example"),[])
        b["total_missing"]=3
        with self.assertRaises(ValueError):
            self.catalog.import_snapshot(a,b,"b"*40)
        self.assertEqual(self.catalog.stats(),stats)

    def test_fresh_snapshot_is_offline(self):
        self.catalog.import_snapshot(*self.snapshot(),"a"*40)
        with patch("astro_music_catalog.fetch_bytes",side_effect=AssertionError("network")):
            self.assertEqual(self.catalog.refresh()["games"],2)

    def add_cache(self,name,title,data,source=""):
        path=self.audio/(name+".wav")
        path.write_bytes(data)
        Path(str(path)+".meta.json").write_text(json.dumps({"title":title,"source_url":source}),encoding="utf-8")
        return path

    def test_recover_exact_cache_and_respect_rejections(self):
        data=wav_bytes(100)
        one=self.add_cache("one","Example II",data,"https://youtu.be/abc")
        self.add_cache("wrong","Example III",wav_bytes(200))
        self.catalog.index_local(self.audio)
        self.assertEqual(Path(self.catalog.cached("Example II")["path"]),one)
        self.assertIsNone(self.catalog.cached("Example II",rejected_hashes=[hashlib.md5(data).hexdigest()]))
        self.assertIsNone(self.catalog.cached("Example II",rejected_ids=["abc"]))
        self.assertIsNone(self.catalog.cached("Example II",pin="https://youtu.be/different"))
        self.add_cache("second","Example II",wav_bytes(300))
        self.catalog.index_local(self.audio)
        self.assertIsNone(self.catalog.cached("Example II"))

    def test_direct_sources_require_checksum_and_rights(self):
        self.assertFalse(direct_url("https://open.spotify.com/album/1"))
        self.assertFalse(direct_url("https://www.youtube.com/watch?v=abc"))
        self.assertFalse(direct_url("file:///C:/test.wav"))
        self.assertTrue(direct_url("https://example.org/theme.ogg"))
        with self.assertRaises(ValueError):
            self.catalog.import_tracks({"schema":1,"tracks":[{"game":"Example II"}]})

    def test_verified_direct_file_and_offline_cache(self):
        data=wav_bytes(100)
        track={"game":"Example II","name":"Main Menu","role":"menu",
               "url":"https://example.org/menu.wav","source":"https://example.org/source",
               "license":"CC0","credit":"Fixture","license_url":"https://example.org/license",
               "sha256":hashlib.sha256(data).hexdigest()}
        self.catalog.import_tracks({"schema":1,"tracks":[track]})
        with patch("astro_music_catalog.fetch_bytes",return_value=data):
            path=self.catalog.prepare_track(track,"Example II",self.audio,lambda raw,name:(raw,0.5,8000))
        self.assertGreater(wav_duration(path),0)
        with patch("astro_music_catalog.fetch_bytes",side_effect=AssertionError("network")):
            self.assertEqual(self.catalog.prepare_track(track,"Example II",self.audio,None),path)
        with self.assertRaises(ValueError):
            self.catalog.prepare_track(track,"Example III",self.audio,None)

    def test_bad_checksum_does_not_publish_audio(self):
        track={"game":"Example II","name":"Menu","role":"menu","url":"https://example.org/theme.wav",
               "source":"https://example.org/source","license":"CC0","credit":"Fixture",
               "license_url":"https://example.org/license","sha256":"0"*64}
        self.catalog.add_track(track)
        with patch("astro_music_catalog.fetch_bytes",return_value=b"wrong"):
            with self.assertRaises(ValueError):
                self.catalog.prepare_track(track,"Example II",self.audio,None)
        self.assertEqual(list(self.audio.glob("*.wav")),[])
        with patch("astro_music_catalog.fetch_bytes",side_effect=AssertionError("retry too soon")):
            with self.assertRaises(RuntimeError):
                self.catalog.prepare_track(track,"Example II",self.audio,None)


if __name__ == "__main__":
    unittest.main()
