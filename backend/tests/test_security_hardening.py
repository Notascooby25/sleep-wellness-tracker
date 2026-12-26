"""Security hardening tests for push SSRF, auth, uploads, coordinates, and CSV export."""

from types import SimpleNamespace

from starlette.requests import Request

from app.routes import auth as auth_routes
from app.routes import mood as mood_routes
from app.schemas import validate_push_endpoint


def _make_request(client_host: str, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "scheme": "http",
        "method": "POST",
        "path": "/auth/login",
        "headers": raw_headers,
        "client": (client_host, 12345),
    }
    return Request(scope)


def test_push_subscribe_rejects_ssrf_and_non_https(signed_in):
    for bad_endpoint in [
        "http://127.0.0.1:8000/internal",
        "https://127.0.0.1/push",
        "https://169.254.169.254/latest/meta-data/",
        "https://localhost:3000/api/mood",
        "https://fcm.googleapis.com.evil.example/send",
        "https://user:pass@fcm.googleapis.com/fcm/send/abc",
        "ftp://fcm.googleapis.com/fcm/send/abc",
    ]:
        resp = signed_in.post(
            "/push/subscribe",
            json={
                "endpoint": bad_endpoint,
                "keys": {"p256dh": "k1", "auth": "a1"},
            },
        )
        assert resp.status_code == 422, f"Expected 422 for {bad_endpoint}, got {resp.status_code}"


def test_push_subscribe_allows_valid_web_push_hosts(signed_in):
    for good_endpoint in [
        "https://fcm.googleapis.com/fcm/send/abc123",
        "https://updates.push.services.mozilla.com/wpush/v2/xyz",
        "https://web.push.apple.com/QAbc123",
        "https://wns2-bn2p.notify.windows.com/w/?token=abc",
    ]:
        assert validate_push_endpoint(good_endpoint) == good_endpoint
        resp = signed_in.post(
            "/push/subscribe",
            json={
                "endpoint": good_endpoint,
                "keys": {"p256dh": "k1", "auth": "a1"},
            },
        )
        assert resp.status_code == 200, f"Expected 200 for {good_endpoint}, got {resp.text}"
        sub_id = resp.json()["id"]
        assert signed_in.delete(f"/push/subscriptions/{sub_id}").status_code == 204


def test_auth_proxy_header_trust_and_dynamic_secure_cookie(client):
    untrusted_req = _make_request(
        "203.0.113.10",
        {"x-real-ip": "198.51.100.99", "x-forwarded-proto": "https"},
    )
    assert auth_routes._client_ip(untrusted_req) == "203.0.113.10"
    assert auth_routes._is_https_request(untrusted_req) is False

    trusted_req = _make_request(
        "172.18.0.2",
        {"x-real-ip": "198.51.100.99", "x-forwarded-proto": "https"},
    )
    assert auth_routes._client_ip(trusted_req) == "198.51.100.99"
    assert auth_routes._is_https_request(trusted_req) is True

    https_login = client.post(
        "/auth/login",
        json={"password": "test-password"},
        headers={"x-forwarded-proto": "https"},
    )
    assert https_login.status_code == 200
    assert "Secure" in https_login.headers.get("set-cookie", "")

    http_login = client.post(
        "/auth/login",
        json={"password": "test-password"},
        headers={"x-forwarded-proto": "http"},
    )
    assert http_login.status_code == 200
    assert "Secure" not in http_login.headers.get("set-cookie", "")


def test_upload_image_verifies_magic_bytes_and_sets_nosniff(signed_in, monkeypatch, tmp_path):
    monkeypatch.setattr(mood_routes, "MOOD_IMAGE_DIR", tmp_path)
    monkeypatch.setattr(mood_routes, "MOOD_IMAGE_REQUIRE_MOUNT", False)

    spoofed = signed_in.post(
        "/mood/upload-image",
        files={"file": ("evil.jpg", b"<html><script>alert(1)</script></html>", "image/jpeg")},
    )
    assert spoofed.status_code == 400
    assert list(tmp_path.iterdir()) == []

    empty = signed_in.post(
        "/mood/upload-image",
        files={"file": ("empty.png", b"", "image/png")},
    )
    assert empty.status_code == 400

    valid_png = signed_in.post(
        "/mood/upload-image",
        files={"file": ("ok.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "image/png")},
    )
    assert valid_png.status_code == 200
    image_url = valid_png.json()["image_url"]
    assert image_url.startswith("/mood/image/")

    fetched = signed_in.get(image_url)
    assert fetched.status_code == 200
    assert fetched.headers.get("x-content-type-options") == "nosniff"


def test_mood_rejects_untrusted_image_urls(signed_in):
    for bad_url in [
        "https://evil.example/tracker.png",
        "/mood/image/../../etc/passwd",
        "javascript:alert(1)",
    ]:
        resp = signed_in.post(
            "/mood",
            json={"timestamp": "2026-01-05T09:00:00Z", "image_url": bad_url},
        )
        assert resp.status_code == 400, f"Expected 400 for {bad_url}, got {resp.status_code}"


def test_coordinates_are_bounded_on_mood_and_headache_checks(signed_in):
    bad_mood = signed_in.post(
        "/mood",
        json={"timestamp": "2026-01-05T09:00:00Z", "latitude": 95.0, "longitude": 0.0},
    )
    assert bad_mood.status_code == 422

    bad_check = signed_in.put(
        "/headache-checks/2026-01-05",
        json={"had_headache": False, "latitude": 0.0, "longitude": -181.0},
    )
    assert bad_check.status_code == 422


def test_export_csv_neutralizes_formula_injection(signed_in, clean_db):
    created = signed_in.post(
        "/mood",
        json={
            "mood_score": 6,
            "notes": "=cmd|'/C calc'!A0",
            "timestamp": "2026-02-01T10:00:00Z",
        },
    )
    assert created.status_code == 200

    exported = signed_in.get(
        "/export/csv",
        params={"sources": "mood", "start_date": "2026-02-01", "end_date": "2026-02-01"},
    )
    assert exported.status_code == 200
    assert "'=cmd|'/C calc'!A0" in exported.text
