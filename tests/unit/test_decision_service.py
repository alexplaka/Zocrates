"""Unit tests for decision service and citation verification configuration endpoints."""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from fastapi.testclient import TestClient

from zocrates.config import get_auth_token
from zocrates.fast_api_app import app
from zocrates.rag.decision_service import (
    LAYA_PACKAGE_SPEC,
    LAYA_PINNED_VERSION,
    _is_laya_process,
    _process_is_on_port,
    check_laya_running,
    find_laya_python,
    find_laya_serve_binary,
    find_uv_binary,
    get_decision_tool_status,
    get_uv_tool_bin_dir,
    get_uv_tool_dir,
    install_laya_tool,
    is_laya_installed,
    is_uv_available,
    parse_laya_tool_list_version,
    start_laya_daemon,
    stop_laya_daemon,
    test_decision_model_connectivity as service_test_connectivity,
)

client = TestClient(app, headers={"Authorization": f"Bearer {get_auth_token()}"})


@pytest.fixture(autouse=True)
def reset_daemon_state():
    """Reset global managed daemon state before and after each test."""
    import zocrates.rag.decision_service as ds

    ds._managed_process = None
    ds._managed_port = None
    yield
    ds._managed_process = None
    ds._managed_port = None


# ---------------------------------------------------------------------------
# Unit tests: decision_service functions
# ---------------------------------------------------------------------------


def test_is_uv_available():
    """Verify is_uv_available returns True when uv binary is found."""
    with patch("shutil.which", return_value="/usr/local/bin/uv"):
        assert is_uv_available() is True

    with patch("shutil.which", return_value=None), patch("pathlib.Path.is_file", return_value=False):
        assert is_uv_available() is False


def test_find_uv_binary_zocrates_data_and_homebrew(tmp_path):
    """Verify find_uv_binary finds uv in zocrates-data/bin/uv and /opt/homebrew/bin/uv."""
    import sys

    zotero_dir = tmp_path / "zotero"
    zocrates_data = zotero_dir / "zocrates-data"
    uv_name = "uv.exe" if sys.platform == "win32" else "uv"
    uv_bin_zocrates = zocrates_data / "bin" / uv_name
    uv_bin_homebrew = Path("/opt/homebrew/bin/uv")

    # 1. Finds in zocrates-data/bin/<uv_name> via resolve_zotero_data_dir
    def fake_is_file_zocrates(path_obj):
        return path_obj == uv_bin_zocrates

    with (
        patch("shutil.which", return_value=None),
        patch("zocrates.rag.decision_service.resolve_zotero_data_dir", return_value=zotero_dir),
        patch("pathlib.Path.is_file", fake_is_file_zocrates),
        patch("os.access", return_value=True),
    ):
        assert find_uv_binary() == str(uv_bin_zocrates)

    # 2. Finds in /opt/homebrew/bin/uv
    def fake_is_file_homebrew(path_obj):
        return path_obj == uv_bin_homebrew

    with (
        patch("shutil.which", return_value=None),
        patch("zocrates.rag.decision_service.resolve_zotero_data_dir", return_value=None),
        patch("pathlib.Path.is_file", fake_is_file_homebrew),
        patch("os.access", return_value=True),
    ):
        assert find_uv_binary() == str(uv_bin_homebrew)

    # 3. Finds in ~/.cargo/bin/uv.exe and ~/.local/bin/uv.exe on Windows
    cargo_uv = Path.home() / ".cargo" / "bin" / "uv.exe"
    with (
        patch("shutil.which", return_value=None),
        patch("sys.platform", "win32"),
        patch("zocrates.rag.decision_service.resolve_zotero_data_dir", return_value=None),
        patch("pathlib.Path.is_file", lambda p: p == cargo_uv),
        patch("os.access", return_value=True),
    ):
        assert find_uv_binary() == str(cargo_uv)

    local_uv = Path.home() / ".local" / "bin" / "uv.exe"
    with (
        patch("shutil.which", return_value=None),
        patch("sys.platform", "win32"),
        patch("zocrates.rag.decision_service.resolve_zotero_data_dir", return_value=None),
        patch("pathlib.Path.is_file", lambda p: p == local_uv),
        patch("os.access", return_value=True),
    ):
        assert find_uv_binary() == str(local_uv)


def test_is_laya_installed():
    """Verify is_laya_installed checks binary, uv tool list, and tool directory."""
    with patch("zocrates.rag.decision_service.find_laya_serve_binary", return_value="/home/user/.local/bin/laya-serve"):
        assert is_laya_installed() is True

    with (
        patch("zocrates.rag.decision_service.find_laya_serve_binary", return_value=None),
        patch("zocrates.rag.decision_service.find_uv_binary", return_value="/bin/uv"),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="laya v0.1.0\n"),
        ),
    ):
        assert is_laya_installed() is True

    with (
        patch("zocrates.rag.decision_service.find_laya_serve_binary", return_value=None),
        patch("zocrates.rag.decision_service.find_uv_binary", return_value=None),
        patch("pathlib.Path.exists", return_value=False),
        patch("pathlib.Path.is_file", return_value=False),
    ):
        assert is_laya_installed() is False


