#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
╔══════════════════════════════════════════════════════════════════════════╗
║                   🕵️  SPY METADATA BOT  —  OSINT TOOLKIT                  ║
║        Extract · Wipe · Inject image metadata (EXIF / GPS / IPTC / XMP)    ║
╚══════════════════════════════════════════════════════════════════════════╝

──────────────────────────────  INSTALL  ──────────────────────────────
    pip install python-telegram-bot Pillow piexif
    (or:  pip install -r requirements.txt)

    Minimum library versions (native colored buttons need the `style` kwarg):
        python-telegram-bot >= 22.7      # style= added in 22.7 (Bot API 9.4)
        Pillow            >= 10.0.0
        piexif            >= 1.1.3

──────────────────────────────  TOKEN  ──────────────────────────────
    Set your token as an ENVIRONMENT VARIABLE (recommended for hosting):
        export BOT_TOKEN="123456:ABC-your-token"
    …or replace the placeholder below.

    BOT_TOKEN = "YOUR_BOT_TOKEN_HERE"

──────────────────────────────  HOSTING  ──────────────────────────────
    • Zero database — everything lives in memory (context.user_data / BytesIO).
      Runs great on Termux, a free-tier VPS, or Render.
    • Render: a tiny HTTP health server auto-binds to $PORT (Flask, with a
      stdlib fallback) so a *Web Service* deploy sees an open port and stays
      healthy. The bot polls in the main thread. Set BOT_TOKEN as an env var.
      (A *Background Worker* also works and needs no port.)

    Built for educational / privacy / OSINT use. Always respect laws & privacy.
