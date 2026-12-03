# Artwork Catalog

The Download menu opens the artwork catalog for game icons, transparent name logos, and backgrounds. Select the matching platform/version if there are multiple games with the same name. Preview available candidates or use Fill missing. Existing artwork selections are not overwritten automatically.

## Data and cache

- LaunchBox Games Database provides platform-specific IDs, names, aliases and image references. Source: https://gamesdb.launchbox-app.com/Metadata.zip
- Steam publisher artwork is preferred for exact Windows game matches; native executable icons are extracted as read-only resources without running the game.
- LaunchBox square/icon images and cover-derived icons are distinguished. Backgrounds may include community art and screenshots. Not all titles have all three image types.
- First use on a new profile: open Artwork Catalog and select Refresh database. After a successful import, the launcher checks for updates weekly while running (conditional HTTP requests, transactional import, retry delay on failure).
- Media is downloaded only on demand and validated for type, dimensions, CRC when available, and SHA-256 for custom manifest entries. Cached files are content-addressed. A CRC mismatch needs explicit preview approval.
- Local selection and cached image recovery precede network lookups; browsing the library does not trigger an image web search.

Data directory: `%APPDATA%/GameStation/artwork_catalog/`. The existing profile, music catalog and legacy image folders remain intact. Catalog database and copyrighted image files are not included in the repository.

## Custom sources

Import a JSON manifest through Artwork Catalog. Schema 1 supports `sources` records with fields `game`, `kind` (icon, name_logo, background), `url` (approved public HTTPS provider), `sha256` (64 lowercase hex characters) and `source` (label).

## Tests

`python -m unittest discover -s tests -v`

The tests exercise exact matching, local recovery, shared emulator identity, image validation, manifest validation, transactional updates and offline reuse. Provider availability and image coverage are not guaranteed. Artwork rights remain with their respective owners; LaunchBox community artwork is not necessarily official publisher material.
