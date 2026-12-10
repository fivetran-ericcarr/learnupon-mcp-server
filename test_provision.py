"""Offline tests for lu_provision_users request payloads (no network, no .env).

Run with:
  uv run --no-project --with 'mcp[cli]>=2,<3' --with requests --with python-dotenv --with pytest python -m pytest -p no:cacheprovider test_provision.py -q
"""

import pytest
from requests.auth import HTTPBasicAuth

import learnupon_server as lu

BASE = "https://example.learnupon.com"
COURSE = {"id": 555, "name": "Test Course", "version": 1}
GROUP = {"id": 777, "title": "Test Group"}


class FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.content = b"x"
        self.ok = 200 <= status < 300

    def json(self):
        return self._body


@pytest.fixture
def posts(monkeypatch):
    sent = []

    def fake_post(url, auth, payload, check=False, retries=3):
        sent.append((url, payload))
        if url.endswith("/api/v1/group_invites"):
            return FakeResp(201, {"group_invites": [{"id": 1}]})
        if url.endswith("/api/v1/enrollments"):
            return FakeResp(200, {"id": 99, "user_id": 42})
        raise AssertionError(f"unexpected POST {url}")

    monkeypatch.setattr(lu, "get_conn", lambda: (HTTPBasicAuth("k", "s"), BASE))
    monkeypatch.setattr(lu, "_get_all_groups", lambda base, auth, fresh=False: [GROUP])
    monkeypatch.setattr(lu, "_get_all_courses", lambda base, auth, fresh=False: [COURSE])
    monkeypatch.setattr(lu, "api_post", fake_post)
    monkeypatch.setattr(lu.time, "sleep", lambda s: None)
    return sent


def _enrollment_payloads(sent):
    return [p for url, p in sent if url.endswith("/api/v1/enrollments")]


def test_enrollment_identifies_user_by_email_not_user_id(posts, monkeypatch):
    monkeypatch.setattr(
        lu, "_build_user_cache",
        lambda base, auth, emails: {"jo@example.com": {"id": 42, "email": "jo@example.com"}},
    )
    result = lu.lu_provision_users(
        users=[{"email": "jo@example.com", "first_name": "Jo", "last_name": "Lee"}],
        group_name="Test Group",
        courses=["Test Course"],
    )
    assert result["summary"]["enrolled"] == 1, result
    payloads = _enrollment_payloads(posts)
    assert payloads == [{"Enrollment": {"email": "jo@example.com", "course_id": 555}}]
    assert "user_id" not in payloads[0]["Enrollment"]


def test_enrollment_falls_back_to_input_email(posts, monkeypatch):
    monkeypatch.setattr(
        lu, "_build_user_cache",
        lambda base, auth, emails: {"jo@example.com": {"id": 42}},
    )
    lu.lu_provision_users(
        users=[{"email": "jo@example.com", "first_name": "Jo", "last_name": "Lee"}],
        group_name="Test Group",
        courses=["Test Course"],
    )
    assert _enrollment_payloads(posts)[0]["Enrollment"]["email"] == "jo@example.com"


def test_pending_invitee_is_not_enrolled(posts, monkeypatch):
    monkeypatch.setattr(lu, "_build_user_cache", lambda base, auth, emails: {})
    result = lu.lu_provision_users(
        users=[{"email": "new@example.com", "first_name": "New", "last_name": "User"}],
        group_name="Test Group",
        courses=["Test Course"],
    )
    assert _enrollment_payloads(posts) == []
    assert result["summary"]["pending_invite"] == 1, result
