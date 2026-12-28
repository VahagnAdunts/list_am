#!/usr/bin/env python3
"""Detect new list.am listing IDs and notify before persisting them.

The script is split into small pieces:

* Fetchers download the page (curl_cffi, urllib, curl, headless browser).
* Parsers extract listings from the HTML.
* Storages read/write the known-IDs JSON (local file or GitHub repo).
* Notifiers send messages (stdout or Telegram).
* `monitor()` glues everything together.

Most behaviour is configured via environment variables so the same script can
run locally and on a Render Cron Job. CLI flags override env vars.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable, Protocol, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen


DEFAULT_SELL_URL = "https://www.list.am/category/62/1?n=8&cmtype=0"
DEFAULT_RENT_URL = "https://www.list.am/category/56/1?n=8&cmtype=0"
# cmtype: 0 = owner listings, 1 = agency listings.
DEFAULT_SELL_AGENCY_URL = "https://www.list.am/category/60/1?n=8&cmtype=1&crc=1"
ROOT = Path(__file__).resolve().parent
DEFAULT_LOCAL_IDS_FILE = ROOT / "listam_listings.json"
DEFAULT_RENT_IDS_FILE = ROOT / "listam_category_56_ids.json"
DEFAULT_SELL_AGENCY_IDS_FILE = ROOT / "listam_category_60_agency_ids.json"

# Limits for the one-time crawl that records every existing listing.
SNAPSHOT_MAX_PAGES = 300
SNAPSHOT_PAGE_DELAY = 2.0
SNAPSHOT_ATTEMPTS = 3

DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "hy-AM,hy;q=0.9,en-US;q=0.8,en;q=0.7",
}

BROWSER_CANDIDATES: tuple[str, ...] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)

FETCHER_AUTO = "auto"
FETCHER_CURL_CFFI = "curl_cffi"
FETCHER_URLLIB = "urllib"
FETCHER_CURL = "curl"
FETCHER_BROWSER = "browser"
FETCHER_CHOICES = (
    FETCHER_AUTO,
    FETCHER_CURL_CFFI,
    FETCHER_URLLIB,
    FETCHER_CURL,
    FETCHER_BROWSER,
)

STORAGE_LOCAL = "local"
STORAGE_GITHUB = "github"
STORAGE_CHOICES = (STORAGE_LOCAL, STORAGE_GITHUB)

NOTIFIER_STDOUT = "stdout"
NOTIFIER_TELEGRAM = "telegram"
NOTIFIER_CHOICES = (NOTIFIER_STDOUT, NOTIFIER_TELEGRAM)


# ---------------------------------------------------------------------------
# Models + parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Listing:
    id: str
    url: str
    title: str
    category: str = ""


@dataclass(frozen=True)
class MonitoredCategory:
    label: str
    url: str
    ids_path: Path
    # On cold start, record the listings of every page instead of only the
    # first, so an old listing that is bumped to page 1 is not seen as new.
    snapshot_all_pages: bool = False
    # Overrides Config.max_new_per_run when set (0 disables the cap).
    max_new_per_run: int | None = None


class _ListingParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._current_href: str | None = None
        self._current_text: list[str] = []
        self._listings_by_id: dict[str, Listing] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return

        href = dict(attrs).get("href")
        if listing_id_from_href(href) is None:
            return

        self._current_href = href
        self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            self._current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or self._current_href is None:
            return

        listing_id = listing_id_from_href(self._current_href)
        if listing_id and listing_id not in self._listings_by_id:
            title = " ".join("".join(self._current_text).split())
            self._listings_by_id[listing_id] = Listing(
                id=listing_id,
                url=urljoin(self.base_url, self._current_href),
                title=title,
            )

        self._current_href = None
        self._current_text = []

    @property
    def listings(self) -> list[Listing]:
        return list(self._listings_by_id.values())


def listing_id_from_href(href: str | None) -> str | None:
    if not href:
        return None

    marker = "/item/"
    if marker not in href:
        return None

    listing_id = href.split(marker, 1)[1].split("?", 1)[0].split("#", 1)[0].strip("/")
    return listing_id if listing_id.isdigit() else None


def parse_listings(content: str, base_url: str) -> list[Listing]:
    parser = _ListingParser(base_url)
    parser.feed(content)
    return parser.listings


# ---------------------------------------------------------------------------
# Fetchers
# ---------------------------------------------------------------------------


def fetch_html(
    url: str,
    fetcher: str,
    browser_binary: str | None,
    proxy_url: str | None = None,
) -> str:
    fetchers: Sequence[str]
    if fetcher == FETCHER_AUTO:
        fetchers = (FETCHER_CURL_CFFI, FETCHER_URLLIB, FETCHER_CURL, FETCHER_BROWSER)
    else:
        fetchers = (fetcher,)

    errors: list[str] = []
    for name in fetchers:
        try:
            if name == FETCHER_CURL_CFFI:
                return _fetch_with_curl_cffi(url, proxy_url)
            if name == FETCHER_URLLIB:
                return _fetch_with_urllib(url, proxy_url)
            if name == FETCHER_CURL:
                return _fetch_with_curl(url, proxy_url)
            if name == FETCHER_BROWSER:
                return _fetch_with_browser(url, browser_binary, proxy_url)
            raise ValueError(f"Unknown fetcher: {name}")
        except Exception as error:  # noqa: BLE001 - capture and continue
            errors.append(f"{name}: {error}")

    joined = "; ".join(errors)
    raise RuntimeError(f"Failed to fetch {url}: {joined}")


def _fetch_with_curl_cffi(url: str, proxy_url: str | None) -> str:
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError as error:
        raise RuntimeError(
            "curl_cffi is not installed. Install with: pip install curl_cffi"
        ) from error

    kwargs: dict[str, object] = {"impersonate": "chrome", "timeout": 30}
    if proxy_url:
        kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}

    response = cffi_requests.get(url, **kwargs)
    response.raise_for_status()
    return response.text


def _fetch_with_urllib(url: str, proxy_url: str | None) -> str:
    request = Request(url, headers=DEFAULT_HEADERS)
    try:
        if proxy_url:
            opener = build_opener(ProxyHandler({"http": proxy_url, "https": proxy_url}))
            with opener.open(request, timeout=30) as response:
                return response.read().decode("utf-8", errors="replace")
        with urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8", errors="replace")
    except (HTTPError, URLError, TimeoutError) as error:
        raise RuntimeError(str(error)) from error


def _fetch_with_curl(url: str, proxy_url: str | None) -> str:
    curl_path = shutil.which("curl")
    if curl_path is None:
        raise RuntimeError("curl is not available on PATH")

    command = [
        curl_path,
        "--fail",
        "--location",
        "--compressed",
        "--silent",
        "--show-error",
    ]
    if proxy_url:
        command.extend(["--proxy", proxy_url])
    for name, value in DEFAULT_HEADERS.items():
        command.extend(["--header", f"{name}: {value}"])
    command.append(url)

    result = subprocess.run(command, capture_output=True, check=False, text=True, timeout=30)
    if result.returncode != 0:
        message = result.stderr.strip() or f"curl exited with {result.returncode}"
        raise RuntimeError(message)

    return result.stdout


def _resolve_browser_binary(browser_binary: str | None) -> str:
    if browser_binary:
        if not Path(browser_binary).is_file():
            raise RuntimeError(f"Browser binary not found: {browser_binary}")
        return browser_binary

    on_path = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
    if on_path:
        return on_path

    for candidate in BROWSER_CANDIDATES:
        if Path(candidate).is_file():
            return candidate

    raise RuntimeError(
        "No Chromium-based browser found. Install Google Chrome or pass --browser-binary."
    )


def _fetch_with_browser(url: str, browser_binary: str | None, proxy_url: str | None) -> str:
    binary = _resolve_browser_binary(browser_binary)

    command = [
        binary,
        "--headless",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--virtual-time-budget=15000",
        f"--user-agent={DEFAULT_HEADERS['User-Agent']}",
    ]
    if proxy_url:
        command.append(f"--proxy-server={proxy_url}")
    command.extend(["--dump-dom", url])

    result = subprocess.run(command, capture_output=True, check=False, text=True, timeout=90)
    if result.returncode != 0 or not result.stdout.strip():
        message = result.stderr.strip() or f"browser exited with {result.returncode}"
        raise RuntimeError(message)

    return result.stdout


# ---------------------------------------------------------------------------
# Storage backends
# ---------------------------------------------------------------------------


class Storage(Protocol):
    def describe(self) -> str: ...

    def read(self) -> list[str]: ...

    def write(self, ids: Iterable[str], message: str) -> None: ...


class LocalStorage:
    def __init__(self, path: Path) -> None:
        self.path = path

    def describe(self) -> str:
        return f"local file {self.path}"

    def read(self) -> list[str]:
        if not self.path.exists():
            return []

        with self.path.open("r", encoding="utf-8") as file:
            data = json.load(file)

        if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
            raise ValueError(f"{self.path} must contain a JSON array of string IDs")

        return data

    def write(self, ids: Iterable[str], message: str) -> None:
        unique_ids = list(dict.fromkeys(ids))
        self.path.parent.mkdir(parents=True, exist_ok=True)

        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=self.path.parent,
            delete=False,
        ) as file:
            json.dump(unique_ids, file, ensure_ascii=False, indent=2)
            file.write("\n")
            temp_path = Path(file.name)

        temp_path.replace(self.path)


class GitHubStorage:
    """Read and write the IDs JSON in a GitHub repository.

    Uses the Contents API (https://docs.github.com/en/rest/repos/contents).
    """

    def __init__(self, repo: str, path: str, token: str, branch: str = "main") -> None:
        if "/" not in repo:
            raise ValueError("GitHub repo must be in the form 'owner/name'")

        self.repo = repo
        self.path = path.lstrip("/")
        self.token = token
        self.branch = branch
        self._sha: str | None = None

    def describe(self) -> str:
        return f"github {self.repo}@{self.branch}:{self.path}"

    @property
    def _api_url(self) -> str:
        return f"https://api.github.com/repos/{self.repo}/contents/{self.path}"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "listam-monitor",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def read(self) -> list[str]:
        url = f"{self._api_url}?ref={self.branch}"
        request = Request(url, headers=self._headers())

        try:
            with urlopen(request, timeout=30) as response:
                payload = json.loads(response.read())
        except HTTPError as error:
            if error.code == 404:
                self._sha = None
                return []
            raise RuntimeError(f"GitHub read failed: {error}") from error
        except URLError as error:
            raise RuntimeError(f"GitHub read failed: {error}") from error

        self._sha = payload.get("sha")
        encoded_content: str = payload.get("content", "")
        raw_content = base64.b64decode(encoded_content).decode("utf-8") if encoded_content else "[]"
        data = json.loads(raw_content) if raw_content.strip() else []

        if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
            raise ValueError(f"{self.repo}:{self.path} must contain a JSON array of string IDs")

        return data

    def write(self, ids: Iterable[str], message: str) -> None:
        unique_ids = list(dict.fromkeys(ids))
        content = json.dumps(unique_ids, ensure_ascii=False, indent=2) + "\n"
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")

        body: dict[str, object] = {
            "message": message,
            "content": encoded,
            "branch": self.branch,
        }
        if self._sha is not None:
            body["sha"] = self._sha

        request = Request(
            self._api_url,
            method="PUT",
            data=json.dumps(body).encode("utf-8"),
            headers={**self._headers(), "Content-Type": "application/json"},
        )

        try:
            with urlopen(request, timeout=30) as response:
                payload = json.loads(response.read())
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace") if error.fp else ""
            raise RuntimeError(f"GitHub write failed ({error.code}): {detail}") from error
        except URLError as error:
            raise RuntimeError(f"GitHub write failed: {error}") from error

        self._sha = payload.get("content", {}).get("sha")


# ---------------------------------------------------------------------------
# Notifiers
# ---------------------------------------------------------------------------


class Notifier(Protocol):
    def __call__(self, listings: list[Listing]) -> list[Listing]: ...


def stdout_notifier(listings: list[Listing]) -> list[Listing]:
    print(f"Found {len(listings)} new listing(s):")
    for listing in listings:
        title = f" - {listing.title}" if listing.title else ""
        prefix = f"{listing.category}: " if listing.category else ""
        print(f"{prefix}{listing.id}: {listing.url}{title}")
    return list(listings)


class TelegramRateLimited(Exception):
    """Raised when Telegram responds with HTTP 429."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"rate limited, retry after {retry_after}s")
        self.retry_after = retry_after


@dataclass
class TelegramNotifier:
    bot_token: str
    chat_id: str
    timeout: float = 20.0

    def __call__(self, listings: list[Listing]) -> list[Listing]:
        sent: list[Listing] = []
        for listing in listings:
            for attempt in range(3):
                try:
                    self._send(self._format(listing))
                    sent.append(listing)
                    time.sleep(1.1)  # stay under Telegram's per-chat rate limit
                    break
                except TelegramRateLimited as error:
                    wait = min(error.retry_after, 30) + 1
                    print(
                        f"Telegram rate-limited (attempt {attempt + 1}/3); "
                        f"waiting {wait}s before retrying {listing.id}...",
                        file=sys.stderr,
                    )
                    time.sleep(wait)
                except Exception as error:  # noqa: BLE001 - log + continue
                    print(
                        f"Telegram notify failed for {listing.id}: {error}",
                        file=sys.stderr,
                    )
                    break
        return sent

    @staticmethod
    def _format(listing: Listing) -> str:
        title = listing.title or f"Listing {listing.id}"
        if len(title) > 250:
            title = title[:247] + "..."
        category = html.escape(listing.category) if listing.category else "listing"
        return (
            f"<b>{category}</b>\n"
            "<b>New list.am listing</b>\n"
            f"{html.escape(title)}\n"
            f"{html.escape(listing.url)}"
        )

    def _send(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        body = json.dumps(
            {
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        request = Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
        )

        try:
            with urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read())
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace") if error.fp else ""
            if error.code == 429:
                retry_after = 5.0
                try:
                    retry_after = float(
                        json.loads(detail).get("parameters", {}).get("retry_after", 5)
                    )
                except Exception:  # noqa: BLE001 - fall back to default wait
                    pass
                raise TelegramRateLimited(retry_after) from error
            raise RuntimeError(f"Telegram error ({error.code}): {detail}") from error
        except URLError as error:
            raise RuntimeError(str(error)) from error

        if not payload.get("ok"):
            raise RuntimeError(f"Telegram error: {payload}")


# ---------------------------------------------------------------------------
# Config + CLI
# ---------------------------------------------------------------------------


DEFAULT_MAX_NEW_PER_RUN = 30
CATEGORY_ALL = "all"
CATEGORY_SELL = "sell"
CATEGORY_RENT = "rent"
CATEGORY_SELL_AGENCY = "sell-agency"
CATEGORY_CHOICES = (CATEGORY_ALL, CATEGORY_SELL, CATEGORY_RENT, CATEGORY_SELL_AGENCY)


@dataclass
class Config:
    categories: list[MonitoredCategory]
    fetcher: str
    browser_binary: str | None
    proxy_url: str | None
    storage: str
    local_ids_path: Path
    github_repo: str | None
    github_path: str
    github_branch: str
    github_token: str | None
    notifier: str
    telegram_bot_token: str | None
    telegram_chat_id: str | None
    html_file: Path | None
    dry_run: bool
    max_new_per_run: int


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Monitor list.am for new apartment listings.")
    parser.add_argument(
        "--category",
        choices=CATEGORY_CHOICES,
        default=env("LISTAM_CATEGORY", CATEGORY_ALL),
        help="Which configured category to monitor. Default monitors all of them.",
    )
    parser.add_argument("--sell-url", default=env("LISTAM_SELL_URL", DEFAULT_SELL_URL))
    parser.add_argument("--rent-url", default=env("LISTAM_RENT_URL", DEFAULT_RENT_URL))
    parser.add_argument(
        "--sell-agency-url",
        default=env("LISTAM_SELL_AGENCY_URL", DEFAULT_SELL_AGENCY_URL),
    )
    parser.add_argument(
        "--url",
        default=env("LISTAM_URL"),
        help="Legacy single-category URL override. Prefer --sell-url or --rent-url.",
    )
    parser.add_argument(
        "--fetcher",
        choices=FETCHER_CHOICES,
        default=env("LISTAM_FETCHER", FETCHER_AUTO),
    )
    parser.add_argument(
        "--browser-binary",
        default=env("LISTAM_BROWSER_BINARY"),
    )
    parser.add_argument(
        "--proxy-url",
        default=env("LISTAM_PROXY_URL"),
        help=(
            "HTTP(S) proxy URL used by every fetcher, e.g. "
            "http://user:pass@host:port. Useful when the host's own IP is "
            "blocked (e.g. list.am blocking cloud/datacenter IP ranges)."
        ),
    )
    parser.add_argument(
        "--storage",
        choices=STORAGE_CHOICES,
        default=env("LISTAM_STORAGE", STORAGE_LOCAL),
    )
    parser.add_argument(
        "--ids-file",
        type=Path,
        default=Path(env("LISTAM_IDS_PATH", str(DEFAULT_LOCAL_IDS_FILE))),
    )
    parser.add_argument(
        "--rent-ids-file",
        type=Path,
        default=Path(env("LISTAM_RENT_IDS_PATH", str(DEFAULT_RENT_IDS_FILE))),
    )
    parser.add_argument(
        "--sell-agency-ids-file",
        type=Path,
        default=Path(env("LISTAM_SELL_AGENCY_IDS_PATH", str(DEFAULT_SELL_AGENCY_IDS_FILE))),
    )
    parser.add_argument("--github-repo", default=env("GITHUB_REPO"))
    parser.add_argument("--github-path", default=env("GITHUB_PATH", "listam_listings.json"))
    parser.add_argument("--github-branch", default=env("GITHUB_BRANCH", "main"))
    parser.add_argument(
        "--notifier",
        choices=NOTIFIER_CHOICES,
        default=env("LISTAM_NOTIFIER", NOTIFIER_STDOUT),
    )
    parser.add_argument(
        "--max-new-per-run",
        type=int,
        default=int(env("LISTAM_MAX_NEW_PER_RUN", str(DEFAULT_MAX_NEW_PER_RUN))),
        help=(
            "Refuse to notify if more than this many listings look new. "
            "Set to 0 to disable the cap."
        ),
    )
    parser.add_argument("--html-file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    return parser


def load_config(args: argparse.Namespace) -> Config:
    categories = build_categories(args)
    return Config(
        categories=categories,
        fetcher=args.fetcher,
        browser_binary=args.browser_binary,
        proxy_url=args.proxy_url,
        storage=args.storage,
        local_ids_path=args.ids_file,
        github_repo=args.github_repo,
        github_path=args.github_path,
        github_branch=args.github_branch,
        github_token=env("GITHUB_TOKEN"),
        notifier=args.notifier,
        telegram_bot_token=env("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=env("TELEGRAM_CHAT_ID"),
        html_file=args.html_file,
        dry_run=args.dry_run,
        max_new_per_run=args.max_new_per_run,
    )


def build_categories(args: argparse.Namespace) -> list[MonitoredCategory]:
    sell_url = args.url or args.sell_url
    configured = {
        CATEGORY_SELL: MonitoredCategory(
            label=CATEGORY_SELL,
            url=sell_url,
            ids_path=args.ids_file,
        ),
        CATEGORY_RENT: MonitoredCategory(
            label=CATEGORY_RENT,
            url=args.rent_url,
            ids_path=args.rent_ids_file,
        ),
        CATEGORY_SELL_AGENCY: MonitoredCategory(
            label=CATEGORY_SELL_AGENCY,
            url=args.sell_agency_url,
            ids_path=args.sell_agency_ids_file,
            snapshot_all_pages=True,
            # Agencies post a lot, and hitting the cap would block this
            # category for good. The full snapshot already prevents a flood.
            max_new_per_run=0,
        ),
    }

    if args.category == CATEGORY_ALL:
        # Agencies go last so a failure there cannot hold up owner listings.
        return [
            configured[CATEGORY_SELL],
            configured[CATEGORY_RENT],
            configured[CATEGORY_SELL_AGENCY],
        ]
    return [configured[args.category]]


def build_storage(config: Config, ids_path: Path) -> Storage:
    if config.storage == STORAGE_LOCAL:
        return LocalStorage(ids_path)

    if config.storage == STORAGE_GITHUB:
        if not config.github_repo:
            raise RuntimeError("GitHub storage requires --github-repo or GITHUB_REPO")
        if not config.github_token:
            raise RuntimeError("GitHub storage requires GITHUB_TOKEN")
        github_path = repo_relative_path(ids_path)
        return GitHubStorage(
            repo=config.github_repo,
            path=github_path,
            token=config.github_token,
            branch=config.github_branch,
        )

    raise ValueError(f"Unknown storage: {config.storage}")


def repo_relative_path(path: Path) -> str:
    if not path.is_absolute():
        return str(path)
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return path.name


def build_notifier(config: Config) -> Notifier:
    if config.notifier == NOTIFIER_STDOUT:
        return stdout_notifier

    if config.notifier == NOTIFIER_TELEGRAM:
        if not config.telegram_bot_token or not config.telegram_chat_id:
            raise RuntimeError(
                "Telegram notifier requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
            )
        return TelegramNotifier(
            bot_token=config.telegram_bot_token,
            chat_id=config.telegram_chat_id,
        )

    raise ValueError(f"Unknown notifier: {config.notifier}")


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------


def monitor(config: Config) -> int:
    notifier = build_notifier(config)
    exit_code = 0

    for category in config.categories:
        category_exit_code = monitor_category(config, category, notifier)
        if category_exit_code != 0 and exit_code == 0:
            exit_code = category_exit_code

    return exit_code


def page_url(url: str, page: int) -> str:
    """Return `url` pointing at another page: /category/60/1 -> /category/60/2."""
    parts = urlsplit(url)
    segments = parts.path.strip("/").split("/")
    index = segments.index("category") + 2
    return urlunsplit(parts._replace(path="/" + "/".join([*segments[:index], str(page)])))


def crawl_remaining_ids(
    config: Config, category: MonitoredCategory, first_page_ids: list[str]
) -> list[str]:
    """Collect listing IDs from page 2 onwards, until a page adds nothing new.

    Raises if a page cannot be fetched, so that an incomplete snapshot is never
    saved (the listings it missed would later be reported as new).
    """
    ids = dict.fromkeys(first_page_ids)
    for page in range(2, SNAPSHOT_MAX_PAGES + 1):
        url = page_url(category.url, page)
        for attempt in range(1, SNAPSHOT_ATTEMPTS + 1):
            time.sleep(SNAPSHOT_PAGE_DELAY * attempt)
            try:
                content = fetch_html(
                    url,
                    fetcher=config.fetcher,
                    browser_binary=config.browser_binary,
                    proxy_url=config.proxy_url,
                )
                break
            except RuntimeError as error:
                if "HTTP Error 404" in str(error):  # past the last page
                    return list(ids)
                if attempt == SNAPSHOT_ATTEMPTS:
                    raise

        before = len(ids)
        ids.update(dict.fromkeys(item.id for item in parse_listings(content, url)))
        print(f"Snapshot page {page}: {len(ids) - before} more, {len(ids)} total", flush=True)
        if len(ids) == before:
            return list(ids)

    print(f"Snapshot stopped at the {SNAPSHOT_MAX_PAGES}-page limit.", file=sys.stderr)
    return list(ids)


def monitor_category(config: Config, category: MonitoredCategory, notifier: Notifier) -> int:
    storage = build_storage(config, category.ids_path)

    print(f"Category: {category.label}")
    print(f"URL: {category.url}")
    print(f"Storage: {storage.describe()}")
    print(f"Proxy: {'enabled' if config.proxy_url else 'disabled'}")
    known_ids = storage.read()
    known_id_set = set(known_ids)
    print(f"Known IDs: {len(known_ids)}")

    if config.html_file:
        content = config.html_file.read_text(encoding="utf-8")
    else:
        content = fetch_html(
            category.url,
            fetcher=config.fetcher,
            browser_binary=config.browser_binary,
            proxy_url=config.proxy_url,
        )

    listings = [
        Listing(
            id=listing.id,
            url=listing.url,
            title=listing.title,
            category=category.label,
        )
        for listing in parse_listings(content, category.url)
    ]
    if not listings:
        raise RuntimeError("No listing IDs were found on the page")
    print(f"Listings on page: {len(listings)}")

    new_listings = [listing for listing in listings if listing.id not in known_id_set]
    print(f"New listings: {len(new_listings)}")

    if not new_listings:
        print("No new listings found.")
        return 0

    if not known_id_set:
        print(
            "Storage is empty (cold start). Saving snapshot of current IDs "
            "without sending notifications. The next run will only notify on "
            "listings that appear after this snapshot.",
            file=sys.stderr,
        )
        if config.dry_run:
            print("Dry run enabled; snapshot was not written.")
            return 0
        all_ids = [listing.id for listing in listings]
        if category.snapshot_all_pages and not config.html_file:
            all_ids = crawl_remaining_ids(config, category, all_ids)
        storage.write(all_ids, message="Bootstrap list.am listing IDs snapshot")
        print(f"Saved {len(all_ids)} ID(s) via {config.storage} as cold-start snapshot.")
        return 0

    max_new = (
        config.max_new_per_run if category.max_new_per_run is None else category.max_new_per_run
    )
    if max_new > 0 and len(new_listings) > max_new:
        print(
            f"Refusing to notify: {len(new_listings)} new listings exceeds the "
            f"safety cap of {max_new}. This usually means storage "
            "was empty or stale. Investigate, then either raise "
            "LISTAM_MAX_NEW_PER_RUN, snapshot manually, or rerun with "
            "--max-new-per-run 0 to disable the cap.",
            file=sys.stderr,
        )
        return 1

    if config.dry_run:
        stdout_notifier(new_listings)
        print("Dry run enabled; storage was not updated.")
        return 0

    sent_listings = notifier(new_listings)
    if not sent_listings:
        print("No notifications were sent; storage was not updated.", file=sys.stderr)
        return 1

    sent_ids = [listing.id for listing in sent_listings]
    storage.write(
        [*known_ids, *sent_ids],
        message=f"Add {len(sent_ids)} new list.am {category.label} listing id(s)",
    )
    print(f"Saved {len(sent_ids)} new {category.label} ID(s) via {config.storage}.")

    if len(sent_listings) != len(new_listings):
        print(
            f"Notification failed for {len(new_listings) - len(sent_listings)} listing(s); "
            "they will be retried next run.",
            file=sys.stderr,
        )
        return 2

    return 0


def main() -> int:
    args = build_parser().parse_args()
    try:
        config = load_config(args)
        return monitor(config)
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
