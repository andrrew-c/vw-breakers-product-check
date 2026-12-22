#!/usr/bin/env python3
"""Watch the VWBreakers badge listing and send plain-text mail with msmtp."""

import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import subprocess
import tempfile
from email.message import EmailMessage
from email.utils import parseaddr
from html.parser import HTMLParser
from urllib.error import URLError
from urllib.request import Request, urlopen


PRODUCT_URL = (
    "https://www.vwbreakers.co.uk/store/"
    "Audi-Tt-MK1-1998-2006-Rear-Badge-5V-18T/10153703/"
)
PRODUCT_NAME = "Audi Tt MK1 1998-2006 Rear Badge 5V 1.8T"
UNAVAILABLE_MESSAGE = (
    "This item is not in immediate stock but we could have one in the yard. "
    "Please email below"
)
APP_NAME = "vw-breakers-product-check"
MAX_PAGE_BYTES = 2_000_000
LOG = logging.getLogger(APP_NAME)


def normalize(text: str) -> str:
    return " ".join(text.split()).casefold()


class ProductPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.div_depth = 0
        self.product_depth = 0
        self.shop_depth = 0
        self.product_count = 0
        self.shop_count = 0
        self.ignored = 0
        self.canonical = ""
        self.html_closed = False
        self.text: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if tag in {"script", "style", "template"}:
            self.ignored += 1
        if self.ignored:
            return
        attributes = dict(attrs)
        if tag == "link" and attributes.get("rel") == "canonical":
            self.canonical = attributes.get("href") or ""
        if tag == "div":
            self.div_depth += 1
            classes = (attributes.get("class") or "").split()
            if "product-detail-text-wrap" in classes:
                self.product_count += 1
                self.product_depth = self.div_depth
            if self.product_depth and "button-shop-wraper" in classes:
                self.shop_count += 1
                self.shop_depth = self.div_depth

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "template"} and self.ignored:
            self.ignored -= 1
            return
        if self.ignored:
            return
        if tag == "div":
            if self.div_depth == self.product_depth:
                self.product_depth = 0
            if self.div_depth == self.shop_depth:
                self.shop_depth = 0
            self.div_depth -= 1
        if tag == "html":
            self.html_closed = True

    def handle_data(self, data: str) -> None:
        if self.product_depth and not self.ignored:
            self.text.append(data)


def message_is_absent(html: str) -> bool:
    page = ProductPage()
    page.feed(html)
    page.close()
    text = normalize(" ".join(page.text))
    if (
        page.canonical.rstrip("/") != PRODUCT_URL.rstrip("/")
        or page.product_count != 1
        or page.shop_count != 1
        or page.product_depth
        or page.shop_depth
        or page.div_depth != 0
        or not page.html_closed
        or normalize(PRODUCT_NAME) not in text
    ):
        raise ValueError(
            "Unrecognised or incomplete product page; refusing to notify"
        )
    return normalize(UNAVAILABLE_MESSAGE) not in text


def fetch_page() -> str:
    request = Request(
        PRODUCT_URL,
        headers={"User-Agent": f"{APP_NAME}/1.0", "Cache-Control": "no-cache"},
    )
    with urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise ValueError(f"Unexpected HTTP status: {response.status}")
        if response.geturl().rstrip("/") != PRODUCT_URL.rstrip("/"):
            raise ValueError("Product request redirected to a different page")
        if response.headers.get_content_type() != "text/html":
            raise ValueError("Product response is not HTML")
        body = response.read(MAX_PAGE_BYTES + 1)
        if len(body) > MAX_PAGE_BYTES:
            raise ValueError("Product response exceeds the page size limit")
        return body.decode(response.headers.get_content_charset() or "utf-8")


def valid_address(value: object) -> bool:
    return (
        isinstance(value, str)
        and not any(character.isspace() for character in value)
        and value.count("@") == 1
        and not value.startswith(("@", "-"))
        and not value.endswith("@")
        and parseaddr(value) == ("", value)
    )


def load_config(path: Path) -> tuple[str, list[str]]:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("Config must be a JSON object")
    sender = config.get("from")
    recipients = config.get("recipients")
    if not valid_address(sender):
        raise ValueError("Config 'from' must be a bare email address")
    if (
        not isinstance(recipients, list)
        or not recipients
        or not all(valid_address(address) for address in recipients)
    ):
        raise ValueError(
            "Config 'recipients' must be a non-empty list of email addresses"
        )
    return str(sender), list(dict.fromkeys(recipients))


def send_email(sender: str, recipient: str, *, test: bool = False) -> None:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = (
        "VWBreakers stock checker: test email"
        if test
        else "VWBreakers: Audi TT badge stock message changed"
    )
    message.set_content(
        (
            "This is a test of the VWBreakers stock checker. "
            "No stock change is implied."
            if test
            else (
                "The following message is no longer displayed "
                "on the product page:\n\n"
                f'"{UNAVAILABLE_MESSAGE}"\n\n'
                "This may indicate a stock change, "
                "but does not guarantee availability. "
                "Please check the listing."
            )
        )
        + f"\n\n{PRODUCT_NAME}\n{PRODUCT_URL}\n"
    )
    subprocess.run(
        ["msmtp", f"--from={sender}", "-t"],
        input=message.as_bytes(),
        check=True,
        timeout=30,
    )


def read_state(path: Path) -> list[str]:
    if not path.exists():
        return []
    state = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(state, dict)
        or not isinstance(state.get("notified_recipients"), list)
        or not all(
            valid_address(item) for item in state["notified_recipients"]
        )
    ):
        raise ValueError(
            "Invalid state file; refusing to risk duplicate notifications"
        )
    return state["notified_recipients"]


def write_state(path: Path, notified: list[str]) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            json.dump({"notified_recipients": notified}, handle)
            handle.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def check(config_path: Path, state_path: Path) -> None:
    sender, recipients = load_config(config_path)
    state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with state_path.with_name(state_path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        notified = read_state(state_path)
        if not message_is_absent(fetch_page()):
            write_state(state_path, [])
            LOG.info("Not in immediate stock; notifications re-armed")
            return
        for recipient in recipients:
            if recipient not in notified:
                send_email(sender, recipient)
                notified.append(recipient)
                # Preserve successes if sending to a later recipient fails.
                write_state(state_path, notified)
                LOG.info("Notification accepted by msmtp")
        LOG.info("Stock message absent; notifications complete")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(
            os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
        )
        / APP_NAME / "config.json",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path(
            os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")
        )
        / APP_NAME / "state.json",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Check only; no config or state needed",
    )
    mode.add_argument(
        "--test-email",
        action="store_true",
        help="Send test mail without checking stock",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s: %(message)s"
    )
    try:
        if args.dry_run:
            absent = message_is_absent(fetch_page())
            LOG.info(
                "Stock message %s; no email sent or state changed",
                "absent" if absent else "present",
            )
        elif args.test_email:
            sender, recipients = load_config(args.config)
            for recipient in recipients:
                send_email(sender, recipient, test=True)
            LOG.info("Test mail accepted by msmtp for all recipients")
        else:
            check(args.config, args.state_file)
    except (
        OSError, ValueError, URLError, subprocess.SubprocessError
    ) as error:
        LOG.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