"""

import io
import os
import html
import struct
import inspect
import logging
import threading

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

from PIL import Image, ImageOps
import piexif

# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

# Conversation states
MENU = 1
INJECT_CHOICE = 2
CUSTOM_NOTE = 3

# Pretty box-drawing divider used across all messages
DIV = "━" * 26

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("SpyMetadataBot")

# ─────────────────────────────────────────────────────────────────────────────
# Colored inline buttons (Telegram Bot API 9.4+ / python-telegram-bot >= 22.7)
#   "primary" (blue)  → inspect / inject
#   "success" (green) → safe / clean actions
#   "danger"  (red)   → cancel / reset / back
# We detect `style` support at runtime so OLDER library versions never crash.
# ─────────────────────────────────────────────────────────────────────────────
_STYLE_SUPPORTED = "style" in inspect.signature(InlineKeyboardButton.__init__).parameters
if not _STYLE_SUPPORTED:
    logger.warning(
        "Installed python-telegram-bot has no `style` kwarg (<22.7). "
        "Buttons will render uncolored but the bot works 100% fine."
    )


def iBtn(text: str, callback_data: str, style: str | None = None) -> InlineKeyboardButton:
    """Build an inline button, attaching a color `style` when supported."""
    if style and _STYLE_SUPPORTED:
        try:
            return InlineKeyboardButton(text=text, callback_data=callback_data, style=style)
        except TypeError:
            return InlineKeyboardButton(text=text, callback_data=callback_data)
    return InlineKeyboardButton(text=text, callback_data=callback_data)


# ─────────────────────────────────────────────────────────────────────────────
# Presets for the Fake-Metadata Injector
# ─────────────────────────────────────────────────────────────────────────────
PRESETS = {
    "eiffel": {
        "label": "Eiffel Tower, Paris",
        "make": "Apple", "model": "iPhone 16 Pro Max", "software": "iOS 18.2",
        "lat": 48.8584, "lon": 2.2945,
    },
    "area51": {
        "label": "Area 51, Nevada",
        "make": "Canon", "model": "Canon EOS R5", "software": "Adobe Lightroom Classic 14.0",
        "lat": 37.2350, "lon": -115.8110,
    },
    "everest": {
        "label": "Mount Everest",
        "make": "Sony", "model": "Sony A7S III", "software": "Sony Imaging Edge",
        "lat": 27.9881, "lon": 86.9250,
    },
}

# Accepted image extensions when mime-type is missing/ambiguous
IMG_EXT = (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp")


# ═══════════════════════════════════════════════════════════════════════════
#  METADATA ENGINE  (pure functions — easy to unit test)
# ═══════════════════════════════════════════════════════════════════════════
def _rational_to_float(r) -> float:
    try:
        return r[0] / r[1]
    except Exception:
        return 0.0


def dms_to_decimal(dms, ref) -> float | None:
    """Convert EXIF GPS DMS (Degrees/Minutes/Seconds) → Decimal Degrees."""
    if not dms:
        return None
    try:
        d = _rational_to_float(dms[0])
        m = _rational_to_float(dms[1])
        s = _rational_to_float(dms[2])
        dec = d + m / 60.0 + s / 3600.0
        if ref in (b"S", b"W"):
            dec = -dec
        return dec
    except Exception:
        return None


def decimal_to_dms_rational(dec: float):
    """Convert Decimal Degrees → EXIF GPS DMS rationals ((num, den), ...)."""
    dec_abs = abs(dec)
    d = int(dec_abs)
    m_float = (dec_abs - d) * 60.0
    m = int(m_float)
    s = (m_float - m) * 60.0
    return ((d, 1), (m, 1), (int(round(s * 1e6)), 1000000))


def decode_comment(b) -> str:
    """Decode an EXIF UserComment that may carry an ASCII/UNICODE charset prefix."""
    if not isinstance(b, bytes):
        return str(b)
    for enc, pre in (("ascii", "ASCII"), ("utf-16-be", "UNICODE")):
        if b.startswith(pre.encode()):
            try:
                return b[len(pre):].decode(enc, "replace").strip("\x00")
            except Exception:
                pass
    try:
        return b.decode("utf-8", "replace")
    except Exception:
        return str(b)


def strip_jpeg_metadata(data: bytes) -> bytes:
    """
    Losslessly remove APP1 (Exif + XMP) and APP13 (IPTC / Photoshop) segments
    from a JPEG byte-stream. Image pixels are never re-encoded → zero quality loss.
    """
    if data[:2] != b"\xff\xd8":              # not a JPEG
        return data
    out = bytearray(data[:2])
    i, n = 2, len(data)
    while i < n:
        if data[i] != 0xFF:                 # corrupted stream guard
            out.extend(data[i:])
            break
        marker = data[i + 1]
        # Standalone markers (no length field)
        if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
            out.extend(data[i:i + 2])
            i += 2
            continue
        if marker == 0xDA:                  # SOS → entropy-coded image data follows
            out.extend(data[i:])
            break
        if i + 4 > n:
            out.extend(data[i:])
            break
        seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
        seg_end = i + 2 + seg_len
        if seg_end > n:
            out.extend(data[i:])
            break
        # Drop metadata-carrying APP segments (keep JFIF/ICC/Adobe)
        if marker in (0xE1, 0xED):          # APP1 = Exif/XMP, APP13 = IPTC
            i = seg_end
            continue
        out.extend(data[i:seg_end])
        i = seg_end
    return bytes(out)


def core_inspect(data: bytes, file_name: str, is_photo: bool):
    """
    Parse EXIF from image bytes.
    Returns (exif_dict, tag_count) on success, or None if no/exif unreadable.
    """
    try:
        exif_dict = piexif.load(data)
    except Exception:
        return None
    tag_count = sum(len(v) for v in exif_dict.values() if isinstance(v, dict))
    return exif_dict, tag_count


def build_inspect_report(exif_dict, tag_count, file_name, is_photo, data) -> str:
    z = exif_dict.get("0th", {})
    ex = exif_dict.get("Exif", {})
    gps = exif_dict.get("GPS", {})

    def g(ifd, tag):
        v = ifd.get(tag)
        if v is None:
            return None
        if isinstance(v, bytes):
            return v.decode("utf-8", "replace").strip("\x00")
        return v

    def esc(v):
        return html.escape(str(v)) if v is not None else "—"

    lines = [f"🔍 <b>METADATA REPORT</b> {DIV}",
             f"📄 <b>File:</b> {esc(file_name)}"]
    if is_photo:
        lines.append("⚠️ <i>Compressed Telegram photo — EXIF is usually stripped.</i>")

    # Image dimensions / format
    try:
        im = Image.open(io.BytesIO(data))
        lines.append(f"🖼️ <b>Dimensions:</b> {im.width} × {im.height} px ({esc(im.format)})")
    except Exception:
        pass

    make = g(z, piexif.ImageIFD.Make)
    model = g(z, piexif.ImageIFD.Model)
    software = g(z, piexif.ImageIFD.Software)
    desc = g(z, piexif.ImageIFD.ImageDescription)
    dt = g(ex, piexif.ExifIFD.DateTimeOriginal) or g(ex, piexif.ExifIFD.DateTimeDigitized)
    lens = g(ex, piexif.ExifIFD.LensModel)
    iso = g(ex, piexif.ExifIFD.ISOSpeedRatings)
    exp = ex.get(piexif.ExifIFD.ExposureTime)
    fnum = ex.get(piexif.ExifIFD.FNumber)
    usercomment = decode_comment(g(ex, piexif.ExifIFD.UserComment) or b"")

    camera = " ".join(filter(None, [make, model])) or None
    lines.append(f"📷 <b>Camera:</b> {esc(camera)}")
    lines.append(f"🧰 <b>Software:</b> {esc(software)}")
    lines.append(f"🕒 <b>Date Taken:</b> {esc(dt)}")
    lines.append(f"🔭 <b>Lens:</b> {esc(lens)}")
    if iso is not None:
        lines.append(f"🌇 <b>ISO:</b> {esc(iso)}")
    if isinstance(exp, tuple):
        lines.append(f"⏱️ <b>Exposure:</b> {exp[0]}/{exp[1]} s" if exp[1] else f"⏱️ <b>Exposure:</b> {exp[0]} s")
    elif exp is not None:
        lines.append(f"⏱️ <b>Exposure:</b> {esc(exp)} s")
    if isinstance(fnum, tuple) and fnum[1]:
        lines.append(f"🔆 <b>Aperture:</b> f/{_rational_to_float(fnum):.1f}")

    # GPS → decimal + Google Maps link
    if gps:
        lat = dms_to_decimal(gps.get(piexif.GPSIFD.GPSLatitude), gps.get(piexif.GPSIFD.GPSLatitudeRef))
        lon = dms_to_decimal(gps.get(piexif.GPSIFD.GPSLongitude), gps.get(piexif.GPSIFD.GPSLongitudeRef))
        if lat is not None and lon is not None:
            lines.append(f"📍 <b>GPS:</b> {lat:.6f}, {lon:.6f}")
            lines.append(f"🗺️ <a href='https://maps.google.com/?q={lat},{lon}'>Open in Google Maps</a>")

    # Hidden text fields
    if desc:
        lines.append(f"📝 <b>ImageDescription:</b> {esc(desc)}")
    if usercomment:
        lines.append(f"💬 <b>UserComment:</b> {esc(usercomment)}")

    lines.append(f"{DIV}\n🧮 <b>Total EXIF tags found:</b> {tag_count}")
    return "\n".join(lines)


NO_EXIF_MSG = (
    f"{DIV}\n"
    "🤷 <b>No EXIF metadata found.</b>\n\n"
    "This usually means the image was:\n"
    "• Sent as a <b>compressed Telegram photo</b>, or\n"
    "• Already stripped by social media / editing apps, or\n"
    "• A format that doesn't carry EXIF (e.g. many PNGs).\n\n"
    "💡 To inspect real metadata, re-send the <b>original as a File / Document</b>."
)


def core_wipe(data: bytes, original_name: str):
    """
    Strip 100% of EXIF / GPS / IPTC / XMP without losing quality.
    Returns (cleaned_bytesio, tags_removed, new_filename).
    """
    tags_removed = 0
    try:
        exif_dict = piexif.load(data)
        tags_removed = sum(len(v) for v in exif_dict.values() if isinstance(v, dict))
    except Exception:
        pass

    img = Image.open(io.BytesIO(data))
    fmt = img.format or "JPEG"
    out = io.BytesIO()

    if fmt == "JPEG":
        # Lossless removal of metadata segments
        cleaned = strip_jpeg_metadata(data)
        out.write(cleaned)
    else:
        # PNG / TIFF: re-save without carrying info dict (text chunks / EXIF dropped)
        img.save(out, fmt)

    out.seek(0)
    base, ext = os.path.splitext(original_name)
    if not ext:
        ext = ".jpg"
    return out, tags_removed, f"clean_{base}{ext}"


def core_inject(data: bytes, original_name: str, preset: dict | None = None, custom_note: str | None = None):
    """
    Inject fake EXIF / GPS and/or a hidden secret note.
    Returns (bytesio, new_filename, converted_to_jpeg_bool).
    """
    src = Image.open(io.BytesIO(data))
    src_format = src.format or "JPEG"
    img = ImageOps.exif_transpose(src)                 # apply orientation, drop old EXIF
    if img.mode in ("RGBA", "P", "LA"):
        img = img.convert("RGB")

    exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}

    if preset:
        exif_dict["0th"][piexif.ImageIFD.Make] = preset["make"].encode()
        exif_dict["0th"][piexif.ImageIFD.Model] = preset["model"].encode()
        exif_dict["0th"][piexif.ImageIFD.Software] = preset["software"].encode()
        if preset.get("lat") is not None:
            lat, lon = preset["lat"], preset["lon"]
            exif_dict["GPS"][piexif.GPSIFD.GPSLatitudeRef] = b"N" if lat >= 0 else b"S"
            exif_dict["GPS"][piexif.GPSIFD.GPSLongitudeRef] = b"E" if lon >= 0 else b"W"
            exif_dict["GPS"][piexif.GPSIFD.GPSLatitude] = decimal_to_dms_rational(lat)
            exif_dict["GPS"][piexif.GPSIFD.GPSLongitude] = decimal_to_dms_rational(lon)

    if custom_note:
        note_b = b"ASCII\x00\x00\x00" + custom_note.encode("utf-8", "replace")
        exif_dict["Exif"][piexif.ExifIFD.UserComment] = note_b
        exif_dict["0th"][piexif.ImageIFD.ImageDescription] = custom_note.encode("utf-8", "replace")

    exif_bytes = piexif.dump(exif_dict)

    out = io.BytesIO()
    base, _ = os.path.splitext(original_name)
    converted = False
    # Only JPEG embeds EXIF reliably via piexif; convert other formats to JPEG.
    if src_format == "JPEG":
        _, ext = os.path.splitext(original_name)
        if not ext:
            ext = ".jpg"
        new_name = f"modified_{base}{ext}"
    else:
        new_name = f"modified_{base}.jpg"
        converted = True
    img.save(out, "JPEG", exif=exif_bytes, quality=95)
    out.seek(0)
    return out, new_name, converted


# ═══════════════════════════════════════════════════════════════════════════
#  KEYBOARDS & MESSAGES
# ═══════════════════════════════════════════════════════════════════════════
WELCOME = (
    f"🕵️‍♂️ <b>Spy Metadata Bot</b> {DIV}\n"
    "Welcome, operative.\n\n"
    "I can <b>extract</b>, <b>wipe</b>, and <b>inject</b> image metadata "
    "(EXIF / GPS / IPTC / XMP).\n\n"
    "⚠️ <b>Important:</b> Telegram <b>compresses</b> normal photos and "
    "<b>strips EXIF</b>. Always send your image as a <b>File / Document</b> "
    "(uncompressed JPEG / JPG / TIFF / PNG) for full functionality.\n\n"
    "Choose a mode below 👇"
)


def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [iBtn("🔍 Inspect Metadata (OSINT)", "mode_inspect", style="primary")],
        [iBtn("🛡️ Wipe Metadata (Privacy Shield)", "mode_wipe", style="success")],
        [iBtn("💉 Inject Fake Metadata & Secret Note", "mode_inject", style="primary")],
    ])


def footer_keyboard(actions):
    """Row of action buttons + a permanent 🏠 Main Menu button."""
    row = [iBtn(label, data, style) for (label, data, style) in actions]
    # Neutral actions (Main Menu) stay unstyled — only primary/success/danger are valid styles.
    return InlineKeyboardMarkup([row, [iBtn("🏠 Main Menu", "main_menu")]])


def quick_action_keyboard():
    return InlineKeyboardMarkup([
        [
            iBtn("🔍 Inspect", "quick_inspect", style="primary"),
            iBtn("🛡️ Clean", "quick_wipe", style="success"),
        ],
        [iBtn("💉 Fake Inject", "quick_inject", style="primary")],
        [iBtn("🏠 Main Menu", "main_menu")],
    ])


def inject_choice_keyboard():
    return InlineKeyboardMarkup([
        [
            iBtn("📍 Eiffel · iPhone 16 PM", "preset_eiffel", style="primary"),
            iBtn("📍 Area 51 · Canon R5", "preset_area51", style="primary"),
        ],
        [iBtn("📍 Everest · Sony A7S III", "preset_everest", style="primary")],
        [iBtn("✍️ Custom Secret Note", "inject_custom", style="primary")],
        [iBtn("🔙 Back", "back", style="danger")],
    ])


def cancel_keyboard():
    return InlineKeyboardMarkup([[iBtn("🔙 Cancel", "cancel", style="danger")]])


# ═══════════════════════════════════════════════════════════════════════════
#  HELPERS
# ═══════════════════════════════════════════════════════════════════════════
async def send_result(update, context, text, reply_markup=None, document=None, filename=None):
    """Send a text result, or a document with caption, to the active chat."""
    chat_id = update.effective_chat.id
    if document is not None:
        doc = InputFile(document, filename=filename) if filename else InputFile(document)
        await context.bot.send_document(
            chat_id=chat_id, document=doc, caption=text,
            parse_mode="HTML", reply_markup=reply_markup,
        )
    else:
        await context.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=reply_markup,
        )


def is_image_doc(doc) -> bool:
    if not doc:
        return False
    if doc.mime_type and doc.mime_type.startswith("image"):
        return True
    if doc.file_name and doc.file_name.lower().endswith(IMG_EXT):
        return True
    return False


# ═══════════════════════════════════════════════════════════════════════════
#  CONVERSATION HANDLERS
# ═══════════════════════════════════════════════════════════════════════════
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/start → sleek welcome banner + main menu."""
    context.user_data.clear()
    await update.message.reply_text(WELCOME, reply_markup=main_menu_keyboard(), parse_mode="HTML")
    return MENU


