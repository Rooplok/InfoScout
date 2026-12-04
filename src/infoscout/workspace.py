import json
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .models import Project, SourcePost

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    interval_minutes INTEGER NOT NULL DEFAULT 0,
    next_run REAL,
    auto_analyze INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT 'qwen3.5:4b-q4_K_M',
    last_collection_status TEXT NOT NULL DEFAULT '',
    last_analysis_status TEXT NOT NULL DEFAULT ''
);
INSERT OR IGNORE INTO settings (id) VALUES (1);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
    goals TEXT NOT NULL, tasks TEXT NOT NULL, technologies TEXT NOT NULL,
    tracked INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL,
    published TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
    url TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    model TEXT NOT NULL, useful INTEGER NOT NULL, target TEXT NOT NULL,
    reason TEXT NOT NULL, evidence TEXT NOT NULL,
    PRIMARY KEY (project_id, post_id, model)
);
"""


def data_directory() -> Path:
    configured = os.environ.get("INFOSCOUT_DATA_DIR")
    if configured:
        return Path(configured).expanduser()
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) / "InfoScout") if local else (Path.home() / ".local/share/infoscout")


@contextmanager
def transaction(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        with connection:
            yield connection
    finally:
        connection.close()


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with transaction(path) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(_SCHEMA)


def project_from_row(row: sqlite3.Row) -> Project:
    return Project(
        row["name"], tuple(json.loads(row["goals"])), tuple(json.loads(row["tasks"])),
        tuple(json.loads(row["technologies"])),
    )


def save_posts(db: sqlite3.Connection, source: str, posts: Iterable[SourcePost]) -> int:
    return db.executemany(
        "INSERT INTO posts (source,published,title,body,url) VALUES (?,?,?,?,?) ON CONFLICT(url) DO NOTHING",
        ((source, post.published, post.publication.title, post.publication.text, post.publication.url)
         for post in posts),
    ).rowcount


def save_project(db: sqlite3.Connection, project: Project, project_id: int | None) -> None:
    values = (
        project.name, json.dumps(project.goals), json.dumps(project.tasks),
        json.dumps(project.technologies),
    )
    if project_id is None:
        db.execute("INSERT INTO projects (name, goals, tasks, technologies) VALUES (?, ?, ?, ?)", values)
    else:
        db.execute(
            "UPDATE projects SET name=?, goals=?, tasks=?, technologies=? WHERE id=?",
            (*values, project_id),
        )
        db.execute("DELETE FROM decisions WHERE project_id=?", (project_id,))
