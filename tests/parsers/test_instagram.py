"""
Tests for the Instagram parser (backed by the InstaFix mirror).

`requests.get` is replaced with a fake — no network access.
"""

import json
from unittest.mock import patch

import pytest
import requests

from core.domain.entity import Content, Link, Photo, Video
from core.exceptions import InvalidUrlError, ParseError
from parsers.instagram.parser import Parser as InstagramParser

POST_URL = "https://www.instagram.com/p/ABC123xyz/"
REEL_URL = "https://www.instagram.com/reels/ABC123xyz/"
SHARE_URL = "https://www.instagram.com/share/ABC123xyz/"

PAGE_HTML = (
    '<meta name="twitter:title" content="@some.user"/>'
    '<meta property="og:description" content="Caption &amp; tags"/>'
    '<meta property="og:image" content="https://eeinstagram.com/images/ABC123xyz/1"/>'
)


class FakeResponse:
    def __init__(self, text="", content_type="text/html", length=None, ok=True, url=""):
        self.text = text
        self.ok = ok
        self.url = url
        self.headers = {"Content-Type": content_type}
        if length is not None:
            self.headers["Content-Length"] = str(length)

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError("503")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def slide(kind: str) -> FakeResponse:
    return FakeResponse(content_type=f"{kind}/x", length=100)


EMPTY = FakeResponse(length=0)


def fake_get(slides: list[str], page: FakeResponse | None = None):
    """Page request gets `page`; slide N gets the Nth entry of `slides`, then an empty body."""
    page = page or FakeResponse(PAGE_HTML)

    def get(url, **kwargs):
        if "/videos/" not in url:
            return page
        index = int(url.rsplit("/", 1)[1])
        return slide(slides[index - 1]) if index <= len(slides) else EMPTY

    return get


@pytest.fixture
def parser():
    return InstagramParser()


def parse(parser, url, **fake):
    with patch("parsers.instagram.parser.requests.get", fake_get(**fake)):
        return parser.parse(url)


class TestSupports:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.instagram.com/p/ABC123/",
            "https://www.instagram.com/reels/ABC123/",
            "https://www.instagram.com/reel/ABC123/",
            "https://www.instagram.com/share/ABC123/",
            "https://instagram.com/p/ABC123/?img_index=1",
            "https://www.instagram.com/p/DgXWda5x90L/?gwpx=NTc4&utm_source=ig_web_copy_link",
        ],
    )
    def test_supported(self, parser, url):
        assert parser.supports(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.instagram.com/some.user/",
            "https://example.com/p/ABC123/",
        ],
    )
    def test_unsupported(self, parser, url):
        assert not parser.supports(url)


def test_rejects_unsupported_url(parser):
    with pytest.raises(InvalidUrlError):
        parser.parse("https://example.com/p/ABC123/")


class TestContent:
    def test_photo_post(self, parser):
        content = parse(parser, POST_URL, slides=["image"])
        assert isinstance(content, Content)
        assert content.backlink == Link(POST_URL)
        assert content.text == "Caption & tags"
        assert content.author == Link("https://www.instagram.com/some.user/", "some.user")
        assert content.media == [Photo(resource_url="https://eeinstagram.com/images/ABC123xyz/1")]

    def test_reel(self, parser):
        content = parse(parser, REEL_URL, slides=["video"])
        assert content.media == [
            Video(
                resource_url="https://eeinstagram.com/videos/ABC123xyz/1",
                mime_type="video/mp4",
                thumbnail_url="https://eeinstagram.com/images/ABC123xyz/1",
            )
        ]

    def test_mixed_carousel_keeps_order_and_types(self, parser):
        content = parse(parser, POST_URL, slides=["video", "image", "video"])
        assert [type(m) for m in content.media] == [Video, Photo, Video]

    def test_tracking_query_is_ignored(self, parser):
        url = POST_URL + "?gwpx=NTc4&utm_source=ig_web_copy_link"
        content = parse(parser, url, slides=["image"])
        assert content.backlink == Link(url)

    def test_missing_caption_and_author_are_none(self, parser):
        page = FakeResponse('<meta property="og:image" content="x"/>')
        content = parse(parser, POST_URL, slides=["image"], page=page)
        assert content.text is None
        assert content.author is None

    def test_slides_are_capped(self, parser):
        content = parse(parser, POST_URL, slides=["image"] * 25)
        assert len(content.media) == 20


