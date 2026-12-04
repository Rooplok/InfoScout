import argparse
import re
import secrets
import sqlite3
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from threading import Event, Thread, Timer

from flask import (
    Flask, abort, flash, redirect, render_template, request, session, url_for,
)
from werkzeug.serving import make_server
from werkzeug.wrappers import Response

from .jobs import Jobs
from .models import Project, Publication
from .ollama_client import ModelError, Ollama, require_installed_model, validate_model
from .web_sources import WebSourceError, normalize_web_source
from .workspace import data_directory, initialize, project_from_row, save_project, transaction

_TABS = {"feed": "Лента", "projects": "Проекты", "sources": "Источники", "model": "Модель"}
_FEED_VIEWS = {"all", "useful", "unchecked", "rejected"}
_WORD = re.compile(r"[^\W_]+(?:\+\+|#(?![^\W_]))?")
_VISIBLE_POSTS = "(p.source LIKE 'rss:%' OR p.source LIKE 'github:%')"
_CHECK_PROJECT = Project("Агрегатор RSS", (), ("Подключить источник",), ("RSS",))
_CHECK_PUBLICATION = Publication(
    "Как добавить RSS-ленту в агрегатор",
    "Пример подключения RSS-ленты. Чтобы подключить источник, добавьте URL ленты в список подписок, "
    "считайте её RSS-парсером и сохраняйте записи по GUID, чтобы при следующем опросе избежать дубликатов.",
    "",
)


def _field(name: str, limit: int) -> str:
    return request.form.get(name, "").strip()[:limit]


def _phrases(name: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(line.strip() for line in _field(name, 2000).splitlines() if line.strip()))[:12]


def _words(text: str) -> tuple[str, ...]:
    return tuple(_WORD.findall(text.casefold().replace("ё", "е")))


