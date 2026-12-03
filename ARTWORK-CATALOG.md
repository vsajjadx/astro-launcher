# Artwork Catalog

The existing game library and Music Catalog share the same optional OSTDB
identity index (Data from https://ostdb.net, CC BY-NC-SA 4.0, non-commercial).
The artwork database stores **locally validated image records and individual
source candidates**, not a claim that every indexed game has artwork.

- Existing valid user selections are preserved.
- Old cache names are recovered by the original installation identity.
  Corrupt files, rejected hashes, incompatible logos and conflicting
  sidecar titles are not silently applied.
- For new games, installed console artwork, exact Steam AppIDs, optional
  IGDB and SteamGridDB credentials, and explicitly imported sources can be
  used. Steam publisher cover art is an icon fallback; community art is
  labelled. Embedded executable icons are a final fallback.
- The worker runs off the GUI thread with a bounded download pool. It
  restores local files first, updates stale source metadata in small batches,
  keeps successful files offline, and backs off failures. Navigation itself
  does not invoke image search. It does not replace valid artwork on refresh.
- The existing Download Icon / Name Logo / BG actions open a catalog panel.
  Choose cached images, refresh alternatives, or import a local image/manifest.
  Preview cancellation leaves the old selection untouched.
- PNG alpha and actual image decoding are validated. Simple self-contained
  SVGs are rasterized with QtSvg; external resources and scripts are rejected.
- The catalogs contain references, not ownership or redistribution rights.
  No publisher images or private library data are committed to GitHub.

Optional SteamGridDB/IGDB credentials use the launcher's existing settings.
Without those credentials the public Steam lookup, installed console images,
existing cache and explicit sources still work. Not every console-exclusive
title has a public matching image source.

## User-authorized source manifest

Import a JSON file using the Artwork Catalog panel. Example schema (the
URL and checksum below are illustrative and must be replaced):

```json
{
  "schema": 1,
  "artwork": [
    {
      "game": "Exact Game Title",
      "kind": "name_logo",
      "url": "https://example.org/title-logo.png",
      "source": "https://example.org/game",
      "sha256": "REPLACE_WITH_64_LOWERCASE_HEX_DIGITS",
      "preferred": true
    }
  ]
}
```

Kinds: icon, name_logo, background. Source files are validated before
publication. Multiple imported variants require selection unless one is
explicitly preferred. Valid existing artwork remains unchanged.

Run tests with `python -m unittest discover -s tests -p "test_*.py" -v`.
