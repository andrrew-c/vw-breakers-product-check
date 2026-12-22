import json
from email import policy
from email.message import Message
from email.parser import BytesParser
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

import check_stock as checker


def page(message: str = checker.UNAVAILABLE_MESSAGE) -> str:
    return (
        f'<html><head><link rel="canonical" href="{checker.PRODUCT_URL}">'
        '</head><body><div class="product-detail-text-wrap">'
        f"<h2>{checker.PRODUCT_NAME}</h2>"
        '<script>{"availability": "InStock"}</script>'
        '<div class="button-shop-wraper"><p>P&amp;P Free UK</p>'
        f"{message}</div>"
        "</div></body></html>"
    )


class PageTests(unittest.TestCase):
    def test_warning_present_despite_instock_metadata(self) -> None:
        self.assertFalse(checker.message_is_absent(page()))

    def test_normalizes_case_whitespace_entities_and_inline_tags(self) -> None:
        message = checker.UNAVAILABLE_MESSAGE.upper().replace(" ", "\n&nbsp;")
        message = message.replace("IMMEDIATE", "<strong>IMMEDIATE</strong>")
        self.assertFalse(checker.message_is_absent(page(message)))

    def test_absence_ignores_warning_in_script_and_comments(self) -> None:
        html = page(
            f"<script>{checker.UNAVAILABLE_MESSAGE}</script>"
            f"<!-- {checker.UNAVAILABLE_MESSAGE} -->Add to basket"
        )
        self.assertTrue(checker.message_is_absent(html))

    def test_rejects_error_wrong_product_and_incomplete_pages(self) -> None:
        for html in (
            "<html><body>Temporarily unavailable</body></html>",
            page().replace(checker.PRODUCT_URL, "https://example.com/"),
            page().replace(checker.PRODUCT_NAME, "A different product"),
            page().replace("button-shop-wraper", "unknown-layout"),
            page()[:page().index(checker.UNAVAILABLE_MESSAGE)],
            page().replace("</html>", ""),
        ):
            with self.subTest(html=html), self.assertRaises(ValueError):
                checker.message_is_absent(html)


class CheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "config.json"
        self.state = Path(self.temp.name) / "state.json"
        self.config.write_text(json.dumps({
            "from": "sender@example.com",
            "recipients": ["one@example.com", "two@example.com"],
        }))

    def run_check(self) -> None:
        checker.check(self.config, self.state)

    @patch.object(checker, "send_email")
    @patch.object(checker, "fetch_page")
    def test_transition_deduplication_and_rearming(self, fetch, send) -> None:
        fetch.return_value = page()
        self.run_check()
        send.assert_not_called()
        fetch.return_value = page("Buy now")
        self.run_check()
        self.run_check()
        self.assertEqual(send.call_count, 2)
        fetch.return_value = page()
        self.run_check()
        fetch.return_value = page("Buy now")
        self.run_check()
        self.assertEqual(send.call_count, 4)

    @patch.object(checker, "send_email")
    @patch.object(checker, "fetch_page", return_value=page("Buy now"))
    def test_partial_mail_failure_only_retries_failed_recipient(
        self, fetch, send
    ) -> None:
        send.side_effect = [None, subprocess.CalledProcessError(1, "msmtp")]
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_check()
        self.assertEqual(checker.read_state(self.state), ["one@example.com"])
        send.reset_mock(side_effect=True)
        self.run_check()
        send.assert_called_once_with("sender@example.com", "two@example.com")

    @patch.object(checker, "send_email")
    @patch.object(checker, "fetch_page")
    def test_fetch_and_page_errors_preserve_state_and_do_not_email(
        self, fetch, send
    ) -> None:
        checker.write_state(self.state, ["one@example.com"])
        original = self.state.read_bytes()
        for error in (URLError("timeout"), None):
            fetch.side_effect = error
            fetch.return_value = "<html>error</html>"
            with self.subTest(error=error):
                with self.assertRaises((URLError, ValueError)):
                    self.run_check()
            self.assertEqual(self.state.read_bytes(), original)
        send.assert_not_called()

    @patch.object(checker, "send_email")
    @patch.object(checker, "fetch_page")
    def test_corrupt_state_is_not_treated_as_first_run(
        self, fetch, send
    ) -> None:
        for contents in ("{", '{"notified_recipients": "invalid"}'):
            self.state.write_text(contents)
            with self.assertRaises(ValueError):
                self.run_check()
        fetch.assert_not_called()
        send.assert_not_called()

    def test_invalid_recipient_and_header_injection_rejected(self) -> None:
        for recipient in (
            "", "no-address", "a@example.com\nBcc:b@example.com"
        ):
            self.config.write_text(json.dumps({
                "from": "sender@example.com", "recipients": [recipient],
            }))
            with self.subTest(recipient=recipient):
                with self.assertRaises(ValueError):
                    checker.load_config(self.config)


