import html
import json
import logging
import re

import requests

from core import (
    Content,
    InvalidUrlError,
    Link,
    ParseError,
    Photo,
    Video,
)
from core import (
    Parser as BaseParser,
)

# InstaFix mirror. It answers only link-preview bots, so requests send a bot User-Agent.
_PAGE_URL = "https://eeinstagram.com/p/{code}/"
_IMAGE_URL = "https://eeinstagram.com/images/{code}/{index}"
_SLIDE_URL = "https://eeinstagram.com/videos/{code}/{index}"
_EMBED_URL = "https://www.instagram.com/p/{code}/embed/captioned/"
# Last resort: answers a preview bot with a redirect to the media file, no caption or author.
_REDIRECT_URL = "https://kkinstagram.com/p/{code}/"
# Last resort too: a pool of InstaFix backends, each call may hit another one. Some of them
# put the video file in og:video.
_POOL_URL = "https://zzinstagram.com/reel/{code}/"
_POOL_ATTEMPTS = 3
_PREVIEW_USER_AGENT = "TelegramBot (like TwitterBot)"
# Instagram allows up to 20 slides in a post.
_MAX_SLIDES = 20


class Parser(BaseParser):
    """Instagram parser: the InstaFix mirror first, the Instagram embed page as a fallback."""

    URL_REGEX = re.compile(r"^https?://(?:www\.)?instagram\.com/(p|reels?|share)/[\w-]+/?.*")
    POST_CODE_REGEX = re.compile(
        r"^https?://(?:www\.)?instagram\.com/(?:p|reels?)/(?P<code>[\w-]+)"
    )
    # The embed page holds the post as a JSON string inside a script.
    EMBED_DATA_REGEX = re.compile(r'"((?:[^"\\]|\\.)*shortcode_media(?:[^"\\]|\\.)*)"')
    META_REGEX = re.compile(
        r'<meta\s+(?:name|property)="(?P<key>[^"]+)"\s+content="(?P<value>[^"]*)"', re.DOTALL
    )

    def __init__(self, timeout: int = 30):
        self.timeout = timeout
        self.headers = {"User-Agent": _PREVIEW_USER_AGENT}

    def supports(self, url: str) -> bool:
        return bool(self.URL_REGEX.match(url))

    def parse(self, url: str) -> Content:
        if not self.URL_REGEX.match(url):
            raise InvalidUrlError()

        code = self._post_code(url)
        try:
            return self._from_mirror(url, code)
        except ParseError as e:
            logging.debug("instagram mirror failed for %s: %s", code, e)

        try:
            return self._from_embed(url, code)
        except ParseError as e:
            logging.debug("instagram embed failed for %s: %s", code, e)

        try:
            return self._from_redirect(url, code)
        except ParseError as e:
            logging.debug("instagram redirect failed for %s: %s", code, e)

        try:
            return self._from_pool(url, code)
        except ParseError as e:
            logging.debug("instagram pool failed for %s: %s", code, e)

        return self._from_embed(url, code, cover_for_hidden_video=True)

    def _from_pool(self, url: str, code: str) -> Content:
        for _ in range(_POOL_ATTEMPTS):
            try:
                page = requests.get(
                    _POOL_URL.format(code=code), headers=self.headers, timeout=self.timeout
                )
            except requests.RequestException as e:
                logging.debug("instagram pool failed for %s: %s", code, e)
                continue
            meta = {
                m["key"]: html.unescape(m["value"]) for m in self.META_REGEX.finditer(page.text)
            }
            if "og:video" in meta and self._is_video_file(meta["og:video"]):
                return Content(
                    backlink=Link(url),
                    media=[Video(resource_url=meta["og:video"], mime_type="video/mp4")],
                )
        raise ParseError("Instagram post not found")

    def _is_video_file(self, file_url: str) -> bool:
        """Some backends give a URL that redirects in a loop or answers with a page."""
        try:
            with requests.get(
                file_url, headers=self.headers, timeout=self.timeout, stream=True
            ) as response:
                return response.ok and response.headers.get("Content-Type", "").startswith("video/")
        except requests.RequestException:
            return False

    def _from_redirect(self, url: str, code: str) -> Content:
        try:
            with requests.get(
                _REDIRECT_URL.format(code=code),
                headers=self.headers,
                timeout=self.timeout,
                stream=True,
            ) as response:
                media_url = response.url
                content_type = response.headers.get("Content-Type", "")
                ok = response.ok
        except requests.RequestException as e:
            raise ParseError(f"Failed to load Instagram media: {e}") from e

        if ok and content_type.startswith("video/"):
            media = Video(resource_url=media_url, mime_type="video/mp4")
        elif ok and content_type.startswith("image/"):
            media = Photo(resource_url=media_url)
        else:
            raise ParseError("Instagram post not found")
        return Content(backlink=Link(url), media=[media])

    def _from_mirror(self, url: str, code: str) -> Content:
        meta = self._page_meta(code)
        username = meta.get("twitter:title", "").lstrip("@") or None
        return Content(
            backlink=Link(url),
            text=meta.get("og:description") or None,
            author=self._author(username),
            media=self._slides(code),
        )

    def _from_embed(self, url: str, code: str, cover_for_hidden_video: bool = False) -> Content:
        try:
            page = requests.get(
                _EMBED_URL.format(code=code), headers=self.headers, timeout=self.timeout
            )
            page.raise_for_status()
        except requests.RequestException as e:
            raise ParseError(f"Failed to load Instagram embed: {e}") from e

        match = self.EMBED_DATA_REGEX.search(page.text)
        if not match:
            raise ParseError("Instagram post not found")
        try:
            data = json.loads(json.loads(f'"{match[1]}"'))["gql_data"]
            post = data.get("shortcode_media") or data["xdt_shortcode_media"]
        except (ValueError, KeyError) as e:
            raise ParseError("Instagram embed data has an unknown format") from e

        items = [edge["node"] for edge in post.get("edge_sidecar_to_children", {}).get("edges", [])]
        media = [self._embed_item(item, cover_for_hidden_video) for item in items or [post]]
        caption = post.get("edge_media_to_caption", {}).get("edges") or [{}]
        return Content(
            backlink=Link(url),
            text=caption[0].get("node", {}).get("text") or None,
            author=self._author(post.get("owner", {}).get("username")),
            metrics=self._metrics(post),
            media=media,
        )

    @staticmethod
    def _embed_item(item: dict, cover_for_hidden_video: bool) -> Photo | Video:
        """Instagram hides the file of some videos. Without the flag that is an error, so the
        cover does not pass for a photo; with it, the cover is the best the post can give."""
        if item.get("is_video"):
            if item.get("video_url"):
                return Video(
                    resource_url=item["video_url"],
                    mime_type="video/mp4",
                    thumbnail_url=item.get("display_url"),
                )
            if not cover_for_hidden_video:
                raise ParseError("Instagram embed data has no video file")
        return Photo(resource_url=item["display_url"])

    @classmethod
    def _metrics(cls, post: dict) -> list[str] | None:
        metrics = []
        comments = post.get("edge_media_to_comment", {}).get("count")
        likes = post.get("edge_liked_by", {}).get("count")
        if comments is not None:
            metrics.append(f"💬 {cls.format_counter(comments)}")
        if likes is not None:
            metrics.append(f"❤️ {cls.format_counter(likes)}")
        return metrics or None

    @staticmethod
    def _author(username: str | None) -> Link | None:
        if not username:
            return None
        return Link(f"https://www.instagram.com/{username}/", username)

    def _post_code(self, url: str) -> str:
        match = self.POST_CODE_REGEX.match(url)
        if not match:
            match = self._resolve_share_link(url)
        return match["code"]

    def _resolve_share_link(self, url: str) -> re.Match:
        """Share links redirect to the post URL, which carries the code."""
        try:
            with requests.get(url, headers=self.headers, timeout=self.timeout, stream=True) as r:
                final_url = r.url
        except requests.RequestException as e:
            raise ParseError(f"Failed to resolve Instagram share link: {e}") from e
        match = self.POST_CODE_REGEX.match(final_url)
        if not match:
            raise ParseError("Instagram share link does not lead to a post")
        return match

    def _page_meta(self, code: str) -> dict[str, str]:
        try:
            page = requests.get(
                _PAGE_URL.format(code=code), headers=self.headers, timeout=self.timeout
            )
            page.raise_for_status()
        except requests.RequestException as e:
            raise ParseError(f"Failed to load Instagram post: {e}") from e

        meta = {m["key"]: html.unescape(m["value"]) for m in self.META_REGEX.finditer(page.text)}
        if "og:image" not in meta:
            raise ParseError("Instagram post not found")
        return meta

    def _slides(self, code: str) -> list[Photo | Video]:
        """Slides are numbered from 1; the mirror answers an empty body past the last slide."""
        media = []
        for index in range(1, _MAX_SLIDES + 1):
            slide_url = _SLIDE_URL.format(code=code, index=index)
            try:
                with requests.get(
                    slide_url, headers=self.headers, timeout=self.timeout, stream=True
                ) as response:
                    content_type = response.headers.get("Content-Type", "")
                    is_empty = response.headers.get("Content-Length") == "0"
                    if not response.ok or is_empty:
                        break
            except requests.RequestException as e:
                logging.debug("instagram slide %s of %s failed: %s", index, code, e)
                break

            # The mirror serves the picture for photo slides, so the type tells them apart.
            if content_type.startswith("video/"):
                media.append(
                    Video(
                        resource_url=slide_url,
                        mime_type="video/mp4",
                        thumbnail_url=_IMAGE_URL.format(code=code, index=index),
                    )
                )
            elif content_type.startswith("image/"):
                media.append(Photo(resource_url=_IMAGE_URL.format(code=code, index=index)))
            else:
                break

        if not media:
            raise ParseError("Instagram post has no media")
        return media

    @staticmethod
    def format_counter(number: int) -> str:
        if number >= 1_000_000:
            return f"{number / 1_000_000:.0f}M"
        if number >= 1_000:
            return f"{number / 1_000:.0f}K"
        return str(number)
