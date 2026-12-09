"""ERP 읽기 전용 클라이언트.

ERP 는 R&BD AI 의 데이터 원천이고, 읽기만 한다(GET). 부를 수 있는 경로는 아래 허용 목록뿐이다.
ERP 쪽 토큰도 범위와 민감 경로를 막지만, 여기서 한 번 더 좁혀 실수로 다른 데이터를 끌어오지 않게 한다.
판단에 쓴 응답은 snapshot() 으로 그때 모습 그대로 저장한다.
"""
import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from sqlalchemy.orm import Session

from hub.config import Settings
from hub.db.rnbd import ErpSnapshot

Fetch = Callable[[str, Mapping[str, str], float], tuple[int, bytes]]

# {x} 는 경로 한 마디(숫자 id). 새 경로는 ERP 의 급여·인사 데이터가 섞이지 않는지 보고 더한다.
ALLOWED_PATHS = (
    "/v1/research/projects",
    "/v1/research/projects/{id}",
    "/v1/research/projects/{id}/budget-utilization",
    "/v1/research/projects/{id}/budget-table",
    "/v1/research/projects/{id}/budget-plans",
    "/v1/research/projects/{id}/execution-detail",
    "/v1/research/projects/{id}/phases",
    "/v1/research/budget-categories",
    "/v1/research/budget-categories/tree",
    "/v1/manufacturing/items",
    "/v1/manufacturing/boms/{id}",
    "/v1/manufacturing/boms/{id}/availability",
    "/v1/manufacturing/inventory",
    "/v1/manufacturing/suppliers",
    "/v1/manufacturing/purchase-requests",
    "/v1/manufacturing/purchase-requests/{id}/detail",
    "/v1/manufacturing/purchase-orders",
    "/v1/manufacturing/purchase-orders/{id}/lines",
)
_ALLOWED = tuple(re.compile("^" + re.escape(p).replace(re.escape("{id}"), r"\d+") + "$") for p in ALLOWED_PATHS)
_LOCAL_HOSTS = {"localhost", "127.0.0.1"}
_MAX_ERROR_BODY = 300


class ErpError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _urllib_fetch(url: str, headers: Mapping[str, str], timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        raise ErpError(f"ERP 에 연결하지 못했습니다: {e.reason}") from None


def canonical_sha256(data: Any) -> str:
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class ErpClient:
    def __init__(self, base_url: str, token: str, fetch: Fetch | None = None, timeout: float = 20.0):
        if not base_url or not token:
            raise ErpError("ERP 주소와 토큰이 모두 있어야 합니다")
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS):
            raise ErpError("ERP 주소는 https 여야 합니다(로컬 ERP 만 http 허용)")
        self._base = base_url.rstrip("/")
        self._token = token
        self._fetch = fetch or _urllib_fetch
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"ErpClient({self._base!r})"

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        if not any(p.match(path) for p in _ALLOWED):
            raise ErpError(f"허용 목록에 없는 ERP 경로입니다: {path}")
        url = self._base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        status, body = self._fetch(url, headers, self._timeout)
        text = body.decode("utf-8", errors="replace")
        if status != 200:
            raise ErpError(f"ERP {path} 응답 {status}: {text[:_MAX_ERROR_BODY]}", status)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise ErpError(f"ERP {path} 응답이 JSON 이 아닙니다", status) from None

    def snapshot(self, db: Session, path: str, *, purpose: str, params: Mapping[str, Any] | None = None,
                 product_id: int | None = None) -> ErpSnapshot:
        data = self.get(path, params)
        snap = ErpSnapshot(product_id=product_id, endpoint=path, params=dict(params or {}), response=data,
                           response_sha256=canonical_sha256(data), purpose=purpose)
        db.add(snap)
        db.commit()
        return snap


def erp_client_from(settings: Settings) -> ErpClient | None:
    """설정이 없으면 None. R&BD AI 의 ERP 기능은 꺼진 채로 Hub 는 그대로 돈다."""
    if not settings.erp_base_url or not settings.erp_token:
        return None
    return ErpClient(settings.erp_base_url, settings.erp_token)
