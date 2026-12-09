"""견적 수신함: 「견적」 라벨 메일만 읽기 전용으로 가져와 한 번만 등록하고, 첨부는 원본 그대로 보관한다."""
import base64
import hashlib
from pathlib import Path


from hub.db.rnbd_quotes import Quote, QuoteAttachment
from hub.services.rnbd_inbox import GmailReader, ingest, refresh_access_token
from tests.conftest import NOW

PDF = b"%PDF-1.7 fake quote"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _message(mid, subject="[견적] MOX 센서", attachments=(("quote.pdf", "application/pdf", PDF),)):
    parts = [{"mimeType": "text/plain", "filename": "", "body": {"data": _b64("견적서 첨부합니다".encode())}}]
    for i, (name, mime, data) in enumerate(attachments):
        parts.append({"mimeType": mime, "filename": name,
                      "body": {"attachmentId": f"att-{mid}-{i}", "size": len(data)}})
    return {"id": mid, "threadId": f"t-{mid}", "internalDate": "1796000000000",
            "payload": {"mimeType": "multipart/mixed", "headers": [
                {"name": "From", "value": "Vendor Sales <sales@vendor.example>"},
                {"name": "Subject", "value": subject}], "parts": parts}}


class FakeGmail:
    def __init__(self, messages, attachments):
        self.messages, self.attachments, self.calls = messages, attachments, []

    def __call__(self, path, params):
        self.calls.append((path, params))
        if path == "users/me/messages":
            return {"messages": [{"id": m["id"]} for m in self.messages]}
        if "/attachments/" in path:
            return {"data": _b64(self.attachments[path.rsplit("/", 1)[1]])}
        mid = path.rsplit("/", 1)[1]
        return next(m for m in self.messages if m["id"] == mid)


def _reader(fake):
    return GmailReader(call=fake, label="견적")


def test_only_the_quote_label_is_listed(db, tmp_path):
    fake = FakeGmail([], {})
    ingest(db, _reader(fake), tmp_path, NOW)
    path, params = fake.calls[0]
    assert path == "users/me/messages" and params["q"] == "label:견적 -in:spam -in:trash"


def test_new_mail_becomes_a_quote_with_its_attachment_kept_by_hash(db, tmp_path):
    fake = FakeGmail([_message("m1")], {"att-m1-0": PDF})
    assert ingest(db, _reader(fake), tmp_path, NOW) == 1

    quote = db.query(Quote).one()
    assert quote.gmail_message_id == "m1" and quote.from_addr == "Vendor Sales <sales@vendor.example>"
    assert quote.subject == "[견적] MOX 센서" and "견적서 첨부" in quote.body_text
    assert quote.status == "received"
    att = db.query(QuoteAttachment).one()
    digest = hashlib.sha256(PDF).hexdigest()
    assert att.sha256 == digest and att.filename == "quote.pdf" and att.size_bytes == len(PDF)
    assert open(att.stored_path, "rb").read() == PDF
    assert att.stored_path.startswith(str(tmp_path))


def test_the_same_mail_is_registered_only_once(db, tmp_path):
    fake = FakeGmail([_message("m1")], {"att-m1-0": PDF})
    ingest(db, _reader(fake), tmp_path, NOW)
    assert ingest(db, _reader(fake), tmp_path, NOW) == 0
    assert db.query(Quote).count() == 1
    fetched = [p for p, _ in fake.calls if p == "users/me/messages/m1"]
    assert len(fetched) == 1


def test_attachment_names_cannot_choose_where_files_are_written(db, tmp_path):
    evil = (("../../.ssh/authorized_keys", "application/pdf", PDF),)
    fake = FakeGmail([_message("m2", attachments=evil)], {"att-m2-0": PDF})
    ingest(db, _reader(fake), tmp_path / "store", NOW)
    att = db.query(QuoteAttachment).one()
    assert att.stored_path.startswith(str(tmp_path / "store"))
    assert ".." not in att.stored_path and "authorized_keys" not in att.stored_path


def test_unsupported_or_oversized_attachments_are_skipped(db, tmp_path):
    atts = (("run.exe", "application/octet-stream", b"MZ"), ("big.pdf", "application/pdf", b"x" * 11))
    fake = FakeGmail([_message("m3", attachments=atts)], {"att-m3-0": b"MZ", "att-m3-1": b"x" * 11})
    ingest(db, GmailReader(call=fake, label="견적", max_attachment_bytes=10), tmp_path, NOW)
    assert db.query(Quote).count() == 1
    assert db.query(QuoteAttachment).count() == 0
    assert not any("/attachments/" in p for p, _ in fake.calls)


def test_reader_never_calls_anything_but_reads(db, tmp_path):
    fake = FakeGmail([_message("m4")], {"att-m4-0": PDF})
    ingest(db, _reader(fake), tmp_path, NOW)
    assert all(not any(w in p for w in ("modify", "trash", "send", "delete", "batch")) for p, _ in fake.calls)