async def show_main_menu(update, context):
    """Return the user to the main menu (edits a callback message or replies)."""
    if update.callback_query:
        await update.callback_query.edit_message_text(
            WELCOME, reply_markup=main_menu_keyboard(), parse_mode="HTML"
        )
    else:
        await update.effective_message.reply_text(
            WELCOME, reply_markup=main_menu_keyboard(), parse_mode="HTML"
        )
    return MENU


async def choose_mode(update, context):
    """Main-menu mode button → remember the mode and ask for a file."""
    query = update.callback_query
    await query.answer()
    mode = query.data.split("_", 1)[1]          # mode_inspect → inspect
    context.user_data["mode"] = mode
    labels = {"inspect": "🔍 Inspect", "wipe": "🛡️ Wipe", "inject": "💉 Inject"}
    text = (
        f"{DIV}\n"
        f"<b>Mode:</b> {labels.get(mode, mode)}\n\n"
        "📎 Now <b>send your image as a File / Document</b> "
        "(uncompressed JPEG/JPG/TIFF/PNG).\n"
        "<i>Compressed photos won't carry EXIF.</i>"
    )
    await query.edit_message_text(text, reply_markup=cancel_keyboard(), parse_mode="HTML")
    return MENU


async def handle_file(update, context):
    """Catch an uploaded image; route it according to the active mode (or show quick actions)."""
    msg = update.message
    doc = msg.document
    photo = msg.photo[-1] if msg.photo else None

    if is_image_doc(doc):
        file_id = doc.file_id
        file_name = doc.file_name or "image.jpg"
        is_photo = False
    elif photo:
        file_id = photo.file_id
        file_name = "photo_compressed.jpg"
        is_photo = True
    else:
        await msg.reply_text(
            "⚠️ Please send an <b>image</b> (JPEG/JPG/TIFF/PNG) as a <b>Document</b>.",
            parse_mode="HTML",
        )
        return MENU

    try:
        tg_file = await context.bot.get_file(file_id)
        # NOTE: In python-telegram-bot >= 20, File.download_to_memory() requires a
        # mandatory `out` (BinaryIO) argument, so calling it with no args raises
        # TypeError on every file. download_as_bytearray() returns the bytes
        # directly and is the robust choice here.
        file_bytes = await tg_file.download_as_bytearray()
        buffer = io.BytesIO(file_bytes)
    except Exception as e:
        logger.error("Download failed: %s", e)
        await msg.reply_text("❌ Failed to download the file. Please try again.", parse_mode="HTML")
        return MENU

    context.user_data["file_bytes"] = buffer.getvalue()
    context.user_data["file_name"] = file_name
    context.user_data["is_photo"] = is_photo

    mode = context.user_data.get("mode")
    if mode == "inspect":
        return await process_inspect(update, context)
    if mode == "wipe":
        return await process_wipe(update, context)
    if mode == "inject":
        return await goto_inject_choice(update, context)
    return await show_quick_actions(update, context)


