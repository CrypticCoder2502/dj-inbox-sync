# dj-inbox-sync

Lightweight iPhone-to-Rekordbox track capture and tagging workflow.

- **Phone side:** Single-file Safari page (`docs/index.html`) launched from iOS Shortcuts.
- **Sync queue:** Private GitHub Gist (`Phase 1`: personal iPhone + work Mac) or iCloud Drive (`Phase 2`: personal Mac).
- **Mac side:** `dj_sync.py` (Python 3 standard library only, zero external packages).

## Quick Start on Mac

```bash
cp .env.example .env
# Edit .env and fill in GITHUB_GIST_ID and GITHUB_GIST_TOKEN

# Pair iPhone Safari with a temporary local QR code (no typing; auto-deletes after Enter)
python3 dj_sync.py --show-qr

# Fetch pending tracks (YouTube links check Beatport first, then Apple Music, and log misses to youtube-not-found.md)
python3 dj_sync.py

# Open Beatport matches in browser and Apple Music matches in Music.app
python3 dj_sync.py --open-matches

# Open resolved Apple Music links in Music.app and ensure "00 DJ Inbox" playlist exists
python3 dj_sync.py --open-apple-music

# Mark synced items once tagged in Rekordbox
python3 dj_sync.py --mark-synced <ITEM_ID>
python3 dj_sync.py --mark-synced ALL
```

See `SHORTCUT_SETUP.md` for the 2-minute iPhone setup (no USB-C cable needed).
