import time
from pathlib import Path
from threading import Event, Lock, Thread

from .models import Publication
from .ollama_client import InvalidDecision, ModelError, Ollama, require_installed_model
from .web_sources import WebSourceError, collect_web_source
from .workspace import project_from_row, save_posts, transaction


class Jobs:
    def __init__(self, database: Path, ollama: Ollama) -> None:
        self.database = database
        self.ollama = ollama
        self._lock = Lock()

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    def start(self, job: str) -> bool:
        if not self._lock.acquire(blocking=False):
            return False
        Thread(target=self._run, args=(job,), daemon=True).start()
        return True

    def schedule(self, stop: Event) -> None:
        while not stop.wait(3):
            with transaction(self.database) as db:
                row = db.execute("SELECT next_run FROM settings WHERE id=1").fetchone()
            if row["next_run"] is not None and row["next_run"] <= time.time():
                self.start("collect")

    def _run(self, job: str) -> None:
        collection_status = analysis_status = None
        current_job = job
        try:
            if job == "collect":
                with transaction(self.database) as db:
                    settings = db.execute("SELECT * FROM settings WHERE id=1").fetchone()
                    if settings["interval_minutes"]:
                        db.execute("UPDATE settings SET next_run=? WHERE id=1", (
                            time.time() + settings["interval_minutes"] * 60,
                        ))
                collection_status = " ".join(self._collect())
                if settings["auto_analyze"]:
                    current_job = "analyze"
                    analysis_status = " ".join(self._analyze())
            else:
                analysis_status = " ".join(self._analyze())
        except Exception:
            from logging import exception
            exception("InfoScout background job failed")
            status = "Сбой фоновой задачи. Подробности в терминале InfoScout."
            if current_job == "collect":
                collection_status = status
            else:
                analysis_status = status
        finally:
            try:
                with transaction(self.database) as db:
                    db.execute(
                        "UPDATE settings SET last_collection_status=COALESCE(?, last_collection_status), "
                        "last_analysis_status=COALESCE(?, last_analysis_status) WHERE id=1",
                        (collection_status, analysis_status),
                    )
            finally:
                self._lock.release()

    def _collect(self) -> list[str]:
        with transaction(self.database) as db:
            sources = db.execute(
                "SELECT id, username, kind FROM sources WHERE enabled=1 AND kind IN ('rss', 'github') ORDER BY id",
            ).fetchall()
        if not sources:
            return ["Добавьте источник."]
        messages: list[str] = []
        added = 0
        for source in sources:
            identity = source["username"]
            try:
                posts = collect_web_source(source["kind"], identity.split(":", 1)[1])
            except WebSourceError as exc:
                messages.append(f"{identity}: {exc}")
                continue
            with transaction(self.database) as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM sources WHERE id=? AND enabled=1", (source["id"],)).fetchone():
                    added += save_posts(db, identity, posts)
        return [f"Новых публикаций: {added}.", *dict.fromkeys(messages)]

    def _analyze(self) -> list[str]:
        with transaction(self.database) as db:
            model = db.execute("SELECT model FROM settings WHERE id=1").fetchone()["model"]
            projects = db.execute("SELECT * FROM projects WHERE tracked=1 ORDER BY id").fetchall()
        if not projects:
            return ["Нет отслеживаемых проектов."]
        try:
            require_installed_model(model, self.ollama.models())
        except ModelError as exc:
            return [str(exc)]
        checked = 0
        failures: list[str] = []
        for project_row in projects:
            project = project_from_row(project_row)
            with transaction(self.database) as db:
                current = db.execute("SELECT * FROM projects WHERE id=?", (project_row["id"],)).fetchone()
                if current is None or tuple(current) != tuple(project_row):
                    continue
                pending = db.execute(
                    "SELECT p.* FROM posts p WHERE EXISTS ("
                    "SELECT 1 FROM sources s WHERE s.username=p.source "
                    "AND s.enabled=1 AND s.kind IN ('rss', 'github')) "
                    "AND NOT EXISTS (SELECT 1 FROM decisions d "
                    "WHERE d.post_id=p.id AND d.project_id=? AND d.model=?) "
                    "ORDER BY p.published DESC, p.id DESC LIMIT 12",
                    (project_row["id"], model),
                ).fetchall()
            for post in pending:
                with transaction(self.database) as db:
                    allowed = db.execute(
                        "SELECT 1 FROM sources WHERE username=? AND enabled=1",
                        (post["source"],),
                    ).fetchone()
                if not allowed:
                    continue
                try:
                    publication = Publication(post["title"], post["body"], post["url"])
                    decision = self.ollama.analyze(model, project, publication)
                except ModelError as exc:
                    if len(failures) < 3:
                        failures.append(f"{project.name}: {exc}")
                    if not isinstance(exc, InvalidDecision):
                        break
                    continue
                with transaction(self.database) as db:
                    db.execute("BEGIN IMMEDIATE")
                    changed = db.execute("SELECT * FROM projects WHERE id=?", (project_row["id"],)).fetchone()
                    if not changed or tuple(changed) != tuple(project_row):
                        break
                    db.execute(
                        "INSERT INTO decisions VALUES (?,?,?,?,?,?,?) "
                        "ON CONFLICT(project_id,post_id,model) DO NOTHING",
                        (project_row["id"], post["id"], model, decision.useful, decision.target,
                         decision.reason, decision.evidence),
                    )
                    checked += 1
        return [f"Оценок модели сохранено: {checked}.", *dict.fromkeys(failures)]
