# Game Music Catalog

Astro uses a local SQLite index and its existing WAV cache. The automatic
startup worker restores unique, exact-title cached themes and prepares known
authorized menu tracks. It does not search YouTube when navigating the library.
An existing user-selected theme is never automatically replaced.

Open a game's **Download > Game Music Catalog** to view source links, prepare
available audio, import your own audio file or authorized source manifest, or
refresh the external catalog. The first import is opt-in. The imported database
is refreshed weekly while Astro is running; failed refreshes retain the last
valid snapshot and retry no sooner than six hours. The old manual YouTube
option remains for videos the user has permission to download. Frozen builds
use their bundled decoder/downloader, not self-relaunching pip commands.

## Data attribution and limitations

Data from [OSTDB (ostdb.net)](https://ostdb.net), imported on the user's machine.
Its GitHub snapshots are CC BY-NC-SA 4.0, non-commercial and share alike.
See [NOTICE](https://github.com/OSTDB/soundtracks/blob/main/NOTICE.md).
No OSTDB snapshot, artwork, commercial audio, or user cache is distributed
in Astro's source tree. Album links are references to official releases, not
downloadable tracks or proof of the title-screen recording. Not every game has
a public downloadable menu theme.

Licensed examples are recorded in `astro_music_catalog.py` with source,
version, license, author and SHA-256. Original audio and decoded WAV files
stay local; their sidecars record the original license and source.

## Add authorized menu audio

Import a local JSON manifest via **Import sources**. The record must identify
the exact title/version, menu track, direct HTTPS download URL, source page,
permission/license, attribution, license URL and SHA-256 of the original file.
Use this only for audio you may download and cache. The following is an
illustration of the schema, not a working URL:

```json
{
  "schema": 1,
  "tracks": [
    {
      "game": "Exact Game Title",
      "name": "Main Menu",
      "role": "menu",
      "url": "https://example.org/menu.ogg",
      "source": "https://example.org/soundtrack",
      "license": "CC-BY-4.0",
      "credit": "Composer",
      "license_url": "https://creativecommons.org/licenses/by/4.0/",
      "sha256": "REPLACE_WITH_64_LOWERCASE_HEX_DIGITS"
    }
  ]
}
```

A direct source must pass its recorded checksum and audio validation before
it is used. Album/streaming page URLs cannot be used as audio files. Missing
or ambiguous audio remains unset rather than substituting an unrelated song.

Run catalog regressions from the repository root with:

```
python -m unittest discover -s tests -p test_music_catalog.py -v
```