async def show_quick_actions(update, context):
    """File arrived without a chosen mode → offer 3 colored quick actions."""
    text = (
        f"{DIV}\n"
        "📥 <b>Image received.</b> Pick an action 👇\n"
        "<i>Tip: sending as a Document (uncompressed) gives accurate results.</i>"
    )
    await update.message.reply_text(text, reply_markup=quick_action_keyboard(), parse_mode="HTML")
    return MENU


async def action_handler(update, context):
    """Handle both `quick_*` (from quick actions) and `result_*` (from footers)."""
    query = update.callback_query
    await query.answer()
    action = query.data.split("_", 1)[1]         # quick_inspect → inspect
    if action == "inspect":
        return await process_inspect(update, context)
    if action == "wipe":
        return await process_wipe(update, context)
    if action == "inject":
        return await goto_inject_choice(update, context)
    return MENU


async def nav_handler(update, context):
    """Cancel / Back / Main Menu → reset mode and return to the main menu."""
    query = update.callback_query
    await query.answer()
    context.user_data.pop("mode", None)
    return await show_main_menu(update, context)


# ── Mode 1: Inspect ──────────────────────────────────────────────────────────
async def process_inspect(update, context):
    data = context.user_data.get("file_bytes")
    file_name = context.user_data.get("file_name", "image.jpg")
    is_photo = context.user_data.get("is_photo", False)

    result = core_inspect(data, file_name, is_photo)
    if result is None:
        text = NO_EXIF_MSG
    else:
        exif_dict, tag_count = result
        if tag_count == 0:
            text = NO_EXIF_MSG
        else:
            text = build_inspect_report(exif_dict, tag_count, file_name, is_photo, data)

    kb = footer_keyboard([
        ("🛡️ Clean", "result_wipe", "success"),
        ("💉 Inject", "result_inject", "primary"),
    ])
    await send_result(update, context, text, reply_markup=kb)
    context.user_data.pop("mode", None)
    return MENU


