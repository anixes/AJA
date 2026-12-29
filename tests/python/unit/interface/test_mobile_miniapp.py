import json
import pytest
from fastapi.testclient import TestClient

from aja.api.bridge import app
from aja.orchestration.tools.mobile import (
    mobile_send_sms,
    mobile_get_battery,
    mobile_get_location,
    mobile_push_notification,
    mobile_manager,
)
from aja.orchestration.tools.native import NativeToolRegistry


@pytest.fixture
def client():
    return TestClient(app)


def test_miniapp_static_mount(client):
    """Verify the built PWA shell is served at / and /app/ without Telegram CDN."""
    for path in ("/", "/app/"):
        response = client.get(path)
        assert response.status_code == 200
        assert "<title>AJA</title>" in response.text
        assert "telegram-web-app.js" not in response.text
        assert 'href="/manifest.webmanifest"' in response.text


def test_miniapp_static_assets(client):
    """Verify PWA manifest, service worker, theme script, and icons are served properly."""
    manifest_res = client.get("/manifest.webmanifest")
    assert manifest_res.status_code == 200
    assert manifest_res.headers["content-type"].startswith("application/manifest+json")
    manifest = manifest_res.json()
    assert manifest["name"] == "AJA Console"
    assert manifest["theme_color"] == "#18181b"

    sw_res = client.get("/sw.js")
    assert sw_res.status_code == 200
    assert "no-cache" in sw_res.headers.get("cache-control", "")
    assert sw_res.headers.get("service-worker-allowed") == "/"

    theme_res = client.get("/theme-init.js")
    assert theme_res.status_code == 200

    icon_res = client.get("/icons/icon-192.png")
    assert icon_res.status_code == 200
    badge_res = client.get("/icons/badge-96.png")
    assert badge_res.status_code == 200


def test_mobile_tools_execution():
    """Verify mobile tools execution and return formatting."""
    battery_raw = mobile_get_battery()
    battery = json.loads(battery_raw)
    assert "level_percent" in battery
    assert battery["level_percent"] > 0

    loc_raw = mobile_get_location()
    loc = json.loads(loc_raw)
    assert "latitude" in loc
    assert "geofence" in loc

    sms_res = mobile_send_sms(to="+15551234567", message="Hello from AJA")
    assert "queued for delivery" in sms_res.lower()

    notify_res = mobile_push_notification(title="Test Alert", body="Mission complete")
    assert "delivered" in notify_res.lower()


def test_native_tool_registry_mobile_tools_hidden_by_default(monkeypatch):
    """Verify simulated mobile_* tools are NOT registered or advertised by default."""
    monkeypatch.delenv("AJA_ENABLE_MOBILE_TOOLS", raising=False)
    registry = NativeToolRegistry()
    for name in (
        "mobile_send_sms",
        "mobile_get_battery",
        "mobile_get_location",
        "mobile_push_notification",
    ):
        assert name not in registry.tools

    schema_names = [s["function"]["name"] for s in registry.get_schemas()]
    for name in (
        "mobile_send_sms",
        "mobile_get_battery",
        "mobile_get_location",
        "mobile_push_notification",
    ):
        assert name not in schema_names


def test_native_tool_registry_mobile_schemas(monkeypatch):
    """Verify NativeToolRegistry registers and exposes mobile tools when opted in."""
    monkeypatch.setenv("AJA_ENABLE_MOBILE_TOOLS", "1")
    registry = NativeToolRegistry()
    assert "mobile_send_sms" in registry.tools
    assert "mobile_get_battery" in registry.tools
    assert "mobile_get_location" in registry.tools
    assert "mobile_push_notification" in registry.tools

    schemas = registry.get_schemas()
    schema_names = [s["function"]["name"] for s in schemas]
    assert "mobile_send_sms" in schema_names
    assert "mobile_get_battery" in schema_names
    assert "mobile_get_location" in schema_names
    assert "mobile_push_notification" in schema_names
