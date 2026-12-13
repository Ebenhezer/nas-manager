"""Connection tests report what actually went wrong."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.errors import RemoteError
from app.services import remotes
from app.services.remote.ftp import FtpProvider, _quiet_close
from app.services.remote.sftp import probe_host_key
from app.services.remote.webdav import WebDavProvider

DAV = {
    "name": "Nextcloud",
    "provider": "webdav",
    "config": {"url": "https://cloud.example/dav/", "username": "me"},
    "secrets": {"password": "app-password-123"},
}


def _dav(handler: Any) -> WebDavProvider:
    return WebDavProvider(
        {"url": "https://dav.example/dav/"},
        {},
        timeout=5,
        transport=httpx2.MockTransport(handler),
    )


def test_describe_failure_adds_the_cause_and_masks_secrets() -> None:
    try:
        try:
            raise OSError(111, "Connection refused")
        except OSError as cause:
            raise RemoteError("Cannot reach nas.example:22") from cause
    except RemoteError as exc:
        assert remotes.describe_failure(exc) == (
            "Cannot reach nas.example:22 (ConnectionRefusedError: [Errno 111] Connection refused)"
        )

    # A "what: why" message already names its cause.
    try:
        try:
            raise OSError("boom")
        except OSError as cause:
            raise RemoteError("Download failed: boom") from cause
    except RemoteError as exc:
        assert remotes.describe_failure(exc) == "Download failed: boom"

    host_key = RemoteError(
        "The SSH host key changed; refusing to connect",
        details={"presented": "SHA256:new", "expected": "SHA256:old"},
    )
    assert remotes.describe_failure(host_key).endswith(
        "(server presented SHA256:new; expected SHA256:old)"
    )

    leaky = ValueError("bad login for s3cret-value")
    assert remotes.describe_failure(leaky, secrets=["s3cret-value"]) == (
        "Unexpected error: ValueError: bad login for ********"
    )


def test_unreachable_sftp_host_says_why() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]  # closed again before the probe
    with pytest.raises(RemoteError) as caught:
        probe_host_key("127.0.0.1", port, timeout=2)
    assert caught.value.message.startswith(f"Cannot reach 127.0.0.1:{port}: ")
    assert "refused" in caught.value.message.lower()


@pytest.mark.parametrize("tls", [False, True], ids=["ftp", "ftps"])
def test_unreachable_ftp_host_says_why(tls: bool) -> None:
    """A refused connection is reported as such, not as the AttributeError
    ftplib raises when QUIT is sent without a socket."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]  # closed again before the connect
    provider = FtpProvider(
        {"host": "127.0.0.1", "port": port}, {"password": "x"}, timeout=2, tls=tls
    )
    with pytest.raises(RemoteError) as caught:
        provider.connect()
    assert caught.value.message.startswith(f"Cannot connect to 127.0.0.1:{port}: ")
    assert "refused" in caught.value.message.lower()
    assert "AttributeError" not in remotes.describe_failure(caught.value)


def test_ftp_quiet_close_without_a_connection() -> None:
    import ftplib

    _quiet_close(ftplib.FTP())  # never connected: must not raise


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx2.Response(401), "check the username and password"),
        (
            httpx2.Response(301, headers={"location": "https://dav.example/remote.php/dav/"}),
            "use that address as the URL: https://dav.example/remote.php/dav/",
        ),
        (httpx2.Response(403), "refused access to '/' (HTTP 403 Forbidden)"),
        (httpx2.Response(405), "does not accept WebDAV requests (HTTP 405 Method Not Allowed)"),
        (httpx2.Response(404), "Remote folder not found (HTTP 404): https://dav.example/dav/"),
        (httpx2.Response(500), "WebDAV PROPFIND returned HTTP 500 Internal Server Error"),
    ],
)
def test_webdav_failures_explain_themselves(response: httpx2.Response, expected: str) -> None:
    provider = _dav(lambda request: response)
    with provider, pytest.raises(RemoteError) as caught:
        provider.test()
    assert expected in caught.value.message


def test_webdav_network_error_names_it() -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("Name or service not known")

    provider = _dav(fail)
    with provider, pytest.raises(RemoteError) as caught:
        provider.test()
    assert "Name or service not known" in caught.value.message


def test_connection_test_reports_unexpected_errors(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Exploding:
        def __enter__(self) -> Exploding:
            raise KeyError("app-password-123 was rejected")

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(remotes, "build_provider", lambda row, cipher, settings: Exploding())
    created = authed_client.post("/api/v1/remotes", json=DAV, headers=csrf_header).json()
    response = authed_client.post(f"/api/v1/remotes/{created['id']}/test", headers=csrf_header)
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["message"] == "Unexpected error: KeyError: '******** was rejected'"
    listed = authed_client.get(f"/api/v1/remotes/{created['id']}").json()
    assert listed["last_test_message"] == body["message"]


def test_connection_test_keeps_the_cause_of_provider_errors(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.remote_fakes import LocalDirProvider

    missing = Path("/nonexistent-remote")
    monkeypatch.setattr(
        remotes, "build_provider", lambda row, cipher, settings: LocalDirProvider(missing)
    )
    created = authed_client.post("/api/v1/remotes", json=DAV, headers=csrf_header).json()
    body = authed_client.post(f"/api/v1/remotes/{created['id']}/test", headers=csrf_header).json()
    assert body["ok"] is False
    assert body["message"].startswith("Remote directory not found")