def embed_page(post: dict) -> FakeResponse:
    """Builds an embed page: the post is a JSON string inside a script, escaped twice."""
    inner = json.dumps({"gql_data": {"shortcode_media": post}})
    return FakeResponse(f"<script>x({json.dumps(inner)})</script>")


VIDEO_POST = {
    "is_video": True,
    "video_url": "https://cdn.test/v.mp4",
    "display_url": "https://cdn.test/t.jpg",
    "owner": {"username": "some.user"},
    "edge_media_to_caption": {"edges": [{"node": {"text": "Embed caption"}}]},
    "edge_media_to_comment": {"count": 1800},
    "edge_liked_by": {"count": 181000},
}


def get_with_dead_mirror(embed: FakeResponse):
    """The mirror does not know the post; the embed page answers with `embed`."""

    def get(url, **kwargs):
        if "/embed/" in url:
            return embed
        if "/videos/" in url:
            return FakeResponse(ok=False)
        return FakeResponse('<meta property="og:description" content="Post not found"/>')

    return get


class TestEmbedFallback:
    def parse(self, parser, embed):
        with patch("parsers.instagram.parser.requests.get", get_with_dead_mirror(embed)):
            return parser.parse(REEL_URL)

    def test_video(self, parser):
        content = self.parse(parser, embed_page(VIDEO_POST))
        assert content.text == "Embed caption"
        assert content.author == Link("https://www.instagram.com/some.user/", "some.user")
        assert content.metrics == ["💬 2K", "❤️ 181K"]
        assert content.media == [
            Video(
                resource_url="https://cdn.test/v.mp4",
                mime_type="video/mp4",
                thumbnail_url="https://cdn.test/t.jpg",
            )
        ]

    def test_carousel(self, parser):
        photo = {"display_url": "https://cdn.test/p.jpg"}
        post = {
            "owner": {"username": "some.user"},
            "edge_sidecar_to_children": {"edges": [{"node": VIDEO_POST}, {"node": photo}]},
        }
        content = self.parse(parser, embed_page(post))
        assert [type(m) for m in content.media] == [Video, Photo]
        assert content.text is None
        assert content.metrics is None

    def parse_embed(self, parser, embed):
        with patch("parsers.instagram.parser.requests.get", return_value=embed):
            return parser._from_embed(REEL_URL, "ABC123xyz")

    def test_hidden_video_is_not_a_photo(self, parser):
        post = {**VIDEO_POST, "video_url": None}
        with pytest.raises(ParseError, match="no video file"):
            self.parse_embed(parser, embed_page(post))

    def test_hidden_video_gives_cover_when_nothing_else_works(self, parser):
        content = self.parse(parser, embed_page({**VIDEO_POST, "video_url": None}))
        assert content.text == "Embed caption"
        assert content.media == [Photo(resource_url="https://cdn.test/t.jpg")]

    def test_hidden_video_falls_back_to_redirect(self, parser):
        video = slide("video")
        video.url = "https://cdn.test/m"

        def get(url, **kwargs):
            if "kkinstagram.com" in url:
                return video
            return get_with_dead_mirror(embed_page({**VIDEO_POST, "video_url": None}))(
                url, **kwargs
            )

        with patch("parsers.instagram.parser.requests.get", get):
            content = parser.parse(REEL_URL)
        assert content.media == [Video(resource_url="https://cdn.test/m", mime_type="video/mp4")]

    def test_page_without_data(self, parser):
        with pytest.raises(ParseError, match="not found"):
            self.parse_embed(parser, FakeResponse("<html></html>"))

    def test_unknown_data_format(self, parser):
        inner = json.dumps({"gql_data": {"other": 1}, "x": "shortcode_media"})
        with pytest.raises(ParseError, match="unknown format"):
            self.parse_embed(parser, FakeResponse(f"<script>x({json.dumps(inner)})</script>"))

    def test_embed_error(self, parser):
        with pytest.raises(ParseError, match="Failed to load"):
            self.parse_embed(parser, FakeResponse(ok=False))


