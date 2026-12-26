"""Model editor tests with temporary profiles, an in-process console and no device or network use."""

import asyncio
import os
from contextlib import closing
from threading import Event
from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from allround import api
from allround.config import BASE_URL, ModelConfig, ModelNotConfigured, Settings
from allround.secure_store import save_config
from allround.tasks import TaskStore

_URL = "https://vision.example.invalid/v1"
_KEY = "synthetic-model-credential"
_PROFILE = ModelConfig(_URL, "vision", _KEY)
_DPAPI = pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")


def _form(**changes):
    return {"base_url": _URL, "model": "vision", "token": _KEY, "record_reasoning": True, **changes}


class _Desktop:
    version = "mock"

    def __init__(self):
        self.changes = []
        self.started = Event()

    def screen_size(self):
        return None

    def configure_model(self, **profile):
        self.changes.append(ModelConfig(**profile))

    async def run(self, text, **kwargs):
        self.started.set()
        await asyncio.Event().wait()  # The busy-state test releases the queue by shutting down.

    async def close(self):
        pass


def _console(settings, desktop):
    return TestClient(
        api.create_app(settings, engine=desktop),
        base_url=BASE_URL,
        headers={"X-AllRound": "1", "X-AllRound-Mode": settings.mode},
    )


@pytest.fixture(autouse=True)
def _no_provider(monkeypatch):
    async def unexpected(**kwargs):
        pytest.fail("a model test attempted a real connection")

    monkeypatch.setattr(api, "test_model_connection", unexpected)


def test_missing_model_does_not_load_legacy_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_API_TOKEN", "dummy")
    monkeypatch.setenv("SKYDIVE_MODEL", "legacy-model")
    monkeypatch.setenv("SKYDIVE_API_BASE_URL", _URL)
    assert not ModelConfig.load(tmp_path / "data").public("local")["configured"]
    with pytest.raises(ModelNotConfigured):
        Settings.load(True, tmp_path)
    assert not (tmp_path / "data").exists()


@_DPAPI
def test_encrypted_profile_roundtrip_and_startup_isolation(tmp_path):
    data = tmp_path / "data"
    _PROFILE.save(data)
    blob = (data / "model.dpapi").read_bytes()
    assert _KEY.encode() not in blob and _URL.encode() not in blob
    assert _KEY not in repr(_PROFILE)
    assert ModelConfig.load(data) == _PROFILE
    live = Settings.load(True, tmp_path)
    assert (live.base_url, live.model, live.token) == (_URL, "vision", _KEY)
    assert _KEY not in repr(live)
    (data / "model.dpapi").write_bytes(b"unreadable")
    with pytest.raises(OSError):
        Settings.load(True, tmp_path)
    assert Settings.load(False, tmp_path) == Settings(live=False, data_root=data)


def test_credentials_stay_bound_to_the_saved_endpoint():
    same = _PROFILE.edit(_form(base_url=_URL + "/", model="replacement", token=" "))
    assert same.token == _KEY and same.base_url == _URL
    assert same.model == "replacement" and same.public("live")["has_token"]
    assert _KEY not in repr(same.public("live"))
    for url in (_URL + "/other", "https://vision.example.invalid:443/v1", "https://other.invalid/v1"):
        with pytest.raises(ValueError, match="密钥"):
            _PROFILE.edit(_form(base_url=url, token=""))
        assert _PROFILE.edit(_form(base_url=url, token="fresh")).token == "fresh"
    with pytest.raises(ValueError, match="密钥"):
        _PROFILE.edit(_form(token="", clear_token=True))


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_loopback_token_is_optional_and_can_be_cleared(host):
    url = f"http://{host}:8080/v1"
    form = _form(base_url=url, token="")
    assert not _PROFILE.edit(form).token
    local = _PROFILE.edit(dict(form, token="local-only"))
    assert local.edit(form).token == "local-only"
    assert not local.edit(dict(form, clear_token=True)).token


@pytest.mark.parametrize("url", [
    "file:///private", "https:///v1", "https://user:pass@provider.invalid/v1",
    "https://host.invalid:0/v1", "https://host.invalid:65536/v1", "https://host.invalid:abc/v1",
    "https://[::1/v1", "https://host.invalid/v1?token=fake", "https://host.invalid/v1#fragment",
    "https://host.invalid/v1/chat/completions/", "https://bad host.invalid/v1", r"https://bad\host/v1",
])
def test_invalid_endpoint_rejected_before_save_or_test(url):
    with pytest.raises(ValueError):
        ModelConfig().edit(_form(base_url=url))


