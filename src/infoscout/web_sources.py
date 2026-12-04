import http.client
import ipaddress
import json
import re
import socket
import ssl
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from itertools import islice
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlsplit, urlunsplit

from .models import Publication, SourcePost

_LIMIT = 2 * 1024 * 1024


class WebSourceError(RuntimeError):
    """A public feed or repository could not be collected."""


def _url(value: str, *, secure: bool = True) -> str:
    if any(ord(char) < 33 or ord(char) == 127 for char in value) or "\\" in value:
        raise WebSourceError("Проверьте адрес источника.")
    try:
        parts = urlsplit(value)
        if parts.scheme not in (("https",) if secure else ("http", "https")):
            raise ValueError
        if not parts.hostname or parts.username is not None or parts.password is not None:
            raise ValueError
        if secure and parts.port not in (None, 443):
            raise ValueError
        return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))
    except ValueError as exc:
        raise WebSourceError("Укажите общедоступный HTTPS-адрес источника.") from exc


def normalize_web_source(kind: str, value: str) -> str:
    value = value.strip()
    if kind == "rss":
        return _url(value)
    if kind != "github":
        raise WebSourceError("Неизвестный тип источника.")
    if "://" in value:
        address = urlsplit(_url(value))
        if address.netloc.lower() != "github.com":
            raise WebSourceError("Укажите репозиторий на github.com.")
        value = address.path.strip("/").removesuffix("/releases")
    owner, _, repo = value.lower().partition("/")
    repo = repo.removesuffix(".git")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}", owner) or not re.fullmatch(r"[a-z0-9_.-]{1,100}", repo):
        raise WebSourceError("Укажите GitHub-репозиторий в формате owner/repository.")
    if repo in {".", ".."}:
        raise WebSourceError("Проверьте имя репозитория.")
    return f"{owner}/{repo}"


def _fetch(url: str, accept: str) -> tuple[bytes, str]:
    context = ssl.create_default_context()
    for _ in range(5):
        url = _url(url)
        parts = urlsplit(url)
        host = parts.hostname
        assert host is not None
        try:
            candidates = list(dict.fromkeys(
                str(item[4][0]) for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            ))
            addresses = [ipaddress.ip_address(ip) for ip in candidates]
            if not addresses or any(
                not address.is_global or address.is_multicast or address.is_reserved
                for address in addresses
            ):
                raise WebSourceError("Разрешены только общедоступные адреса источников.")
            if not parts.path.isascii() or not parts.query.isascii():
                raise WebSourceError("Адрес источника должен быть в URL-кодировке.")
            connection = http.client.HTTPSConnection(host, timeout=8, context=context)
            try:
                # Connect to the checked address, then verify TLS for the original hostname.
                for ip in candidates[:4]:
                    try:
                        with socket.create_connection((ip, 443), timeout=5) as raw:
                            connection.sock = context.wrap_socket(raw, server_hostname=host)
                        break
                    except OSError:
                        continue
                if connection.sock is None:
                    raise WebSourceError("Источник недоступен.")
                path = urlunsplit(("", "", parts.path or "/", parts.query, ""))
                connection.request("GET", path, headers={"Accept": accept, "User-Agent": "InfoScout/0.1"})
                with connection.getresponse() as response:
                    if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                        url = urljoin(url, response.getheader("Location") or "")
                        continue
                    if response.status != 200:
                        raise WebSourceError(f"Источник ответил HTTP {response.status}.")
                    data = response.read(_LIMIT + 1)
                    if len(data) > _LIMIT:
                        raise WebSourceError("Ответ источника превышает 2 МБ.")
                    return data, url
            finally:
                connection.close()
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise WebSourceError("Не удалось прочитать источник по HTTPS.") from exc
    raise WebSourceError("Слишком много перенаправлений у источника.")


def _date(value: str) -> str:
    value = value.strip()
    if value:
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            try:
                result = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                result = datetime.now(timezone.utc)
    else:
        result = datetime.now(timezone.utc)
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc).isoformat()


def _text(value: str) -> str:
    from html import unescape

    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]*>", " ", value))).strip()


def parse_feed(data: bytes, base_url: str) -> list[SourcePost]:
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", data.replace(b"\x00", b""), re.IGNORECASE):
        raise WebSourceError("Этот XML-канал использует неподдерживаемые объявления.")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError) as exc:
        raise WebSourceError("Ответ источника не является RSS или Atom.") from exc
    if root.tag.rsplit("}", 1)[-1].lower() not in {"rss", "feed", "rdf"}:
        raise WebSourceError("Ответ источника не является RSS или Atom.")
    return list(islice(_feed_entries(root, base_url), 50))


def _feed_entries(root: ET.Element, base_url: str) -> Iterator[SourcePost]:
    for entry in root.iter():
        if entry.tag.rsplit("}", 1)[-1] not in {"item", "entry"}:
            continue
        fields: dict[str, str] = {}
        link = ""
        for field in entry:
            tag = field.tag.rsplit("}", 1)[-1]
            if tag == "link" and field.get("rel", "alternate") == "alternate":
                link = (field.get("href") or field.text or "").strip()
            elif tag != "link":
                fields[tag] = "".join(field.itertext())
        if not link:
            link = fields.get("guid", "")
            if not link.startswith(("http://", "https://")):
                continue
        xml_base = "{http://www.w3.org/XML/1998/namespace}base"
        origin = urljoin(urljoin(base_url, root.get(xml_base, "")), entry.get(xml_base, ""))
        try:
            url = _url(urljoin(origin, link), secure=False)
        except WebSourceError:
            continue
        title = _text(fields.get("title", "")) or PurePosixPath(urlsplit(url).path).name or "Публикация"
        body = _text(fields.get("encoded") or fields.get("content") or fields.get("description") or fields.get("summary", ""))
        date = fields.get("published") or fields.get("pubDate") or fields.get("updated") or fields.get("date", "")
        yield SourcePost(_date(date), Publication(title[:300], body[:20000] or title, url))


def parse_releases(data: bytes) -> list[SourcePost]:
    try:
        parsed = json.loads(data)
    except (UnicodeError, ValueError) as exc:
        raise WebSourceError("GitHub вернул некорректный JSON.") from exc
    if not isinstance(parsed, list):
        raise WebSourceError("GitHub не вернул список релизов.")
    records: list[SourcePost] = []
    for entry in parsed:
        if not isinstance(entry, dict) or entry.get("draft"):
            continue
        title = entry.get("name") or entry.get("tag_name")
        body, link, date = (entry.get(field) for field in ("body", "html_url", "published_at"))
        if not isinstance(title, str) or not isinstance(link, str):
            continue
        try:
            url = _url(link)
        except WebSourceError:
            continue
        if urlsplit(url).netloc.lower() != "github.com":
            continue
        records.append(SourcePost(
            _date(date if isinstance(date, str) else ""),
            Publication(title[:300], body[:20000] if isinstance(body, str) and body.strip() else title, url),
        ))
    return records


def collect_web_source(kind: str, address: str) -> list[SourcePost]:
    address = normalize_web_source(kind, address)
    if kind == "rss":
        data, base = _fetch(address, "application/rss+xml, application/atom+xml, application/xml, text/xml")
        return parse_feed(data, base)
    data, _ = _fetch(f"https://api.github.com/repos/{address}/releases?per_page=30", "application/vnd.github+json")
    return parse_releases(data)
