"""
Automated tests verifying LoveYou.exe SyncService + LoveYouAgent + AgentApiClient
upload screenshots to Xoose Backend API (for server-side Google Drive storage),
keep offline retry behavior intact, and support explicit supabase fallback mode.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.agent.api_client import AgentApiClient, AgentAuthRevokedError
from backend.agent.identity import DeviceIdentityStore
from backend.agent.runtime import LoveYouAgent
from backend.schemas import validate_service_config
from backend.services.manager import ServiceManager
from backend.services.sync import SyncService


class DummySupabaseLogger:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, str]] = []
        self.records: list[dict[str, Any]] = []

    def upload_file(self, filepath: str, remote_filename: str) -> str:
        self.uploads.append((filepath, remote_filename))
        return f"https://example.supabase.co/storage/v1/object/public/screenshots/{remote_filename}"

    def log_record(self, **kwargs: Any) -> dict[str, Any]:
        self.records.append(kwargs)
        return kwargs


def test_api_client_upload_screenshot_sends_multipart_and_handles_auth_revoked(tmp_path: Path) -> None:
    shot_file = tmp_path / "ss_drive_01.webp"
    shot_bytes = b"RIFF\x00\x00\x00\x00WEBP_TEST_BYTES"
    shot_file.write_bytes(shot_bytes)

    captured_requests: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        captured_requests.append((request.method, str(request.url), body))
        auth = request.headers.get("Authorization", "")
        if auth == "Bearer revoked-token":
            return httpx.Response(401, json={"message": "Revoked"})
        assert auth == "Bearer dev-token-xyz"
        assert b"RIFF\x00\x00\x00\x00WEBP_TEST_BYTES" in body
        assert b'name="user_name"' in body
        assert b"Roedi" in body
        assert b'name="origin_domain"' in body
        assert b"example.com" in body
        return httpx.Response(
            201,
            json={
                "ok": True,
                "storage_provider": "gdrive",
                "gdrive_file_id": "1AbCdEfGhIjKlMnOpQr",
                "image_url": "/remote/media/gdrive/1AbCdEfGhIjKlMnOpQr",
            },
        )

    client = AgentApiClient(
        base_url="https://xoose.local",
        device_token="dev-token-xyz",
        transport=httpx.MockTransport(handler),
    )
    res = client.upload_screenshot(
        filepath=str(shot_file),
        filename="ss_drive_01.webp",
        user_name="Roedi",
        resolution="1920x1080",
        active_window="Chrome",
        device_name="DESKTOP-TEST",
        capture_metadata={"source": "browser_tab", "origin_domain": "example.com"},
    )
    assert res["storage_provider"] == "gdrive"
    assert res["gdrive_file_id"] == "1AbCdEfGhIjKlMnOpQr"
    assert len(captured_requests) == 1

    client.set_token("revoked-token")
    with pytest.raises(AgentAuthRevokedError):
        client.upload_screenshot(filepath=str(shot_file), filename="ss_drive_01.webp")
    client.close()


def test_sync_service_routes_to_xoose_gdrive_api_when_agent_ready_and_cleans_local_file(tmp_path: Path) -> None:
    uploaded_payloads: list[dict[str, Any]] = []
    call_counter = {"upload_attempts": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/agent/enroll":
            return httpx.Response(
                201,
                json={
                    "ok": True,
                    "device_id": "uuid-device-001",
                    "device_code": "DEV-DRIVE88",
                    "device_token": "xly_dev_token_abc",
                },
            )
        if path == "/api/v1/agent/screenshots":
            call_counter["upload_attempts"] += 1
            body = request.read()
            if call_counter["upload_attempts"] == 1:
                # Simulate transient 502 error first to test retry resilience
                return httpx.Response(502, json={"message": "Temporary error"})
            assert request.headers.get("Authorization") == "Bearer xly_dev_token_abc"
            uploaded_payloads.append({"len": len(body), "contains_bytes": b"WEBP_CONTENT_999" in body})
            return httpx.Response(
                201,
                json={
                    "ok": True,
                    "storage_provider": "gdrive",
                    "gdrive_file_id": "1DriveFileXyz0001",
                    "storage_path": "gdrive://1DriveFileXyz0001",
                    "image_url": "/remote/media/gdrive/1DriveFileXyz0001",
                },
            )
        return httpx.Response(200, json={"ok": True})

    identity_store = DeviceIdentityStore(app_slug="loveyou-drive", storage_dir=str(tmp_path / "identity"))
    api_client = AgentApiClient(base_url="http://localhost:8000", transport=httpx.MockTransport(handler))
    mgr = ServiceManager()
    dummy_logger = DummySupabaseLogger()
    uploaded_events: list[dict[str, Any]] = []

    agent = LoveYouAgent(
        service_manager=mgr,
        api_base_url="http://localhost:8000",
        app_slug="loveyou-drive",
        enrollment_code="XLY-TEST-CODE",
        storage_dir=str(tmp_path / "identity"),
        api_client=api_client,
        identity_store=identity_store,
    )

    sync_svc = SyncService(
        initial_config={"upload_mode": "auto", "max_upload_retries": 3, "retry_backoff_seconds": 0.2},
        logger_factory=lambda: dummy_logger,
        get_user_fn=lambda: "Salsa",
        keep_local_file_fn=lambda: False,
        on_uploaded=uploaded_events.append,
        agent_upload_fn=agent.upload_screenshot,
        agent_ready_fn=agent.is_upload_ready,
    )
    mgr.register(sync_svc)

    shot_path = tmp_path / "ss_agent_test.webp"
    shot_path.write_bytes(b"WEBP_CONTENT_999")

    ok = sync_svc.process_item(
        {
            "filepath": str(shot_path),
            "filename": "ss_agent_test.webp",
            "resolution": "1920x1080",
            "active_window": "Visual Studio Code",
            "file_size": 16,
            "user_name": "anonymous",
        }
    )

    assert ok is True
    assert call_counter["upload_attempts"] == 2
    assert len(uploaded_payloads) == 1 and uploaded_payloads[0]["contains_bytes"] is True
    # Direct Supabase Storage must NOT have been called when Xoose API Drive succeeded
    assert dummy_logger.uploads == []
    assert dummy_logger.records == []
    assert not shot_path.exists()
    assert uploaded_events[-1]["provider"] == "gdrive"
    assert uploaded_events[-1]["gdrive_file_id"] == "1DriveFileXyz0001"
    api_client.close()


def test_sync_service_explicit_supabase_mode_and_schema_validation(tmp_path: Path) -> None:
    valid_auto, norm_auto, err_auto = validate_service_config("sync_service", {"upload_mode": "xoose_api"})
    assert valid_auto is True and err_auto is None
    assert norm_auto["upload_mode"] == "xoose_api"

    valid_bad, _, _ = validate_service_config("sync_service", {"upload_mode": "invalid_target"})
    assert valid_bad is False

    dummy_logger = DummySupabaseLogger()
    agent_called = {"flag": False}

    def fail_if_called(_item: dict[str, Any]) -> dict[str, Any]:
        agent_called["flag"] = True
        return {}

    sync_svc = SyncService(
        initial_config={"upload_mode": "supabase", "supabase_url": "https://example.supabase.co"},
        logger_factory=lambda: dummy_logger,
        get_user_fn=lambda: "Budi",
        keep_local_file_fn=lambda: True,
        agent_upload_fn=fail_if_called,
        agent_ready_fn=lambda: True,
    )

    shot_path = tmp_path / "ss_legacy.webp"
    shot_path.write_bytes(b"LEGACY_WEBP")

    ok = sync_svc.process_item(
        {
            "filepath": str(shot_path),
            "filename": "ss_legacy.webp",
            "resolution": "1280x720",
            "active_window": "Notepad",
            "file_size": 11,
            "user_name": "Budi",
        }
    )

    assert ok is True
    assert agent_called["flag"] is False
    assert len(dummy_logger.uploads) == 1
    assert len(dummy_logger.records) == 1
    assert shot_path.exists()


def test_concurrent_enrollment_is_serialized_and_uploads_multiple_screenshots_to_gdrive(tmp_path: Path) -> None:
    import threading
    import time

    state = {
        "enroll_count": 0,
        "active_token": "",
        "uploads": 0,
    }
    state_lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/agent/enroll":
            # Delay slightly so two threads would collide without a lock
            time.sleep(0.08)
            with state_lock:
                state["enroll_count"] += 1
                tok = f"xly_dev_token_{state['enroll_count']}"
                state["active_token"] = tok
            return httpx.Response(
                201,
                json={
                    "ok": True,
                    "device_id": "uuid-concurrent-01",
                    "device_code": "DEV-CONC01",
                    "device_token": tok,
                },
            )

        with state_lock:
            expected_auth = f"Bearer {state['active_token']}"
        if request.headers.get("Authorization") != expected_auth:
            return httpx.Response(401, json={"message": "Stale token"})

        if path == "/api/v1/agent/screenshots":
            with state_lock:
                state["uploads"] += 1
                n = state["uploads"]
            return httpx.Response(
                201,
                json={
                    "ok": True,
                    "storage_provider": "gdrive",
                    "gdrive_file_id": f"1DriveConcurrentFile000{n}",
                    "storage_path": f"gdrive://1DriveConcurrentFile000{n}",
                    "image_url": f"/remote/media/gdrive/1DriveConcurrentFile000{n}",
                },
            )
        if path == "/api/v1/agent/commands/pending":
            return httpx.Response(200, json={"commands": []})
        if path == "/api/v1/agent/configs":
            return httpx.Response(200, json={"configs": []})
        return httpx.Response(200, json={"ok": True})

    identity_store = DeviceIdentityStore(app_slug="loveyou-conc", storage_dir=str(tmp_path / "identity"))
    api_client = AgentApiClient(base_url="http://localhost:8000", transport=httpx.MockTransport(handler))
    mgr = ServiceManager()
    dummy_logger = DummySupabaseLogger()

    agent = LoveYouAgent(
        service_manager=mgr,
        api_base_url="http://localhost:8000",
        app_slug="loveyou-conc",
        enrollment_code="XLY-CONC-TEST",
        storage_dir=str(tmp_path / "identity"),
        api_client=api_client,
        identity_store=identity_store,
    )
    sync_svc = SyncService(
        initial_config={"upload_mode": "auto", "max_upload_retries": 2, "retry_backoff_seconds": 0.2},
        logger_factory=lambda: dummy_logger,
        get_user_fn=lambda: "Tester",
        keep_local_file_fn=lambda: False,
        agent_upload_fn=agent.upload_screenshot,
        agent_ready_fn=agent.is_upload_ready,
    )
    mgr.register(sync_svc)

    shot1 = tmp_path / "shot1.webp"
    shot1.write_bytes(b"SHOT_1")
    shot2 = tmp_path / "shot2.webp"
    shot2.write_bytes(b"SHOT_2")
    shot3 = tmp_path / "shot3.webp"
    shot3.write_bytes(b"SHOT_3")

    results: dict[str, Any] = {}

    def run_agent_cycle() -> None:
        results["cycle"] = agent.run_cycle(force_all=True)

    def run_upload_first() -> None:
        results["u1"] = sync_svc.process_item({"filepath": str(shot1), "filename": "shot1.webp", "user_name": "Tester"})

    t1 = threading.Thread(target=run_agent_cycle)
    t2 = threading.Thread(target=run_upload_first)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    # Subsequent screenshots MUST all keep going to Google Drive (never revoked or falling back to Supabase)
    u2 = sync_svc.process_item({"filepath": str(shot2), "filename": "shot2.webp", "user_name": "Tester"})
    u3 = sync_svc.process_item({"filepath": str(shot3), "filename": "shot3.webp", "user_name": "Tester"})

    assert state["enroll_count"] == 1
    assert agent.identity.is_revoked is False
    assert results.get("u1") is True
    assert u2 is True
    assert u3 is True
    assert state["uploads"] == 3
    assert dummy_logger.uploads == []
    api_client.close()
