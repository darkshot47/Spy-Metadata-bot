# 🕵️ Spy Metadata Bot

An advanced **OSINT & Image Metadata Stripper / Injector** Telegram bot built with
[`python-telegram-bot`](https://github.com/python-telegram-bot/python-telegram-bot) (v22.7+),
[`Pillow`](https://python-pillow.org/) and [`piexif`](https://github.com/hMatoba/Piexif).

Send an image as a **File / Document** and the bot can:

- 🔍 **Inspect** EXIF / GPS / IPTC / XMP — camera, lens, ISO, exposure, GPS → Google Maps link, hidden notes.
- 🛡️ **Wipe** 100% of metadata (lossless for JPEG) and return a clean file.
- 💉 **Inject** fake metadata + GPS presets, or hide a secret note inside EXIF `UserComment` / `ImageDescription`.

Only **one command** (`/start`) exists — everything else is driven by clean, colored inline buttons.
No database: all state lives in memory (`context.user_data` + `io.BytesIO`), so it runs great on
Termux, a free-tier VPS, or Render.

---

## Install

```bash
pip install -r requirements.txt
# equivalent to:
pip install python-telegram-bot Pillow piexif
```

> Native colored buttons (`style=`) need **python-telegram-bot ≥ 22.7** (Telegram client update
> from Feb 2026). On older library versions the bot still works perfectly — buttons just render
> without color (handled via runtime detection).

## Run

```bash
export BOT_TOKEN="123456:ABC-your-token"   # or edit the placeholder in bot.py
python bot.py
```

---

## How the modes work

| Mode | What it does |
|------|--------------|
| **🔍 Inspect Metadata (OSINT)** | Extracts EXIF/GPS, shows a Google Maps link for coordinates, reveals hidden `UserComment` / `ImageDescription`. |
| **🛡️ Wipe Metadata (Privacy Shield)** | Strips EXIF / GPS / IPTC / XMP losslessly (JPEG) and returns `clean_<name>`. |
| **💉 Inject Fake Metadata & Secret Note** | Applies a preset (Eiffel/iPhone, Area 51/Canon, Everest/Sony) or embeds your own hidden note; returns `modified_<name>`. |

**⚠️ Important:** Telegram compresses normal photos and strips EXIF. Always send images as a
**File / Document** (uncompressed JPEG/JPG/TIFF/PNG) for full functionality. Compressed photos are
handled gracefully (they just show “no metadata found”).

---

## Testing via GitHub Actions

A workflow (`.github/workflows/test.yml`) is included:

1. Installs dependencies and runs a syntax/import check on every push.
2. If you add a repo secret **`BOT_TOKEN`** (Settings ▸ Secrets), it also performs a short *live
   smoke test*: it starts the bot, and if the token is valid the bot polls until the timeout → PASS;
   an invalid token fails fast → FAIL.

Add the secret, then run **Actions ▸ Test Bot ▸ Run workflow** (or just push).

---

## Deploy on Render (future)

1. Push this repo to GitHub.
2. In Render, create a new **Background Worker** (a Web Service also works with the start command below).
3. **Build command:** `pip install -r requirements.txt`
4. **Start command:** `python bot.py`
5. Add an environment variable **`BOT_TOKEN`** with your bot token.

No database or disk writes are required.