@pytest.mark.parametrize("change", [
    {"model": []}, {"model": " "}, {"model": "x" * 257}, {"base_url": None},
    {"token": True}, {"token": "bad\nkey"}, {"token": "a b"}, {"token": "x" * 8193},
    {"record_reasoning": 0}, {"record_reasoning": "yes"}, {"clear_token": 1},
    {"clear_token": True, "token": "incompatible"}, {"model": _KEY},
])
def test_invalid_editor_fields_are_not_coerced(change):
    with pytest.raises(ValueError) as error:
        ModelConfig().edit(_form(**change))
    assert _KEY not in str(error.value)


def test_all_model_routes_enforce_console_boundary(tmp_path):
    settings = Settings(data_root=tmp_path)
    with _console(settings, _Desktop()) as client:
        for path, method in (("/api/model", "GET"), ("/api/model", "POST"), ("/api/model/test", "POST")):
            for headers, code in (
                ({"X-AllRound": ""}, 403), ({"X-AllRound-Mode": "local"}, 409),
                ({"Origin": "https://other.invalid"}, 403), ({"Host": "other.invalid"}, 403),
                ({"Sec-Fetch-Site": "cross-site"}, 403),
            ):
                payload = {"json": _form()} if method == "POST" else {}
                response = client.request(method, path, headers=headers, **payload)
                assert response.status_code == code
                assert _KEY not in response.text
    assert not (tmp_path / "model.dpapi").exists()


def test_first_save_starts_the_same_workstation_and_recovers_only_its_queue(tmp_path, monkeypatch):
    settings = Settings(data_root=tmp_path)
    assert settings.mode == "live" and settings.needs_setup
    with closing(TaskStore(tmp_path / "local" / "tasks.sqlite3")) as old:
        old.enqueue("旧版测试")
    with closing(TaskStore(settings.data_dir / "tasks.sqlite3")) as queue:
        queue.enqueue("等待模型的任务")
    services = []
    for service in (api.MailService, api.WeChatService, api.Scheduler):
        start = Mock()
        monkeypatch.setattr(service, "start", start)
        services.append(start)
    save = Mock()
    monkeypatch.setattr(ModelConfig, "save", save)
    engine = _Desktop()
    with _console(settings, engine) as client:
        status = client.get("/api/status").json()
        assert status["needs_setup"] and not status["ready"] and not status["preview_available"]
        assert status["queue"]["queued"] == 1
        before = client.get("/api/model")
        assert before.json() == ModelConfig().public("live")
        assert before.headers["cache-control"] == "no-store"
        assert client.post("/api/tasks", json={"text": "检查运行环境"}).status_code == 503
        assert client.post("/api/model", json=_form(model="")).status_code == 400
        save.side_effect = OSError("private-file-data")
        assert client.post("/api/model", json=_form()).status_code == 500
        assert not engine.started.is_set() and not engine.changes
        assert not any(start.called for start in services)
        save.side_effect = None
        saved = client.post("/api/model", json=_form())
        assert saved.json() == _PROFILE.public("live")
        assert _KEY not in saved.text and _KEY not in client.get("/api/model").text
        assert "token" not in saved.json()
        assert engine.started.wait(2)
        assert engine.changes == [_PROFILE]
        for start in services:
            start.assert_called_once()
        status = client.get("/api/status").json()
        assert status["ready"] and not status["needs_setup"] and status["preview_available"]
        assert status["active_task"]["text"] == "等待模型的任务"
        assert client.post("/api/tasks", json={"text": "普通模型任务"}).status_code == 202
    with closing(TaskStore(tmp_path / "local" / "tasks.sqlite3")) as old:
        assert old.counts()["queued"] == 1


@_DPAPI
def test_first_configuration_persists_and_subsequent_saves_do_not_restart_services(tmp_path):
    settings = Settings(data_root=tmp_path / "data")
    engine = _Desktop()
    with _console(settings, engine) as client:
        assert client.post("/api/model", json=_form()).json()["configured"]
        worker = client.app.state.worker
        runner = worker._runner
        assert runner and worker.ready
        assert client.post("/api/model", json=_form(model="changed", token="")).is_success
        assert worker._runner is runner and worker.ready
        assert client.post("/api/tasks", json={"text": "普通模型任务"}).status_code == 202
        assert engine.started.wait(2)
    saved = Settings.load(root=tmp_path)
    assert saved.model == "changed" and saved.token == _KEY and not saved.needs_setup


@_DPAPI
def test_idle_live_save_updates_engine_status_preview_and_next_start(tmp_path):
    _PROFILE.save(tmp_path / "data")
    engine = _Desktop()
    with _console(Settings.load(True, tmp_path), engine) as client:
        assert client.get("/api/model").json() == _PROFILE.public("live")
        for capture in (False, True):
            model = "with-preview" if capture else "without-preview"
            form = _form(model=model, record_reasoning=capture, token="")
            response = client.post("/api/model", json=form)
            expected = ModelConfig(_URL, model, _KEY, capture)
            assert response.json() == expected.public("live")
            assert client.get("/api/model").json() == expected.public("live")
            assert engine.changes[-1] == expected
            status = client.get("/api/status")
            assert _KEY not in status.text and status.json()["model"] == model
            assert status.json()["preview_available"] is capture
            assert client.head("/api/companion/stream").status_code == (200 if capture else 403)
            assert ModelConfig.load(tmp_path / "data") == expected
    assert Settings.load(True, tmp_path).model == "with-preview"


