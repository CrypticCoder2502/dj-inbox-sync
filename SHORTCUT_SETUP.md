# iPhone Shortcut Setup ("Tag for DJ")

No USB-C cable or Xcode install is needed. Follow these steps once on your personal iPhone.

## Prerequisites (Personal GitHub, 2 minutes)

1. Sign in to your **personal GitHub** account (keep it separate from your Adobe work account).
2. Create a **Secret Gist** at `https://gist.github.com`:
   - Filename: `dj-inbox.json`
   - Content: `[]`
   - Copy the **Gist ID** from the URL (`https://gist.github.com/<user>/<GIST_ID>`).
3. Create a **Classic Personal Access Token** (`GitHub → Settings → Developer settings → Personal access tokens → Tokens (classic)`):
   - Check **only `gist`**. Leave all other scopes off.
   - Copy the `ghp_...` token into `.env` on your Mac (`GITHUB_GIST_TOKEN=`).
4. Push this repo to your personal GitHub and enable **Settings → Pages → Deploy from branch (`main`, `/docs`)**.
   - Your mobile Tag Page URL is `https://crypticcoder2502.github.io/dj-inbox-sync/`.
5. Pair iPhone Safari with one scan (no manual token typing):
   - Run `python3 dj_sync.py --show-qr` on your Mac.
   - Point your iPhone Camera at the QR code in Preview and tap the Safari link.
   - Safari reads the local `#setup=` fragment (never sent to GitHub's servers), saves both values in `localStorage`, strips `#setup=` from the URL bar, and runs **Test Gist** automatically.
   - Press **Enter** in your Mac terminal to delete the temporary QR image.
   - Do not add the page as a standalone Home Screen web app, because Safari and standalone web apps do not share `localStorage`.

## Shortcut 1: Share Sheet ("Tag for DJ")

Use this for Spotify, Apple Music, Beatport, and Shazam links.

1. Open the **Shortcuts** app on iPhone and tap **+**.
2. Name it **Tag for DJ**.
3. Tap the **i** button at the bottom and turn on **Show in Share Sheet**.
4. Set **Receive** to **URLs** and **Text**.
5. Add these 3 actions:
   - **URL Encode** → Input: `Shortcut Input`
   - **URL** → `https://crypticcoder2502.github.io/dj-inbox-sync/?text=[URL Encoded Text]`
   - **Open URLs** → Input: `URL`

## Shortcut 2: Instagram Reels & Live Audio ("Shazam for DJ")

Use this while listening on Instagram Reels, in a car, or at a club.

1. Create a second Shortcut named **Shazam for DJ**.
2. Add these 5 actions:
   - **Recognize Music** (built-in Shazam)
   - **URL Encode** → `Shazam Media` (tap and pick **Title**)
   - **URL Encode** → `Shazam Media` (tap and pick **Artist**)
   - **URL Encode** → `Shazam Media` (tap and pick **Apple Music URL**)
   - **URL** → `https://crypticcoder2502.github.io/dj-inbox-sync/?source=shazam&title=[Encoded Title]&artist=[Encoded Artist]&url=[Encoded Apple Music URL]`
   - **Open URLs** → Input: `URL`
3. Optional: Map **Shazam for DJ** to **Settings → Action Button** or **Settings → Accessibility → Touch → Back Tap → Double Tap**.

## Phase 2 Upgrade (Personal Mac on Same Apple Account)

When you move to a personal Mac using the same Apple Account:
1. Add one **Add to Playlist** (`00 DJ Inbox`) action inside **Shazam for DJ** using the `Shazam Media` result.
2. Optionally switch `DJ_INBOX_STORAGE=icloud` in `.env` on your personal Mac.