# ── Mode 2: Wipe ──────────────────────────────────────────────────────────
async def process_wipe(update, context):
    data = context.user_data["file_bytes"]
    original_name = context.user_data.get("file_name", "image.jpg")
    try:
        cleaned, removed, new_name = core_wipe(data, original_name)
    except Exception as e:
        logger.error("Wipe failed: %s", e)
        await send_result(update, context, "❌ Could not strip metadata from this file.")
        return MENU

    text = (
        f"🛡️ <b>PRIVACY SHIELD — DONE</b> {DIV}\n"
        f"✅ Removed <b>{removed}</b> metadata tag(s) (EXIF / GPS / IPTC / XMP).\n"
        f"📉 Image quality preserved (lossless for JPEG).\n\n"
        f"📎 Returning: <code>{html.escape(new_name)}</code>"
    )
    kb = footer_keyboard([
        ("🔍 Inspect", "result_inspect", "primary"),
        ("💉 Inject", "result_inject", "primary"),
    ])
    await send_result(update, context, text, reply_markup=kb, document=cleaned, filename=new_name)
    context.user_data.pop("mode", None)
    return MENU


# ── Mode 3: Inject ──────────────────────────────────────────────────────────
async def goto_inject_choice(update, context):
    text = (
        f"{DIV}\n"
        "💉 <b>INJECTOR</b> — pick a fake profile, or write your own secret note 👇\n"
        "<i>The secret note is hidden inside EXIF UserComment / ImageDescription.</i>"
    )
    await send_result(update, context, text, reply_markup=inject_choice_keyboard())
    return INJECT_CHOICE


