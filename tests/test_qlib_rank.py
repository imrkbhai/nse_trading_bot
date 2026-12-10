import json
import threading
from pathlib import Path

import pytest

from market.qlib_rank import QlibRankService


def make_root(tmp_path: Path, installed: bool = True, ranking: dict | None = None) -> Path:
    python = tmp_path / ".venv-qlib" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    if installed:
        for pkg in ("qlib", "lightgbm"):
            (tmp_path / ".venv-qlib" / "Lib" / "site-packages" / pkg).mkdir(parents=True)
    if ranking is not None:
        (tmp_path / "db").mkdir()
        (tmp_path / "db" / "qlib_rank.json").write_text(json.dumps(ranking), encoding="utf-8")
    return tmp_path


def test_environment_reports_missing_venv_and_missing_packages(tmp_path):
    assert QlibRankService(tmp_path).environment()["ready"] is False
    svc = QlibRankService(make_root(tmp_path, installed=False))
    env = svc.environment()
    assert env["ready"] is False and "not installed" in env["message"]
    with pytest.raises(RuntimeError, match="not installed"):
        svc.start()


def test_ranking_file_and_validation(tmp_path):
    svc = QlibRankService(make_root(tmp_path, ranking={"data_through": "2026-11-13", "ranking": [{"symbol": "TCS"}]}))
    assert svc.environment()["ready"] is True
    assert svc.ranking()["ranking"][0]["symbol"] == "TCS"
    with pytest.raises(ValueError):
        svc.start(top=5)


def test_one_training_run_at_a_time_and_log_is_captured(tmp_path, monkeypatch):
    svc = QlibRankService(make_root(tmp_path))
    release = threading.Event()

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            assert cmd[1:3] == ["-u", str(svc.script)] and "--top" in cmd
            self.stdout = iter(["[10:00:00] universe: 200 of 900 eligible stocks\n", "\n"])

        def wait(self):
            release.wait(2)
            return 0

        def kill(self):
            pass

    monkeypatch.setattr("market.qlib_rank.subprocess.Popen", FakeProc)
    svc.start(top=200, top_k=20)
    with pytest.raises(RuntimeError, match="already in progress"):
        svc.start()
    release.set()
    for _ in range(200):
        if svc.status()["job"]["state"] != "running":
            break
        threading.Event().wait(0.01)
    status = svc.status()
    assert status["job"]["state"] == "done"
    assert status["job"]["log"] == ["[10:00:00] universe: 200 of 900 eligible stocks"]


def test_routes_page_and_remote_train_is_blocked(tmp_path, monkeypatch):
    from dashboard.app import create_app

    app_svc = QlibRankService(make_root(tmp_path, ranking={"data_through": "2026-11-13", "ranking": []}))
    monkeypatch.setattr("market.qlib_rank.QlibRankService", lambda project_root: app_svc)
    client = create_app().test_client()
    assert 'href="/qlib"' in client.get("/fii-dii").get_data(as_text=True)
    assert "Qlib Ranking" in client.get("/qlib").get_data(as_text=True)
    data = client.get("/api/qlib/rank").get_json()
    assert data["ranking"]["data_through"] == "2026-11-13" and data["environment"]["ready"] is True
    remote = client.post("/api/qlib/train", json={}, environ_base={"REMOTE_ADDR": "203.0.113.9"})
    assert remote.status_code == 403
    assert client.post("/api/qlib/train", json={"top": 5}).status_code == 400
