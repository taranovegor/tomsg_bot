"""
Tests for parser timeouts: every requests.get / requests.post in every parser
must pass timeout=self.timeout (from the constructor, not hardcoded) so that
a hanging external server cannot occupy a thread pool slot indefinitely, and
so the timeout is configurable from a single env var.
"""

import json
import pathlib
from unittest.mock import MagicMock, patch

import pytest
import responses as responses_lib

_FIXTURES = pathlib.Path(__file__).parent.parent / "fixtures"


def _assert_timeout_in_call(mock_requests_fn, expected_timeout: int, call_index: int = 0):
    c = mock_requests_fn.call_args_list[call_index]
    assert "timeout" in c.kwargs, (
        f"requests call #{call_index} has no timeout= kwarg.\nFull call: {c}"
    )
    assert c.kwargs["timeout"] == expected_timeout, (
        f"Expected timeout={expected_timeout}, got {c.kwargs['timeout']}"
    )


class TestTwitterTimeout:
    @responses_lib.activate
    def test_requests_get_uses_constructor_timeout(self):
        """timeout= in requests.get must come from self.timeout, not hardcoded."""
        responses_lib.add(
            responses_lib.GET,
            "https://api.vxtwitter.com/status/123",
            json={
                "user_screen_name": "user",
                "user_name": "User",
                "text": "hello",
                "replies": 0,
                "retweets": 0,
                "likes": 0,
                "date": "Thu Jan 01 00:00:00 +0000 2015",
                "media_extended": [],
            },
        )
        import requests as _requests

        from parsers.twitter.parser import Parser

        with patch("parsers.twitter.parser.requests.get", wraps=_requests.get) as mock_get:
            Parser("test-agent", timeout=99).parse("https://x.com/user/status/123")

        _assert_timeout_in_call(mock_get, expected_timeout=99)

    def test_default_timeout_is_thirty(self):
        from parsers.twitter.parser import Parser

        assert Parser("agent").timeout == 30


class TestInstagramTimeout:
    def test_requests_use_constructor_timeout(self):
        from parsers.instagram.parser import Parser

        def get(url, **kwargs):
            response = MagicMock(text='<meta property="og:image" content="x"/>')
            response.__enter__.return_value = response
            # One image slide, then an empty body.
            is_first_slide = url.endswith("/1")
            response.headers = {"Content-Type": "image/jpeg" if is_first_slide else "text/html"}
            response.ok = is_first_slide or "/p/" in url
            return response

        with patch("parsers.instagram.parser.requests.get", side_effect=get) as mock_get:
            Parser(timeout=99).parse("https://www.instagram.com/p/ABC/")

        for index in range(len(mock_get.call_args_list)):
            _assert_timeout_in_call(mock_get, expected_timeout=99, call_index=index)

    def test_default_timeout_is_thirty(self):
        from parsers.instagram.parser import Parser

        assert Parser().timeout == 30


class TestCmttTimeout:
    @responses_lib.activate
    def test_requests_get_uses_constructor_timeout(self):
        fixture = json.loads((_FIXTURES / "cmtt" / "comment_text_only.json").read_text())
        responses_lib.add(
            responses_lib.GET,
            "https://api.dtf.ru/v2.5/comments?commentId=49646537",
            json=fixture,
        )
        import requests as _requests

        from parsers.cmtt.parser import Parser

        with patch("parsers.cmtt.parser.requests.get", wraps=_requests.get) as mock_get:
            Parser("test-agent", timeout=99).parse("https://dtf.ru/life/x?comment=49646537")

        _assert_timeout_in_call(mock_get, expected_timeout=99)

    def test_default_timeout_is_thirty(self):
        from parsers.cmtt.parser import Parser

        assert Parser("agent").timeout == 30


def _get_all_parser_keys():
    import parsers
    from bootstrap import keys

    return sorted(keys.PARSER_TEMPLATE.format(name) for name in parsers.registry.get_factories())


class TestContainerPassesTimeout:
    ALL_PARSER_KEYS = _get_all_parser_keys()

    @pytest.mark.parametrize("key", ALL_PARSER_KEYS)
    def test_each_parser_receives_timeout_from_config(self, stub_config, key):
        """Every parser registered in the container must expose timeout=42 when
        config.parser_http_timeout=42. A missing timeout attribute or wrong value
        means the parser ignores PARSER_HTTP_TIMEOUT."""
        from bootstrap.container import load_container

        stub_config.parser_http_timeout = 42
        container = load_container(stub_config)

        parser = container.get(key)
        assert hasattr(parser, "timeout"), (
            f"{key}: parser has no timeout attribute — constructor param missing"
        )
        assert parser.timeout == 42, (
            f"{key}: expected timeout=42, got {parser.timeout!r} — "
            f"container factory not passing parser_http_timeout"
        )