async def preset_handler(update, context):
    query = update.callback_query
    await query.answer()
    key = query.data.split("_", 1)[1]            # preset_eiffel → eiffel
    preset = PRESETS.get(key)
    return await process_inject(update, context, preset=preset)


async def inject_custom_handler(update, context):
    query = update.callback_query
    await query.answer()
    text = (
        f"{DIV}\n"
        "✍️ <b>Type your secret note</b> below.\n"
        "It will be embedded invisibly in the image's EXIF.\n"
        "<i>(Or press Back / send /start to abort.)</i>"
    )
    await query.edit_message_text(text, reply_markup=cancel_keyboard(), parse_mode="HTML")
    return CUSTOM_NOTE


async def custom_note_handler(update, context):
    note = (update.message.text or "").strip()
    if not note:
        await update.message.reply_text("⚠️ Empty note — please type some text.", parse_mode="HTML")
        return CUSTOM_NOTE
    return await process_inject(update, context, custom_note=note)


async def process_inject(update, context, preset=None, custom_note=None):
    data = context.user_data["file_bytes"]
    original_name = context.user_data.get("file_name", "image.jpg")
    try:
        out, new_name, converted = core_inject(data, original_name, preset, custom_note)
    except Exception as e:
        logger.error("Inject failed: %s", e)
        await send_result(update, context, "❌ Could not inject metadata into this file.")
        return MENU

    info = []
    if preset:
        info.append(f"📍 <b>Fake GPS:</b> {html.escape(preset['label'])}")
        info.append(f"📷 <b>Fake Camera:</b> {html.escape(preset['make'])} {html.escape(preset['model'])}")
    if custom_note:
        info.append("🔐 <b>Secret note</b> embedded in UserComment / ImageDescription.")
    if converted:
        info.append("⚠️ Original was PNG — converted to JPEG so EXIF can be stored.")

    text = (
        f"💉 <b>FAKE DATA INJECTED</b> {DIV}\n"
        f"✅ Metadata written successfully.\n"
        + ("\n".join(info) + "\n\n" if info else "\n")
        + f"📎 Returning: <code>{html.escape(new_name)}</code>\n"
        f"<i>Open it in any EXIF viewer to see the planted data.</i>"
    )
    kb = footer_keyboard([
        ("🔍 Inspect", "result_inspect", "primary"),
        ("🛡️ Wipe", "result_wipe", "success"),
    ])
    await send_result(update, context, text, reply_markup=kb, document=out, filename=new_name)
    context.user_data.pop("mode", None)
    return MENU


