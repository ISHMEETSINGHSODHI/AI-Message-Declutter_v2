"""Turn whatever arrived into text before the pipeline sees it.

    voice / audio   -> SIE ASR       openai/whisper-large-v3-turbo
    photo / image   -> SIE OCR       lightonai/LightOnOCR-3-4B
    pdf / document  -> SIE docling   text layer first, OCR if the PDF is scanned
    text            -> unchanged

Every path here was run against a real file: a Hindi voice note in WhatsApp's
own OGG/Opus format, a UPI payment screenshot, and both a text and a scanned
PDF work order (data/media/). Earlier versions of this module called the wrong
SIE operation and had never been exercised.

A caption sent with a photo or document is kept and put in front of the
extracted text, since it is usually the sender saying what the file is.

Fixture messages in data/messages.json carry a typed transcript and no file
(`fixture_text: true`). Those pass through unchanged, which keeps the
evaluation numbers comparable across runs.

Never raises. If a file cannot be read, `text` is empty and `error` says why,
so the caller can route it to the owner instead of classifying nothing.
"""
from __future__ import annotations

import html
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]

AUDIO = {"voice", "audio"}
IMAGE = {"photo", "image"}
DOCUMENT = {"pdf", "document"}

_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"[ \t]+")


def flatten_markup(text: str) -> str:
    """OCR returns markdown with HTML tables. Keep the words and numbers,
    drop the markup, so regexes and the classifier see plain text."""
    text = _TAG.sub(" ", text)
    text = html.unescape(text)
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    lines = [_SPACE.sub(" ", ln).strip() for ln in text.splitlines()]
    return " | ".join(ln for ln in lines if ln)


def resolve_media(msg: dict, media_root: str | pathlib.Path | None = None) -> pathlib.Path | None:
    name = msg.get("media_file")
    if not name:
        return None
    p = pathlib.Path(name)
    if not p.is_absolute():
        p = pathlib.Path(media_root or (ROOT / "data" / "media")) / name
    return p if p.exists() else None


def to_text(msg: dict, media_root=None, transcribe=None, ocr=None, read_document=None) -> dict:
    """Return {text, source, model, error}."""
    modality = msg.get("modality", "text")
    caption = (msg.get("caption") or "").strip()

    if modality == "text":
        return {"text": msg.get("text", ""), "source": "text", "model": None, "error": None}

    path = resolve_media(msg, media_root)
    if path is None:
        if msg.get("media_file"):
            return {"text": "", "source": "missing_file", "model": None,
                    "error": f"media file not found: {msg['media_file']}"}
        # sample data: a typed stand-in for the file
        return {"text": msg.get("text", ""),
                "source": "fixture" if msg.get("fixture_text") else "text",
                "model": None, "error": None}

    from . import sie_tools
    transcribe = transcribe or sie_tools.transcribe
    ocr = ocr or sie_tools.ocr
    read_document = read_document or sie_tools.read_document

    try:
        if modality in AUDIO:
            out = transcribe(path)
            text = out["text"] if isinstance(out, dict) else out
            model, source = sie_tools.ASR_MODEL, "sie_asr"
        elif modality in IMAGE:
            text, model, source = flatten_markup(ocr(path)), sie_tools.OCR_MODEL, "sie_ocr"
        elif modality in DOCUMENT:
            text = flatten_markup(read_document(path))
            model, source = sie_tools.DOC_MODEL, "sie_docling"
        else:
            return {"text": caption, "source": "unsupported", "model": None,
                    "error": f"no reader for modality {modality!r}"}
    except Exception as e:                                       # noqa: BLE001
        return {"text": caption, "source": "read_failed", "model": None, "error": repr(e)[:200]}

    text = (text or "").strip()
    if caption:
        text = f"{caption} | {text}" if text else caption
    return {"text": text, "source": source, "model": model,
            "error": None if text else "the model returned no text"}


def prepare(msg: dict, **kw) -> dict:
    """A copy of the message with `text` replaced by what was read from the
    file, plus an `ingest` block saying where that text came from."""
    out = to_text(msg, **kw)
    return {**msg, "text": out["text"], "ingest": out}
