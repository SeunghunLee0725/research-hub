"""ERP 읽기 클라이언트: 허용한 조회 경로만 부르고, 판단에 쓴 응답은 스냅샷으로 남긴다."""
import hashlib
import json
import os

import pytest

from hub.db.rnbd import ErpSnapshot, Product
from hub.config import Settings
from hub.services.erp_client import ErpClient, ErpError, erp_client_from

TOKEN = "erpk_test-token-value"


class FakeFetch:
    def __init__(self, status=200, body=b"[]"):
        self.status, self.body, self.calls = status, body, []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, headers, timeout))
        return self.status, self.body


def _client(fetch):
    return ErpClient("https://erp.example/api", TOKEN, fetch=fetch)


def test_get_sends_bearer_token_and_query_to_allowed_path():
    fetch = FakeFetch(body=b'{"id": 3, "name": "Q-Lab Pro"}')
    data = _client(fetch).get("/v1/research/projects/3")
    assert data == {"id": 3, "name": "Q-Lab Pro"}
    url, headers, _ = fetch.calls[0]
    assert url == "https://erp.example/api/v1/research/projects/3"
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Accept"] == "application/json"


def test_query_params_are_encoded():
    fetch = FakeFetch()
    _client(fetch).get("/v1/manufacturing/items", {"q": "MOX 센서", "page": 0})
    assert fetch.calls[0][0] == "https://erp.example/api/v1/manufacturing/items?q=MOX+%EC%84%BC%EC%84%9C&page=0"


@pytest.mark.parametrize("path", [
    "/v1/hr/employees",
    "/v1/research/projects/3/members",
    "/v1/research/labor-cost/export",
    "/v1/research/projects/../../hr/employees",
    "/v1/research/projects/3/budget-utilization/extra",
    "/v1/manufacturing/costs",
    "v1/research/projects",
])
def test_paths_outside_the_allow_list_are_refused_before_any_request(path):
    fetch = FakeFetch()
    with pytest.raises(ErpError):
        _client(fetch).get(path)
    assert fetch.calls == []


def test_error_status_raises_without_leaking_the_token():
    fetch = FakeFetch(status=403, body=b'{"error":"API_CLIENT_SCOPE"}')
    with pytest.raises(ErpError) as err:
        _client(fetch).get("/v1/research/projects")
    assert err.value.status == 403
    assert "API_CLIENT_SCOPE" in str(err.value)
    assert TOKEN not in str(err.value)


def test_non_json_body_raises():
    with pytest.raises(ErpError):
        _client(FakeFetch(body=b"<html>login</html>")).get("/v1/research/projects")


def test_missing_token_or_url_is_refused():
    with pytest.raises(ErpError):
        ErpClient("", TOKEN)
    with pytest.raises(ErpError):
        ErpClient("https://erp.example/api", "")
    with pytest.raises(ErpError):
        ErpClient("http://erp.example/api", TOKEN)  # 토큰이 평문으로 나가는 주소


def test_plain_http_is_allowed_only_for_a_local_erp():
    ErpClient("http://localhost:8090/api", TOKEN)
    ErpClient("http://127.0.0.1:8090/api", TOKEN)


def test_client_repr_hides_the_token():
    assert TOKEN not in repr(_client(FakeFetch()))


def test_client_from_settings_is_none_until_configured(settings):
    assert erp_client_from(settings) is None
    configured = settings.model_copy(update={"erp_base_url": "https://erp.example/api", "erp_token": TOKEN})
    assert repr(erp_client_from(configured)) == "ErpClient('https://erp.example/api')"


def test_settings_repr_hides_the_erp_token(settings):
    configured = settings.model_copy(update={"erp_token": TOKEN})
    assert TOKEN not in repr(configured)


def test_snapshot_keeps_the_response_with_a_stable_hash(db):
    product = Product(slug="qlab-pro", name="Q-Lab Pro")
    db.add(product)
    db.commit()
    body = {"budget": 1000, "spent": 250, "name": "가스센서"}
    fetch = FakeFetch(body=json.dumps(body).encode())

    snap = _client(fetch).snapshot(db, "/v1/research/projects/3/budget-utilization",
                                   purpose="견적 예산 대조", product_id=product.id)

    stored = db.get(ErpSnapshot, snap.id)
    assert stored.response == body
    assert stored.endpoint == "/v1/research/projects/3/budget-utilization"
    assert stored.params == {}
    assert stored.purpose == "견적 예산 대조"
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    assert stored.response_sha256 == hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.skipif(not os.environ.get("ERP_CONTRACT_URL"), reason="로컬 ERP 가 없으면 건너뛴다")
def test_contract_against_a_running_erp():
    """ERP_CONTRACT_URL(예: http://localhost:8090/api)과 ERP_CONTRACT_TOKEN 으로 실제 ERP 를 부른다."""
    client = ErpClient(os.environ["ERP_CONTRACT_URL"], os.environ["ERP_CONTRACT_TOKEN"])
    categories = client.get("/v1/research/budget-categories")
    assert isinstance(categories, list)
    with pytest.raises(ErpError) as err:
        client.get("/v1/research/projects/1/members")
    assert err.value.status is None  # 허용 목록에서 먼저 막힌다


@pytest.mark.parametrize("path", ["/v1/research/projects\n", "/v1/research/projects/١"])
def test_allow_list_rejects_trailing_newlines_and_non_ascii_digits(path):
    fetch = FakeFetch()
    with pytest.raises(ErpError):
        _client(fetch).get(path)
    assert fetch.calls == []


def test_error_message_does_not_echo_the_response_body():
    with pytest.raises(ErpError) as err:
        _client(FakeFetch(status=500, body=b'{"salary": 9000000}')).get("/v1/research/projects")
    assert "9000000" not in str(err.value) and err.value.status == 500


def test_list_params_are_repeated():
    fetch = FakeFetch()
    _client(fetch).get("/v1/manufacturing/items", {"type": ["RAW", "PART"]})
    assert fetch.calls[0][0].endswith("?type=RAW&type=PART")


def test_redirects_are_refused_so_the_token_stays_with_the_erp():
    from hub.services.erp_client import _NoRedirect
    import urllib.request
    handler = _NoRedirect()
    req = urllib.request.Request("https://erp.example/api/v1/research/projects")
    assert handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/") is None
