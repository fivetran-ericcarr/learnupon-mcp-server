"""
Offline unit tests for LearnUpon OAuth support in learnupon_server.

No network and no dependence on .env: environment variables are set with
monkeypatch and HTTP is faked by mounting a small adapter on the server's
pooled session.

Run:
    uv run --no-project --with 'mcp[cli]>=2,<3' --with requests --with python-dotenv \\
        --with pytest python -m pytest -p no:cacheprovider test_oauth.py -q
"""

import base64
import json
import threading
import time
from urllib.parse import parse_qs

import pytest
import requests
from requests.adapters import BaseAdapter
from requests.auth import HTTPBasicAuth

import learnupon_server as lu

SUBDOMAIN = "unit-test"
BASE = f"https://{SUBDOMAIN}.learnupon.com"
CLIENT_ID = "test-client-id"
CLIENT_SECRET = "s3cr3t-client-value"

ENV_VARS = (
    "LU_SUBDOMAIN",
    "LU_OAUTH_CLIENT_ID",
    "LU_OAUTH_CLIENT_SECRET",
    "LU_API_KEY",
    "LU_API_SECRET",
)


class FakeLearnUpon(BaseAdapter):
    """Minimal fake of the LearnUpon token endpoint and one API endpoint."""

    def __init__(self, token_status=200, token_body=None, api_401_tokens=None, api_always_401=False):
        super().__init__()
        self.lock = threading.Lock()
        self.token_requests = []
        self.api_requests = []
        self.issued = 0
        self.token_status = token_status
        self.token_body = token_body
        self.api_401_tokens = set(api_401_tokens or ())
        self.api_always_401 = api_always_401
        self.token_delay = 0.0

    def _response(self, request, status, body):
        resp = requests.Response()
        resp.status_code = status
        resp.reason = {200: "OK", 401: "Unauthorized"}.get(status, "Status")
        resp._content = json.dumps(body).encode()
        resp.headers["Content-Type"] = "application/json"
        resp.url = request.url
        resp.request = request
        resp.connection = self
        return resp

    def send(self, request, **kwargs):
        if request.url.endswith("/oauth/token"):
            if self.token_delay:
                time.sleep(self.token_delay)
            with self.lock:
                self.token_requests.append(request)
                self.issued += 1
                n = self.issued
            if self.token_body is not None:
                return self._response(request, self.token_status, self.token_body)
            body = {
                "access_token": f"tok-{n}",
                "refresh_token": f"refresh-{n}",
                "expires_in": 3600,
                "token_type": "Bearer",
            }
            return self._response(request, self.token_status, body)

        with self.lock:
            self.api_requests.append(request)
        auth = request.headers.get("Authorization", "")
        token = auth[len("Bearer "):] if auth.startswith("Bearer ") else None
        if self.api_always_401 or token is None or token in self.api_401_tokens:
            return self._response(request, 401, {"message": "Unauthorized"})
        return self._response(request, 200, {"groups": [{"id": 1, "title": "G"}]})

    def close(self):
        pass


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    for k in ENV_VARS:
        monkeypatch.delenv(k, raising=False)
    with lu._oauth_instances_lock:
        lu._oauth_instances.clear()
    lu._invalidate_directory_cache()
    yield
    with lu._oauth_instances_lock:
        lu._oauth_instances.clear()
    lu._invalidate_directory_cache()


@pytest.fixture
def fake():
    adapter = FakeLearnUpon()
    lu._session.mount(BASE, adapter)
    yield adapter
    del lu._session.adapters[BASE]