def _post_cards(rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    cards: list[sqlite3.Row] = []
    bodies: set[tuple[str, ...]] = set()
    titles: set[tuple[str, ...]] = set()
    preferred = sorted(
        enumerate(rows), key=lambda item: (item[1]["useful"] == 1, len(item[1]["body"])),
        reverse=True,
    )
    kept = set()
    for index, row in preferred:
        title = _words(row["title"])
        body = _words(row["body"])
        if (title and title in titles) or (body and body in bodies):
            continue
        titles.add(title)
        bodies.add(body)
        kept.add(index)
    cards.extend(row for index, row in enumerate(rows) if index in kept)
    return cards


def _feed(db: sqlite3.Connection, model: str, selected: int | None, project_count: int,
          view: str) -> tuple[list[sqlite3.Row], sqlite3.Row, dict[int, list[sqlite3.Row]]]:
    scope = (
        "WITH scoped AS (SELECT d.*, q.name AS project_name FROM decisions d "
        "JOIN projects q ON d.project_id=q.id JOIN posts p ON p.id=d.post_id WHERE d.model=:model "
        f"AND {_VISIBLE_POSTS} AND ((:project IS NULL AND q.tracked=1) OR q.id=:project))"
    )
    verdicts = scope + (
        ", verdicts AS (SELECT post_id, count(*) AS reviewed, CASE WHEN max(useful)=1 THEN 1 "
        "WHEN count(*)=:project_count THEN 0 END AS useful FROM scoped GROUP BY post_id)"
    )
    parameters = {"model": model, "project": selected, "project_count": project_count, "view": view}
    assessment = db.execute(
        verdicts + " SELECT count(*) AS checked, count(CASE WHEN useful=1 THEN 1 END) AS useful, "
        "count(CASE WHEN useful=0 THEN 1 END) AS rejected FROM verdicts",
        parameters,
    ).fetchone()
    posts = _post_cards(db.execute(
        verdicts + " SELECT p.*, v.useful, v.reviewed FROM posts p LEFT JOIN verdicts v ON p.id=v.post_id "
        f"WHERE {_VISIBLE_POSTS} AND (:view='all' OR (:view='useful' AND v.useful=1) "
        "OR (:view='rejected' AND v.useful=0) OR (:view='unchecked' AND v.useful IS NULL)) "
        "ORDER BY p.published DESC, p.id DESC LIMIT 100",
        parameters,
    ).fetchall())
    reviews: dict[int, list[sqlite3.Row]] = {}
    if posts:
        post_parameters = {f"post_{index}": post["id"] for index, post in enumerate(posts)}
        post_ids = ",".join(f":{name}" for name in post_parameters)
        verdict_by_post = {post["id"]: post["useful"] for post in posts}
        for review in db.execute(
            scope + f" SELECT * FROM scoped WHERE post_id IN ({post_ids}) ORDER BY project_id",
            {**parameters, **post_parameters},
        ):
            post_id = review["post_id"]
            if review["useful"] == verdict_by_post[post_id]:
                reviews.setdefault(post_id, []).append(review)
    return posts, assessment, reviews


def create_app(directory: Path, *, ollama: Ollama | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32),
        TRUSTED_HOSTS=["127.0.0.1", "localhost"],
        SESSION_COOKIE_SAMESITE="Strict",
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    database = directory / "workspace.sqlite3"
    initialize(database)
    model_client = ollama or Ollama()
    jobs = Jobs(database, model_client)
    app.extensions["infoscout_jobs"] = jobs

    @app.before_request
    def verify_form() -> None:
        if request.method == "POST":
            token = session.get("csrf")
            if not isinstance(token, str) or not secrets.compare_digest(token, request.form.get("csrf", "")):
                abort(403)
        session.setdefault("csrf", secrets.token_urlsafe(24))

    def back(tab: str, *, project: int | None = None, edit: int | None = None,
             view: str | None = None) -> Response:
        return redirect(url_for("page", tab=tab, project=project, edit=edit, view=view), code=303)

    def render(tab: str) -> str:
        selected = request.args.get("project", type=int)
        view = request.args.get("view", "useful")
        if view not in _FEED_VIEWS:
            view = "useful"
        with transaction(database) as db:
            settings = db.execute("SELECT * FROM settings WHERE id=1").fetchone()
            projects = db.execute("SELECT * FROM projects ORDER BY id").fetchall()
            if not any(row["id"] == selected for row in projects):
                selected = None
            tracked_count = sum(project["tracked"] == 1 for project in projects)
            counts = db.execute(
                f"SELECT (SELECT count(*) FROM posts p WHERE {_VISIBLE_POSTS}) AS posts, "
                "(SELECT count(*) FROM projects) AS projects, "
                "(SELECT count(*) FROM sources WHERE enabled=1 AND kind IN ('rss', 'github')) AS sources"
            ).fetchone()
            sources = db.execute(
                "SELECT id, username, kind FROM sources WHERE enabled=1 AND kind IN ('rss', 'github') ORDER BY id",
            ).fetchall() if tab == "sources" else []
            posts, assessment, reviews = _feed(
                db, settings["model"], selected, 1 if selected is not None else tracked_count, view,
            ) if tab == "feed" else ([], None, {})
            edit = request.args.get("edit", type=int)
            edited = next((row for row in projects if row["id"] == edit), None)
            delete_id = request.args.get("delete", type=int)
            deleting = next((row for row in projects if row["id"] == delete_id), None)
        next_run = settings["next_run"]
        installed_models: list[str] = []
        model_status = ""
        ollama_online = False
        analysis_check: dict[str, object] = {}
        if tab == "model":
            try:
                installed_models = model_client.models()
                ollama_online = True
                if not installed_models:
                    model_status = "В Ollama пока нет локальных моделей."
            except ModelError as exc:
                model_status = str(exc)
            saved_check = session.get("analysis_check", {})
            if saved_check.get("key") == settings["model"]:
                analysis_check = saved_check
        selected_model = settings["model"]
        if selected_model not in installed_models and f"{selected_model}:latest" in installed_models:
            selected_model = f"{selected_model}:latest"
        return render_template(
            "index.html", tab=tab, tabs=_TABS, counts=counts, settings=settings, assessment=assessment,
            projects=projects, selected=selected, view=view, project=project_from_row(edited) if edited else None,
            edited=edited, deleting=deleting, sources=sources, tracked_count=tracked_count,
            posts=posts, reviews=reviews, busy=jobs.busy,
            next_run=datetime.fromtimestamp(next_run).strftime("%d.%m %H:%M") if next_run is not None else "",
            csrf=session["csrf"], analysis_check=analysis_check, ollama_online=ollama_online,
            installed_models=installed_models, selected_model=selected_model, model_status=model_status,
        )

    @app.get("/")
    @app.get("/<tab>")
    def page(tab: str = "feed") -> str:
        if tab not in _TABS:
            abort(404)
        return render(tab)

    @app.get("/status")
    def status() -> dict[str, object]:
        return {"busy": jobs.busy}

    @app.post("/projects/save")
    def project_save() -> Response:
        project = Project(_field("name", 120), _phrases("goals"), _phrases("tasks"), _phrases("technologies"))
        project_id = request.form.get("id", type=int)
        if not project.name or not (project.goals or project.tasks):
            flash("Укажите название и хотя бы одну задачу или цель.", "error")
            return back("projects", edit=project_id)
        with transaction(database) as db:
            save_project(db, project, project_id)
        flash("Проект сохранён.")
        return back("projects")

    @app.post("/projects/track")
    def project_track() -> Response:
        project_id = request.form.get("id", type=int)
        with transaction(database) as db:
            db.execute("UPDATE projects SET tracked=? WHERE id=?", (int(request.form.get("tracked") == "on"), project_id))
        return back("projects", edit=request.form.get("edit", type=int))

    @app.post("/projects/delete")
    def project_delete() -> Response:
        if request.form.get("confirm") != "yes":
            abort(400)
        with transaction(database) as db:
            deleted = db.execute("DELETE FROM projects WHERE id=?", (request.form.get("id", type=int),)).rowcount
        if deleted:
            flash("Проект удалён. Публикации остались в ленте.")
        return back("projects")

    @app.post("/sources/save")
    def source_save() -> Response:
        kind = request.form.get("kind", "rss")
        address = _field("channel", 1600)
        try:
            username = f"{kind}:{normalize_web_source(kind, address)}"
        except WebSourceError as exc:
            flash(str(exc), "error")
        except ValueError:
            flash("Проверьте адрес источника.", "error")
        else:
            with transaction(database) as db:
                db.execute(
                    "INSERT INTO sources(username,kind,enabled) VALUES (?,?,1) "
                    "ON CONFLICT(username) DO UPDATE SET enabled=1",
                    (username, kind),
                )
            flash("Источник сохранён.")
        return back("sources")

    @app.post("/sources/remove")
    def source_remove() -> Response:
        with transaction(database) as db:
            db.execute("UPDATE sources SET enabled=0 WHERE id=?", (request.form.get("id", type=int),))
        flash("Источник отключён. Собранные публикации сохранены.")
        return back("sources")

    @app.post("/settings/schedule")
    def schedule_save() -> Response:
        interval = request.form.get("minutes", type=int)
        if interval is None or (interval != 0 and not 5 <= interval <= 10080):
            flash("Задайте интервал от 5 до 10 080 минут или 0 для отключения.", "error")
        else:
            next_run = time.time() + interval * 60 if interval else None
            with transaction(database) as db:
                db.execute("UPDATE settings SET interval_minutes=?, next_run=?, auto_analyze=? WHERE id=1",
                           (interval, next_run, int(request.form.get("auto_analyze") == "on")))
            flash("Расписание сохранено.")
        return back("sources")

    @app.post("/model/settings")
    def model_save() -> Response:
        try:
            model = validate_model(_field("model", 120))
            require_installed_model(model, model_client.models())
        except ModelError as exc:
            flash(str(exc), "error")
            return back("model")
        with transaction(database) as db:
            db.execute("UPDATE settings SET model=? WHERE id=1", (model,))
        flash("Настройки анализа сохранены.")
        return back("model")

    @app.post("/model/test")
    def model_test() -> Response:
        with transaction(database) as db:
            model = db.execute("SELECT model FROM settings WHERE id=1").fetchone()["model"]
        passed = False
        try:
            require_installed_model(model, model_client.models())
            decision = model_client.analyze(model, _CHECK_PROJECT, _CHECK_PUBLICATION)
        except ModelError as exc:
            status = f"Проверка не выполнена. {exc}"
        else:
            passed = decision.useful
            status = (
                "Проверка пройдена" if passed
                else "Проверка не пройдена. Ожидалось «Полезно», получено «Отклонено»."
            )
        session["analysis_check"] = {"key": model, "status": status, "passed": passed}
        return back("model")

    @app.post("/jobs/<job>")
    def job_run(job: str) -> Response:
        if job not in {"collect", "analyze"}:
            abort(404)
        project_id = request.form.get("project", type=int)
        view = request.form.get("view")
        if job == "analyze":
            with transaction(database) as db:
                project = db.execute("SELECT 1 FROM projects WHERE tracked=1 LIMIT 1").fetchone()
                model = db.execute("SELECT model FROM settings WHERE id=1").fetchone()["model"]
            if project is None:
                flash("Отметьте проекты, которые нужно отслеживать.", "error")
                return back("projects")
            if not jobs.busy:
                try:
                    require_installed_model(model, model_client.models())
                except ModelError as exc:
                    flash(f"Оценка не запущена. {exc}", "error")
                    return back("model")
        if not jobs.start(job):
            flash("Фоновая задача уже выполняется.")
        if job == "collect":
            return back("sources")
        return back("feed", project=project_id, view=view if view in _FEED_VIEWS else None)

    return app


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="infoscout", description="Запустить локальный InfoScout")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="Открыть интерфейс в браузере")
    args = parser.parse_args(arguments)
    app = create_app(data_directory())
    server = make_server("127.0.0.1", args.port, app, threaded=True)
    stop_scheduler = Event()
    try:
        jobs: Jobs = app.extensions["infoscout_jobs"]
        Thread(target=jobs.schedule, args=(stop_scheduler,), daemon=True).start()
        print(f"InfoScout: http://127.0.0.1:{args.port}/", flush=True)
        if args.open:
            browser = Timer(0.7, webbrowser.open, (f"http://127.0.0.1:{args.port}/",))
            browser.daemon = True
            browser.start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_scheduler.set()
        server.server_close()
    return 0
