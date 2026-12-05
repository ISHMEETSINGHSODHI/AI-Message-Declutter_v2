"""WhatsApp Cloud API: verify webhooks, parse them, download media, send replies.

Written against Meta's docs as of December 2026:
  - webhooks are signed with HMAC-SHA256 of the raw body using the app secret,
    in the X-Hub-Signature-256 header
  - delivery is at-least-once and retried for up to 7 days, so receivers must
    dedupe on the message id
  - since 2026 a sender may have a username instead of a visible phone number;
    their business-scoped user id (BSUID) arrives as `from_user_id`, and you can
    send to it with `recipient` instead of `to`
  - free-form replies only work inside the 24-hour customer service window;
    outside it the API returns error 131047

Sending defaults to DRY RUN. Nothing reaches WhatsApp until WHATSAPP_DRY_RUN=0
and a token and phone number id are set.
"""
from __future__ import annotations

import hashlib
import hmac
import mimetypes
import os
import pathlib
import re
import uuid
from datetime import datetime

import httpx

GRAPH = "https://graph.facebook.com"
WINDOW_CLOSED = 131047


def _truthy(v: str | None) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- signatures
def sign(body: bytes, app_secret: str) -> str:
    """The header value Meta would send. Used by the simulator and the tests."""
    return "sha256=" + hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(body: bytes, header: str | None, app_secret: str) -> bool:
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    return hmac.compare_digest(sign(body, app_secret), header)


# -------------------------------------------------------------------- parsing
MODALITY = {"text": "text", "audio": "voice", "image": "photo", "document": "pdf",
            "video": "video", "interactive": "text", "button": "text",
            "location": "location", "contacts": "contacts"}
IGNORED = {"reaction", "sticker", "unsupported", "system", "request_welcome", "ephemeral"}
MEDIA = {"audio", "image", "document", "video"}


def _e164(phone: str | None) -> str | None:
    if not phone:
        return None
    return phone if phone.startswith("+") else "+" + phone