@pytest.fixture
def oauth_env(monkeypatch):
    monkeypatch.setenv("LU_SUBDOMAIN", SUBDOMAIN)
    monkeypatch.setenv("LU_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("LU_OAUTH_CLIENT_SECRET", CLIENT_SECRET)


def _groups_url():
    return f"{BASE}/api/v1/groups"


# 1, 7
def test_oauth_wins_over_api_key_and_is_reused(monkeypatch, oauth_env):
    monkeypatch.setenv("LU_API_KEY", "key")
    monkeypatch.setenv("LU_API_SECRET", "secret")
    auth, base = lu.get_conn()
    assert isinstance(auth, lu.LearnUponOAuth)
    assert base == BASE
    auth2, _ = lu.get_conn()
    assert auth2 is auth
    assert auth.username == CLIENT_ID


def test_env_values_are_stripped(monkeypatch):
    monkeypatch.setenv("LU_SUBDOMAIN", f"  {SUBDOMAIN} ")
    monkeypatch.setenv("LU_OAUTH_CLIENT_ID", f" {CLIENT_ID}\n")
    monkeypatch.setenv("LU_OAUTH_CLIENT_SECRET", f"{CLIENT_SECRET} ")
    auth, base = lu.get_conn()
    assert base == BASE
    assert auth.username == CLIENT_ID


# 2
def test_basic_auth_when_only_api_key(monkeypatch):
    monkeypatch.setenv("LU_SUBDOMAIN", SUBDOMAIN)
    monkeypatch.setenv("LU_API_KEY", "key")
    monkeypatch.setenv("LU_API_SECRET", "secret")
    auth, base = lu.get_conn()
    assert type(auth) is HTTPBasicAuth
    assert auth.username == "key"
    assert base == BASE


# 3
@pytest.mark.parametrize(
    "present,missing",
    [("LU_OAUTH_CLIENT_ID", "LU_OAUTH_CLIENT_SECRET"), ("LU_OAUTH_CLIENT_SECRET", "LU_OAUTH_CLIENT_ID")],
)
def test_one_oauth_var_raises_naming_missing(monkeypatch, present, missing):
    monkeypatch.setenv("LU_SUBDOMAIN", SUBDOMAIN)
    monkeypatch.setenv(present, "value")
    # API key present too: must not silently fall back to it.
    monkeypatch.setenv("LU_API_KEY", "key")
    monkeypatch.setenv("LU_API_SECRET", "secret")
    with pytest.raises(RuntimeError) as exc:
        lu.get_conn()
    assert missing in str(exc.value)


@pytest.mark.parametrize(
    "present,missing",
    [("LU_API_KEY", "LU_API_SECRET"), ("LU_API_SECRET", "LU_API_KEY")],
)
def test_one_api_key_var_raises_naming_missing(monkeypatch, present, missing):
    monkeypatch.setenv("LU_SUBDOMAIN", SUBDOMAIN)
    monkeypatch.setenv(present, "value")
    with pytest.raises(RuntimeError) as exc:
        lu.get_conn()
    msg = str(exc.value)
    assert msg.startswith(f"Missing environment variable: {missing}.")


def test_missing_subdomain_raises(monkeypatch):
    monkeypatch.setenv("LU_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("LU_OAUTH_CLIENT_SECRET", CLIENT_SECRET)
    with pytest.raises(RuntimeError) as exc:
        lu.get_conn()
    assert "LU_SUBDOMAIN" in str(exc.value)


def test_no_credentials_raises_with_both_options(monkeypatch):
    monkeypatch.setenv("LU_SUBDOMAIN", SUBDOMAIN)
    with pytest.raises(RuntimeError) as exc:
        lu.get_conn()
    msg = str(exc.value)
    for name in ("LU_OAUTH_CLIENT_ID", "LU_OAUTH_CLIENT_SECRET", "LU_API_KEY", "LU_API_SECRET"):
        assert name in msg


# 4
def test_token_reused_then_refreshed_inside_margin(monkeypatch, oauth_env, fake):
    clock = [1000.0]
    monkeypatch.setattr(lu.time, "monotonic", lambda: clock[0])
    auth, base = lu.get_conn()
    for _ in range(3):
        lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 1

    clock[0] = 1000.0 + 3539  # 61 s before expiry: still outside the 60-second margin
    lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 1

    clock[0] = 1000.0 + 3541  # 59 s before expiry: inside the 60-second margin
    lu.api_get(_groups_url(), auth)
    lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 2
    assert fake.api_requests[-1].headers["Authorization"] == "Bearer tok-2"


def test_missing_expires_in_defaults_to_3600(monkeypatch, oauth_env, fake):
    clock = [0.0]
    monkeypatch.setattr(lu.time, "monotonic", lambda: clock[0])
    fake.token_body = {"access_token": "fixed", "token_type": "Bearer"}
    auth, _ = lu.get_conn()
    lu.api_get(_groups_url(), auth)
    clock[0] = 3539
    lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 1
    clock[0] = 3541
    lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 2


def test_short_lived_token_uses_half_life_margin(monkeypatch, oauth_env, fake):
    clock = [0.0]
    monkeypatch.setattr(lu.time, "monotonic", lambda: clock[0])
    fake.token_body = {"access_token": "short", "expires_in": 30, "token_type": "Bearer"}
    auth, _ = lu.get_conn()
    for _ in range(4):
        lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 1
    clock[0] = 14
    lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 1
    clock[0] = 16
    lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 2


@pytest.mark.parametrize("bad", [0, -5, "soon", None])
def test_non_positive_or_non_numeric_expires_in_treated_as_3600(monkeypatch, oauth_env, fake, bad):
    clock = [0.0]
    monkeypatch.setattr(lu.time, "monotonic", lambda: clock[0])
    fake.token_body = {"access_token": "fixed", "expires_in": bad, "token_type": "Bearer"}
    auth, _ = lu.get_conn()
    for _ in range(3):
        lu.api_get(_groups_url(), auth)
    clock[0] = 3539
    lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 1
    clock[0] = 3541
    lu.api_get(_groups_url(), auth)
    assert len(fake.token_requests) == 2


# 5
def test_401_triggers_one_refresh_and_one_retry(oauth_env, fake):
    fake.api_401_tokens = {"tok-1"}
    auth, _ = lu.get_conn()
    data = lu.api_get(_groups_url(), auth)
    assert data == {"groups": [{"id": 1, "title": "G"}]}
    assert len(fake.token_requests) == 2
    assert len(fake.api_requests) == 2
    assert fake.api_requests[0].headers["Authorization"] == "Bearer tok-1"
    assert fake.api_requests[1].headers["Authorization"] == "Bearer tok-2"


def test_401_retry_response_has_history(oauth_env, fake):
    fake.api_401_tokens = {"tok-1"}
    auth, _ = lu.get_conn()
    resp = lu._session.get(_groups_url(), auth=auth, timeout=30)
    assert resp.status_code == 200
    assert len(resp.history) == 1 and resp.history[0].status_code == 401


def test_persistent_401_returned_after_single_retry(oauth_env, fake):
    fake.api_always_401 = True
    auth, _ = lu.get_conn()
    resp = lu._session.get(_groups_url(), auth=auth, timeout=30)
    assert resp.status_code == 401
    assert len(fake.api_requests) == 2
    assert len(fake.token_requests) == 2
    with pytest.raises(requests.HTTPError) as exc:
        lu.api_get(_groups_url(), auth)
    assert "401" in str(exc.value)
    assert len(fake.api_requests) == 4  # again exactly one retry


def test_stale_token_only_dropped_if_still_cached(oauth_env, fake):
    auth, _ = lu.get_conn()
    assert auth._get_token() == "tok-1"
    assert auth._get_token(stale="tok-1") == "tok-2"
    # Another caller reporting the same (already replaced) token must not force a fetch.
    assert auth._get_token(stale="tok-1") == "tok-2"
    assert len(fake.token_requests) == 2


# 6
def test_failing_token_endpoint_raises_without_secrets(oauth_env, fake):
    fake.token_status = 401
    fake.token_body = {"error": "invalid_client", "error_description": "Client authentication failed"}
    auth, _ = lu.get_conn()
    with pytest.raises(requests.HTTPError) as exc:
        lu.api_get(_groups_url(), auth)
    msg = str(exc.value)
    assert "401" in msg
    assert "invalid_client" in msg
    assert "OAuth token request" in msg
    assert CLIENT_SECRET not in msg
    assert "tok-" not in msg
    assert fake.api_requests == []


def test_2xx_without_access_token_raises_runtime_error(oauth_env, fake):
    fake.token_body = {"token_type": "Bearer", "refresh_token": "refresh-secret"}
    auth, _ = lu.get_conn()
    with pytest.raises(RuntimeError) as exc:
        lu.api_get(_groups_url(), auth)
    msg = str(exc.value)
    assert "access_token" in msg
    assert "refresh-secret" not in msg and CLIENT_SECRET not in msg


def test_repr_hides_secret_and_token(oauth_env, fake):
    auth, _ = lu.get_conn()
    lu.api_get(_groups_url(), auth)
    text = repr(auth) + str(auth)
    assert CLIENT_SECRET not in text
    assert "tok-1" not in text
    assert CLIENT_ID in text


def test_lms_status_reports_oauth_mode(oauth_env, fake):
    result = lu.lu_lms_status()
    assert result["status"] == "connected"
    assert result["auth_mode"] == "oauth"


def test_lms_status_misconfigured_suggestion(monkeypatch):
    monkeypatch.setenv("LU_SUBDOMAIN", SUBDOMAIN)
    monkeypatch.setenv("LU_OAUTH_CLIENT_ID", CLIENT_ID)
    result = lu.lu_lms_status()
    assert result["status"] == "misconfigured"
    assert result["auth_mode"] == "oauth"
    assert "LU_OAUTH_CLIENT_SECRET" in result["error"]
    assert "LU_OAUTH_CLIENT_ID" in result["suggestion"] and "LU_API_KEY" in result["suggestion"]


# 7 (directory cache key)
def test_directory_cache_key_uses_client_id(oauth_env, fake):
    auth, base = lu.get_conn()
    lu._get_all_groups(base, auth)
    assert (base, CLIENT_ID, "/api/v1/groups") in lu._directory_cache


# 8
def test_concurrent_callers_single_token_request(oauth_env, fake):
    fake.token_delay = 0.2
    auth, _ = lu.get_conn()
    barrier = threading.Barrier(8)
    errors = []

    def worker():
        try:
            barrier.wait()
            lu.api_get(_groups_url(), auth)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    assert len(fake.token_requests) == 1
    assert len(fake.api_requests) == 8


# 9
def test_token_request_shape_and_bearer_header(oauth_env, fake):
    auth, _ = lu.get_conn()
    lu.api_get(_groups_url(), auth)
    tok_req = fake.token_requests[0]
    assert tok_req.method == "POST"
    assert tok_req.url == f"{BASE}/oauth/token"
    expected = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    assert tok_req.headers["Authorization"] == expected
    assert tok_req.headers["Accept"] == "application/json"
    assert tok_req.headers["Content-Type"] == "application/x-www-form-urlencoded"
    form = parse_qs(tok_req.body)
    assert form["grant_type"] == ["client_credentials"]
    assert form["scope"] == [lu._OAUTH_SCOPE]
    assert fake.api_requests[0].headers["Authorization"] == "Bearer tok-1"