def test_refresh_token_exchange_posts_the_client_credentials():
    seen = {}

    def post(url, form):
        seen.update(url=url, form=form)
        return {"access_token": "ya29.x", "expires_in": 3599}
    token = refresh_access_token("cid", "csecret", "rtoken", post=post)
    assert token == "ya29.x"
    assert seen["url"] == "https://oauth2.googleapis.com/token"
    assert seen["form"] == {"client_id": "cid", "client_secret": "csecret", "refresh_token": "rtoken",
                            "grant_type": "refresh_token"}


def test_reader_repr_has_no_secrets():
    assert "rtoken" not in repr(GmailReader(call=lambda p, q: {}, label="견적"))


def test_inbox_is_off_until_gmail_is_configured(settings):
    from hub.rnbd_inbox_worker import reader_from
    assert reader_from(settings) is None
    ready = settings.model_copy(update={"gmail_client_id": "cid", "gmail_client_secret": "GOCSPX-zz9",
                                        "gmail_refresh_token": "1//rt-zz9"})
    reader = reader_from(ready, post=lambda url, form: {"access_token": "ya29"})
    assert reader is not None and reader.label == "견적"
    assert "GOCSPX-zz9" not in repr(ready) and "1//rt-zz9" not in repr(ready)


def test_listing_follows_pages(db, tmp_path):
    pages = {None: {"messages": [{"id": "a"}], "nextPageToken": "p2"}, "p2": {"messages": [{"id": "b"}]}}

    def call(path, params):
        return pages[params.get("pageToken")]
    assert GmailReader(call=call, label="견적").list_ids() == ["a", "b"]


def test_a_mail_with_too_many_attachment_bytes_keeps_only_what_fits(db, tmp_path):
    atts = tuple((f"q{i}.pdf", "application/pdf", b"%PDF" + bytes([i]) * 4) for i in range(3))
    fake = FakeGmail([_message("m5", attachments=atts)], {f"att-m5-{i}": atts[i][2] for i in range(3)})
    ingest(db, GmailReader(call=fake, label="견적", max_mail_bytes=17), tmp_path, NOW)
    assert db.query(QuoteAttachment).count() == 2


def test_stored_files_and_folders_are_owner_only(db, tmp_path):
    import stat
    fake = FakeGmail([_message("m6")], {"att-m6-0": PDF})
    ingest(db, _reader(fake), tmp_path / "store", NOW)
    att = db.query(QuoteAttachment).one()
    assert stat.S_IMODE(Path(att.stored_path).stat().st_mode) == 0o600
    assert stat.S_IMODE(Path(att.stored_path).parent.stat().st_mode) == 0o700


def test_extra_query_narrows_the_label(db, tmp_path):
    fake = FakeGmail([], {})
    ingest(db, GmailReader(call=fake, label="견적", extra_query="-from:q-solutions.net"), tmp_path, NOW)
    assert fake.calls[0][1]["q"] == "label:견적 -in:spam -in:trash -from:q-solutions.net"


def test_a_reply_carrying_the_same_quote_file_is_marked_duplicate(db, tmp_path):
    fake = FakeGmail([_message("m7"), _message("m8", subject="RE: [견적] MOX 센서")],
                     {"att-m7-0": PDF, "att-m8-0": PDF})
    ingest(db, _reader(fake), tmp_path, NOW)
    first, reply = db.query(Quote).order_by(Quote.id).all()
    assert first.status == "received" and reply.status == "duplicate"


def test_a_reply_with_a_new_file_is_a_new_quote(db, tmp_path):
    fake = FakeGmail([_message("m9"), _message("m10")], {"att-m9-0": PDF, "att-m10-0": PDF + b" rev2"})
    ingest(db, _reader(fake), tmp_path, NOW)
    assert [q.status for q in db.query(Quote).order_by(Quote.id)] == ["received", "received"]


def test_the_inbox_process_loads_every_table_its_rows_point_at():
    """수신함은 별도 프로세스라 다른 모듈이 테이블을 미리 불러 주지 않는다."""
    import subprocess
    import sys
    code = ("import hub.rnbd_inbox_worker\n"
            "from hub.db.rnbd_quotes import Quote, QuoteLine\n"
            "print([fk.column.table.name for t in (Quote.__table__, QuoteLine.__table__) for fk in t.foreign_keys])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr[-500:]
    assert "products" in out.stdout and "work_bom_lines" in out.stdout


def test_attachment_names_are_stored_in_composed_form(db, tmp_path):
    import unicodedata
    nfd = unicodedata.normalize("NFD", "견적서.pdf")
    fake = FakeGmail([_message("m11", attachments=((nfd, "application/pdf", PDF),))], {"att-m11-0": PDF})
    ingest(db, _reader(fake), tmp_path, NOW)
    assert db.query(QuoteAttachment).one().filename == "견적서.pdf"