def _local_iso(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return datetime.now().isoformat(timespec="seconds")


def parse_webhook(payload: dict) -> dict:
    """Meta's payload -> {messages, statuses, ignored}, each message in the same
    shape as data/messages.json so the pipeline cannot tell live from sample."""
    out = {"messages": [], "statuses": [], "ignored": []}
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return out

    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            if change.get("field") != "messages":
                continue                         # echoes, account updates, history sync
            v = change.get("value") or {}
            names = {}
            for c in v.get("contacts") or []:
                name = (c.get("profile") or {}).get("name")
                for key in (c.get("wa_id"), c.get("user_id")):
                    if key:
                        names[key] = name

            for m in v.get("messages") or []:
                mtype = m.get("type")
                if mtype in IGNORED:
                    out["ignored"].append({"id": m.get("id"), "type": mtype})
                    continue
                body = m.get(mtype) or {}
                text, caption, media = "", None, None
                if mtype == "text":
                    text = body.get("body", "")
                elif mtype in MEDIA:
                    caption = body.get("caption")
                    media = {"id": body.get("id"), "mime_type": body.get("mime_type"),
                             "filename": body.get("filename"), "voice": body.get("voice")}
                elif mtype == "interactive":
                    picked = body.get("button_reply") or body.get("list_reply") or {}
                    text = picked.get("title", "")
                elif mtype == "button":
                    text = body.get("text", "")
                elif mtype == "location":
                    text = " ".join(x for x in ("[location]", body.get("name"), body.get("address")) if x)
                elif mtype == "contacts":
                    text = "[shared a contact card]"

                modality = MODALITY.get(mtype, mtype)
                if mtype == "document" and (media or {}).get("mime_type") != "application/pdf":
                    modality = "document"

                phone, bsuid = m.get("from"), m.get("from_user_id")
                out["messages"].append({
                    "id": m.get("id"),
                    "sender_phone": _e164(phone),
                    "sender_bsuid": bsuid,
                    "sender_name": names.get(phone) or names.get(bsuid),
                    "wa_type": mtype,
                    "modality": modality,
                    "text": text,
                    "caption": caption,
                    "media": media,
                    "media_file": None,
                    "fixture_text": False,
                    "language": None,
                    "received_at": _local_iso(m.get("timestamp")),
                    "reply_to": (m.get("context") or {}).get("id"),
                    "expected": {},
                    "duplicate_of": None,
                })

            for s in v.get("statuses") or []:
                out["statuses"].append({
                    "id": s.get("id"), "status": s.get("status"),
                    "recipient": s.get("recipient_id"), "timestamp": s.get("timestamp"),
                    "errors": s.get("errors") or [], "pricing": s.get("pricing")})
    return out


# --------------------------------------------------------------------- client
_EXT = {"audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/aac": ".aac",
        "audio/amr": ".amr", "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
        "application/pdf": ".pdf"}
_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


class WhatsAppClient:
    """Configured from the environment:

        WHATSAPP_TOKEN            system-user access token (never commit it)
        WHATSAPP_PHONE_NUMBER_ID  the business number's id, not the number itself
        WHATSAPP_API_VERSION      default v27.0
        WHATSAPP_DRY_RUN          default 1: record what would be sent, send nothing
        WHATSAPP_MEDIA_STUB_DIR   test only: read media from here instead of Meta
    """

    def __init__(self, token=None, phone_number_id=None, dry_run=None, api_version=None,
                 media_dir=None, stub_dir=None, timeout: float = 30.0):
        self.token = token if token is not None else os.getenv("WHATSAPP_TOKEN", "")
        self.phone_number_id = (phone_number_id if phone_number_id is not None
                                else os.getenv("WHATSAPP_PHONE_NUMBER_ID", ""))
        self.dry_run = (_truthy(os.getenv("WHATSAPP_DRY_RUN", "1"))
                        if dry_run is None else bool(dry_run))
        self.api_version = api_version or os.getenv("WHATSAPP_API_VERSION", "v27.0")
        root = pathlib.Path(__file__).resolve().parents[1]
        self.media_dir = pathlib.Path(media_dir or root / "var" / "media")
        stub = stub_dir if stub_dir is not None else os.getenv("WHATSAPP_MEDIA_STUB_DIR")
        self.stub_dir = pathlib.Path(stub) if stub else None
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.token and self.phone_number_id)

    def _auth(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    # ---------------------------------------------------------------- media
    def download_media(self, media_id: str, mime_type: str | None = None) -> pathlib.Path:
        """Two calls: the media id gives a short-lived URL, and that URL needs
        the same bearer token. Saved under var/media so it can be re-read."""
        safe = _SAFE.sub("_", str(media_id))
        if self.stub_dir is not None:
            hits = sorted(self.stub_dir.glob(f"{safe}.*"))
            if not hits:
                raise FileNotFoundError(f"no stub media for {media_id} in {self.stub_dir}")
            return hits[0]
        if not self.token:
            raise RuntimeError("WHATSAPP_TOKEN is not set, cannot download media")

        meta = httpx.get(f"{GRAPH}/{self.api_version}/{media_id}", headers=self._auth(),
                         timeout=self.timeout)
        meta.raise_for_status()
        info = meta.json()
        data = httpx.get(info["url"], headers=self._auth(), timeout=self.timeout,
                         follow_redirects=True)
        data.raise_for_status()

        mime = (info.get("mime_type") or mime_type or "").split(";")[0].strip()
        ext = _EXT.get(mime) or mimetypes.guess_extension(mime) or ".bin"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        path = self.media_dir / f"{safe}{ext}"
        path.write_bytes(data.content)
        return path

    # ----------------------------------------------------------------- send
    def send_text(self, body: str, to: str | None = None, recipient: str | None = None,
                  reply_to: str | None = None) -> dict:
        """Returns {ok, wamid, dry_run, code, error, window_closed}.

        `to` is a phone number; `recipient` is a BSUID for senders who hide
        their number behind a username. `reply_to` quotes the message being
        answered, which is how a reply reads naturally in a busy chat."""
        if not (to or recipient):
            return {"ok": False, "error": "no phone number or BSUID to send to", "code": None}
        payload = {"messaging_product": "whatsapp", "recipient_type": "individual",
                   "type": "text", "text": {"body": body, "preview_url": False}}
        if to:
            payload["to"] = to
        else:
            payload["recipient"] = recipient
        if reply_to and not str(reply_to).startswith(("wamid.SIM", "sim.")):
            payload["context"] = {"message_id": reply_to}

        if self.dry_run:
            return {"ok": True, "wamid": f"dryrun.{uuid.uuid4().hex[:16]}", "dry_run": True,
                    "payload": payload, "code": None, "error": None}
        if not self.configured:
            return {"ok": False, "dry_run": False, "code": None,
                    "error": "WHATSAPP_TOKEN or WHATSAPP_PHONE_NUMBER_ID is not set"}
        try:
            r = httpx.post(f"{GRAPH}/{self.api_version}/{self.phone_number_id}/messages",
                           headers=self._auth(), json=payload, timeout=self.timeout)
        except httpx.HTTPError as e:
            return {"ok": False, "dry_run": False, "code": None, "error": repr(e)[:200]}
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400 or "error" in data:
            err = data.get("error") or {}
            code = err.get("code")
            return {"ok": False, "dry_run": False, "code": code,
                    "error": err.get("message") or r.text[:200],
                    "window_closed": code == WINDOW_CLOSED}
        return {"ok": True, "dry_run": False, "code": None, "error": None,
                "wamid": (data.get("messages") or [{}])[0].get("id")}