def test_check_laya_running():
    """Verify check_laya_running returns True if /health returns 200 with Laya signature."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"status": "ok", "device": "cpu"}

    with patch("requests.get", return_value=mock_resp):
        assert check_laya_running("http://127.0.0.1:8005/v1/systemone") is True

    # Fallback probe to /openapi.json when /health fails
    mock_health_fail = MagicMock(status_code=404)
    mock_openapi_ok = MagicMock(status_code=200)
    mock_openapi_ok.json.return_value = {"info": {"title": "Laya API", "version": "0.1.0"}}

    def mock_get(url, *args, **kwargs):
        if url.endswith("/health"):
            return mock_health_fail
        if url.endswith("/openapi.json"):
            return mock_openapi_ok
        return MagicMock(status_code=404)

    with patch("requests.get", side_effect=mock_get):
        assert check_laya_running("http://127.0.0.1:8005/v1/systemone") is True

    with patch("requests.get", side_effect=requests.ConnectionError("Connection refused")):
        assert check_laya_running("http://127.0.0.1:8005/v1/systemone") is False


def test_check_laya_running_rejects_unrelated_server():
    """Verify unrelated responses (404, HTML, non-Laya JSON) return False."""
    # 1. 404 on /health and /openapi.json
    mock_404 = MagicMock(status_code=404)
    with patch("requests.get", return_value=mock_404):
        assert check_laya_running("http://127.0.0.1:8005/v1/systemone") is False

    # 2. HTML response on /health (json() raises ValueError)
    mock_html = MagicMock(status_code=200)
    mock_html.json.side_effect = ValueError("Invalid JSON: <html>...</html>")
    with patch("requests.get", return_value=mock_html):
        assert check_laya_running("http://127.0.0.1:8005/v1/systemone") is False

    # 3. Non-Laya JSON on /health and non-Laya JSON on /openapi.json
    mock_non_laya = MagicMock(status_code=200)
    mock_non_laya.json.return_value = {"app": "other_service", "status": "running"}
    with patch("requests.get", return_value=mock_non_laya):
        assert check_laya_running("http://127.0.0.1:8005/v1/systemone") is False

    # 4. Old loose check: 200/404/405 on GET / is rejected
    def mock_server(url, *args, **kwargs):
        if url.endswith("/health") or url.endswith("/openapi.json"):
            return MagicMock(status_code=404)
        if url.endswith("/"):
            return MagicMock(status_code=200)
        return MagicMock(status_code=404)

    with patch("requests.get", side_effect=mock_server):
        assert check_laya_running("http://127.0.0.1:8005/v1/systemone") is False


def test_get_decision_tool_status():
    """Verify get_decision_tool_status reports runtime environment correctly."""
    with (
        patch("zocrates.rag.decision_service.is_uv_available", return_value=True),
        patch("zocrates.rag.decision_service.is_laya_installed", return_value=True),
        patch("zocrates.rag.decision_service.get_installed_laya_version", return_value="0.6.0"),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
        patch("zocrates.rag.decision_service.load_zocrates_config", side_effect=AssertionError("unexpected config read")),
        patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")),
    ):
        status = get_decision_tool_status(config={})
        assert status["status"] == "success"
        assert status["uv_available"] is True
        assert status["tool_installed"] is True
        assert status["server_running"] is False
        assert status["daemon_starting"] is False
        assert status["active_device"] == "installed (offline)"


def test_get_decision_tool_status_daemon_starting():
    """Verify daemon_starting is True when daemon_managed is True but server is not yet running."""
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None  # Process running
    with (
        patch("zocrates.rag.decision_service.is_uv_available", return_value=True),
        patch("zocrates.rag.decision_service.is_laya_installed", return_value=True),
        patch("zocrates.rag.decision_service.get_installed_laya_version", return_value="0.6.0"),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
        patch("zocrates.rag.decision_service.load_zocrates_config", side_effect=AssertionError("unexpected config read")),
        patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")),
        patch("zocrates.rag.decision_service._managed_process", mock_proc),
    ):
        status = get_decision_tool_status(config={})
        assert status["server_running"] is False
        assert status["daemon_managed"] is True
        assert status["daemon_starting"] is True


def test_install_laya_tool():
    """Verify install_laya_tool runs uv tool install command."""
    with patch("zocrates.rag.decision_service.find_uv_binary", return_value=None):
        res = install_laya_tool()
        assert res["status"] == "error"
        assert "not found" in res["message"]

    with (
        patch("zocrates.rag.decision_service.find_uv_binary", return_value="/bin/uv"),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ),
    ):
        res = install_laya_tool()
        assert res["status"] == "success"
        assert "successfully" in res["message"]


def test_start_laya_daemon_already_running():
    """Verify start_laya_daemon does not respawn if server already running."""
    with patch("zocrates.rag.decision_service.check_laya_running", return_value=True):
        res = start_laya_daemon(port=8005)
        assert res["status"] == "success"
        assert "already running" in res["message"]


def test_start_laya_daemon_port_conflict_with_backend():
    """Verify error when port equals get_backend_port()."""
    with patch("zocrates.rag.decision_service.get_backend_port", return_value=8005):
        res = start_laya_daemon(port=8005)
        assert res["status"] == "error"
        assert "Port 8005 conflicts with the active Zocrates backend server." in res["message"]


def test_start_laya_daemon_writes_pid_file(tmp_path):
    """Verify laya.pid and laya.port are written upon daemon launch."""
    mock_proc = MagicMock()
    mock_proc.poll.side_effect = [None, None]
    mock_proc.pid = 42424

    with (
        patch("zocrates.rag.decision_service.get_backend_port", return_value=8765),
        patch("zocrates.rag.decision_service.check_laya_running", side_effect=[False, True]),
        patch("zocrates.rag.decision_service.find_laya_serve_binary", return_value="/bin/laya-serve"),
        patch("subprocess.Popen", return_value=mock_proc),
        patch("zocrates.rag.decision_service.get_zocrates_data_dir", return_value=tmp_path),
    ):
        res = start_laya_daemon(port=8005)
        assert res["status"] == "success"
        pid_file = tmp_path / "laya.pid"
        port_file = tmp_path / "laya.port"
        assert pid_file.exists()
        assert pid_file.read_text(encoding="utf-8").strip() == "42424"
        assert port_file.exists()
        assert port_file.read_text(encoding="utf-8").strip() == "8005"


def test_stop_laya_daemon_cleans_pid_file(tmp_path):
    """Verify laya.pid and laya.port are cleaned up when stopping daemon."""
    pid_file = tmp_path / "laya.pid"
    port_file = tmp_path / "laya.port"
    pid_file.write_text("42424", encoding="utf-8")
    port_file.write_text("8005", encoding="utf-8")

    mock_proc = MagicMock()
    mock_proc.pid = 42424
    mock_proc.name.return_value = "laya-serve"
    mock_proc.cmdline.return_value = ["laya-serve", "--port", "8005"]

    with (
        patch("zocrates.rag.decision_service.get_zocrates_data_dir", return_value=tmp_path),
        patch("psutil.pid_exists", return_value=True),
        patch("psutil.Process", return_value=mock_proc),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
    ):
        res = stop_laya_daemon(port=8005)
        assert res["status"] == "success"
        mock_proc.terminate.assert_called_once()
        assert not pid_file.exists()
        assert not port_file.exists()


def test_stop_laya_daemon_never_kills_unrelated_process(tmp_path):
    """Verify an unrelated process on port 8005 is not terminated."""
    pid_file = tmp_path / "laya.pid"
    port_file = tmp_path / "laya.port"
    pid_file.write_text("12345", encoding="utf-8")
    port_file.write_text("8005", encoding="utf-8")

    unrelated_proc = MagicMock()
    unrelated_proc.pid = 12345
    unrelated_proc.name.return_value = "nginx"
    unrelated_proc.cmdline.return_value = ["/usr/sbin/nginx", "-g", "daemon off;"]

    with (
        patch("zocrates.rag.decision_service.get_zocrates_data_dir", return_value=tmp_path),
        patch("psutil.pid_exists", return_value=True),
        patch("psutil.Process", return_value=unrelated_proc),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
        patch("psutil.process_iter", return_value=[unrelated_proc]),
    ):
        res = stop_laya_daemon(port=8005)
        assert res["status"] == "success"
        unrelated_proc.terminate.assert_not_called()
        unrelated_proc.kill.assert_not_called()
        assert not pid_file.exists()
        assert not port_file.exists()


def test_start_and_stop_laya_daemon(tmp_path):
    """Verify start_laya_daemon spawns process and stop_laya_daemon terminates it."""
    mock_proc = MagicMock()
    mock_proc.poll.side_effect = [None, None, 0]
    mock_proc.pid = 99999

    with (
        patch("zocrates.rag.decision_service.get_backend_port", return_value=8765),
        patch("zocrates.rag.decision_service.check_laya_running", side_effect=[False, True, False]),
        patch("zocrates.rag.decision_service.find_laya_serve_binary", return_value="/bin/laya-serve"),
        patch("subprocess.Popen", return_value=mock_proc),
        patch("zocrates.rag.decision_service.get_zocrates_data_dir", return_value=tmp_path),
    ):
        start_res = start_laya_daemon(port=8005)
        assert start_res["status"] == "success"

        stop_res = stop_laya_daemon(port=8005)
        assert stop_res["status"] == "success"
        mock_proc.terminate.assert_called_once()


def test_decision_model_connectivity_openrouter():
    """Verify connectivity test against OpenRouter decisions."""
    with (
        patch(
            "zocrates.rag.decision_service.load_zocrates_config",
            return_value={"citation_verification_provider": "openrouter"},
        ),
        patch("zocrates.agents.library_search.citation_verifier._check_support_openrouter", return_value=0.98),
    ):
        res = service_test_connectivity(
            provider="openrouter",
            model="typesafe/jev-1.13",
            openrouter_api_key="sk-or-test-key",
        )
        assert res["status"] == "ok"
        assert res["ok"] is True
        assert res["provider"] == "openrouter"
        assert res["support_probability"] == 0.98
        assert "Successfully verified" in res["message"]

    # When key is missing
    with (
        patch("zocrates.rag.decision_service.load_zocrates_config", return_value={}),
        patch("zocrates.rag.decision_service.get_secure_api_key", return_value=None),
        patch.dict("os.environ", {}, clear=True),
    ):
        res = service_test_connectivity(provider="openrouter", openrouter_api_key=None)
        assert res["status"] == "error"
        assert res["ok"] is False
        assert "missing" in res["message"]


def test_decision_model_connectivity_local_laya():
    """Verify connectivity test against Local Laya endpoint."""
    with (
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
    ):
        res = service_test_connectivity(
            provider="local_laya",
            local_url="http://127.0.0.1:8005/v1/systemone",
        )
        assert res["status"] == "error"
        assert res["ok"] is False
        assert "not reachable" in res["message"]

    with (
        patch("zocrates.rag.decision_service.check_laya_running", return_value=True),
        patch("zocrates.agents.library_search.citation_verifier._check_support_local_laya", return_value=0.92) as mock_check,
    ):
        res = service_test_connectivity(
            provider="local_laya",
            model="inception/mercury-decide:free",
            local_url="http://127.0.0.1:8005/v1/systemone",
        )
        assert res["status"] == "ok"
        assert res["ok"] is True
        assert res["provider"] == "local_laya"
        assert res["model"] == "laya"
        assert res["support_probability"] == 0.92
        assert mock_check.call_args.kwargs["model"] == "laya"


# ---------------------------------------------------------------------------
# Unit tests: FastAPI Endpoints
# ---------------------------------------------------------------------------


def test_status_endpoint_includes_citation_verification_settings():
    """Verify /status exposes citation_verification_* configuration."""
    response = client.get("/status")
    assert response.status_code == 200
    data = response.json()
    assert "citation_verification_enabled" in data
    assert "citation_verification_provider" in data
    assert "citation_verification_model" in data
    assert "citation_verification_threshold" in data
    assert "citation_verification_local_url" in data
    assert "citation_verification_local_port" in data
    assert "citation_verification_auto_start_local" in data
    assert "citation_verification_timeout_sec" in data
    assert "citation_verification_turn_budget_sec" in data


def test_llm_config_get_and_post_verification_settings():
    """Verify /config GET returns and POST updates citation verification options."""
    get_res = client.get("/config")
    assert get_res.status_code == 200
    get_data = get_res.json()
    assert "citation_verification_enabled" in get_data
    assert "citation_verification_provider" in get_data
    assert "citation_verification_model" in get_data
    assert "citation_verification_threshold" in get_data

    with (
        patch("zocrates.config.save_zocrates_config") as mock_save,
        patch("zocrates.llm.get_llm_model"),
        patch("zocrates.agents.app.set_agent_models"),
    ):
        post_res = client.post(
            "/config",
            json={
                "citation_verification_enabled": True,
                "citation_verification_provider": "local_laya",
                "citation_verification_threshold": 0.75,
                "citation_verification_auto_start_local": False,
            },
        )
        assert post_res.status_code == 200
        mock_save.assert_called_once()
        saved_dict = mock_save.call_args[0][0]
        assert saved_dict["citation_verification_enabled"] is True
        assert saved_dict["citation_verification_provider"] == "local_laya"
        assert saved_dict["citation_verification_threshold"] == 0.75
        assert saved_dict["citation_verification_auto_start_local"] is False


def test_test_decision_model_endpoint():
    """Verify POST /llm/test_decision_model calls service and returns result."""
    with patch(
        "zocrates.rag.decision_service.test_decision_model_connectivity",
        return_value={"status": "ok", "message": "Connected successfully", "support_probability": 0.99},
    ) as mock_test:
        res = client.post(
            "/llm/test_decision_model",
            json={
                "provider": "openrouter",
                "model": "typesafe/jev-1.13",
                "openrouter_api_key": "sk-or-test",
            },
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "ok"
        mock_test.assert_called_once_with(
            provider="openrouter",
            model="typesafe/jev-1.13",
            local_url=None,
            openrouter_api_key="sk-or-test",
        )


def test_decision_tool_management_endpoints():
    """Verify /llm/decision_tool/status, install, start, and stop endpoints."""
    with patch(
        "zocrates.rag.decision_service.get_decision_tool_status",
        return_value={"status": "success", "server_running": True},
    ):
        res = client.get("/llm/decision_tool/status")
        assert res.status_code == 200
        assert res.json()["server_running"] is True

    with patch(
        "zocrates.rag.decision_service.install_laya_tool",
        return_value={"status": "success", "message": "Installed"},
    ):
        res = client.post("/llm/decision_tool/install")
        assert res.status_code == 200
        assert res.json()["status"] == "success"

    with patch(
        "zocrates.rag.decision_service.start_laya_daemon",
        return_value={"status": "success", "message": "Started", "port": 8005},
    ):
        res = client.post("/llm/decision_tool/start")
        assert res.status_code == 200
        assert res.json()["status"] == "success"

    with patch(
        "zocrates.rag.decision_service.stop_laya_daemon",
        return_value={"status": "success", "message": "Stopped", "port": 8005},
    ):
        res = client.post("/llm/decision_tool/stop")
        assert res.status_code == 200
        assert res.json()["status"] == "success"


def test_cleanup_managed_daemon(tmp_path):
    """Verify _cleanup_managed_daemon terminates managed process and removes matching laya.pid."""
    pid_file = tmp_path / "laya.pid"
    port_file = tmp_path / "laya.port"
    pid_file.write_text("55555", encoding="utf-8")
    port_file.write_text("8005", encoding="utf-8")

    mock_proc = MagicMock()
    mock_proc.pid = 55555
    mock_proc.poll.return_value = None

    import zocrates.rag.decision_service as ds
    ds._managed_process = mock_proc
    ds._managed_port = 8005

    with patch("zocrates.rag.decision_service.get_zocrates_data_dir", return_value=tmp_path):
        ds._cleanup_managed_daemon()
        mock_proc.terminate.assert_called_once()
        assert not pid_file.exists()
        assert not port_file.exists()
        assert ds._managed_process is None
        assert ds._managed_port is None


def test_is_laya_process_exact_matching():
    """Verify _is_laya_process rejects substring false positives and matches valid Laya processes."""
    # 1. False positives that contain "laya" as substring
    p_himalaya = MagicMock()
    p_himalaya.name.return_value = "himalaya"
    p_himalaya.cmdline.return_value = ["/usr/bin/himalaya", "list"]
    p_himalaya.exe.return_value = "/usr/bin/himalaya"
    assert _is_laya_process(p_himalaya) is False

    p_pytest = MagicMock()
    p_pytest.name.return_value = "python3"
    p_pytest.cmdline.return_value = ["python3", "-m", "pytest", "tests/unit/test_citation_verifier_local_laya.py"]
    p_pytest.exe.return_value = "/usr/bin/python3"
    assert _is_laya_process(p_pytest) is False

    p_proj = MagicMock()
    p_proj.name.return_value = "python"
    p_proj.cmdline.return_value = ["python", "/home/alex/laya-project/server.py"]
    p_proj.exe.return_value = "/usr/bin/python"
    assert _is_laya_process(p_proj) is False

    # 2. Genuine Laya processes
    p_laya_serve = MagicMock()
    p_laya_serve.name.return_value = "laya-serve"
    p_laya_serve.cmdline.return_value = ["/home/alex/.local/bin/laya-serve", "--port", "8005"]
    p_laya_serve.exe.return_value = "/home/alex/.local/bin/laya-serve"
    assert _is_laya_process(p_laya_serve) is True

    p_uv_tool = MagicMock()
    p_uv_tool.name.return_value = "python3"
    p_uv_tool.cmdline.return_value = ["/home/alex/.local/share/uv/tools/laya/bin/python3", "-m", "laya.serve"]
    p_uv_tool.exe.return_value = "/home/alex/.local/share/uv/tools/laya/bin/python3"
    assert _is_laya_process(p_uv_tool) is True


def test_process_is_on_port_listen_only():
    """Verify _process_is_on_port requires connection to be in LISTEN status."""
    import psutil

    # 1. Active LISTEN socket on port 8005 -> True
    conn_listen = MagicMock()
    conn_listen.status = psutil.CONN_LISTEN
    conn_listen.laddr.port = 8005

    p_listening = MagicMock()
    p_listening.net_connections.return_value = [conn_listen]
    assert _process_is_on_port(p_listening, 8005) is True

    # 2. Outbound ESTABLISHED client connection to 8005 -> False
    conn_client = MagicMock()
    conn_client.status = psutil.CONN_ESTABLISHED
    conn_client.laddr.port = 45678  # client ephemeral port
    conn_client.raddr.port = 8005

    p_client = MagicMock()
    p_client.net_connections.return_value = [conn_client]
    assert _process_is_on_port(p_client, 8005) is False


def test_stop_laya_daemon_fallback_scan_terminates_genuine_laya(tmp_path):
    """Fallback scan identifies and terminates a genuine Laya daemon listening on port."""
    import psutil

    laya_proc = MagicMock()
    laya_proc.pid = 77777
    laya_proc.name.return_value = "laya-serve"
    laya_proc.cmdline.return_value = ["laya-serve", "--port", "8005"]

    conn = MagicMock()
    conn.status = psutil.CONN_LISTEN
    conn.laddr.port = 8005
    laya_proc.net_connections.return_value = [conn]

    with (
        patch("zocrates.rag.decision_service.get_zocrates_data_dir", return_value=tmp_path),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=True),
        patch("psutil.process_iter", return_value=[laya_proc]),
    ):
        res = stop_laya_daemon(port=8005)
        assert res["status"] == "success"
        laya_proc.terminate.assert_called_once()


def test_stop_laya_daemon_fallback_scan_skips_unrelated_on_port(tmp_path):
    """Fallback scan ignores unrelated processes (e.g. nginx) listening on the port."""
    import psutil

    nginx_proc = MagicMock()
    nginx_proc.pid = 88888
    nginx_proc.name.return_value = "nginx"
    nginx_proc.cmdline.return_value = ["/usr/sbin/nginx", "-g", "daemon off;"]

    conn = MagicMock()
    conn.status = psutil.CONN_LISTEN
    conn.laddr.port = 8005
    nginx_proc.net_connections.return_value = [conn]

    with (
        patch("zocrates.rag.decision_service.get_zocrates_data_dir", return_value=tmp_path),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=True),
        patch("psutil.process_iter", return_value=[nginx_proc]),
    ):
        res = stop_laya_daemon(port=8005)
        assert res["status"] == "success"
        nginx_proc.terminate.assert_not_called()
        nginx_proc.kill.assert_not_called()


def test_stop_laya_daemon_pid_port_mismatch_ignored(tmp_path):
    """If laya.port records a different port, stop_laya_daemon(port) leaves it alone."""
    pid_file = tmp_path / "laya.pid"
    port_file = tmp_path / "laya.port"
    pid_file.write_text("66666", encoding="utf-8")
    port_file.write_text("8006", encoding="utf-8")  # Different port!

    other_proc = MagicMock()
    other_proc.pid = 66666
    other_proc.name.return_value = "laya-serve"
    other_proc.cmdline.return_value = ["laya-serve", "--port", "8006"]

    with (
        patch("zocrates.rag.decision_service.get_zocrates_data_dir", return_value=tmp_path),
        patch("psutil.pid_exists", return_value=True),
        patch("psutil.Process", return_value=other_proc),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
    ):
        # We request stopping port 8005, but recorded port is 8006
        res = stop_laya_daemon(port=8005)
        assert res["status"] == "success"
        other_proc.terminate.assert_not_called()
        # The pid/port files for port 8006 are preserved
        assert pid_file.exists()
        assert port_file.exists()


def test_parse_laya_tool_list_version_parses_laya_line_precisely():
    """Verify parse_laya_tool_list_version reads the laya version and ignores other tools."""
    stdout = "arize-phoenix v23.0.0\n- phoenix\nlaya v0.6.0\n- laya\n- laya-serve\n"
    assert parse_laya_tool_list_version(stdout) == "0.6.0"
    assert parse_laya_tool_list_version("laya v0.5.2\n- laya-serve\n") == "0.5.2"
    assert parse_laya_tool_list_version("laya 0.4.0\n") == "0.4.0"
    assert parse_laya_tool_list_version("layafoo v9.9.9\n") is None
    assert parse_laya_tool_list_version("laya\n- laya-serve\n") is None
    assert parse_laya_tool_list_version("") is None


def test_get_decision_tool_status_version_fields(tmp_path):
    """Verify installed_version/pinned_version/install_source/needs_update across install states."""
    assert LAYA_PINNED_VERSION == "0.6.0"
    assert LAYA_PACKAGE_SPEC == "laya==0.6.0"

    # 1. Outdated uv_tool install -> needs_update True
    with (
        patch("zocrates.rag.decision_service.is_uv_available", return_value=True),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
        patch("zocrates.rag.decision_service.is_laya_installed", return_value=True),
        patch("zocrates.rag.decision_service.get_installed_laya_version", return_value="0.5.0"),
        patch("zocrates.rag.decision_service.load_zocrates_config", side_effect=AssertionError("unexpected config read")),
        patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
    ):
        status = get_decision_tool_status(config={})
        assert status["install_source"] == "uv_tool"
        assert status["installed_version"] == "0.5.0"
        assert status["pinned_version"] == "0.6.0"
        assert status["needs_update"] is True

    # 2. Current uv_tool install -> needs_update False
    with (
        patch("zocrates.rag.decision_service.is_uv_available", return_value=True),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
        patch("zocrates.rag.decision_service.is_laya_installed", return_value=True),
        patch("zocrates.rag.decision_service.get_installed_laya_version", return_value="0.6.0"),
        patch("zocrates.rag.decision_service.load_zocrates_config", side_effect=AssertionError("unexpected config read")),
        patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
    ):
        status = get_decision_tool_status(config={})
        assert status["install_source"] == "uv_tool"
        assert status["installed_version"] == "0.6.0"
        assert status["pinned_version"] == "0.6.0"
        assert status["needs_update"] is False

    # 3. Standalone binary -> standalone source, no version, never needs_update
    with (
        patch("zocrates.rag.decision_service.is_uv_available", return_value=True),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
        patch("zocrates.rag.decision_service.is_laya_installed", return_value=True),
        patch("zocrates.rag.decision_service.get_installed_laya_version", return_value=None),
        patch("zocrates.rag.decision_service.load_zocrates_config", side_effect=AssertionError("unexpected config read")),
        patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
    ):
        status = get_decision_tool_status(config={})
        assert status["install_source"] == "standalone"
        assert status["installed_version"] is None
        assert status["pinned_version"] == "0.6.0"
        assert status["needs_update"] is False

    # 4. Not installed -> none
    with (
        patch("zocrates.rag.decision_service.is_uv_available", return_value=True),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
        patch("zocrates.rag.decision_service.is_laya_installed", return_value=False),
        patch("zocrates.rag.decision_service.load_zocrates_config", side_effect=AssertionError("unexpected config read")),
        patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
    ):
        status = get_decision_tool_status(config={})
        assert status["install_source"] == "none"
        assert status["installed_version"] is None
        assert status["pinned_version"] == "0.6.0"
        assert status["needs_update"] is False


def test_no_uv_standalone_not_classified_as_uv_tool(tmp_path):
    """Without positive uv metadata, PATH standalone stays standalone with no uv precedence."""
    standalone = tmp_path / "path-bin" / "laya-serve"
    standalone.parent.mkdir()
    standalone.write_text("#!/bin/sh\n", encoding="utf-8")
    fallback_bin = tmp_path / "xdg-bin"
    fallback_bin.mkdir()
    (fallback_bin / "laya-serve").write_text("#!/bin/sh\n", encoding="utf-8")

    with (
        patch("sys.platform", "linux"),
        patch("zocrates.rag.decision_service.find_uv_binary", return_value=None),
        patch("zocrates.rag.decision_service.load_zocrates_config", side_effect=AssertionError("unexpected config read")),
        patch("zocrates.rag.decision_service.check_laya_running", return_value=False),
        patch("shutil.which", return_value=str(standalone)),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
        patch("os.access", return_value=True),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess in standalone mode")),
        patch.dict(
            "os.environ",
            {"XDG_BIN_HOME": str(fallback_bin), "XDG_DATA_HOME": str(tmp_path / "xdg-data")},
            clear=True,
        ),
    ):
        # PATH standalone must win; an executable in the fallback bin dir is not uv evidence
        assert find_laya_serve_binary() == str(standalone)
        status = get_decision_tool_status(config={})
        assert status["install_source"] == "standalone"
        assert status["installed_version"] is None
        assert status["pinned_version"] == "0.6.0"
        assert status["needs_update"] is False


def test_install_laya_tool_pins_version_with_force():
    """Verify install_laya_tool runs uv tool install --force ... laya==0.6.0."""
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    with (
        patch("zocrates.rag.decision_service.find_uv_binary", return_value="/bin/uv"),
        patch("subprocess.run", return_value=completed) as mock_run,
    ):
        res = install_laya_tool()
        assert res["status"] == "success"
        cmd = mock_run.call_args.args[0]
        assert cmd == [
            "/bin/uv",
            "tool",
            "install",
            "--force",
            "--with",
            "uvicorn",
            "--with",
            "fastapi",
            "laya==0.6.0",
        ]


def test_install_laya_tool_concurrent_call_fails_fast():
    """Verify a concurrent install call is rejected while another install holds the lock."""
    import zocrates.rag.decision_service as ds

    with (
        patch("zocrates.rag.decision_service.find_uv_binary", return_value="/bin/uv") as mock_find,
        patch("subprocess.run") as mock_run,
    ):
        assert ds._laya_install_lock.acquire(blocking=False)
        try:
            res = install_laya_tool()
        finally:
            ds._laya_install_lock.release()
        assert res["status"] == "error"
        assert "already in progress" in res["message"]
        mock_find.assert_not_called()
        mock_run.assert_not_called()


def test_uv_tool_dir_dynamic_query_and_fallbacks(tmp_path):
    """Verify dynamic `uv tool dir` resolution and POSIX fallbacks."""
    fake_home = tmp_path / "home"
    # Dynamic tool dir query
    with (
        patch("zocrates.rag.decision_service.find_uv_binary", return_value="/bin/uv"),
        patch("pathlib.Path.home", return_value=fake_home),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=f"{tmp_path}/uv/tools\n", stderr=""),
        ) as mock_run,
    ):
        assert get_uv_tool_dir() == tmp_path / "uv" / "tools"
        assert mock_run.call_args.args[0] == ["/bin/uv", "tool", "dir"]

    # Dynamic tool bin dir query
    with (
        patch("zocrates.rag.decision_service.find_uv_binary", return_value="/bin/uv"),
        patch("pathlib.Path.home", return_value=fake_home),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=f"{tmp_path}/uv/bin\n", stderr=""),
        ) as mock_run,
    ):
        assert get_uv_tool_bin_dir() == tmp_path / "uv" / "bin"
        assert mock_run.call_args.args[0] == ["/bin/uv", "tool", "dir", "--bin"]

    # Linux fallbacks from XDG env vars when uv is unavailable
    with (
        patch("zocrates.rag.decision_service.find_uv_binary", return_value=None),
        patch("sys.platform", "linux"),
        patch("pathlib.Path.home", return_value=fake_home),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess")),
        patch.dict(
            "os.environ",
            {"XDG_DATA_HOME": str(tmp_path / "xdg-data"), "XDG_BIN_HOME": str(tmp_path / "xdg-bin")},
            clear=False,
        ),
    ):
        assert get_uv_tool_dir() == tmp_path / "xdg-data" / "uv" / "tools"
        assert get_uv_tool_bin_dir() == tmp_path / "xdg-bin"

    # Linux default ~/.local paths when XDG vars are unset
    with (
        patch("zocrates.rag.decision_service.find_uv_binary", return_value=None),
        patch("sys.platform", "linux"),
        patch("pathlib.Path.home", return_value=fake_home),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess")),
        patch.dict("os.environ", {}, clear=True),
    ):
        assert get_uv_tool_dir() == fake_home / ".local" / "share" / "uv" / "tools"
        assert get_uv_tool_bin_dir() == fake_home / ".local" / "bin"


def test_uv_tool_path_fallbacks_macos_and_windows(tmp_path):
    """Verify macOS and Windows fallback directories and executable naming."""
    import zocrates.rag.decision_service as ds

    fake_home = tmp_path / "home"
    # macOS: same as POSIX plus Homebrew / usr local bins
    with (
        patch("zocrates.rag.decision_service.find_uv_binary", return_value=None),
        patch("sys.platform", "darwin"),
        patch("pathlib.Path.home", return_value=fake_home),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess")),
        patch.dict("os.environ", {}, clear=True),
    ):
        assert get_uv_tool_bin_dir() == fake_home / ".local" / "bin"
        fallback_dirs = ds._fallback_bin_dirs()
        assert Path("/opt/homebrew/bin") in fallback_dirs
        assert Path("/usr/local/bin") in fallback_dirs
        assert fake_home / ".cargo" / "bin" in fallback_dirs

    # Windows: %APPDATA%/uv/tools and %USERPROFILE%/.local/bin with .exe names
    appdata = tmp_path / "AppData" / "Roaming"
    userprofile = tmp_path / "UserProfile"
    with (
        patch("zocrates.rag.decision_service.find_uv_binary", return_value=None),
        patch("sys.platform", "win32"),
        patch("pathlib.Path.home", return_value=fake_home),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess")),
        patch.dict(
            "os.environ",
            {"APPDATA": str(appdata), "USERPROFILE": str(userprofile)},
            clear=True,
        ),
    ):
        assert get_uv_tool_dir() == appdata / "uv" / "tools"
        assert get_uv_tool_bin_dir() == userprofile / ".local" / "bin"
        assert ds._laya_serve_name() == "laya-serve.exe"


def test_find_laya_serve_binary_prefers_uv_managed_and_cross_platform_fallbacks(tmp_path):
    """Verify uv-managed binary preference and POSIX/Windows fallback discovery."""
    uv_bin_dir = tmp_path / "uv-bin"
    uv_bin_dir.mkdir()
    uv_serve = uv_bin_dir / "laya-serve"
    uv_serve.write_text("#!/bin/sh\n", encoding="utf-8")

    with (
        patch("sys.platform", "linux"),
        patch("zocrates.rag.decision_service.get_installed_laya_version", return_value="0.6.0"),
        patch("zocrates.rag.decision_service.get_uv_tool_bin_dir", return_value=uv_bin_dir),
        patch("shutil.which", return_value="/usr/local/bin/laya-serve"),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
        patch("os.access", return_value=True),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess")),
    ):
        assert find_laya_serve_binary() == str(uv_serve)

    # Windows .exe fallback under %USERPROFILE%/.local/bin when uv tool bin dir has none
    userprofile = tmp_path / "UserProfile"
    win_bin = userprofile / ".local" / "bin"
    win_bin.mkdir(parents=True)
    win_serve = win_bin / "laya-serve.exe"
    win_serve.write_text("", encoding="utf-8")

    empty_uv_bin = tmp_path / "empty-uv-bin"
    empty_uv_bin.mkdir()
    with (
        patch("sys.platform", "win32"),
        patch("zocrates.rag.decision_service.get_uv_tool_bin_dir", return_value=empty_uv_bin),
        patch("zocrates.rag.decision_service.find_uv_binary", return_value=None),
        patch("shutil.which", return_value=None),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
        patch.dict("os.environ", {"USERPROFILE": str(userprofile)}, clear=True),
        patch("os.access", return_value=True),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess")),
    ):
        assert find_laya_serve_binary() == str(win_serve)


def test_find_laya_python_tool_env_and_platform_layouts(tmp_path):
    """Verify find_laya_python resolves POSIX/Windows tool envs and shebang fallback."""
    tool_dir = tmp_path / "tools"
    posix_py = tool_dir / "laya" / "bin" / "python3"
    posix_py.parent.mkdir(parents=True)
    posix_py.write_text("", encoding="utf-8")

    with (
        patch("sys.platform", "linux"),
        patch("zocrates.rag.decision_service.get_uv_tool_dir", return_value=tool_dir),
        patch("zocrates.rag.decision_service.find_laya_serve_binary", return_value=None),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
        patch("os.access", return_value=True),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess")),
    ):
        assert find_laya_python() == str(posix_py)

    win_py = tool_dir / "laya" / "Scripts" / "python.exe"
    win_py.parent.mkdir(parents=True)
    win_py.write_text("", encoding="utf-8")

    with (
        patch("sys.platform", "win32"),
        patch("zocrates.rag.decision_service.get_uv_tool_dir", return_value=tool_dir),
        patch("zocrates.rag.decision_service.find_laya_serve_binary", return_value=None),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
        patch("os.access", return_value=True),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess")),
    ):
        assert find_laya_python() == str(win_py)

    # Shebang fallback when no uv tool python exists
    empty_tools = tmp_path / "empty-tools"
    fake_python = tmp_path / "fake-python"
    fake_python.write_text("", encoding="utf-8")
    fake_serve = tmp_path / "laya-serve"
    fake_serve.write_text(f"#!{fake_python}\n", encoding="utf-8")

    with (
        patch("sys.platform", "linux"),
        patch("zocrates.rag.decision_service.get_uv_tool_dir", return_value=empty_tools),
        patch("zocrates.rag.decision_service.find_laya_serve_binary", return_value=str(fake_serve)),
        patch("pathlib.Path.home", return_value=tmp_path / "home"),
        patch("os.access", return_value=True),
        patch("subprocess.run", side_effect=AssertionError("unexpected uv subprocess")),
    ):
        assert find_laya_python() == str(fake_python)


def test_start_laya_daemon_uv_fallback_uses_pinned_spec_and_path(tmp_path):
    """Verify uv tool run fallback pins laya==0.6.0 and injects uv bin dir into PATH."""
    mock_proc = MagicMock()
    mock_proc.poll.side_effect = [None, None]
    mock_proc.pid = 51515
    uv_bin_dir = tmp_path / "uv-bin"
    fallback_dir = tmp_path / "fallback-bin"

    with (
        patch("zocrates.rag.decision_service.get_backend_port", return_value=8765),
        patch("zocrates.rag.decision_service.check_laya_running", side_effect=[False, True]),
        patch("zocrates.rag.decision_service.find_laya_serve_binary", return_value=None),
        patch("zocrates.rag.decision_service.find_uv_binary", return_value="/bin/uv"),
        patch("zocrates.rag.decision_service.find_laya_python", return_value=None),
        patch("zocrates.rag.decision_service.get_uv_tool_bin_dir", return_value=uv_bin_dir),
        patch("zocrates.rag.decision_service._fallback_bin_dirs", return_value=[fallback_dir]),
        patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
        patch("subprocess.run", side_effect=AssertionError("unexpected subprocess.run")),
        patch("zocrates.rag.decision_service.get_zocrates_data_dir", return_value=tmp_path),
    ):
        res = start_laya_daemon(port=8005)
        assert res["status"] == "success"
        cmd = mock_popen.call_args.args[0]
        assert cmd == [
            "/bin/uv",
            "tool",
            "run",
            "--from",
            "laya==0.6.0",
            "--with",
            "uvicorn",
            "--with",
            "fastapi",
            "laya-serve",
        ]
        env = mock_popen.call_args.kwargs["env"]
        path_parts = env["PATH"].split(":")
        assert path_parts[0] == str(uv_bin_dir)
        assert path_parts[1] == str(fallback_dir)
