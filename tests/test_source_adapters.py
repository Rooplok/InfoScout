import pytest

from infoscout.models import Publication, SourcePost
from infoscout.web_sources import WebSourceError, normalize_web_source, parse_feed, parse_releases


def test_parses_rss_atom_and_releases() -> None:
    rss = parse_feed(b"""<rss><channel><item><title>A &amp; B</title><link>/post</link>
        <description><![CDATA[<p>First entry</p>]]></description>
        <pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>""", "https://example.org/feed")
    atom = parse_feed(b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <title>Atom entry</title><link rel="alternate" href="https://example.org/atom"/>
        <summary>Text.</summary><updated>2026-12-01T10:00:00Z</updated></entry></feed>""", "https://example.org/feed")
    releases = parse_releases(b"""[{"name":"Release","body":"Changes",
        "html_url":"https://github.com/example/project/releases/tag/v1","published_at":"2026-12-01T10:00:00Z"},
        {"draft":true,"tag_name":"v2"}]""")
    assert rss == [SourcePost("2026-12-01T10:00:00+00:00",
                              Publication("A & B", "First entry", "https://example.org/post"))]
    assert atom[0].publication.title == "Atom entry"
    assert [item.publication.title for item in releases] == ["Release"]
    assert normalize_web_source("github", "https://github.com/Some/Repo/releases") == "some/repo"


def test_feed_keeps_only_the_first_fifty_valid_items() -> None:
    entries = "".join(f"<item><title>Post {index}</title><link>/post/{index}</link></item>" for index in range(60))
    feed = f"<rss><channel><item><title>No link</title></item>{entries}</channel></rss>".encode()
    posts = parse_feed(feed, "https://example.org/feed")
    assert len(posts) == 50
    assert posts[-1].publication.title == "Post 49"


def test_rejects_unsupported_feed_input() -> None:
    with pytest.raises(WebSourceError):
        parse_feed(b'<!DOCTYPE feed [<!ENTITY secret SYSTEM "file:///test">]><rss/>', "https://example.org/")
    with pytest.raises(WebSourceError):
        normalize_web_source("rss", "http://example.org/feed.xml")
    with pytest.raises(WebSourceError):
        normalize_web_source("github", "https://example.org/owner/repo")
