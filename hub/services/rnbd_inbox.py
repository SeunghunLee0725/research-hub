"""견적 수신함: cto@ 메일함에서 「견적」 라벨 메일만 Gmail API(gmail.readonly)로 읽어 견적으로 등록한다.

메일을 고치거나 지우거나 보내는 호출은 없다(권한도 읽기 전용이다). 처리 여부는 Gmail 라벨이 아니라
quotes.gmail_message_id 로 판단한다. 첨부는 내용 해시로 이름 붙여 저장하므로 메일 쪽 파일 이름이
저장 위치를 정할 수 없다.
"""
import base64
import hashlib
import json
import logging
import os
import re
import unicodedata
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from hub.db.rnbd_quotes import Quote, QuoteAttachment

log = logging.getLogger(__name__)

GmailCall = Callable[[str, Mapping[str, Any]], dict]
FormPost = Callable[[str, Mapping[str, str]], dict]

_GMAIL = "https://gmail.googleapis.com/gmail/v1/"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_EXT_BY_MIME = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-excel": ".xls",
    "text/csv": ".csv",
    "image/png": ".png",
    "image/jpeg": ".jpg",
}
_ALLOWED_EXT = set(_EXT_BY_MIME.values())
_SAFE_EXT = re.compile(r"\.[a-z0-9]{1,5}")
_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_MAX_MAIL_BYTES = 50 * 1024 * 1024
_MAX_LISTED = 500


def _form_post(url: str, form: Mapping[str, str]) -> dict:
    request = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read())


def refresh_access_token(client_id: str, client_secret: str, refresh_token: str, post: FormPost | None = None) -> str:
    body = (post or _form_post)(_TOKEN_URL, {"client_id": client_id, "client_secret": client_secret,
                                             "refresh_token": refresh_token, "grant_type": "refresh_token"})
    return body["access_token"]


def gmail_call(access_token: Callable[[], str]) -> GmailCall:
    def call(path: str, params: Mapping[str, Any]) -> dict:
        url = _GMAIL + path + ("?" + urllib.parse.urlencode(params) if params else "")
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token()}"}, method="GET")
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    return call


def _decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _walk(part: Mapping) -> Iterator[Mapping]:
    yield part
    for child in part.get("parts") or []:
        yield from _walk(child)


def _extension(filename: str, mime: str) -> str | None:
    suffix = Path(filename.replace("\\", "/")).suffix.lower()
    if suffix in _ALLOWED_EXT:
        return suffix
    return _EXT_BY_MIME.get(mime)


class GmailReader:
    def __init__(self, call: GmailCall, label: str, max_attachment_bytes: int = _MAX_ATTACHMENT_BYTES,
                 max_mail_bytes: int = _MAX_MAIL_BYTES, max_listed: int = _MAX_LISTED, extra_query: str = ""):
        self._call, self.label, self.extra_query = call, label, extra_query.strip()
        self.max_attachment_bytes, self.max_mail_bytes, self._max_listed = (max_attachment_bytes, max_mail_bytes,
                                                                            max_listed)

    def __repr__(self) -> str:
        return f"GmailReader(label={self.label!r})"

    def list_ids(self) -> list[str]:
        ids: list[str] = []
        token = None
        while len(ids) < self._max_listed:
            query = f"label:{self.label} -in:spam -in:trash" + (f" {self.extra_query}" if self.extra_query else "")
            params = {"q": query, "maxResults": 100}
            body = self._call("users/me/messages", {**params, "pageToken": token} if token else params)
            ids.extend(m["id"] for m in body.get("messages") or [])
            token = body.get("nextPageToken")
            if not token:
                break
        return ids[:self._max_listed]

    def get(self, message_id: str) -> dict:
        return self._call(f"users/me/messages/{_q(message_id)}", {"format": "full"})

    def attachment(self, message_id: str, attachment_id: str) -> bytes:
        body = self._call(f"users/me/messages/{_q(message_id)}/attachments/{_q(attachment_id)}", {})
        return _decode(body["data"])