# ── Global error handler ─────────────────────────────────────────────────────
async def error_handler(update, context):
    logger.error("Unhandled exception: %s", context.error)


# ═══════════════════════════════════════════════════════════════════════════
#  APPLICATION BOOTSTRAP
# ═══════════════════════════════════════════════════════════════════════════
def start_health_server():
    """
    Bind a tiny HTTP server on $PORT so Render's *Web Service* detects an open
    port and marks the deploy healthy. Uses Flask when available, with a
    zero-dependency stdlib fallback so the bot never crashes if Flask is absent.
    """
    port = int(os.getenv("PORT", "10000"))
    try:
        from flask import Flask
        flask_app = Flask(__name__)

        @flask_app.route("/")
        @flask_app.route("/healthz")
        def _health():
            return "Spy Metadata Bot is alive 🤖", 200

        logger.info("Health server (Flask) listening on port %s", port)
        flask_app.run(host="0.0.0.0", port=port)
    except Exception as exc:  # Flask missing/crashed → fall back to stdlib
        logger.warning("Flask unavailable (%s); using stdlib http.server on %s", exc, port)
        import http.server
        import socketserver

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write("Spy Metadata Bot is alive".encode("utf-8"))

            def log_message(self, *args):
                pass  # silence noisy access logs

        with socketserver.TCPServer(("0.0.0.0", port), _Handler) as httpd:
            httpd.serve_forever()