class MailTests(unittest.TestCase):
    @patch.object(checker.subprocess, "run")
    def test_plain_text_email_includes_link_and_has_no_attachment(
        self, run
    ) -> None:
        checker.send_email("sender@example.com", "one@example.com")
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["msmtp", "--from=sender@example.com", "-t"])
        self.assertTrue(kwargs["check"])
        self.assertEqual(kwargs["timeout"], 30)
        message = BytesParser(policy=policy.default).parsebytes(
            kwargs["input"]
        )
        self.assertEqual(message["To"], "one@example.com")
        self.assertEqual(message.get_content_type(), "text/plain")
        self.assertFalse(message.is_multipart())
        self.assertIn(checker.PRODUCT_URL, message.get_content())
        self.assertEqual(list(message.iter_attachments()), [])


class FetchTests(unittest.TestCase):
    @patch.object(checker, "urlopen")
    def test_rejects_bad_status_redirect_non_html_and_oversized_body(
        self, urlopen
    ) -> None:
        response = urlopen.return_value.__enter__.return_value
        for status, url, content_type, body in (
            (503, checker.PRODUCT_URL, "text/html", b"error"),
            (200, "https://www.vwbreakers.co.uk/", "text/html", b"home"),
            (200, checker.PRODUCT_URL, "application/json", b"{}"),
            (
                200, checker.PRODUCT_URL, "text/html",
                b"x" * (checker.MAX_PAGE_BYTES + 1),
            ),
        ):
            response.status = status
            response.geturl.return_value = url
            response.headers = Message()
            response.headers["Content-Type"] = content_type
            response.read.return_value = body
            with self.subTest(
                status=status, url=url, content_type=content_type
            ):
                with self.assertRaises(ValueError):
                    checker.fetch_page()


class CommandTests(unittest.TestCase):
    @patch.object(checker, "check")
    @patch.object(checker, "send_email")
    @patch.object(checker, "fetch_page", return_value=page())
    def test_dry_run_needs_no_config_and_does_not_notify_or_write(
        self, fetch, send, check
    ) -> None:
        with patch("sys.argv", ["check_stock.py", "--dry-run"]):
            self.assertEqual(checker.main(), 0)
        fetch.assert_called_once_with()
        send.assert_not_called()
        check.assert_not_called()

    @patch.object(checker, "check", side_effect=URLError("request failed"))
    def test_error_returns_nonzero_and_is_logged(self, check) -> None:
        with patch("sys.argv", ["check_stock.py"]):
            with self.assertLogs(checker.LOG, level="ERROR"):
                self.assertEqual(checker.main(), 1)

    @patch.object(checker, "check")
    @patch.object(checker, "fetch_page")
    @patch.object(checker, "send_email")
    @patch.object(
        checker, "load_config",
        return_value=("sender@example.com", ["one@example.com"]),
    )
    def test_test_email_does_not_fetch_or_change_stock_state(
        self, config, send, fetch, check
    ) -> None:
        with patch("sys.argv", ["check_stock.py", "--test-email"]):
            self.assertEqual(checker.main(), 0)
        send.assert_called_once_with(
            "sender@example.com", "one@example.com", test=True
        )
        fetch.assert_not_called()
        check.assert_not_called()


if __name__ == "__main__":
    unittest.main()
