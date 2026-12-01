# Verify the wake HTTP transport boundary without network access.
# Covers timeout, redirect refusal and unchanged ensure stamps using stdlib mocks.
import unittest
import urllib.request
from dataclasses import replace
from unittest.mock import MagicMock, patch

from rbox import config, ensure, wake


class WakeTransportTests(unittest.TestCase):
    def test_post_uses_ten_second_timeout_without_reading_response(self) -> None:
        request = urllib.request.Request("https://example.com/hooks/box-a", method="POST")
        response = MagicMock(status=204)
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response
        with patch.object(urllib.request, "build_opener", return_value=opener) as build:
            self.assertEqual(wake.post(request), 204)
        opener.open.assert_called_once_with(request, timeout=10)
        response.read.assert_not_called()
        self.assertIsInstance(build.call_args.args[0], urllib.request.HTTPRedirectHandler)

    def test_redirect_handler_does_not_forward_authorization(self) -> None:
        request = urllib.request.Request("https://example.com/hooks/box-a", method="POST",
                                         headers={"Authorization": "Bearer synthetic-token"})
        handler = wake._NoRedirect()
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                self.assertIsNone(handler.redirect_request(
                    request, None, code, "redirect", {}, "https://example.com/hooks/box-b"))

    def test_wake_configuration_does_not_change_ensure_stamp(self) -> None:
        box = config.Box(config.BoxName("box-a"))
        configured = replace(box, wake=wake.Wake("https://example.com/hooks/box-a",
                                                "synthetic-token"))
        self.assertEqual(ensure.components(box), ensure.components(configured))
        self.assertEqual(ensure.stamp(box), ensure.stamp(configured))
