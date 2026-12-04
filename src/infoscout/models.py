from dataclasses import dataclass


@dataclass(frozen=True)
class Project:
    name: str
    goals: tuple[str, ...]
    tasks: tuple[str, ...]
    technologies: tuple[str, ...]


@dataclass(frozen=True)
class Publication:
    title: str
    text: str
    url: str


@dataclass(frozen=True)
class SourcePost:
    published: str
    publication: Publication
