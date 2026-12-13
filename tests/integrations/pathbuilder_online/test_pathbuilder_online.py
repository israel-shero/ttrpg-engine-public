"""Tests for Pathbuilder online share retrieval (INT-03)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

from ttrpg_engine.integrations.pathbuilder_online import (
    PathbuilderOnlineClient,
    ShareConfig,
    ShareResult,
    ShareStatus,
)


class TestShareConfig(unittest.TestCase):
    def test_default_config(self) -> None:
        config = ShareConfig()
        self.assertTrue(config.base_url.startswith("https://"))
        self.assertEqual(config.timeout_seconds, 30)

    def test_config_requires_https(self) -> None:
        with self.assertRaises(ValueError):
            ShareConfig(base_url="http://pathbuilder2e.com")

    def test_config_validates_timeout(self) -> None:
        with self.assertRaises(ValueError):
            ShareConfig(timeout_seconds=0)
        with self.assertRaises(ValueError):
            ShareConfig(timeout_seconds=301)

    def test_config_validates_retries(self) -> None:
        with self.assertRaises(ValueError):
            ShareConfig(max_retries=0)
        with self.assertRaises(ValueError):
            ShareConfig(max_retries=6)

    def test_config_validates_size(self) -> None:
        with self.assertRaises(ValueError):
            ShareConfig(max_size_bytes=0)


class TestShareResult(unittest.TestCase):
    def test_success_result(self) -> None:
        result = ShareResult(
            share_id="abc123",
            status=ShareStatus.SUCCESS,
            data={"character": "test"},
        )
        self.assertTrue(result.is_success)
        self.assertFalse(result.is_retryable)

    def test_result_requires_share_id(self) -> None:
        with self.assertRaises(ValueError):
            ShareResult(
                share_id="",
                status=ShareStatus.SUCCESS,
                data={},
            )

    def test_success_requires_data(self) -> None:
        with self.assertRaises(ValueError):
            ShareResult(
                share_id="abc123",
                status=ShareStatus.SUCCESS,
                data=None,
            )

    def test_retryable_statuses(self) -> None:
        for status in (ShareStatus.NETWORK_ERROR, ShareStatus.RATE_LIMITED):
            result = ShareResult(share_id="test", status=status, retryable=True)
            self.assertTrue(result.is_retryable)

        for status in (ShareStatus.SUCCESS, ShareStatus.EXPIRED, ShareStatus.NOT_FOUND):
            result = ShareResult(share_id="test", status=status, data={})
            self.assertFalse(result.is_retryable)


class TestPathbuilderOnlineClient(unittest.TestCase):
    def setUp(self) -> None:
        self.config = ShareConfig(max_retries=1, timeout_seconds=1)
        self.client = PathbuilderOnlineClient(self.config)

    def test_retrieve_empty_share_id(self) -> None:
        result = self.client.retrieve("")
        self.assertEqual(result.status, ShareStatus.NOT_FOUND)
        self.assertIn("required", result.error or "")

    def test_retrieve_whitespace_share_id(self) -> None:
        result = self.client.retrieve("   ")
        self.assertEqual(result.status, ShareStatus.NOT_FOUND)

    @patch("urllib.request.urlopen")
    def test_retrieve_success(self, mock_urlopen: MagicMock) -> None:
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"character": {"name": "Hero"}}'
        mock_response.__enter__ = lambda self: self
        mock_response.__exit__ = lambda self, *args: None
        mock_urlopen.return_value = mock_response

        result = self.client.retrieve("abc123")
        self.assertEqual(result.status, ShareStatus.SUCCESS)
        self.assertIsNotNone(result.data)
        self.assertEqual(result.data["character"]["name"], "Hero")
        self.assertIsNotNone(result.checksum)

    @patch("urllib.request.urlopen")
    def test_retrieve_not_found(self, mock_urlopen: MagicMock) -> None:
        import urllib.error
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://pathbuilder2e.com/share/abc123.json",
            404,
            "Not Found",
            {},
            None,
        )

        result = self.client.retrieve("abc123")
        self.assertEqual(result.status, ShareStatus.NOT_FOUND)
        self.assertIn("not found", result.error or "")

    @patch("urllib.request.urlopen")
    def test_retrieve_rate_limited(self, mock_urlopen: MagicMock) -> None:
        import urllib.error
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://pathbuilder2e.com/share/abc123.json",
            429,
            "Too Many Requests",
            {"Retry-After": "1"},
            None,
        )

        result = self.client.retrieve("abc123")
        self.assertEqual(result.status, ShareStatus.RATE_LIMITED)

    @patch("urllib.request.urlopen")
    def test_retrieve_network_error(self, mock_urlopen: MagicMock) -> None:
        import urllib.error
        mock_urlopen.side_effect = urllib.error.URLError("Connection refused")

        result = self.client.retrieve("abc123")
        self.assertEqual(result.status, ShareStatus.NETWORK_ERROR)
        self.assertTrue(result.is_retryable)

    @patch("urllib.request.urlopen")
    def test_retrieve_parse_error(self, mock_urlopen: MagicMock) -> None:
        mock_response = MagicMock()
        mock_response.read.return_value = b"not valid json"
        mock_response.__enter__ = lambda self: self
        mock_response.__exit__ = lambda self, *args: None
        mock_urlopen.return_value = mock_response

        result = self.client.retrieve("abc123")
        self.assertEqual(result.status, ShareStatus.PARSE_ERROR)

    @patch("urllib.request.urlopen")
    def test_retrieve_oversized_response(self, mock_urlopen: MagicMock) -> None:
        config = ShareConfig(max_retries=1, max_size_bytes=1024)
        client = PathbuilderOnlineClient(config)

        mock_response = MagicMock()
        mock_response.read.return_value = b"x" * 2000
        mock_response.__enter__ = lambda self: self
        mock_response.__exit__ = lambda self, *args: None
        mock_urlopen.return_value = mock_response

        result = client.retrieve("abc123")
        self.assertEqual(result.status, ShareStatus.UNSUPPORTED_FORMAT)

    @patch("urllib.request.urlopen")
    def test_retrieve_caches_result(self, mock_urlopen: MagicMock) -> None:
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"test": true}'
        mock_response.__enter__ = lambda self: self
        mock_response.__exit__ = lambda self, *args: None
        mock_urlopen.return_value = mock_response

        result1 = self.client.retrieve("abc123")
        result2 = self.client.retrieve("abc123")

        self.assertEqual(result1, result2)
        # Should only call urlopen once due to caching
        self.assertEqual(mock_urlopen.call_count, 1)

    def test_clear_cache(self) -> None:
        # Manually populate cache
        self.client._cache["test"] = ShareResult(
            share_id="test",
            status=ShareStatus.SUCCESS,
            data={},
        )
        self.assertIsNotNone(self.client.get_cached("test"))

        self.client.clear_cache()
        self.assertIsNone(self.client.get_cached("test"))

    def test_get_cached_returns_none(self) -> None:
        self.assertIsNone(self.client.get_cached("nonexistent"))


class TestPathbuilderOnlineIntegration(unittest.TestCase):
    """Integration tests for online retrieval workflow."""

    @patch("urllib.request.urlopen")
    def test_full_retrieval_workflow(self, mock_urlopen: MagicMock) -> None:
        """Complete workflow: retrieve, validate, cache."""
        config = ShareConfig(max_retries=2)
        client = PathbuilderOnlineClient(config)

        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "character": {
                "name": "Test Hero",
                "level": 5,
                "class": "Fighter",
            }
        }).encode()
        mock_response.__enter__ = lambda self: self
        mock_response.__exit__ = lambda self, *args: None
        mock_urlopen.return_value = mock_response

        result = client.retrieve("share-001")
        self.assertTrue(result.is_success)
        self.assertEqual(result.data["character"]["name"], "Test Hero")

        # Second call uses cache
        cached = client.get_cached("share-001")
        self.assertIsNotNone(cached)
        self.assertEqual(cached.checksum, result.checksum)

    @patch("urllib.request.urlopen")
    def test_fallback_on_error(self, mock_urlopen: MagicMock) -> None:
        """When online fails, user can fall back to file export."""
        import urllib.error
        mock_urlopen.side_effect = urllib.error.URLError("Service unavailable")

        client = PathbuilderOnlineClient(ShareConfig(max_retries=1))
        result = client.retrieve("share-001")

        self.assertFalse(result.is_success)
        self.assertTrue(result.is_retryable)
        # Caller should fall back to file export


if __name__ == "__main__":
    unittest.main()