def _q(segment: str) -> str:
    return urllib.parse.quote(segment, safe="")


def _store(data: bytes, ext: str, store_dir: Path) -> tuple[str, Path]:
    digest = hashlib.sha256(data).hexdigest()
    target = store_dir / digest[:2] / f"{digest}{ext}"
    store_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.parent.mkdir(exist_ok=True, mode=0o700)
    if not target.exists():
        tmp = target.with_suffix(target.suffix + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        tmp.replace(target)
    return digest, target


def _register(db: Session, reader: GmailReader, message: dict, store_dir: Path) -> Quote:
    payload = message.get("payload") or {}
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers") or []}
    parts = list(_walk(payload))
    body = "\n".join(_decode(p["body"]["data"]).decode("utf-8", errors="replace")
                     for p in parts if p.get("mimeType") == "text/plain" and (p.get("body") or {}).get("data"))
    quote = Quote(gmail_message_id=message["id"], gmail_thread_id=message.get("threadId"),
                  from_addr=headers.get("from", "")[:320], subject=headers.get("subject", ""),
                  received_at=datetime.fromtimestamp(int(message["internalDate"]) / 1000, tz=timezone.utc),
                  body_text=body or None)
    db.add(quote)
    db.flush()
    seen: set[str] = set()
    total = 0
    for part in parts:
        att_id = (part.get("body") or {}).get("attachmentId")
        raw_name = unicodedata.normalize("NFC", part.get("filename") or "")
        filename = os.path.basename(raw_name.replace("\\", "/"))[:255]
        ext = _extension(filename, part.get("mimeType", ""))
        if not att_id or not filename or ext is None:
            continue
        if (part["body"].get("size") or 0) > reader.max_attachment_bytes:
            log.warning("견적 %s 첨부 %s 이 너무 커서 건너뜁니다", message["id"], filename)
            continue
        if total + (part["body"].get("size") or 0) > reader.max_mail_bytes:
            log.warning("견적 %s 첨부 합계가 한도를 넘어 %s 부터 건너뜁니다", message["id"], filename)
            break
        data = reader.attachment(message["id"], att_id)
        if len(data) > reader.max_attachment_bytes or total + len(data) > reader.max_mail_bytes:
            break
        total += len(data)
        digest, path = _store(data, ext, store_dir)
        if digest in seen:
            continue
        seen.add(digest)
        db.add(QuoteAttachment(quote_id=quote.id, filename=filename, mime_type=part.get("mimeType", "")[:128],
                               sha256=digest, size_bytes=len(data), stored_path=str(path)))
    if seen and _all_seen_before(db, quote.id, seen):
        quote.status = "duplicate"  # 회신에 같은 견적서가 다시 붙어 온 경우: 다시 추출하지 않는다
    return quote


def _all_seen_before(db: Session, quote_id: int, digests: set[str]) -> bool:
    earlier = set(db.scalars(select(QuoteAttachment.sha256).where(QuoteAttachment.sha256.in_(digests),
                                                                  QuoteAttachment.quote_id != quote_id)))
    return digests <= earlier


def ingest(db: Session, reader: GmailReader, store_dir: Path, now: datetime) -> int:
    """새 견적 메일을 등록하고 등록한 수를 돌려준다. 한 통이 실패해도 나머지는 계속한다."""
    ids = reader.list_ids()
    if not ids:
        return 0
    known = set(db.scalars(select(Quote.gmail_message_id).where(Quote.gmail_message_id.in_(ids))))
    added = 0
    for message_id in ids:
        if message_id in known:
            continue
        try:
            _register(db, reader, reader.get(message_id), Path(store_dir))
            db.commit()
            added += 1
        except Exception:
            db.rollback()
            log.exception("견적 메일 %s 등록 실패", message_id)
    return added