def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        logger.warning(
            "BOT_TOKEN is not set! Set the BOT_TOKEN environment variable "
            "or replace the placeholder before running."
        )

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            MENU: [
                CallbackQueryHandler(choose_mode, pattern="^mode_"),
                CallbackQueryHandler(action_handler, pattern="^(quick|result)_(inspect|wipe|inject)$"),
                CallbackQueryHandler(nav_handler, pattern="^(cancel|main_menu|back)$"),
                MessageHandler(filters.Document.IMAGE | filters.PHOTO, handle_file),
            ],
            INJECT_CHOICE: [
                CallbackQueryHandler(preset_handler, pattern="^preset_"),
                CallbackQueryHandler(inject_custom_handler, pattern="^inject_custom$"),
                CallbackQueryHandler(nav_handler, pattern="^(cancel|main_menu|back)$"),
                MessageHandler(filters.Document.IMAGE | filters.PHOTO, handle_file),
            ],
            CUSTOM_NOTE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, custom_note_handler),
                CallbackQueryHandler(nav_handler, pattern="^(cancel|main_menu|back)$"),
            ],
        },
        fallbacks=[CommandHandler("start", start)],
    )

    app.add_handler(conv)
    # Catch-all so stray callbacks (e.g. from an expired session) never crash.
    app.add_handler(CallbackQueryHandler(lambda u, c: u.callback_query.answer(), pattern=".*"))
    app.add_error_handler(error_handler)

    # Bind a tiny HTTP server on $PORT (Render Web Service needs an open port).
    # Runs in a daemon thread; the bot keeps polling in the main thread.
    threading.Thread(target=start_health_server, daemon=True).start()

    logger.info("Spy Metadata Bot is live — polling for updates…")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
