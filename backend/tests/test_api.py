import asyncio
import base64
import hashlib
import json
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from struct import pack
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pixel_relay import api as api_module
from pixel_relay import config as config_module
from pixel_relay import google_quota
from pixel_relay.adb import AdbError
from pixel_relay.api import create_app
from pixel_relay.auth import AuthService
from pixel_relay.config import Settings
from pixel_relay.database import Database
from pixel_relay.states import ItemState
from starlette.websockets import WebSocketDisconnect


def configured_app(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        frontend_dist=tmp_path / "dist",
        device_poll_seconds=3600,
        worker_enabled=False,
    )
    settings.prepare()
    db = Database(settings.database_path)
    db.migrate()
    AuthService(db, settings).create_admin("admin", "a secure local password")
    return create_app(settings)


def test_default_import_root_is_project_data_directory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None, data_dir=tmp_path / "runtime")

    assert settings.import_root == tmp_path / "data"
    settings.prepare()
    assert settings.import_root.is_dir()


def test_default_data_directory_uses_local_app_data_on_windows(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(config_module.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))

    assert config_module.default_data_dir() == tmp_path / "LocalAppData" / "PixelRelay"


def test_health_is_public_but_dashboard_is_private(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/dashboard").status_code == 401


def test_device_google_accounts_requires_sign_in_and_prevents_caching(
    tmp_path: Path, monkeypatch
) -> None:
    app = configured_app(tmp_path)

    async def google_accounts() -> list[str]:
        return ["relay@example.com"]

    monkeypatch.setattr(app.state.adb, "google_accounts", google_accounts)
    with TestClient(app) as client:
        endpoint = "/api/v1/device/google-accounts"
        assert client.get(endpoint).status_code == 401
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        assert login.status_code == 200
        response = client.get(endpoint)
        assert response.json() == {"accounts": ["relay@example.com"]}
        assert response.headers["Cache-Control"] == "no-store"


def test_google_storage_connect_refresh_restart_and_disconnect(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PIXEL_RELAY_GOOGLE_OAUTH_CLIENT_ID", "quota-client")
    monkeypatch.setenv("PIXEL_RELAY_GOOGLE_OAUTH_CLIENT_SECRET", "quota-secret")
    app = configured_app(tmp_path)
    origin = "http://127.0.0.1:8741"
    endpoint = "/api/v1/google-storage"
    google_calls = []
    challenge = ""
    quota_reads = 0

    def google(request):
        nonlocal quota_reads
        google_calls.append(request.url.path)
        fields = parse_qs(request.content.decode())
        if request.url.path == "/token":
            assert fields["client_secret"] == ["quota-secret"]
            if fields["grant_type"] == ["authorization_code"]:
                assert fields["redirect_uri"] == [origin + google_quota.CALLBACK_PATH]
                assert fields["code"] == ["code"]
                verifier = hashlib.sha256(fields["code_verifier"][0].encode()).digest()
                assert base64.urlsafe_b64encode(verifier).decode().rstrip("=") == challenge
                return httpx.Response(200, json={
                    "access_token": "access", "refresh_token": "refresh", "expires_in": 3600,
                })
            assert fields["grant_type"] == ["refresh_token"]
            assert fields["refresh_token"] == ["refresh"]
            return httpx.Response(200, json={"access_token": "access", "expires_in": 3600})
        if request.url.path == "/revoke":
            assert fields == {"token": ["refresh"]}
            return httpx.Response(200)
        assert request.url.path == "/drive/v3/about"
        assert request.headers["Authorization"] == "Bearer access"
        assert request.url.params["fields"] == "user(emailAddress),storageQuota(usage,limit)"
        quota_reads += 1
        storage = {"usage": str(quota_reads * 1000)}
        if quota_reads == 1:
            storage["limit"] = "15000"
        return httpx.Response(200, json={
            "user": {"emailAddress": "backup@example.com"}, "storageQuota": storage,
        })

    http_client = httpx.AsyncClient
    monkeypatch.setattr(
        google_quota.httpx, "AsyncClient",
        lambda **kwargs: http_client(transport=httpx.MockTransport(google), **kwargs),
    )
    credentials = {"username": "admin", "password": "a secure local password"}
    with TestClient(app, base_url=origin) as client:
        assert client.get(endpoint).status_code == 401
        csrf = client.post("/api/v1/auth/login", json=credentials).json()["csrf_token"]
        headers = {"X-CSRF-Token": csrf}
        assert client.get(endpoint).json()["state"] == "disconnected"
        assert client.post(f"{endpoint}/connect").status_code == 403
        wrong_origin = client.post(
            f"{endpoint}/connect", headers={**headers, "Host": "localhost:8741"}
        )
        assert wrong_origin.json()["code"] == "google_oauth_origin"
        start = client.post(f"{endpoint}/connect", headers=headers)
        consent_url = urlsplit(start.json()["authorization_url"])
        consent = parse_qs(consent_url.query)
        assert consent_url.netloc == "accounts.google.com"
        assert consent["scope"] == [google_quota.SCOPE]
        assert consent["access_type"] == ["offline"]
        assert consent["code_challenge_method"] == ["S256"]
        challenge = consent["code_challenge"][0]
        params = {"state": consent["state"][0], "code": "code"}

        cookie = client.cookies.get("pixel_relay_session")
        client.post("/api/v1/auth/login", json=credentials)
        invalid = client.get(google_quota.CALLBACK_PATH, params=params, follow_redirects=False)
        assert invalid.headers["location"] == "/?google-storage=expired"
        assert not google_calls
        client.cookies.clear()
        client.cookies.set("pixel_relay_session", cookie)
        completed = client.get(google_quota.CALLBACK_PATH, params=params, follow_redirects=False)
        assert completed.headers["location"] == "/?google-storage=connected"
        replay = client.get(google_quota.CALLBACK_PATH, params=params, follow_redirects=False)
        assert replay.headers["location"] == "/?google-storage=expired"

        quota = client.get(endpoint)
        assert quota.headers["Cache-Control"] == "no-store"
        assert quota.json()["quota"]["email"] == "backup@example.com"
        assert quota.json()["quota"]["used_bytes"] == 1000
        assert quota.json()["quota"]["limit_bytes"] == 15000
        assert "access_token" not in quota.json()
        assert quota_reads == 1
        fresh = client.post(f"{endpoint}/refresh", headers=headers).json()
        assert fresh["quota"]["used_bytes"] == 2000
        assert fresh["quota"]["limit_bytes"] is None

    settings = app.state.repository.settings
    with TestClient(create_app(settings), base_url=origin) as client:
        csrf = client.post("/api/v1/auth/login", json=credentials).json()["csrf_token"]
        assert client.get(endpoint).json()["quota"]["used_bytes"] == 3000
        assert google_calls.count("/token") == 2
        assert client.delete(endpoint).status_code == 403
        assert client.delete(endpoint, headers={"X-CSRF-Token": csrf}).status_code == 204
        assert client.get(endpoint).json()["state"] == "disconnected"
    assert google_calls[-1] == "/revoke"


def test_source_scan_reports_eta_after_enumeration(tmp_path: Path, monkeypatch) -> None:
    app = configured_app(tmp_path)
    scan_events: list[dict] = []
    timestamps = iter((100, 110, 112, 116, 117))

    def scan_root(_root_id, _paths, report, *, full_verify):
        report({"phase": "enumerating", "processed": 80, "total": 0})
        report({"phase": "hashing", "processed": 80, "total": 100})
        report({"phase": "hashing", "processed": 85, "total": 100})
        report({"phase": "hashing", "processed": 100, "total": 100})
        report({"phase": "saving", "processed": 100, "total": 100})
        return {"files": [], "skipped": [], "stats": {}}

    async def publish(kind, payload):
        if kind == "scan":
            if payload["phase"] == "saving" and not payload["complete"]:
                await asyncio.sleep(0.01)
            scan_events.append(payload)

    monkeypatch.setattr(app.state.repository, "scan_root", scan_root)
    monkeypatch.setattr(app.state.events, "publish", publish)
    monkeypatch.setattr(
        api_module, "time", SimpleNamespace(
            monotonic=lambda: next(timestamps),
            perf_counter=time.perf_counter,
        ),
    )
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/sources/1/scan",
            json={},
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 200
    assert [
        (event["phase"], event["processed"], event.get("eta_seconds"))
        for event in scan_events
        if not event["complete"]
    ] == [
        ("enumerating", 0, None),
        ("enumerating", 80, None),
        ("hashing", 80, None),
        ("hashing", 85, 6),
        ("hashing", 100, None),
        ("saving", 100, None),
    ]
    assert scan_events[-1]["complete"]
    assert scan_events[-1].get("eta_seconds") is None


def test_startup_requeues_media_scan_interrupted_by_restart(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    source_folder = tmp_path / "restart-scan"
    source_folder.mkdir()
    source = source_folder / "photo.jpg"
    source.write_bytes(b"staged")
    root = app.state.repository.add_root("Restart scan", str(source_folder))
    record = app.state.repository.register_file(source, root["id"])
    batch = app.state.repository.create_batch("Interrupted scan", [record["id"]], 1)
    item_id = batch["items"][0]["id"]
    app.state.repository.transition(item_id, ItemState.TRANSFERRING)
    app.state.repository.transition(item_id, ItemState.STAGED_ON_PIXEL)

    with TestClient(app):
        recovered = app.state.repository.get_batch(batch["id"])

    assert recovered["states"] == {"queued": 1}
    events = app.state.db.fetchall(
        "SELECT to_state FROM state_events WHERE item_id=? ORDER BY id DESC LIMIT 2",
        (item_id,),
    )
    assert [event["to_state"] for event in events] == ["queued", "media_scan_failed"]


def test_authenticated_user_can_request_graceful_server_shutdown(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    callbacks: list[str] = []
    app.state.shutdown_callback = lambda: callbacks.append("shutdown")

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/server/shutdown",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 202
    assert response.json() == {"shutdown_requested": True}
    assert callbacks == ["shutdown"]
    assert app.state.events.shutdown_requested is True


def test_server_shutdown_requires_runtime_control(tmp_path: Path) -> None:
    app = configured_app(tmp_path)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/server/shutdown",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 409
    assert response.json()["code"] == "server_shutdown_unavailable"


def test_dashboard_restart_announces_restart_and_marks_health_unavailable(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    callbacks: list[str] = []

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        endpoint = "/api/v1/server/restart"
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        assert client.post(endpoint).status_code == 403
        assert client.post(endpoint, headers=headers).json()["code"] == "server_restart_unavailable"
        app.state.restart_callback = lambda: callbacks.append("restart")

        response = client.post(endpoint, headers=headers)

        assert response.status_code == 202
        assert response.json() == {"restarting": True}
        assert client.get("/api/v1/health").status_code == 503
        assert client.post(endpoint, headers=headers).json()["code"] == "server_stopping"
        assert '"action":"restart"' in client.get("/api/v1/events").text
    assert callbacks == ["restart"]


def test_app_update_rebuilds_and_restarts_when_git_is_already_current(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    (checkout / "frontend").mkdir()
    callbacks: list[str] = []
    commands: list[list[str]] = []
    app.state.restart_callback = lambda: callbacks.append("restart")
    monkeypatch.setattr(api_module, "application_root", lambda: checkout)
    monkeypatch.setattr(api_module.shutil, "which", lambda command: f"/tools/{command}")

    def run(command, **_kwargs):
        commands.append(command)
        stdout = (
            "Already up to date.\n"
            if command[0].endswith("git") and command[1:2] == ["pull"]
            else ""
        )
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(api_module.subprocess, "run", run)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/app/update",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 200
    assert response.json()["updated"] is False
    assert response.json()["restarting"] is True
    assert callbacks == ["restart"]
    assert commands == [
        ["/tools/git", "status", "--porcelain"],
        ["/tools/git", "pull", "--ff-only"],
        ["/tools/uv", "sync", "--project", str(checkout)],
        ["/tools/npm", "--prefix", str(checkout / "frontend"), "ci"],
        ["/tools/npm", "--prefix", str(checkout / "frontend"), "run", "build"],
    ]


def test_windows_command_launchers_use_cmd_exe(tmp_path: Path, monkeypatch) -> None:
    captured: list[list[str]] = []
    monkeypatch.setattr(api_module.sys, "platform", "win32")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")

    def run(command, **_kwargs):
        captured.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(api_module.subprocess, "run", run)

    api_module.run_local_command(
        [r"C:\Program Files\nodejs\npm.cmd", "--prefix", r"C:\TheDoPixel\frontend", "ci"],
        cwd=tmp_path,
    )

    assert captured[0][:4] == [
        r"C:\Windows\System32\cmd.exe",
        "/d",
        "/s",
        "/c",
    ]
    assert captured[0][4] == (
        r'""C:\Program Files\nodejs\npm.cmd" '
        r'--prefix C:\TheDoPixel\frontend ci"'
    )


def test_windows_network_checkout_uses_local_cwd_and_git_dash_c(monkeypatch) -> None:
    monkeypatch.setattr(api_module.sys, "platform", "win32")
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")

    cwd, git_command = api_module.maintenance_command_context(
        Path(r"\\nas\photos\TheDoPixel"),
        r"C:\GitHubDesktop\git.exe",
    )

    assert str(cwd) == r"C:\Windows"
    assert git_command == [
        r"C:\GitHubDesktop\git.exe",
        "-C",
        r"\\nas\photos\TheDoPixel",
    ]


def test_windows_finds_git_bundled_with_github_desktop(
    tmp_path: Path,
    monkeypatch,
) -> None:
    local_app_data = tmp_path / "LocalAppData"
    bundled_git = (
        local_app_data
        / "GitHubDesktop"
        / "app-3.5.2"
        / "resources"
        / "app"
        / "git"
        / "cmd"
        / "git.exe"
    )
    bundled_git.parent.mkdir(parents=True)
    bundled_git.touch()
    monkeypatch.setattr(api_module.sys, "platform", "win32")
    monkeypatch.setattr(api_module.shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "User"))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "Program Files"))

    assert api_module.maintenance_tool("git") == str(bundled_git)


def test_windows_app_update_uses_bundled_tools_rebuilds_and_restarts(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    checkout = tmp_path / "TheDoPixel"
    (checkout / ".git").mkdir(parents=True)
    (checkout / "frontend").mkdir()
    local_app_data = tmp_path / "LocalAppData"
    user_profile = tmp_path / "User"
    program_files = tmp_path / "Program Files"
    git = (
        local_app_data
        / "GitHubDesktop"
        / "app-3.5.2"
        / "resources"
        / "app"
        / "git"
        / "cmd"
        / "git.exe"
    )
    uv = user_profile / ".local" / "bin" / "uv.exe"
    npm = program_files / "nodejs" / "npm.cmd"
    for tool in (git, uv, npm):
        tool.parent.mkdir(parents=True, exist_ok=True)
        tool.touch()

    callbacks: list[str] = []
    commands: list[list[str]] = []
    app.state.restart_callback = lambda: callbacks.append("restart")
    monkeypatch.setattr(api_module, "application_root", lambda: checkout)
    monkeypatch.setattr(api_module.sys, "platform", "win32")
    monkeypatch.setattr(api_module.shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("USERPROFILE", str(user_profile))
    monkeypatch.setenv("PROGRAMFILES", str(program_files))
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")

    def run(command, **_kwargs):
        commands.append(command)
        stdout = "Updating f36cacf..c9c2808\n" if command[1:3] == ["pull", "--ff-only"] else ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(api_module.subprocess, "run", run)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/app/update",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 200
    assert response.json()["updated"] is True
    assert response.json()["restarting"] is True
    assert callbacks == ["restart"]
    assert commands[:3] == [
        [str(git), "status", "--porcelain"],
        [str(git), "pull", "--ff-only"],
        [str(uv), "sync", "--project", str(checkout)],
    ]
    assert len(commands) == 5
    for command in commands[3:]:
        assert command[:4] == [r"C:\Windows\System32\cmd.exe", "/d", "/s", "/c"]
        assert f'"{npm}"' in command[4]


def test_dashboard_separates_active_batch_from_five_other_in_progress_batches(
    tmp_path: Path,
) -> None:
    app = configured_app(tmp_path)
    source_folder = tmp_path / "overview-batches"
    source_folder.mkdir()
    root = app.state.repository.add_root("Overview", str(source_folder))
    active_names = []
    active_batches = []
    for index in range(7):
        source = source_folder / f"active-{index}.jpg"
        source.write_bytes(f"active-{index}".encode())
        record = app.state.repository.register_file(source, root["id"])
        batch = app.state.repository.create_batch(f"Active {index}", [record["id"]], 1)
        active_names.append(batch["name"])
        active_batches.append(batch)

    ready_source = source_folder / "ready.jpg"
    ready_source.write_bytes(b"ready")
    ready_record = app.state.repository.register_file(ready_source, root["id"])
    ready = app.state.repository.create_batch("Ready", [ready_record["id"]], 1)
    ready_item = ready["items"][0]["id"]
    app.state.repository.transition(ready_item, ItemState.TRANSFERRING)
    app.state.repository.transition(ready_item, ItemState.STAGED_ON_PIXEL)
    app.state.repository.transition(ready_item, ItemState.AWAITING_BACKUP_CONFIRMATION)

    failed_source = source_folder / "failed.jpg"
    failed_source.write_bytes(b"failed")
    failed_record = app.state.repository.register_file(failed_source, root["id"])
    failed = app.state.repository.create_batch("Needs attention", [failed_record["id"]], 1)
    app.state.repository.transition(failed["items"][0]["id"], ItemState.TRANSFER_FAILED)
    app.state.worker.active_batch_id = active_batches[-1]["id"]
    active_item = active_batches[-1]["items"][0]
    app.state.worker.active_item_id = active_item["id"]

    with TestClient(app) as client:
        client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.get("/api/v1/dashboard")

    assert response.status_code == 200
    payload = response.json()
    assert payload["active_batch"]["name"] == active_names[-1]
    assert payload["active_item"] == {
        key: active_item[key] for key in ("id", "batch_id", "path", "remote_path", "media_kind")
    }
    names = [batch["name"] for batch in payload["batches"]]
    assert names == list(reversed(active_names[-6:-1]))
    assert payload["batch_actions"] == [
        {
            "id": ready["id"],
            "name": "Ready",
            "action": "verify",
            "pixel_copy_count": 1,
            "pixel_copy_bytes": len(b"ready"),
        }
    ]


def test_batch_media_preview_and_camera_are_private(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    repository = app.state.repository
    source = tmp_path / "preview-source"
    source.mkdir()
    root = repository.add_root("Preview", str(source))
    video = source / "clip.mp4"
    video.write_bytes(b"0123456789")
    photo = source / "photo.arw"
    jpeg = b"\xff\xd8\xff\xe0demo\xff\xd9"
    model = b"ILCE-7M4\0"
    string_offset = 8 + 2 + 3 * 12 + 4
    photo.write_bytes(
        b"II" + pack("<HIH", 42, 8, 3)
        + pack("<HHII", 0x0110, 2, len(model), string_offset)
        + pack("<HHII", 0x0201, 4, 1, string_offset + len(model))
        + pack("<HHII", 0x0202, 4, 1, len(jpeg))
        + pack("<I", 0) + model + jpeg
    )
    files = [repository.register_file(path, root["id"]) for path in (video, photo)]
    batch = repository.create_batch("Media Preview", [file["id"] for file in files], 1)
    items = {Path(item["path"]).name: item["id"] for item in batch["items"]}
    video_url = f"/api/v1/batches/{batch['id']}/items/{items['clip.mp4']}"
    photo_url = f"/api/v1/batches/{batch['id']}/items/{items['photo.arw']}"

    with TestClient(app) as client:
        assert client.get(f"{video_url}/preview").status_code == 401
        assert client.get(f"{photo_url}/camera").status_code == 401
        client.post("/api/v1/auth/login", json={
            "username": "admin", "password": "a secure local password",
        })
        other_batch = f"/api/v1/batches/other/items/{items['clip.mp4']}/preview"
        assert client.get(other_batch).status_code == 404
        partial = client.get(f"{video_url}/preview", headers={"Range": "bytes=2-5"})
        assert partial.status_code == 206
        assert partial.content == b"2345"
        assert partial.headers["Content-Type"] == "video/mp4"
        assert partial.headers["Cache-Control"] == "private, no-store"
        assert partial.headers["Cross-Origin-Resource-Policy"] == "same-origin"
        assert client.get(f"{video_url}/camera").json() == {"camera_model": None}

        preview = client.get(f"{photo_url}/preview")
        assert preview.content == jpeg
        assert preview.headers["Content-Type"] == "image/jpeg"
        assert client.get(f"{photo_url}/camera").json() == {"camera_model": "ILCE-7M4"}
        photo.write_bytes(b"changed")
        assert client.get(f"{photo_url}/preview").status_code == 409
        video.unlink()
        assert client.get(f"{video_url}/preview").status_code == 404


def test_failed_items_can_be_listed_and_retried_across_batches(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    source_folder = tmp_path / "failed-items"
    source_folder.mkdir()
    root = app.state.repository.add_root("Failures", str(source_folder))
    batches = []
    for index in range(2):
        source = source_folder / f"failed-{index}.jpg"
        source.write_bytes(f"failed-{index}".encode())
        record = app.state.repository.register_file(source, root["id"])
        batch = app.state.repository.create_batch(f"Failure {index}", [record["id"]], 1)
        app.state.repository.transition(
            batch["items"][0]["id"],
            ItemState.TRANSFER_FAILED,
            detail=f"failure {index}",
            error_code="copy_failed",
        )
        batches.append(batch)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        listed = client.get("/api/v1/batches/failed-items")
        retried = client.post("/api/v1/batches/failed-items/retry", headers=headers)

    assert listed.status_code == 200
    assert listed.json()["total"] == 2
    assert listed.json()["batch_count"] == 2
    assert {item["batch_name"] for item in listed.json()["items"]} == {
        "Failure 0",
        "Failure 1",
    }
    assert all(item["error_detail"].startswith("failure") for item in listed.json()["items"])
    assert retried.status_code == 200
    assert retried.json() == {"retried": 2, "batch_count": 2}
    assert all(
        app.state.repository.get_batch(batch["id"])["items"][0]["state"] == "queued"
        for batch in batches
    )


def test_global_queue_can_drain_after_active_batch_and_resume(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    source_folder = tmp_path / "queue-control"
    source_folder.mkdir()
    source = source_folder / "photo.jpg"
    source.write_bytes(b"queue-control")
    root = app.state.repository.add_root("Queue control", str(source_folder))
    record = app.state.repository.register_file(source, root["id"])
    batch = app.state.repository.create_batch("Active queue batch", [record["id"]], 1)
    app.state.worker.active_batch_id = batch["id"]

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}

        draining = client.post("/api/v1/queue/stop", headers=headers)
        assert draining.status_code == 200
        assert draining.json()["mode"] == "draining"
        assert draining.json()["drain_batch_id"] == batch["id"]
        assert app.state.repository.setting("queue_mode") == "draining"

        started = client.post("/api/v1/queue/start", headers=headers)
        assert started.status_code == 200
        assert started.json()["mode"] == "running"
        assert started.json()["drain_batch_id"] is None

        app.state.worker.active_batch_id = None
        stopped = client.post("/api/v1/queue/stop", headers=headers)
        assert stopped.status_code == 200
        assert stopped.json()["mode"] == "stopped"


def test_login_csrf_and_settings_flow(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        assert login.status_code == 200
        session_cookie = login.headers["set-cookie"].lower()
        assert "samesite=lax" in session_cookie
        assert "httponly" in session_cookie
        csrf = login.json()["csrf_token"]
        assert client.get("/api/v1/settings").status_code == 200

        rejected = client.patch(
            "/api/v1/settings",
            json={"expected_primary_uuid": "adopted-uuid"},
        )
        assert rejected.status_code == 403
        accepted = client.patch(
            "/api/v1/settings",
            headers={"X-CSRF-Token": csrf},
            json={"expected_primary_uuid": "adopted-uuid"},
        )
        assert accepted.status_code == 200
        assert accepted.json()["expected_primary_uuid"] == "adopted-uuid"
        for invalid_uuid in ("null", " None "):
            rejected = client.patch(
                "/api/v1/settings",
                headers={"X-CSRF-Token": csrf},
                json={"expected_primary_uuid": invalid_uuid},
            )
            assert rejected.status_code == 400
            assert app.state.repository.expected_uuid() == "adopted-uuid"


def test_source_path_must_exist(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        csrf = login.json()["csrf_token"]
        response = client.post(
            "/api/v1/sources",
            headers={"X-CSRF-Token": csrf},
            json={"name": "Missing", "path": str(tmp_path / "does-not-exist")},
        )
        assert response.status_code == 400


def test_authenticated_clients_can_browse_server_directories(tmp_path: Path) -> None:
    visible = tmp_path / "Visible Folder"
    visible.mkdir()
    (tmp_path / "not-a-folder.jpg").write_bytes(b"media")
    app = configured_app(tmp_path)

    with TestClient(app) as client:
        assert (
            client.get(
                "/api/v1/system/directories",
                params={"path": str(tmp_path)},
            ).status_code
            == 401
        )
        client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )

        response = client.get(
            "/api/v1/system/directories",
            params={"path": str(tmp_path)},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["path"] == str(tmp_path.resolve())
        assert payload["parent"] == str(tmp_path.parent.resolve())
        assert {"name": visible.name, "path": str(visible)} in payload["entries"]
        assert all(entry["name"] != "not-a-folder.jpg" for entry in payload["entries"])


def test_directory_browser_uses_host_default_without_a_macos_path(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(api_module, "default_server_directory", lambda: tmp_path)
    app = configured_app(tmp_path)

    with TestClient(app) as client:
        client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.get("/api/v1/system/directories")

    assert response.status_code == 200
    assert response.json()["path"] == str(tmp_path.resolve())


def test_source_can_be_removed_without_deleting_folder(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    source_folder = tmp_path / "archive"
    source_folder.mkdir()
    root = app.state.repository.add_root("Archive", str(source_folder))
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        csrf = login.json()["csrf_token"]
        assert client.delete(f"/api/v1/sources/{root['id']}").status_code == 403

        removed = client.delete(
            f"/api/v1/sources/{root['id']}",
            headers={"X-CSRF-Token": csrf},
        )

        assert removed.status_code == 200
        assert removed.json()["originals_deleted"] is False
        assert source_folder.is_dir()
        assert client.get("/api/v1/sources").json() == []


def test_built_frontend_and_operational_logs_are_served(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    dist = app.state.settings.frontend_dist
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>TheDoPixel</title>")
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        assert client.get("/").status_code == 200
        logs = client.get("/api/v1/logs")
        assert logs.status_code == 200
        assert isinstance(logs.json(), list)
        assert login.headers["content-type"].startswith("application/json")


def test_runtime_settings_are_editable_and_persisted(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    import_root = tmp_path / "relay-imports"
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        csrf = login.json()["csrf_token"]
        response = client.patch(
            "/api/v1/settings",
            headers={"X-CSRF-Token": csrf},
            json={
                "connection_mode": "usb",
                "device_serial": "192.168.1.99:5555",
                "max_batch_files": 42,
                "pause_temperature_c": 44,
                "resume_temperature_c": 39,
                "import_root": str(import_root),
            },
        )
        assert response.status_code == 200
        assert response.json()["connection_mode"] == "usb"
        assert response.json()["import_root"] == str(import_root)
        assert import_root.is_dir()
        assert client.get("/api/v1/settings").json()["max_batch_files"] == 42

        cleared = client.patch(
            "/api/v1/settings",
            headers={"X-CSRF-Token": csrf},
            json={"import_root": ""},
        )
        assert cleared.status_code == 200
        assert cleared.json()["import_root"] == str(Path.cwd() / "data")


def test_storage_buffer_cannot_exceed_measured_pixel_internal_storage(
    tmp_path: Path,
) -> None:
    app = configured_app(tmp_path)
    internal_capacity = 32 * 1024**3
    app.state.worker.latest_device["internal_storage_total_bytes"] = internal_capacity
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        csrf = login.json()["csrf_token"]
        settings = client.get("/api/v1/settings").json()
        assert settings["pixel_internal_storage_bytes"] == internal_capacity

        rejected = client.patch(
            "/api/v1/settings",
            headers={"X-CSRF-Token": csrf},
            json={"reserve_bytes": internal_capacity + 1},
        )
        assert rejected.status_code == 400
        assert rejected.json()["code"] == "storage_buffer_too_large"

        accepted = client.patch(
            "/api/v1/settings",
            headers={"X-CSRF-Token": csrf},
            json={"reserve_bytes": internal_capacity},
        )
        assert accepted.status_code == 200
        assert accepted.json()["reserve_bytes"] == internal_capacity


def test_storage_options_explain_adopted_and_portable_volumes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    app.state.settings.connection_mode = "ftp"
    adopted_uuid = "01234567-89ab-cdef-0123-456789abcdef"
    app.state.worker.latest_device.update(
        {
            "state": "device",
            "primary_storage_uuid": adopted_uuid,
            "storage_total_bytes": 500 * 1024**3,
            "storage_free_bytes": 400 * 1024**3,
            "internal_storage_total_bytes": 32 * 1024**3,
            "internal_storage_free_bytes": 20 * 1024**3,
            "disks": ["disk:8,96"],
            "volumes": [
                "private mounted null",
                "public:8,97 mounted 7479-08F4",
                f"private:8,98 mounted {adopted_uuid}",
                f"emulated:8,98;0 mounted {adopted_uuid}",
            ],
        }
    )

    async def storage_devices() -> dict:
        return {
            "current_primary_uuid": adopted_uuid,
            "dump_supported": True,
            "disks": [
                {
                    "disk_id": "disk:8,96",
                    "flags": ["FLAG_ADOPTABLE", "FLAG_USB"],
                    "adoptable": True,
                    "default_primary": False,
                    "usb": True,
                    "sd": False,
                    "size_bytes": 500 * 1024**3,
                    "label": "Relay SSD",
                    "volume_ids": ["public:8,97", "private:8,98"],
                    "sys_path": "/devices/usb1",
                    "volumes": [],
                }
            ],
            "ignored_disks": [
                {
                    "disk_id": "disk:8,80",
                    "flags": ["ADOPTABLE", "USB"],
                    "adoptable": True,
                    "default_primary": False,
                    "usb": True,
                    "sd": False,
                    "size_bytes": -1,
                    "label": "Mass",
                    "volume_ids": [],
                    "sys_path": "/devices/usb1/block/sdg",
                    "volumes": [],
                    "ignored_reason": "empty_usb_bridge",
                }
            ],
            "volumes": [
                {
                    "volume_id": "private",
                    "volume_type": "private",
                    "state": "mounted",
                    "fs_uuid": None,
                    "disk_id": None,
                },
                {
                    "volume_id": "emulated",
                    "volume_type": "emulated",
                    "state": "mounted",
                    "fs_uuid": None,
                    "disk_id": None,
                },
                {
                    "volume_id": "private:1,2",
                    "volume_type": "private",
                    "state": "mounted",
                    "fs_uuid": "INTERNAL-METADATA-UUID",
                    "disk_id": None,
                },
                {
                    "volume_id": "public:259,1",
                    "volume_type": "public",
                    "state": "mounted",
                    "fs_uuid": "UNMATCHED-DISK-UUID",
                    "disk_id": "disk:259,0",
                },
                {
                    "volume_id": "public:8,97",
                    "volume_type": "public",
                    "state": "mounted",
                    "fs_uuid": "7479-08F4",
                    "disk_id": "disk:8,96",
                },
                {
                    "volume_id": "private:8,98",
                    "volume_type": "private",
                    "state": "mounted",
                    "fs_uuid": adopted_uuid,
                    "disk_id": "disk:8,96",
                },
            ],
        }

    monkeypatch.setattr(app.state.adb, "storage_devices", storage_devices)
    with TestClient(app) as client:
        client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.get("/api/v1/device/storage-options?refresh=true")

    assert response.status_code == 200
    payload = response.json()
    internal = next(option for option in payload["options"] if option["kind"] == "internal")
    adopted = next(option for option in payload["options"] if option["kind"] == "adopted")
    portable = next(option for option in payload["options"] if option["kind"] == "portable")
    assert internal["volume_ids"] == ["private", "emulated"]
    assert not any(
        option["uuid"] in {"INTERNAL-METADATA-UUID", "UNMATCHED-DISK-UUID"}
        for option in payload["options"]
    )
    assert adopted["uuid"] == adopted_uuid
    assert adopted["current"] is True
    assert adopted["selectable"] is True
    assert adopted["free_bytes"] == 400 * 1024**3
    assert portable["uuid"] == "7479-08F4"
    assert portable["selectable"] is False
    assert portable["total_bytes"] == 500 * 1024**3
    assert payload["media"][0]["label"] == "Relay SSD"
    assert payload["media"][0]["usb"] is True
    assert payload["disks"] == ["disk:8,96"]
    assert payload["ignored_media"][0]["disk_id"] == "disk:8,80"
    assert not any(option.get("disk_id") == "disk:8,80" for option in payload["options"])
    assert payload["details_supported"] is True


def test_storage_adoption_records_uuid_without_typed_confirmation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    adopted_uuid = "01234567-89ab-cdef-0123-456789abcdef"
    calls: list[dict] = []

    async def adopt_storage(disk_id: str, **options) -> dict:
        progress = options.pop("progress")
        await progress(
            {
                "stage": "partitioning",
                "message": "Erasing and encrypting the drive",
                "step": 4,
                "step_count": 7,
                "percent": 25,
            }
        )
        calls.append({"disk_id": disk_id, **options})
        return {
            "disk_id": disk_id,
            "adopted_uuid": adopted_uuid,
            "migrated_primary": True,
            "migration_error": None,
            "force_adoptable_enabled": True,
            "storage": {},
        }

    async def refresh_device() -> dict:
        return {
            "state": "device",
            "primary_storage_uuid": adopted_uuid,
            "storage_ready": True,
        }

    monkeypatch.setattr(app.state.adb, "adopt_storage", adopt_storage)
    monkeypatch.setattr(app.state.worker, "refresh_device", refresh_device)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        csrf = login.json()["csrf_token"]
        accepted = client.post(
            "/api/v1/device/storage/adopt",
            headers={"X-CSRF-Token": csrf},
            json={
                "disk_id": "disk:8,96",
                "force_adoptable": True,
                "migrate_primary": True,
            },
        )
        status = client.get("/api/v1/device/storage/adoption")

    assert calls == [
        {
            "disk_id": "disk:8,96",
            "force_adoptable": True,
            "migrate_primary": True,
        }
    ]
    assert accepted.status_code == 202
    assert accepted.json()["operation_id"]
    assert status.status_code == 200
    assert status.json()["operation"]["status"] == "completed"
    assert status.json()["operation"]["result"]["adopted_uuid"] == adopted_uuid
    assert app.state.repository.expected_uuid() == adopted_uuid
    assert app.state.worker.maintenance_reason is None


def test_storage_adoption_runs_independently_of_start_request(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    started = threading.Event()
    release = threading.Event()

    async def adopt_storage(disk_id: str, **_options) -> dict:
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return {
            "disk_id": disk_id,
            "adopted_uuid": "background-adopted-uuid",
            "migrated_primary": False,
            "migration_error": None,
            "force_adoptable_enabled": False,
            "storage": {"disks": [], "volumes": []},
        }

    async def refresh_device() -> dict:
        return {"state": "device", "storage_ready": True}

    monkeypatch.setattr(app.state.adb, "adopt_storage", adopt_storage)
    monkeypatch.setattr(app.state.worker, "refresh_device", refresh_device)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        csrf = login.json()["csrf_token"]
        accepted = client.post(
            "/api/v1/device/storage/adopt",
            headers={"X-CSRF-Token": csrf},
            json={"disk_id": "disk:8,96"},
        )

        assert accepted.status_code == 202
        assert started.wait(timeout=1)
        running = client.get("/api/v1/device/storage/adoption").json()["operation"]
        assert running["status"] == "running"
        assert app.state.worker.maintenance_reason == "storage_adoption"

        duplicate = client.post(
            "/api/v1/device/storage/adopt",
            headers={"X-CSRF-Token": csrf},
            json={"disk_id": "disk:8,112"},
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["code"] == "adoption_in_progress"

        release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            completed = client.get("/api/v1/device/storage/adoption").json()["operation"]
            if completed["status"] == "completed":
                break
            time.sleep(0.01)
        assert completed["status"] == "completed"
        assert completed["result"]["adopted_uuid"] == "background-adopted-uuid"

        dismissed = client.post(
            "/api/v1/device/storage/adoption/dismiss",
            headers={"X-CSRF-Token": csrf},
        )
        assert dismissed.status_code == 200
        assert client.get("/api/v1/device/storage/adoption").json()["operation"] is None


def test_primary_storage_switch_updates_pixel_and_uuid_lock_together(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    target_uuid = "01234567-89ab-cdef-0123-456789abcdef"
    calls: list[str] = []

    async def switch_primary_storage(target: str, **options) -> dict:
        calls.append(target)
        await options["progress"](
            {
                "stage": "migrating",
                "message": "Migrating /sdcard",
                "step": 2,
                "step_count": 4,
                "percent": 20,
            }
        )
        return {
            "previous_uuid": "",
            "target_uuid": target,
            "changed": True,
            "storage": {
                "disks": [],
                "volumes": [],
                "current_primary_uuid": target,
            },
        }

    async def refresh_device() -> dict:
        return {
            "state": "device",
            "primary_storage_uuid": target_uuid,
            "storage_ready": True,
        }

    monkeypatch.setattr(app.state.adb, "switch_primary_storage", switch_primary_storage)
    monkeypatch.setattr(app.state.worker, "refresh_device", refresh_device)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        accepted = client.post(
            "/api/v1/device/storage/primary-switch",
            headers=headers,
            json={"target_uuid": target_uuid},
        )
        status = client.get("/api/v1/device/storage/primary-switch")

    assert accepted.status_code == 202
    assert calls == [target_uuid]
    operation = status.json()["operation"]
    assert operation["status"] == "completed"
    assert operation["result"]["target_uuid"] == target_uuid
    assert operation["result"]["destination_root"] == ("/sdcard/DCIM/Camera/PixelRelay")
    assert app.state.repository.expected_uuid() == target_uuid
    assert app.state.settings.destination_root == "/sdcard/DCIM/Camera/PixelRelay"
    assert app.state.worker.maintenance_reason is None


def test_primary_storage_switch_waits_for_active_file_then_runs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    calls: list[str] = []
    app.state.worker.active_batch_id = "active-batch"

    async def switch_primary_storage(target: str, **options) -> dict:
        calls.append(target)
        return {
            "previous_uuid": "adopted-uuid",
            "target_uuid": target,
            "changed": True,
            "storage": {"disks": [], "volumes": [], "current_primary_uuid": target},
        }

    async def refresh_device() -> dict:
        return {"state": "device", "primary_storage_uuid": "", "storage_ready": True}

    monkeypatch.setattr(app.state.adb, "switch_primary_storage", switch_primary_storage)
    monkeypatch.setattr(app.state.worker, "refresh_device", refresh_device)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        accepted = client.post(
            "/api/v1/device/storage/primary-switch",
            headers=headers,
            json={"target_uuid": ""},
        )
        assert accepted.status_code == 202
        assert accepted.json()["status"] == "running"
        assert app.state.worker.maintenance_reason == "storage_primary_switch"
        assert calls == []

        app.state.worker.active_batch_id = None
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            operation = client.get("/api/v1/device/storage/primary-switch").json()["operation"]
            if operation["status"] == "completed":
                break
            time.sleep(0.01)

    assert operation["status"] == "completed"
    assert calls == [""]
    assert app.state.repository.expected_uuid() == ""
    assert app.state.worker.maintenance_reason is None


def test_primary_storage_switch_exposes_adb_failure_as_copyable_diagnostic(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)

    async def switch_primary_storage(_target: str, **_options) -> dict:
        raise AdbError("Unlock every Android profile and retry", output="Failure [-10]")

    monkeypatch.setattr(app.state.adb, "switch_primary_storage", switch_primary_storage)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        accepted = client.post(
            "/api/v1/device/storage/primary-switch",
            headers=headers,
            json={"target_uuid": ""},
        )
        assert accepted.status_code == 202
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            operation = client.get("/api/v1/device/storage/primary-switch").json()["operation"]
            if operation["status"] == "failed":
                break
            time.sleep(0.01)

    assert operation["error"] == "Unlock every Android profile and retry"
    assert operation["diagnostic"] == "Failure [-10]"
    assert app.state.worker.maintenance_reason is None


def test_storage_unmount_records_the_exact_disk_and_volumes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    calls: list[str] = []

    async def unmount_storage(disk_id: str) -> dict:
        calls.append(disk_id)
        return {
            "disk_id": disk_id,
            "unmounted_volume_ids": ["public:8,97"],
            "storage": {"disks": [], "volumes": []},
        }

    async def refresh_device() -> dict:
        return {"state": "device", "storage_ready": True}

    monkeypatch.setattr(app.state.adb, "unmount_storage", unmount_storage)
    monkeypatch.setattr(app.state.worker, "refresh_device", refresh_device)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/device/storage/unmount",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"disk_id": "disk:8,96"},
        )

    assert response.status_code == 200
    assert response.json()["unmounted_volume_ids"] == ["public:8,97"]
    assert calls == ["disk:8,96"]
    assert app.state.worker.maintenance_reason is None


def test_adb_speed_test_reports_current_connection_and_releases_worker(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)

    async def speed_test() -> dict:
        return {
            "connection_mode": "usb",
            "serial": "USB",
            "size_bytes": 32 * 1024**2,
            "duration_seconds": 2.0,
            "bytes_per_second": 16 * 1024**2,
            "megabytes_per_second": 16.0,
            "megabits_per_second": 134.217728,
            "checksum_verified": True,
            "temporary_files_removed": True,
        }

    monkeypatch.setattr(app.state.adb, "speed_test", speed_test)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/device/adb-speed-test",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 200
    assert response.json()["connection_mode"] == "usb"
    assert response.json()["bytes_per_second"] == 16 * 1024**2
    assert response.json()["checksum_verified"] is True
    assert app.state.worker.maintenance_reason is None


def test_speed_test_publishes_progress_for_the_requested_test_id(tmp_path, monkeypatch) -> None:
    app = configured_app(tmp_path)
    test_id = "2c32c5d2-e33f-4805-a2cf-563d5df93f7f"
    samples = []

    async def speed_test(*, progress) -> dict:
        progress("downlink", 1024, 2048, 4.5)
        return {
            "connection_mode": "usb",
            "serial": "USB",
            "size_bytes": 2048,
            "duration_seconds": 1,
            "bytes_per_second": 2048,
            "megabits_per_second": 0.016384,
            "checksum_verified": True,
            "temporary_files_removed": True,
        }

    async def publish(kind, payload):
        if kind == "speed_test":
            samples.append(payload)

    monkeypatch.setattr(app.state.adb, "speed_test", speed_test)
    monkeypatch.setattr(app.state.events, "publish", publish)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/device/adb-speed-test",
            params={"test_id": test_id},
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 200
    assert samples == [{
        "test_id": test_id, "phase": "downlink", "transferred_bytes": 1024,
        "total_bytes": 2048, "mbps": 4.5,
    }]
    assert app.state.worker.maintenance_reason is None


def test_internet_speed_test_runs_on_idle_pixel_and_releases_worker(
    tmp_path: Path, monkeypatch,
) -> None:
    app = configured_app(tmp_path)

    async def internet_speed_test() -> dict:
        assert app.state.worker.maintenance_reason == "internet_speed_test"
        return {
            "server": "speed.cloudflare.com",
            "size_bytes": 8 * 1024**2,
            "download_megabits_per_second": 80,
            "upload_megabits_per_second": 16,
        }

    monkeypatch.setattr(app.state.adb, "internet_speed_test", internet_speed_test)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        app.state.worker.maintenance_reason = "adb_speed_test"
        endpoint = "/api/v1/device/internet-speed-test"
        assert client.post(endpoint, headers=headers).status_code == 409
        app.state.worker.maintenance_reason = None
        response = client.post(endpoint, headers=headers)

    assert response.status_code == 200
    assert response.json()["upload_megabits_per_second"] == 16
    assert app.state.worker.maintenance_reason is None


def test_internet_speed_test_can_wait_without_interrupting_active_work(
    tmp_path: Path, monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    worker = app.state.worker
    worker.active_batch_id = "current-batch"
    waiting = threading.Event()
    responses = []

    async def publish(kind, payload):
        if kind == "speed_test" and payload["phase"] == "waiting_for_idle":
            waiting.set()

    async def run_test(*, progress):
        assert progress is not None
        assert worker.active_batch_id is None
        assert worker.maintenance_reason == "internet_speed_test"
        return {"download_megabits_per_second": 80, "upload_megabits_per_second": 16}

    monkeypatch.setattr(app.state.events, "publish", publish)
    monkeypatch.setattr(app.state.adb, "internet_speed_test", run_test)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        endpoint = "/api/v1/device/internet-speed-test"
        params = {
            "test_id": "2c32c5d2-e33f-4805-a2cf-563d5df93f7f",
            "wait_for_idle": "true",
        }
        request = threading.Thread(target=lambda: responses.append(
            client.post(endpoint, params=params, headers=headers)
        ))
        request.start()
        try:
            assert waiting.wait(timeout=5)
            assert worker.active_batch_id == "current-batch"
            assert worker.maintenance_reason is None
            assert not responses
            assert client.post(endpoint, params=params, headers=headers).status_code == 409
        finally:
            worker.active_batch_id = None
            request.join(timeout=5)

    assert not request.is_alive()
    assert [response.status_code for response in responses] == [200]
    assert responses[0].json()["upload_megabits_per_second"] == 16
    assert worker.maintenance_reason is None


def test_ftp_speed_test_reports_upload_and_verification_and_releases_worker(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)

    received: list[dict | None] = []

    async def ftp_speed_test(overrides: dict | None) -> dict:
        received.append(overrides)
        return {
            "connection_mode": "ftp",
            "server": "pixel.local:2121",
            "size_bytes": 32 * 1024**2,
            "upload_duration_seconds": 2.0,
            "upload_bytes_per_second": 16 * 1024**2,
            "upload_megabytes_per_second": 16.0,
            "upload_megabits_per_second": 134.217728,
            "verification_duration_seconds": 4.0,
            "verification_bytes_per_second": 8 * 1024**2,
            "verified_duration_seconds": 6.0,
            "verified_bytes_per_second": 32 * 1024**2 / 6,
            "checksum_verified": True,
            "temporary_files_removed": True,
        }

    monkeypatch.setattr(app.state.adb, "ftp_speed_test", ftp_speed_test)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/device/ftp-speed-test",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={
                "ftp_host": "pixel.local",
                "ftp_port": 2121,
                "ftp_username": "pixel",
                "ftp_password": "draft-secret",
                "ftp_destination_root": "/DCIM/Camera/PixelRelay",
            },
        )
        saved_response = client.post(
            "/api/v1/device/ftp-speed-test",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 200
    assert saved_response.status_code == 200
    assert response.json()["connection_mode"] == "ftp"
    assert response.json()["upload_bytes_per_second"] == 16 * 1024**2
    assert response.json()["checksum_verified"] is True
    assert received == [
        {
            "ftp_host": "pixel.local",
            "ftp_port": 2121,
            "ftp_username": "pixel",
            "ftp_password": "draft-secret",
            "ftp_destination_root": "/DCIM/Camera/PixelRelay",
        },
        None,
    ]
    assert app.state.worker.maintenance_reason is None


def test_ftp_connection_test_uses_draft_values_without_saving_them(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    received: list[dict] = []

    async def ftp_connection_test(overrides: dict) -> dict:
        received.append(overrides)
        return {
            "connected": True,
            "server": "draft.pixel:2021",
            "destination_root": "/draft/PixelRelay",
        }

    monkeypatch.setattr(app.state.adb, "ftp_connection_test", ftp_connection_test)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/device/ftp-connection-test",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={
                "ftp_host": " draft.pixel ",
                "ftp_port": 2021,
                "ftp_username": " draft-user ",
                "ftp_password": "draft-secret",
                "ftp_destination_root": "/draft/PixelRelay/",
            },
        )

    assert response.status_code == 200
    assert response.json()["connected"] is True
    assert received == [
        {
            "ftp_host": "draft.pixel",
            "ftp_port": 2021,
            "ftp_username": "draft-user",
            "ftp_password": "draft-secret",
            "ftp_destination_root": "/draft/PixelRelay",
        }
    ]
    assert app.state.settings.ftp_host != "draft.pixel"
    assert app.state.repository.setting("ftp_password") == ""


def test_ftp_password_is_never_returned_or_written_to_audit(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        csrf = login.json()["csrf_token"]
        response = client.patch(
            "/api/v1/settings",
            headers={"X-CSRF-Token": csrf},
            json={
                "connection_mode": "ftp",
                "ftp_host": "pixel.local",
                "ftp_port": 2121,
                "ftp_username": "pixel",
                "ftp_password": "ftp-secret",
                "ftp_destination_root": "/DCIM/Camera/PixelRelay",
            },
        )
        assert response.status_code == 200
        assert "ftp_password" not in response.json()
        assert response.json()["ftp_password_configured"] is True
        assert "ftp-secret" not in str(app.state.repository.audit_entries())


def test_batch_can_be_manually_confirmed_without_picker(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    repository = app.state.repository
    source_folder = tmp_path / "photos"
    source_folder.mkdir()
    source = source_folder / "IMG_1234.JPG"
    source.write_bytes(b"photo")
    root = repository.add_root("Photos", str(source_folder))
    record = repository.register_file(source, root["id"])
    batch = repository.create_batch("Cloud check", [record["id"]], 1)
    item_id = batch["items"][0]["id"]
    repository.transition(item_id, ItemState.TRANSFERRING)
    repository.transition(item_id, ItemState.STAGED_ON_PIXEL)
    repository.transition(item_id, ItemState.AWAITING_BACKUP_CONFIRMATION)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        csrf = login.json()["csrf_token"]
        confirmed = client.post(
            f"/api/v1/batches/{batch['id']}/confirm",
            headers={"X-CSRF-Token": csrf},
            json={"acknowledgement": "I verified this batch in Google Photos"},
        )
        assert confirmed.status_code == 200
        assert confirmed.json()["states"] == {"confirmed_backed_up": 1}
        assert client.get("/api/v1/dashboard").json()["batch_actions"] == [
            {
                "id": batch["id"],
                "name": "Cloud check",
                "action": "cleanup",
                "pixel_copy_count": 1,
                "pixel_copy_bytes": len(b"photo"),
            }
        ]

        manifest = client.get(f"/api/v1/batches/{batch['id']}/manifest")
        assert manifest.status_code == 200
        assert "attachment;" in manifest.headers["content-disposition"]
        assert manifest.json()["items"][0]["sha256"] == record["sha256"]
        assert manifest.json()["items"][0]["events"][-1]["to_state"] == ("confirmed_backed_up")

        backed_up = client.get("/api/v1/backups/items?limit=10&offset=0")
        assert backed_up.status_code == 200
        assert backed_up.json()["total"] == 1
        assert backed_up.json()["items"][0]["batch_id"] == batch["id"]
        assert backed_up.json()["items"][0]["state"] == "confirmed_backed_up"

        repository.mark_items_purged([item_id])
        assert client.get("/api/v1/dashboard").json()["batch_actions"] == []
        assert all("picker" not in path for path in app.openapi()["paths"])


def test_skipped_completed_work_can_be_restored_safely(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    repository = app.state.repository
    source_folder = tmp_path / "restore-completed"
    source_folder.mkdir()
    root = repository.add_root("Restore", str(source_folder))
    records = []
    for index in range(2):
        source = source_folder / f"photo-{index}.jpg"
        source.write_bytes(f"restore-{index}".encode())
        records.append(repository.register_file(source, root["id"]))
    batch = repository.create_batch("Restore completed", [item["id"] for item in records], 1)
    first, second = batch["items"]
    for item in (first, second):
        repository.transition(item["id"], ItemState.TRANSFERRING)
        repository.transition(item["id"], ItemState.STAGED_ON_PIXEL)
    repository.transition(first["id"], ItemState.AWAITING_BACKUP_CONFIRMATION)
    cancelled = repository.cancel_batch(batch["id"], 1)
    assert cancelled["restorable_completed_work"] is True

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            f"/api/v1/batches/{batch['id']}/restore-completed",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 200
    assert response.json()["cancelled_at"] is None
    assert response.json()["states"] == {"awaiting_backup_confirmation": 1, "queued": 1}
    assert response.json()["restorable_completed_work"] is False


def test_all_completed_batches_can_be_confirmed_in_one_request(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    repository = app.state.repository
    source_folder = tmp_path / "completed-batches"
    source_folder.mkdir()
    root = repository.add_root("Completed batches", str(source_folder))
    completed = []
    for index in range(2):
        source = source_folder / f"complete-{index}.jpg"
        source.write_bytes(f"complete-{index}".encode())
        record = repository.register_file(source, root["id"])
        batch = repository.create_batch(f"Completed {index}", [record["id"]], 1)
        item_id = batch["items"][0]["id"]
        repository.transition(item_id, ItemState.TRANSFERRING)
        repository.transition(item_id, ItemState.STAGED_ON_PIXEL)
        repository.transition(item_id, ItemState.AWAITING_BACKUP_CONFIRMATION)
        completed.append(batch)

    pending_source = source_folder / "pending.jpg"
    pending_source.write_bytes(b"pending")
    pending_record = repository.register_file(pending_source, root["id"])
    pending = repository.create_batch("Still pending", [pending_record["id"]], 1)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/batches/confirm-ready",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"acknowledgement": "I verified this batch in Google Photos"},
        )

    assert response.status_code == 200
    assert response.json()["verified"] == 2
    assert set(response.json()["batch_ids"]) == {batch["id"] for batch in completed}
    assert all(repository.get_batch(batch["id"])["confirmed_at"] for batch in completed)
    assert repository.get_batch(pending["id"])["confirmed_at"] is None


def test_clean_slate_removes_only_relay_tree_and_reconciles_batches(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    repository = app.state.repository
    source_folder = tmp_path / "clean-slate-sources"
    source_folder.mkdir()
    root = repository.add_root("Clean slate", str(source_folder))

    confirmed_source = source_folder / "confirmed.jpg"
    confirmed_source.write_bytes(b"confirmed-source")
    confirmed_record = repository.register_file(confirmed_source, root["id"])
    confirmed = repository.create_batch("Confirmed", [confirmed_record["id"]], 1)
    confirmed_item = confirmed["items"][0]
    repository.transition(confirmed_item["id"], ItemState.TRANSFERRING)
    repository.transition(confirmed_item["id"], ItemState.STAGED_ON_PIXEL)
    repository.transition(confirmed_item["id"], ItemState.AWAITING_BACKUP_CONFIRMATION)
    repository.confirm_batch(confirmed["id"], 1)

    unfinished_source = source_folder / "unfinished.jpg"
    unfinished_source.write_bytes(b"unfinished-source")
    unfinished_record = repository.register_file(unfinished_source, root["id"])
    unfinished = repository.create_batch("Unfinished", [unfinished_record["id"]], 1)
    unfinished_item = unfinished["items"][0]
    repository.transition(unfinished_item["id"], ItemState.TRANSFERRING)
    repository.transition(unfinished_item["id"], ItemState.STAGED_ON_PIXEL)
    repository.transition(unfinished_item["id"], ItemState.AWAITING_BACKUP_CONFIRMATION)

    destination = app.state.settings.destination_root
    reset_calls: list[str] = []

    async def ensure_ready(_expected_uuid: str):
        return SimpleNamespace(storage_total_bytes=1000, storage_free_bytes=100)

    async def storage_inventory(path: str):
        assert path == destination
        return [
            {"path": confirmed_item["remote_path"], "allocated_bytes": 10},
            {"path": unfinished_item["remote_path"], "allocated_bytes": 20},
            {
                "path": f"{destination}/0123456789abcdef0123456789abcdef/photos/orphan.jpg",
                "allocated_bytes": 30,
            },
        ]

    async def reset_destination_tree() -> str:
        reset_calls.append(destination)
        return destination

    async def refresh_device() -> dict:
        return {"state": "device"}

    monkeypatch.setattr(app.state.adb, "ensure_ready", ensure_ready)
    monkeypatch.setattr(app.state.adb, "storage_inventory", storage_inventory)
    monkeypatch.setattr(app.state.adb, "reset_destination_tree", reset_destination_tree)
    monkeypatch.setattr(app.state.worker, "refresh_device", refresh_device)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        rejected = client.post(
            "/api/v1/device/storage/clean-slate",
            headers=headers,
            json={"acknowledgement": "DELETE EVERYTHING"},
        )
        response = client.post(
            "/api/v1/device/storage/clean-slate",
            headers=headers,
            json={"acknowledgement": "DELETE PIXEL RELAY TREE"},
        )

    assert rejected.status_code == 422
    assert response.status_code == 200
    assert response.json()["known_files_deleted"] == 3
    assert response.json()["known_bytes_deleted"] == 60
    assert response.json()["confirmed_batches_purged"] == 1
    assert response.json()["unconfirmed_batches_cancelled"] == 1
    assert reset_calls == [destination]
    confirmed_after = repository.get_batch(confirmed["id"])
    unfinished_after = repository.get_batch(unfinished["id"])
    assert confirmed_after["states"] == {"purged_from_pixel": 1}
    assert confirmed_after["purged_at"]
    assert unfinished_after["states"] == {"cancelled": 1}
    assert unfinished_after["cancelled_at"]
    assert unfinished_after["purged_at"]
    assert confirmed_source.read_bytes() == b"confirmed-source"
    assert unfinished_source.read_bytes() == b"unfinished-source"


def test_batch_creation_uses_current_pixel_storage_for_balanced_splitting(
    tmp_path: Path,
) -> None:
    app = configured_app(tmp_path)
    app.state.settings.max_batch_bytes = 100
    app.state.settings.reserve_bytes = 5
    app.state.settings.reserve_percent = 10
    app.state.worker.latest_device.update(
        {
            "storage_free_bytes": 35,
            "storage_total_bytes": 100,
        }
    )
    source_folder = tmp_path / "storage-plan"
    source_folder.mkdir()
    root = app.state.repository.add_root("Storage plan", str(source_folder))
    records = []
    for index in range(4):
        source = source_folder / f"photo-{index}.jpg"
        source.write_bytes(bytes([index]) * 10)
        records.append(app.state.repository.register_file(source, root["id"]))

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/batches",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={
                "name": "Storage-aware",
                "file_ids": [record["id"] for record in records],
            },
        )

    assert response.status_code == 201
    batches = response.json()
    assert [batch["total_bytes"] for batch in batches] == [20, 20]
    assert all(batch["planned_capacity_bytes"] == 25 for batch in batches)
    assert all(batch["split_reason"] == "pixel_storage" for batch in batches)


def test_batch_preflight_is_read_only_and_uses_pixel_capacity(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    app.state.settings.max_batch_bytes = 100
    app.state.settings.reserve_bytes = 5
    app.state.settings.reserve_percent = 10
    app.state.worker.latest_device.update({"storage_free_bytes": 35, "storage_total_bytes": 100})
    source_folder = tmp_path / "preflight"
    source_folder.mkdir()
    root = app.state.repository.add_root("Preflight", str(source_folder))
    records = []
    for index in range(4):
        source = source_folder / f"photo-{index}.jpg"
        source.write_bytes(bytes([index + 1]) * 10)
        records.append(app.state.repository.register_file(source, root["id"]))

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/batches/plan",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"name": "Preview", "file_ids": [record["id"] for record in records]},
        )

    assert response.status_code == 200
    assert response.json()["batch_count"] == 2
    assert response.json()["batch_byte_limit"] == 25
    assert response.json()["storage_reserve_bytes"] == 10
    assert app.state.repository.list_batches() == []


def test_batch_pause_and_resume_endpoints_control_queue_eligibility(
    tmp_path: Path,
) -> None:
    app = configured_app(tmp_path)
    source_folder = tmp_path / "pause-api"
    source_folder.mkdir()
    source = source_folder / "photo.jpg"
    source.write_bytes(b"pause-me")
    root = app.state.repository.add_root("Pause API", str(source_folder))
    record = app.state.repository.register_file(source, root["id"])
    batch = app.state.repository.create_batch("Controllable", [record["id"]], 1)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}

        paused = client.post(f"/api/v1/batches/{batch['id']}/pause", headers=headers)
        assert paused.status_code == 200
        assert paused.json()["paused_at"]
        assert app.state.repository.next_work_item() is None

        resumed = client.post(f"/api/v1/batches/{batch['id']}/resume", headers=headers)
        assert resumed.status_code == 200
        assert resumed.json()["paused_at"] is None
        assert app.state.repository.next_work_item()["batch_id"] == batch["id"]


def test_device_telemetry_returns_bounded_history_and_summary(tmp_path: Path) -> None:
    app = configured_app(tmp_path)
    start = datetime.now(UTC) - timedelta(hours=2)
    for index in range(30):
        app.state.db.execute(
            "INSERT INTO device_samples(status_json, created_at) VALUES (?, ?)",
            (
                json.dumps(
                    {
                        "state": "device",
                        "battery_level": 60 + index,
                        "temperature_c": 30 + index / 10,
                        "storage_free_bytes": 1000 - index * 10,
                        "storage_total_bytes": 2000,
                        "storage_used_bytes": 1000 + index * 10,
                    }
                ),
                (start + timedelta(minutes=index * 4)).isoformat(),
            ),
        )

    with TestClient(app) as client:
        client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.get(
            "/api/v1/device/telemetry",
            params={"hours": 6, "max_points": 24},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["sample_count"] <= 25
    assert payload["points"][-1]["battery_level"] == 89
    assert payload["summary"]["temperature_c"]["minimum"] == 30
    assert payload["summary"]["storage_free_bytes"]["latest"] == 710


def test_enable_adb_over_ip_switches_to_verified_network_connection(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)

    async def enable_tcpip(port: int) -> dict:
        assert port == 5566
        return {
            "enabled": True,
            "connected": True,
            "port": 5566,
            "address": "192.168.1.35",
            "serial": "192.168.1.35:5566",
            "addresses": ["192.168.1.35"],
            "connection_attempts": [],
            "port_diagnostics": {
                "inspection_supported": True,
                "listeners": [],
                "adb_tcp_port_before_restart": None,
                "inspection_error": None,
            },
        }

    async def refresh_device() -> dict:
        device = {
            "state": "device",
            "connection_mode": "network",
            "serial": "192.168.1.35:5566",
        }
        app.state.worker.latest_device = device
        return device

    monkeypatch.setattr(app.state.adb, "enable_tcpip", enable_tcpip)
    monkeypatch.setattr(app.state.worker, "refresh_device", refresh_device)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/device/adb-over-ip",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"port": 5566},
        )

    assert response.status_code == 200
    assert response.json()["connected"] is True
    assert response.json()["device"]["connection_mode"] == "network"
    assert app.state.settings.connection_mode == "network"
    assert app.state.settings.device_serial == "192.168.1.35:5566"
    assert app.state.repository.setting("connection_mode") == "network"


def test_authenticated_user_can_restart_fixed_adb_server(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)

    async def restart_server() -> dict:
        return {
            "restarted": True,
            "stop_returncode": 0,
            "stop_output": None,
            "start_output": None,
        }

    async def refresh_device() -> dict:
        return {"state": "device", "connection_mode": "usb", "serial": "USB"}

    monkeypatch.setattr(app.state.adb, "restart_server", restart_server)
    monkeypatch.setattr(app.state.worker, "refresh_device", refresh_device)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/device/adb-server/restart",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )

    assert response.status_code == 200
    assert response.json()["restarted"] is True
    assert response.json()["device"]["state"] == "device"


def test_authenticated_user_can_run_audited_advanced_adb_shell(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = configured_app(tmp_path)
    calls: list[tuple[str, int]] = []

    async def advanced_shell(command: str, *, timeout: int):
        calls.append((command, timeout))
        return SimpleNamespace(returncode=0, stdout="Pixel", stderr="")

    monkeypatch.setattr(app.state.adb, "advanced_shell", advanced_shell)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        response = client.post(
            "/api/v1/device/adb-shell",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"command": "getprop ro.product.model", "timeout_seconds": 12},
        )

    assert response.status_code == 200
    assert response.json() == {
        "command": "getprop ro.product.model",
        "return_code": 0,
        "stdout": "Pixel",
        "stderr": "",
        "output_truncated": False,
    }
    assert calls == [("getprop ro.product.model", 12)]
    audit = app.state.db.fetchone(
        "SELECT action, detail_json FROM audit_log WHERE action='device.adb_shell'"
    )
    assert audit["action"] == "device.adb_shell"
    assert json.loads(audit["detail_json"])["command"] == "getprop ro.product.model"


def test_adb_shell_stream_preserves_utf8_and_audits_exit(tmp_path: Path, monkeypatch) -> None:
    app = configured_app(tmp_path)
    app.state.worker.active_batch_id = "active-transfer"

    async def advanced_shell(command, *, timeout, output_callback):
        assert command == "getprop ro.product.model"
        assert timeout == 30
        assert app.state.worker.maintenance_reason is None
        assert app.state.worker.active_batch_id == "active-transfer"
        output_callback("stdout", b"Pixel \xc3")
        output_callback("stdout", b"\xa9\n")
        output_callback("stderr", b"diagnostic\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(app.state.adb, "advanced_shell", advanced_shell)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        endpoint = "/api/v1/device/adb-shell/stream"
        payload = {"command": "getprop ro.product.model"}
        assert client.post(endpoint, json=payload).status_code == 403
        result = client.post(
            endpoint,
            json=payload,
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )
        assert result.status_code == 200
        assert [json.loads(line) for line in result.text.splitlines()] == [
            {"type": "output", "stream": "stdout", "text": "Pixel "},
            {"type": "output", "stream": "stdout", "text": "é\n"},
            {"type": "output", "stream": "stderr", "text": "diagnostic\n"},
            {"type": "exit", "return_code": 0, "output_truncated": False},
        ]
    assert app.state.worker.maintenance_reason is None
    audit = app.state.db.fetchone(
        "SELECT detail_json FROM audit_log WHERE action='device.adb_shell'"
    )
    assert json.loads(audit["detail_json"])["return_code"] == 0


def test_interactive_adb_terminal_keeps_the_queue_running(tmp_path: Path, monkeypatch) -> None:
    app = configured_app(tmp_path)
    endpoint = "/api/v1/device/adb-terminal"
    worker = app.state.worker
    worker.active_batch_id = "active-transfer"
    events = []

    @asynccontextmanager
    async def open_terminal(adb_client, rows, columns):
        assert adb_client is not app.state.adb.control
        assert worker.active_batch_id == "active-transfer"
        assert worker.maintenance_reason is None
        events.append((rows, columns))
        output = asyncio.Queue()
        output.put_nowait(b"pixel:/ $ ")

        async def write(data):
            output.put_nowait(b"" if data == b"exit\r" else data)

        yield SimpleNamespace(
            read=output.get, write=write, resize=lambda *size: events.append(size)
        )

    monkeypatch.setattr(api_module, "open_adb_terminal", open_terminal)
    with TestClient(app) as client:
        origin = {"Origin": "http://testserver"}
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(endpoint, headers=origin):
            pass
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a secure local password"},
        )
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(endpoint, headers={"Origin": "http://other.test"}),
        ):
            pass
        with client.websocket_connect(endpoint, headers=origin) as ws:
            ws.send_json({"csrf_token": "wrong", "rows": 24, "columns": 80})
            with pytest.raises(WebSocketDisconnect):
                ws.receive_text()
        with client.websocket_connect(endpoint, headers=origin) as ws:
            ws.send_json({"csrf_token": login.json()["csrf_token"], "rows": 24, "columns": 80})
            assert ws.receive_text() == "ready"
            assert ws.receive_bytes() == b"pixel:/ $ "
            ws.send_bytes(b"pwd\r")
            assert ws.receive_bytes() == b"pwd\r"
            ws.send_json({"rows": 30, "columns": 100})
            ws.send_bytes(b"\x03")
            assert ws.receive_bytes() == b"\x03"
            ws.send_bytes(b"exit\r")
            with pytest.raises(WebSocketDisconnect):
                ws.receive_bytes()
    assert events == [(24, 80), (30, 100)]
    assert worker.active_batch_id == "active-transfer"
    assert worker.maintenance_reason is None
