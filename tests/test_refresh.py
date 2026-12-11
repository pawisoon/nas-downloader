"""Session expiry: auto-pause on 401/403 and feeding fresh tokens into a manifest."""

from __future__ import annotations

import json
import time

import pytest

from app.models import Job, Manifest, db
from app.worker import init_worker, shutdown_worker, submit_manifest


@pytest.fixture(autouse=True)
def clean_worker():
    yield
    shutdown_worker()


@pytest.fixture()
def worker_app(app):
    init_worker(app)
    return app


def _manifest(httpserver, n=1, path="/old", headers=None):
    return {
        "name": "M",
        "destRoot": "Downloads",
        "defaults": {"retries": 1, "retryBackoffSec": 0, "minBytes": 1, "headers": headers or {}},
        "files": [
            {"id": f"f{i}", "url": httpserver.url_for(f"{path}/{i}"), "dest": f"d/{i}.bin"}
            for i in range(n)
        ],
    }


def _upload(client, data) -> str:
    r = client.post("/api/manifests", data=json.dumps(data), content_type="application/json")
    assert r.status_code == 201, r.get_json()
    return r.get_json()["id"]


def _wait(pred, timeout=8):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        time.sleep(0.05)
    raise TimeoutError


def _job(app, manifest_id, file_id="f0") -> Job:
    with app.app_context():
        j = Job.query.filter_by(manifest_id=manifest_id, file_id=file_id).one()
        db.session.expunge(j)
        return j


def _manifest_status(app, manifest_id) -> str:
    with app.app_context():
        return db.session.get(Manifest, manifest_id).status


# ── auto-pause on auth errors ─────────────────────────────────────────────────


@pytest.mark.parametrize("code", [401, 403])
def test_auth_error_pauses_manifest_without_using_retry(worker_app, auth_client, httpserver, code):
    httpserver.expect_request("/old/0").respond_with_data("nope", status=code)
    mid = _upload(auth_client, _manifest(httpserver))
    submit_manifest(mid, worker_app)

    _wait(lambda: _manifest_status(worker_app, mid) == "paused")
    j = _job(worker_app, mid)
    # retries=1 would have marked it failed; instead it waits for new credentials
    assert j.status == "pending"
    assert j.attempt_count == 0
    assert j.last_error.startswith(f"auth expired (HTTP {code})")


def test_paused_manifest_does_not_start_queued_jobs(worker_app, auth_client, httpserver):
    httpserver.expect_request("/old/0").respond_with_data("data", status=200)
    mid = _upload(auth_client, _manifest(httpserver))
    with worker_app.app_context():
        db.session.get(Manifest, mid).status = "paused"
        db.session.commit()

    from app.worker import _enqueue

    with worker_app.app_context():
        _enqueue(_job(worker_app, mid).id)
    time.sleep(0.5)
    assert _job(worker_app, mid).status == "pending"
    assert len(httpserver.log) == 0


def test_non_auth_http_error_still_uses_retries(worker_app, auth_client, httpserver):
    httpserver.expect_request("/old/0").respond_with_data("boom", status=500)
    mid = _upload(auth_client, _manifest(httpserver))
    submit_manifest(mid, worker_app)
    _wait(lambda: _job(worker_app, mid).status == "failed")
    assert _manifest_status(worker_app, mid) != "paused"


# ── refresh endpoint ──────────────────────────────────────────────────────────


def test_refresh_end_to_end(worker_app, auth_client, httpserver, data_dir):
    """403 mid-way → feed new manifest → remaining files finish."""
    httpserver.expect_request("/old/0").respond_with_data("first", status=200)
    httpserver.expect_request("/old/1").respond_with_data("expired", status=403)
    httpserver.expect_request("/new/1", headers={"Cookie": "s=new"}).respond_with_data(
        "second", status=200
    )
    mid = _upload(auth_client, _manifest(httpserver, n=2, headers={"Cookie": "s=old"}))
    submit_manifest(mid, worker_app)
    _wait(
        lambda: (
            _manifest_status(worker_app, mid) == "paused"
            and _job(worker_app, mid, "f0").status == "done"
        )
    )

    fresh = _manifest(httpserver, n=2, path="/new", headers={"Cookie": "s=new"})
    r = auth_client.post(
        f"/api/manifests/{mid}/refresh", data=json.dumps(fresh), content_type="application/json"
    )
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["headers_replaced"] is True
    assert body["jobs_updated"] == 2
    assert body["jobs_requeued"] == 1
    assert body["status"] == "running"

    _wait(lambda: _job(worker_app, mid, "f1").status == "done")
    assert (data_dir / "Downloads" / "d" / "1.bin").read_bytes() == b"second"
    # f0 was already done and was not fetched again
    assert sum(1 for req, _ in httpserver.log if req.path == "/old/0") == 1


def test_refresh_resets_failed_jobs_and_keeps_paused_when_asked(app, auth_client, httpserver):
    mid = _upload(auth_client, _manifest(httpserver, n=2))
    with app.app_context():
        m = db.session.get(Manifest, mid)
        m.status = "paused"
        for j in m.jobs:
            j.status, j.attempt_count, j.last_error = "failed", 5, "403"
        db.session.commit()

    partial = {"files": [{"id": "f1", "url": "https://cdn.example/new?token=abc"}, {"id": "zzz"}]}
    r = auth_client.post(
        f"/api/manifests/{mid}/refresh?resume=0",
        data=json.dumps(partial),
        content_type="application/json",
    )
    body = r.get_json()
    assert r.status_code == 200, body
    assert body == {
        "headers_replaced": False,
        "jobs_updated": 1,
        "jobs_requeued": 2,
        "unknown_count": 1,
        "unknown_ids": ["zzz"],
        "status": "paused",
    }
    j1 = _job(app, mid, "f1")
    assert j1.url == "https://cdn.example/new?token=abc"
    assert (j1.status, j1.attempt_count, j1.last_error) == ("pending", 0, None)
    assert _job(app, mid, "f0").url.endswith("/old/0")


def test_refresh_headers_only(app, auth_client, httpserver):
    mid = _upload(auth_client, _manifest(httpserver, headers={"Cookie": "old", "Referer": "r"}))
    r = auth_client.post(
        f"/api/manifests/{mid}/refresh",
        data=json.dumps({"defaults": {"headers": {"Cookie": "new"}}}),
        content_type="application/json",
    )
    assert r.status_code == 200
    with app.app_context():
        assert db.session.get(Manifest, mid).default_headers == {"Cookie": "new"}


@pytest.mark.parametrize(
    "payload, msg",
    [
        ("not json", "Invalid JSON"),
        ("[]", "JSON object"),
        ("{}", "nothing to refresh"),
        ('{"files": [{"url": "https://x"}]}', "missing required field: id"),
        ('{"files": [{"id": "f0", "url": "ftp://x"}]}', "http or https"),
    ],
)
def test_refresh_validation(auth_client, httpserver, payload, msg):
    mid = _upload(auth_client, _manifest(httpserver))
    r = auth_client.post(
        f"/api/manifests/{mid}/refresh", data=payload, content_type="application/json"
    )
    assert r.status_code == 400
    assert msg in r.get_json()["error"]


def test_refresh_requires_login(client):
    assert client.post("/api/manifests/x/refresh", data="{}").status_code in (302, 401)
