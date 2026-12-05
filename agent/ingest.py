"""Turn whatever arrived into text, before the pipeline sees it.

WhatsApp messages are not all text. In the sample data a payment confirmation is
a screenshot, a work order is a PDF and three messages are voice notes. Each of
those carries the information the agent needs to act.

    voice           -> SIE ASR    (openai/whisper-large-v3-turbo)
    photo / pdf     -> SIE OCR    (lightonai/LightOnOCR-3-4B)
    text            -> unchanged

`fixture_text: true` in data/messages.json means the sample ships a human
transcription instead of a media file, so the rest of the pipeline can be
evaluated without binaries in the repo. When a real `media_file` is present it
is transcribed for real and the fixture is ignored.

The `source` field on the result records which path was taken, so a demo can
show that the transcript came from SIE rather than from a fixture.
"""
from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]

AUDIO = {"voice", "audio"}
IMAGE = {"photo", "image", "pdf", "document"}


def resolve_media(msg: dict, media_root: str | pathlib.Path | None = None) -> pathlib.Path | None:
    name = msg.get("media_file")
    if not name:
        return None
    p = pathlib.Path(media_root or (ROOT / "data" / "media")) / name
    return p if p.exists() else None


def to_text(msg: dict, media_root=None, transcribe=None, ocr=None) -> dict:
    """Return {text, source, model, error}. Never raises: a message that cannot
    be read still has to reach the owner, so failure degrades to the fixture
    text and records why."""
    modality = msg.get("modality", "text")
    if modality == "text":
        return {"text": msg["text"], "source": "text", "model": None, "error": None}

    path = resolve_media(msg, media_root)
    if path is None:
        return {"text": msg["text"],
                "source": "fixture" if msg.get("fixture_text") else "text",
                "model": None, "error": None}

    from . import sie_tools
    transcribe = transcribe or sie_tools.transcribe
    ocr = ocr or sie_tools.ocr

    try:
        if modality in AUDIO:
            return {"text": transcribe(path), "source": "sie_asr",
                    "model": sie_tools.ASR_MODEL, "error": None}
        if modality in IMAGE:
            return {"text": ocr(path), "source": "sie_ocr",
                    "model": sie_tools.OCR_MODEL, "error": None}
    except Exception as e:                                       # noqa: BLE001
        return {"text": msg["text"], "source": "fixture_after_error",
                "model": None, "error": repr(e)[:200]}

    return {"text": msg["text"], "source": "text", "model": None, "error": None}


def prepare(msg: dict, **kw) -> dict:
    """A copy of the message with `text` replaced by the transcript, plus an
    `ingest` block describing where that text came from."""
    out = to_text(msg, **kw)
    return {**msg, "text": out["text"] or msg["text"], "ingest": out}
