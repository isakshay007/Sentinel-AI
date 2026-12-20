"""Only the console's origin may call the API from a browser (threat model T2)."""

import pytest

from backend.main import DEFAULT_CORS_ORIGINS, parse_cors_origins


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, [DEFAULT_CORS_ORIGINS]),
        ("", [DEFAULT_CORS_ORIGINS]),
        (
            "https://console.example.com/, http://localhost:3000",
            ["https://console.example.com", "http://localhost:3000"],
        ),
        ("*", [DEFAULT_CORS_ORIGINS]),
        ("*, https://console.example.com", ["https://console.example.com"]),
    ],
)
def test_parse_cors_origins(raw, expected) -> None:
    assert parse_cors_origins(raw) == expected


def preflight(client, origin: str, method: str = "POST"):
    return client.options(
        "/api/approve/x",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "content-type",
        },
    )


def test_console_origin_may_post(client) -> None:
    resp = preflight(client, "http://localhost:3000")
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert "access-control-allow-credentials" not in resp.headers


def test_other_sites_are_refused(client) -> None:
    resp = preflight(client, "https://evil.example")
    assert resp.status_code == 400
    assert "access-control-allow-origin" not in resp.headers


def test_simple_get_from_other_site_gets_no_cors_header(client) -> None:
    resp = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in resp.headers


def test_unused_methods_are_not_allowed(client) -> None:
    assert preflight(client, "http://localhost:3000", method="DELETE").status_code == 400
