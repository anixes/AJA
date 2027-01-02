import base64
import hashlib
import hmac
import json
import shutil
from unittest.mock import MagicMock, patch

from aja.runtime.handover import BatonManager


def test_local_json_baton_flow():
    mgr = BatonManager()

    objective = "Audit codebase for structural security flaws"
    state = {
        "run_id": "test-run-123",
        "history": [{"role": "user", "content": "hello"}],
        "metadata": {"test": True},
    }

    code = mgr.capture(objective, state)
    assert len(code) == 6
    assert (mgr.baton_dir / f"baton_{code}.json").exists()
    assert not (mgr.baton_dir / f"baton_{code}.arrow").exists()

    loaded = mgr.pickup(code)
    assert loaded is not None
    assert loaded["objective"] == objective
    assert loaded["run_id"] == "test-run-123"
    assert loaded["history"] == [{"role": "user", "content": "hello"}]
    assert loaded["metadata"]["test"] is True

    mgr.cleanup_expired()


def test_remote_baton_serialization(monkeypatch):
    secret = "remote-handover-test-secret"
    monkeypatch.setenv("AJA_BATON_SECRET", secret)
    mgr = BatonManager()

    objective = "Test remote baton fleet transmission"
    state = {
        "run_id": "remote-123",
        "history": [],
        "metadata": {"fleet": True},
    }

    code = mgr.capture(objective, state)

    baton_path = mgr.baton_dir / f"baton_{code}.json"
    raw_baton = baton_path.read_bytes()
    doc = json.loads(raw_baton.decode("utf-8"))
    meta = {k: doc[k] for k in ("code", "timestamp", "ttl") if k in doc}

    payload = {
        "code": code,
        "meta": meta,
        "baton_data_b64": base64.b64encode(raw_baton).decode("utf-8"),
    }
    raw_body = json.dumps(payload).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    remote_mgr = BatonManager()
    remote_mgr.baton_dir = remote_mgr.baton_dir.parent / "remote_test_batons"
    remote_mgr.baton_dir.mkdir(parents=True, exist_ok=True)

    try:
        rx_code = remote_mgr.receive_baton(payload, signature=signature, raw_body=raw_body)
        assert rx_code == code
        assert (remote_mgr.baton_dir / f"baton_{code}.json").exists()
        assert not (remote_mgr.baton_dir / f"baton_{code}.arrow").exists()

        loaded = remote_mgr.pickup(rx_code)
        assert loaded is not None
        assert loaded["objective"] == objective
        assert loaded["run_id"] == "remote-123"
        assert loaded["metadata"]["fleet"] is True

        # Legacy wire key alias arrow_data_b64 with JSON bytes is also accepted
        legacy_payload = {
            "code": code,
            "meta": meta,
            "arrow_data_b64": base64.b64encode(raw_baton).decode("utf-8"),
        }
        legacy_body = json.dumps(legacy_payload).encode("utf-8")
        legacy_sig = hmac.new(secret.encode("utf-8"), legacy_body, hashlib.sha256).hexdigest()
        remote_mgr.clear_memory_cache()
        assert remote_mgr.receive_baton(legacy_payload, signature=legacy_sig, raw_body=legacy_body) == code
        assert remote_mgr.pickup(code)["objective"] == objective
    finally:
        if remote_mgr.baton_dir.exists():
            shutil.rmtree(remote_mgr.baton_dir)


@patch("urllib.request.urlopen")
def test_remote_baton_transmission(mock_urlopen):
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_urlopen.return_value.__enter__.return_value = mock_resp

    mgr = BatonManager()
    objective = "Transmit mission step"
    state = {
        "run_id": "tx-123",
        "history": [],
        "metadata": {},
    }

    code = mgr.capture(objective, state)

    success = mgr.transmit_baton(code, "https://remote-swarm-worker:8000/baton/receive")
    assert success is True
    assert mock_urlopen.called
    req = mock_urlopen.call_args.args[0]
    sent = json.loads(req.data.decode("utf-8"))
    assert "baton_data_b64" in sent
    assert "arrow_data_b64" not in sent
