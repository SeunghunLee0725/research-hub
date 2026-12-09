"""처음 한 번 하는 Google 승인: 메일 읽기 권한 하나만 요청하고, 받은 토큰은 화면이 아니라 파일에 쓴다."""
import json
import stat
import urllib.parse

from hub.gmail_auth import SCOPE, auth_url, exchange_code, load_client, save_refresh_token


def test_auth_url_asks_only_for_read_only_mail_with_pkce():
    url = auth_url("cid.apps.googleusercontent.com", "http://127.0.0.1:8765", "challenge123", "state9")
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert SCOPE == "https://www.googleapis.com/auth/gmail.readonly"
    assert q["scope"] == [SCOPE]
    assert q["code_challenge"] == ["challenge123"] and q["code_challenge_method"] == ["S256"]
    assert q["access_type"] == ["offline"] and q["prompt"] == ["consent"]
    assert q["login_hint"] == ["cto@q-solutions.net"] and q["state"] == ["state9"]


def test_exchange_posts_code_and_verifier():
    seen = {}

    def post(url, form):
        seen.update(url=url, form=form)
        return {"refresh_token": "1//r", "scope": SCOPE}
    assert exchange_code("cid", "sec", "code1", "verifier1", "http://127.0.0.1:8765", post=post) == "1//r"
    assert seen["form"]["code_verifier"] == "verifier1" and seen["form"]["grant_type"] == "authorization_code"


def test_exchange_refuses_a_grant_with_more_than_read_only_scope():
    import pytest

    def post(url, form):
        return {"refresh_token": "1//r", "scope": SCOPE + " https://mail.google.com/"}
    with pytest.raises(ValueError):
        exchange_code("cid", "sec", "c", "v", "http://127.0.0.1:1", post=post)


def test_client_file_from_google_console_is_read(tmp_path):
    f = tmp_path / "client_secret.json"
    f.write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "sec"}}))
    assert load_client(f) == ("cid", "sec")


def test_refresh_token_is_written_owner_only(tmp_path):
    out = tmp_path / "gmail-refresh-token"
    save_refresh_token("1//secret", out)
    assert out.read_text() == "1//secret"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
