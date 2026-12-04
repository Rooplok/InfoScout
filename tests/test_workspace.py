import json
import time
from pathlib import Path
from threading import Event, Thread

import pytest
from flask.testing import FlaskClient

from infoscout.jobs import Jobs
from infoscout.models import Publication, SourcePost
from infoscout.ollama_client import ModelError, Ollama
from infoscout.web import create_app
from infoscout.workspace import transaction


class ModelStub(Ollama):
    evidence = "Пример подключения"
    useful = True

    def _request(self, route: str, payload: dict[str, object] | None = None) -> object:
        if route == "tags":
            return {"models": [{"name": "qwen3.5:4b-q4_K_M"}, {"name": "test-model:latest"}]}
        return {"message": {"content": json.dumps({
            "useful": self.useful, "target": "Подключить источник",
            "reason": "Можно применить пример.", "evidence": self.evidence,
        })}}


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[FlaskClient, str, Path, Jobs, ModelStub]:
    model = ModelStub()
    app = create_app(tmp_path, ollama=model)
    client = app.test_client()
    client.get("/projects")
    with client.session_transaction() as state:
        csrf: str = state["csrf"]
    return client, csrf, tmp_path / "workspace.sqlite3", app.extensions["infoscout_jobs"], model


@pytest.fixture
def publication() -> SourcePost:
    return SourcePost("2026-12-01T10:00:00+00:00",
                      Publication("Руководство", "Пример подключения RSS-ленты.", "https://example.org/post"))


def test_collects_and_deduplicates_from_enabled_sources(
    workspace: tuple[FlaskClient, str, Path, Jobs, ModelStub], monkeypatch: pytest.MonkeyPatch,
    publication: SourcePost,
) -> None:
    client, csrf, database, jobs, _ = workspace
    source = {"csrf": csrf, "kind": "rss", "channel": "https://example.org/feed"}
    client.post("/sources/save", data=source)
    monkeypatch.setattr("infoscout.jobs.collect_web_source", lambda kind, address: [publication])
    assert jobs._collect() == ["Новых публикаций: 1."]
    assert jobs._collect() == ["Новых публикаций: 0."]
    client.post("/sources/remove", data={"csrf": csrf, "id": "1"})
    assert jobs._collect() == ["Добавьте источник."]
    with transaction(database) as db:
        assert db.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 1
    client.post("/sources/save", data=source)
    assert jobs._collect() == ["Новых публикаций: 0."]


def test_background_schedule_collects_and_analyzes(
    workspace: tuple[FlaskClient, str, Path, Jobs, ModelStub], monkeypatch: pytest.MonkeyPatch,
    publication: SourcePost,
) -> None:
    client, csrf, database, jobs, _ = workspace
    client.post("/projects/save", data={"csrf": csrf, "name": "Агент", "tasks": "Подключить источник"})
    client.post("/sources/save", data={"csrf": csrf, "kind": "rss", "channel": "https://example.org/feed"})
    monkeypatch.setattr("infoscout.jobs.collect_web_source", lambda kind, address: [publication])
    with transaction(database) as db:
        db.execute("UPDATE settings SET interval_minutes=5, next_run=1, auto_analyze=1")
    stop = Event()
    scheduler = Thread(target=jobs.schedule, args=(stop,))
    scheduler.start()
    try:
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            with transaction(database) as db:
                state = db.execute("SELECT * FROM settings").fetchone()
            if state["last_analysis_status"]:
                break
            time.sleep(0.05)
        assert state["last_collection_status"] == "Новых публикаций: 1."
        assert state["last_analysis_status"] == "Оценок модели сохранено: 1."
        assert state["next_run"] > time.time()
    finally:
        stop.set()
        scheduler.join()
    assert state["last_analysis_status"] not in client.get("/sources").get_data(as_text=True)
    assert state["last_analysis_status"] in client.get("/model").get_data(as_text=True)


def test_tracking_and_delete_keep_the_shared_feed_consistent(
    workspace: tuple[FlaskClient, str, Path, Jobs, ModelStub],
) -> None:
    client, csrf, database, jobs, _ = workspace
    for name in ("Дашборд", "Справочник"):
        client.post("/projects/save", data={"csrf": csrf, "name": name, "tasks": "Подключить источник"})
    with transaction(database) as db:
        db.executemany("INSERT INTO posts VALUES (?, 'rss:https://example.org/feed', '2026-12-01', ?, ?, ?)", (
            (1, "Ряд значений", "Первый текст.", "https://example.org/a"),
            (2, "Каталог материалов", "Второй текст.", "https://example.org/b"),
        ))
        db.executemany(
            "INSERT INTO decisions VALUES (?, ?, 'qwen3.5:4b-q4_K_M', 1, 'Задача', 'Причина', '')",
            ((1, 1), (2, 2)),
        )
    feed = client.get("/feed").get_data(as_text=True)
    assert "Ряд значений" in feed
    assert "Каталог материалов" in feed
    assert "Оценено 2 из 2 · Полезных 2" in feed

    client.post("/projects/track", data={"csrf": csrf, "id": "2"})
    assert "Каталог материалов" not in client.get("/feed").get_data(as_text=True)
    assert "Каталог материалов" in client.get("/feed?project=2").get_data(as_text=True)

    assert "Удалить проект?" in client.get("/projects?delete=1").get_data(as_text=True)
    assert client.post("/projects/delete", data={"csrf": csrf, "id": "1"}).status_code == 400
    client.post("/projects/delete", data={"csrf": csrf, "id": "1", "confirm": "yes"})
    assert jobs._analyze() == ["Нет отслеживаемых проектов."]
    with transaction(database) as db:
        assert db.execute("SELECT id FROM projects").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM posts").fetchone()[0] == 2
        assert db.execute("SELECT DISTINCT project_id FROM decisions").fetchone()[0] == 2


def test_ollama_diagnostics_and_offline_error(
    workspace: tuple[FlaskClient, str, Path, Jobs, ModelStub], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, csrf, _, jobs, model = workspace
    assert client.post("/model/test").status_code == 403
    check_form = {"csrf": csrf}
    assert "Проверка пройдена" in client.post("/model/test", data=check_form,
                                             follow_redirects=True).get_data(as_text=True)
    choice = client.post("/model/settings", data={"csrf": csrf, "model": "test-model:latest"}, follow_redirects=True)
    assert '<option value="test-model:latest" selected>' in choice.get_data(as_text=True)
    assert "Проверка пройдена" not in choice.get_data(as_text=True)
    model.evidence = "Несуществующая цитата"
    assert "Проверка не выполнена" in client.post("/model/test", data=check_form,
                                                 follow_redirects=True).get_data(as_text=True)

    client.post("/projects/save", data={"csrf": csrf, "name": "Агент", "tasks": "Подключить источник"})
    form = {"csrf": csrf, "project": "1", "view": "useful"}
    starts: list[str] = []

    def start(job: str) -> bool:
        starts.append(job)
        return True

    monkeypatch.setattr(jobs, "start", start)
    assert client.post("/jobs/analyze", data=form).location == "/feed?project=1&view=useful"
    assert starts == ["analyze"]

    def offline() -> list[str]:
        raise ModelError("Нет подключения")

    monkeypatch.setattr(model, "models", offline)
    html = client.post("/jobs/analyze", data=form, follow_redirects=True).get_data(as_text=True)
    assert "Оценка не запущена. Нет подключения" in html
    assert "Сервер недоступен" in html