class TestRedirectFallback:
    @staticmethod
    def get(media: FakeResponse):
        """The mirror and the embed page fail; the redirect host answers with `media`."""

        def get(url, **kwargs):
            if "kkinstagram.com" in url:
                return media
            return get_with_dead_mirror(FakeResponse("<html></html>"))(url, **kwargs)

        return get

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            ("video", Video(resource_url="https://cdn.test/m", mime_type="video/mp4")),
            ("image", Photo(resource_url="https://cdn.test/m")),
        ],
    )
    def test_media(self, parser, kind, expected):
        media = slide(kind)
        media.url = "https://cdn.test/m"
        with patch("parsers.instagram.parser.requests.get", self.get(media)):
            content = parser.parse(REEL_URL)
        assert content.media == [expected]
        assert content.text is None
        assert content.author is None

    def test_html_answer_is_not_media(self, parser):
        with patch("parsers.instagram.parser.requests.get", self.get(FakeResponse("<html/>"))):
            with pytest.raises(ParseError, match="not found"):
                parser.parse(REEL_URL)


class TestPoolFallback:
    @staticmethod
    def get(pool_pages: list[FakeResponse]):
        """Every earlier source fails; the pool answers with the next page of `pool_pages`."""
        pages = iter(pool_pages)

        def get(url, **kwargs):
            if "zzinstagram.com" in url:
                return next(pages)
            if "cdn.test" in url:
                return slide("video")
            if "kkinstagram.com" in url:
                return FakeResponse("<html/>")
            return get_with_dead_mirror(FakeResponse("<html></html>"))(url, **kwargs)

        return get

    def test_retries_until_a_backend_gives_video(self, parser):
        video = FakeResponse('<meta property="og:video" content="https://cdn.test/v.mp4"/>')
        pages = [FakeResponse("<html/>"), video]
        with patch("parsers.instagram.parser.requests.get", self.get(pages)):
            content = parser.parse(REEL_URL)
        assert content.media == [
            Video(resource_url="https://cdn.test/v.mp4", mime_type="video/mp4")
        ]

    def test_skips_a_file_that_is_not_video(self, parser):
        page = FakeResponse('<meta property="og:video" content="https://cdn.test/v.mp4"/>')

        def get(url, **kwargs):
            if "cdn.test" in url:
                return FakeResponse("<html/>")
            return TestPoolFallback.get([page] * 3)(url, **kwargs)

        with patch("parsers.instagram.parser.requests.get", get):
            with pytest.raises(ParseError, match="not found"):
                parser.parse(REEL_URL)

    def test_gives_up_after_three_attempts(self, parser):
        pages = [FakeResponse("<html/>")] * 3
        with patch("parsers.instagram.parser.requests.get", self.get(pages)):
            with pytest.raises(ParseError, match="not found"):
                parser.parse(REEL_URL)


class TestShareLink:
    def test_resolves_to_post(self, parser):
        share = FakeResponse(url="https://www.instagram.com/reel/ABC123xyz/?igsh=1")

        def get(url, **kwargs):
            if "/share/" in url:
                return share
            return fake_get(slides=["video"])(url, **kwargs)

        with patch("parsers.instagram.parser.requests.get", get):
            content = parser.parse(SHARE_URL)
        assert content.backlink == Link(SHARE_URL)
        assert len(content.media) == 1

    def test_not_a_post(self, parser):
        share = FakeResponse(url="https://www.instagram.com/accounts/login/")
        with patch("parsers.instagram.parser.requests.get", return_value=share):
            with pytest.raises(ParseError, match="does not lead to a post"):
                parser.parse(SHARE_URL)


class TestFailures:
    def test_every_source_fails(self, parser):
        with pytest.raises(ParseError, match="Failed to load"):
            parse(parser, POST_URL, slides=["image"], page=FakeResponse(ok=False))

    def test_page_without_image(self, parser):
        page = FakeResponse('<meta property="og:description" content="x"/>')
        with pytest.raises(ParseError, match="not found"):
            parse(parser, POST_URL, slides=["image"], page=page)

    def test_no_slides_falls_back_to_embed(self, parser):
        with pytest.raises(ParseError, match="not found"):
            parse(parser, POST_URL, slides=[])

    def test_unknown_slide_type_stops_reading(self, parser):
        with pytest.raises(ParseError, match="not found"):
            parse(parser, POST_URL, slides=["text"])