def test_failed_save_is_sanitized_and_does_not_modify_live_settings(tmp_path, monkeypatch):
    def denied(profile, root):
        assert root == tmp_path
        raise PermissionError("private-file-data " + profile.token)

    monkeypatch.setattr(ModelConfig, "save", denied)
    settings = Settings(live=True, data_root=tmp_path, base_url=_URL, model="vision", token=_KEY)
    engine = _Desktop()
    with _console(settings, engine) as client:
        failed = client.post("/api/model", json=_form(model="changed", record_reasoning=False))
        assert failed.status_code == 500
        assert _KEY not in failed.text and "private-file-data" not in failed.text
        assert not engine.changes and client.get("/api/status").json()["preview_available"]
        assert client.get("/api/model").json() == _PROFILE.public("live")


@_DPAPI
def test_busy_live_worker_does_not_mutate_profile(tmp_path):
    _PROFILE.save(tmp_path / "data")
    engine = _Desktop()
    with _console(Settings.load(True, tmp_path), engine) as client:
        assert client.post("/api/tasks", json={"text": "mock work"}).status_code == 202
        assert engine.started.wait(2)
        assert client.post("/api/tasks", json={"text": "pending"}).json()["status"] == "queued"
        failed = client.post("/api/model", json=_form(model="blocked", record_reasoning=False))
        assert failed.status_code == 409 and _KEY not in failed.text
        assert not engine.changes and client.get("/api/status").json()["preview_available"]
        assert client.get("/api/model").json() == _PROFILE.public("live")
    assert ModelConfig.load(tmp_path / "data") == _PROFILE


@_DPAPI
@pytest.mark.parametrize("live", [False, True])
def test_probe_uses_draft_without_changing_disk_queue_or_engine(tmp_path, monkeypatch, live):
    _PROFILE.save(tmp_path / "data")
    engine, calls = _Desktop(), []

    async def probe(**kwargs):
        calls.append(kwargs)
        return "合成图测试通过"

    monkeypatch.setattr(api, "test_model_connection", probe)
    with _console(Settings.load(live, tmp_path), engine) as client:
        route = "/api/model/test"
        draft = _form(model="draft", token="")
        assert client.post(route, json=draft).json() == {"message": "合成图测试通过"}
        other = dict(draft, base_url="https://other.invalid/v1")
        assert client.post(route, json=other).status_code == 400
        assert client.post(route, json=dict(other, token="draft-key")).status_code == 200
        assert calls == [
            {"base_url": _URL, "model": "draft", "token": _KEY},
            {"base_url": other["base_url"], "model": "draft", "token": "draft-key"},
        ]
        assert not engine.changes and not engine.started.is_set()
        assert client.get("/api/tasks").json()["tasks"] == []
        assert client.get("/api/model").json() == _PROFILE.public("live" if live else "local")
    assert ModelConfig.load(tmp_path / "data") == _PROFILE


@_DPAPI
def test_switch_profiles_preserves_legacy_and_isolates_keys(tmp_path):
    root = tmp_path / "data"
    save_config(root / "model.dpapi", _form(), "model v1")
    engine = _Desktop()
    route = "/api/model?profiles=1"
    with _console(Settings.load(True, tmp_path), engine) as client:
        initial = client.get(route).json()
        first = initial["active_id"]
        assert initial["profiles"][0]["model"] == "vision"
        draft = _form(profile_id="", model="another", token="", record_reasoning=False)
        assert client.post(route, json=draft).status_code == 400
        added = client.post(route, json=dict(draft, token="second-secret"))
        assert _KEY not in added.text and "second-secret" not in added.text
        second = added.json()["active_id"]
        assert second != first and len(added.json()["profiles"]) == 2
        assert Settings.load(True, tmp_path).token == "second-secret"
        assert not engine.changes[-1].record_reasoning
        remove = {"profile_id": second, "delete": True}
        assert client.post(route, json=remove).status_code == 400
        assert client.post(route, json=_form(profile_id=first, token="")).is_success
        assert engine.changes[-1] == _PROFILE == ModelConfig.load(root)
        assert client.post(route, json=remove).json() == initial
        assert client.post(route, json=dict(draft, profile_id=second)).status_code == 409
        assert len(engine.changes) == 2
        assert client.post("/api/tasks", json={"text": "mock work"}).status_code == 202
        assert engine.started.wait(2)
        assert client.post(route, json=_form(profile_id="", model="blocked")).status_code == 409
        assert client.get(route).json() == initial
