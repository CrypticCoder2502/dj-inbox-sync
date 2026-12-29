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

# One-time Beatport OAuth login (password is never saved; OAuth token stored in gitignored .beatport-token.json)
dj-sync --beatport-login

# Fetch pending tracks (Beatport first -> Apple Music second -> not-found.md) and sync Beatport hits to Beatport '00 DJ Inbox'
dj-sync --sync-playlists

# Re-check existing pending tracks against Beatport and sync Beatport '00 DJ Inbox'
dj-sync --recheck-beatport --sync-playlists

# Open Beatport matches in browser and Apple Music fallbacks in Music.app
dj-sync --open-matches

# View cumulative list of all tracks not found on Beatport or Apple Music (saved locally in not-found.md and in your private Gist)
dj-sync --not-found

# Mark synced items once tagged in Rekordbox
python3 dj_sync.py --mark-synced <ITEM_ID>
python3 dj_sync.py --mark-synced ALL
```

See `SHORTCUT_SETUP.md` for the 2-minute iPhone setup (no USB-C cable needed).
