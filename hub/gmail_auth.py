"""cto@ 메일함 읽기 승인을 처음 한 번 받는다(맥에서 실행).

    uv run python -m hub.gmail_auth ~/Downloads/client_secret_....json ~/gmail-refresh-token

브라우저로 승인 화면을 열고, 127.0.0.1 로 돌아온 코드를 refresh token 으로 바꿔 파일(권한 600)에 쓴다.
토큰은 화면에 찍지 않는다. 요청하는 권한은 gmail.readonly 하나다.
"""
import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import urllib.parse
import webbrowser
from collections.abc import Callable, Mapping
from pathlib import Path

from hub.services.rnbd_inbox import _form_post

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN = "https://oauth2.googleapis.com/token"


def auth_url(client_id: str, redirect_uri: str, challenge: str, state: str) -> str:
    return _AUTH + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "scope": SCOPE,
        "code_challenge": challenge, "code_challenge_method": "S256", "access_type": "offline",
        "prompt": "consent", "login_hint": "cto@q-solutions.net", "state": state})


def exchange_code(client_id: str, client_secret: str, code: str, verifier: str, redirect_uri: str,
                  post: Callable[[str, Mapping[str, str]], dict] | None = None) -> str:
    body = (post or _form_post)(_TOKEN, {"client_id": client_id, "client_secret": client_secret, "code": code,
                                         "code_verifier": verifier, "redirect_uri": redirect_uri,
                                         "grant_type": "authorization_code"})
    granted = set((body.get("scope") or "").split())
    if granted != {SCOPE}:
        raise ValueError(f"읽기 전용 외의 권한이 함께 승인되었습니다: {sorted(granted)}")
    return body["refresh_token"]


def load_client(path: Path) -> tuple[str, str]:
    data = json.loads(Path(path).read_text())
    section = data.get("installed") or data.get("web") or {}
    return section["client_id"], section["client_secret"]


def save_refresh_token(token: str, out: Path) -> None:
    out = Path(out)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    os.chmod(out, 0o600)


def _wait_for_code(port: int, state: str) -> str:
    result: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            ok = q.get("state") == [state] and "code" in q
            if ok:
                result["code"] = q["code"][0]
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("승인을 받았습니다. 이 창을 닫아도 됩니다.".encode() if ok else "잘못된 응답입니다.".encode())

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", port), Handler) as server:
        while "code" not in result:
            server.handle_request()
    return result["code"]


def main(argv: list[str]) -> int:
    client_file, out = Path(argv[0]).expanduser(), Path(argv[1]).expanduser()
    client_id, client_secret = load_client(client_file)
    port = 8765
    redirect = f"http://127.0.0.1:{port}"
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(16)
    url = auth_url(client_id, redirect, challenge, state)
    print("브라우저에서 cto@q-solutions.net 으로 로그인해 허용을 누르세요:\n" + url, flush=True)
    webbrowser.open(url)
    code = _wait_for_code(port, state)
    save_refresh_token(exchange_code(client_id, client_secret, code, verifier, redirect), out)
    print(f"refresh token 을 {out} 에 저장했습니다(권한 600).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
