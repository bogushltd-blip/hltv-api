# app/services/hltv_base.py

import json
import logging
import random
from dataclasses import dataclass, field
from typing import cast

import requests
from bs4 import BeautifulSoup
from curl_cffi.requests.models import Response as CurlResponse
from fastapi import HTTPException
from lxml import etree
from lxml.etree import _Element
from requests.models import Response as RequestsResponse

from app.services import flaresolverr_sessions
from app.settings import settings
from app.utils.utils import trim

logger = logging.getLogger(__name__)


class FlareSolverrResponse:
    """Wraps a FlareSolverr solution so downstream code can call .content or .json()."""

    def __init__(self, body: str, status_code: int) -> None:
        self.content = body.encode("utf-8")
        self.status_code = status_code

    def json(self) -> dict:
        return json.loads(self.content)


# ==================== HELPERS ====================

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
]

_SEC_CH_UA = [
    '"Chromium";v="122", "Not(A:Brand";v="24", "Google Chrome";v="122"',
    '"Chromium";v="123", "Not(A:Brand";v="24", "Google Chrome";v="123"',
]

_ACCEPT_LANGUAGES = ["pt-BR,pt;q=0.9,en;q=0.8", "en-US,en;q=0.9,pt;q=0.8"]


def _get_random_headers() -> dict[str, str]:
    """Generate random HTTP headers to avoid fingerprinting.

    Returns:
        dict with headers

    """
    ua = random.choice(_USER_AGENTS)
    sec_ch_ua = random.choice(_SEC_CH_UA)
    accept_lang = random.choice(_ACCEPT_LANGUAGES)
    platform = "Windows" if "Windows" in ua else "macOS"
    return {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": accept_lang,
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Cache-Control": "max-age=0",
        "sec-ch-ua": sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": f'"{platform}"',
    }


# ==================== BASE CLASS ====================


@dataclass
class HLTVBase:
    """class for making HTTP requests to HLTV and extracting data from web pages.

    Attributes:
        response (dict): stores the response data (results, metadata, etc.)
        use_proxy (bool): if True, proxy support can be enabled (reserved for future)

    """

    URL: str = field(init=False)
    response: dict = field(default_factory=dict, init=False)
    use_proxy: bool = field(default=False, init=False)
    use_flaresolverr: bool = field(default=False, init=False)

    # ==================== INIT METHODS ====================

    def __post_init__(self) -> None:
        """Initialize session and logging after dataclass init."""
        self._init_session()
        self._init_logging()

    def _init_session(self) -> None:
        """Create HTTP session with TLS fingerprint spoofing."""
        try:
            from curl_cffi import requests as curl_requests

            self._session = curl_requests.Session(impersonate="chrome124")
            logger.info("using curl_cffi session with chrome 124 impersonate")
        except ImportError:
            import cloudscraper

            self._session = cloudscraper.create_scraper(
                interpreter="nodejs",
                delay=15,
                browser={
                    "browser": "chrome",
                    "platform": "windows",
                    "desktop": True,
                    "mobile": False,
                },
            )
            logger.info("using cloudscraper fallback session")
        self._session.headers.update(_get_random_headers())

    def _init_logging(self) -> None:
        """Set up logger instance."""
        self.logger = logger

    def _refresh_headers(self) -> None:
        """Update session headers with fresh random set."""
        self._session.headers.update(_get_random_headers())

    # ==================== REQUEST METHODS ====================

    def make_request(self, url: str | None = None) -> CurlResponse | RequestsResponse:
        """
        Perform a single HTTP GET request, routing through FlareSolverr if enabled.

        Args:
            url (str | None, optional): target URL; uses self.URL if not provided. Defaults to None.

        Raises:
            HTTPException: on connection errors, redirect loops, or HTTP errors.

        Returns:
            CurlResponse | RequestsResponse: response object with 2xx status.
        """
        url = url or self.URL
        self._refresh_headers()

        if self.use_flaresolverr:
            return self._make_request_flaresolverr(url)
        return self._make_request_direct(url)

    def _make_request_direct(self, url: str) -> CurlResponse | RequestsResponse:
        # Phase 6 v2: rotate residential proxies on the direct path too.
        # `use_flaresolverr=False` services (profile / trophies / team /
        # match stats / ranking — the bulk of upstream endpoints) used
        # to share the container's exit IP, defeating Phase 6 v1's
        # multi-IP gain. Acquiring a round-robin proxy here brings them
        # in line with the FS-path services.
        proxy_entry = flaresolverr_sessions.acquire_proxy_only()
        proxies: dict[str, str] | None = None
        if proxy_entry is not None:
            url_with_creds = flaresolverr_sessions.proxy_url(proxy_entry)
            proxies = {"http": url_with_creds, "https": url_with_creds}

        try:
            # curl_cffi.Session and cloudscraper both accept `proxies=`
            # per-call; None == no proxy (legacy behaviour preserved).
            response = self._session.get(
                url, timeout=30, allow_redirects=True, proxies=proxies
            )
            self.logger.info(
                f"request to {url} - status: {response.status_code} "
                f"(proxy={proxy_entry.label if proxy_entry else 'none'})"
            )
            # Surface the status to the per-IP counter so Grafana can
            # split direct-path traffic alongside FS-path. Done before
            # raise_for_status so 4xx/5xx still get a metric entry.
            if proxy_entry is not None:
                if response.status_code < 400:
                    flaresolverr_sessions.mark_proxy_used(proxy_entry, "direct_ok")
                elif response.status_code == 403:
                    flaresolverr_sessions.mark_proxy_used(proxy_entry, "direct_challenge")
                else:
                    flaresolverr_sessions.mark_proxy_used(
                        proxy_entry, f"direct_http_{response.status_code}"
                    )
            response.raise_for_status()
            return response
        except requests.exceptions.HTTPError as e:
            if hasattr(e.response, "status_code") and e.response.status_code == 403:
                raise HTTPException(status_code=403, detail=f"access forbidden: {url}")
            raise HTTPException(
                status_code=getattr(e.response, "status_code", 500),
                detail=str(e),
            )
        except requests.exceptions.ConnectionError:
            if proxy_entry is not None:
                flaresolverr_sessions.mark_proxy_used(proxy_entry, "direct_error")
            raise HTTPException(status_code=500, detail=f"connection error: {url}")
        except requests.exceptions.TooManyRedirects:
            raise HTTPException(status_code=404, detail=f"not found: {url}")

    def _make_request_flaresolverr(self, url: str) -> FlareSolverrResponse:
        # Multi-IP proxy pool — when configured via HLTV_SIDECAR_PROXIES_FILE,
        # acquire one of N pre-created FS sessions (each bound to a different
        # residential proxy). If the pool is empty, fall through to the
        # legacy session-less call (FS goes out via the container IP).
        entry = flaresolverr_sessions.acquire_session()
        payload: dict[str, object] = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": 60000,
        }
        if entry is not None:
            payload["session"] = entry.session_id

        try:
            try:
                fs_response = requests.post(
                    settings.FLARESOLVERR_URL,
                    json=payload,
                    timeout=70,
                )
                fs_data = fs_response.json()
            except Exception as e:
                if entry is not None:
                    flaresolverr_sessions.mark_failure(entry, reason="network_error")
                raise HTTPException(status_code=500, detail=f"request error: {e!s}")

            if fs_data.get("status") != "ok":
                if entry is not None:
                    should_recreate = flaresolverr_sessions.mark_failure(
                        entry, reason="fs_error"
                    )
                    if should_recreate:
                        flaresolverr_sessions.recreate_session(entry)
                raise HTTPException(
                    status_code=500,
                    detail=f"flaresolverr error: {fs_data.get('message')}",
                )

            status = fs_data["solution"]["status"]
            self.logger.info(
                "flaresolverr request to %s - status: %s (session=%s)",
                url,
                status,
                entry.session_id if entry else "none",
            )

            if status == 404:
                # 404 is a stable "resource doesn't exist" — proxy is fine.
                if entry is not None:
                    flaresolverr_sessions.mark_success(entry)
                raise HTTPException(status_code=404, detail=f"not found: {url}")
            if status == 403:
                # The only status that legitimately points at the proxy:
                # 403 = Cloudflare challenged this IP. Bump failure counter
                # and recreate after threshold so the residential pool can
                # rotate to a fresh exit IP.
                if entry is not None:
                    should_recreate = flaresolverr_sessions.mark_failure(
                        entry, reason="challenge"
                    )
                    if should_recreate:
                        flaresolverr_sessions.recreate_session(entry)
                raise HTTPException(status_code=403, detail=f"access forbidden: {url}")
            if status >= 400:
                # Other 4xx/5xx (e.g. 500 from an upstream parser bug, 502
                # from HLTV's edge) — the proxy already delivered the
                # response, the failure is upstream of us. Don't burn the
                # session's failure counter for issues it has no influence
                # over; the response status is propagated to the caller
                # so retries / categorisation still happen at that layer.
                if entry is not None:
                    flaresolverr_sessions.mark_success(entry)
                raise HTTPException(
                    status_code=status, detail=f"HTTP error {status}: {url}"
                )

            # 2xx — proxy worked, reset the failure counter.
            if entry is not None:
                flaresolverr_sessions.mark_success(entry)
            return FlareSolverrResponse(fs_data["solution"]["response"], status)

        except HTTPException:
            raise
        except Exception as e:
            if entry is not None:
                flaresolverr_sessions.mark_failure(entry, reason="exception")
            raise HTTPException(status_code=500, detail=f"request error: {e!s}")
        finally:
            if entry is not None:
                flaresolverr_sessions.release_session(entry)

    def request_url_bsoup(self, url: str | None = None) -> BeautifulSoup:
        """
        Fetch a URL and parse it with BeautifulSoup.

        Args:
            url (str | None, optional): target URL; uses self.URL if not provided. Defaults to None.

        Returns:
            BeautifulSoup: parsed document.
        """
        response = self.make_request(url)
        return BeautifulSoup(response.content, "html.parser")

    def request_url_page(self, url: str | None = None) -> _Element:
        """
        Fetch a URL and return an lxml element tree for XPath queries.

        Args:
            url (str | None, optional): target URL; uses self.URL if not provided. Defaults to None.

        Returns:
            _Element: lxml element tree.
        """
        bsoup = self.request_url_bsoup(url)
        return self.convert_bsoup_to_page(bsoup)

    @staticmethod
    def convert_bsoup_to_page(bsoup: BeautifulSoup) -> _Element:
        """
        Convert a BeautifulSoup object to an lxml element tree.

        Args:
            bsoup (BeautifulSoup): parsed BeautifulSoup document.

        Returns:
            _Element: lxml element tree.
        """
        return etree.HTML(str(bsoup))

    # ==================== PARSING METHODS ====================

    def get_all_by_xpath(self, xpath: str, element=None) -> list[str]:
        """
        Extract all text strings matching an XPath expression.

        Args:
            xpath (str): XPath expression.
            element (_type_, optional): lxml element to query; uses self.page if not provided. Defaults to None.

        Returns:
            list[str]: list of trimmed strings.
        """
        try:
            target = element if element is not None else self.page
            elements = target.xpath(xpath)
            return [trim(e) for e in elements if e]
        except Exception as e:
            msg = f"xpath extraction error '{xpath}': {e}"
            raise ValueError(msg) from e

    def get_text_by_xpath(
        self,
        xpath: str,
        pos: int = 0,
        iloc: int | None = None,
        iloc_from: int | None = None,
        iloc_to: int | None = None,
        join_str: str | None = None,
        attribute: str | None = None,
        element=None,
    ) -> str | None:
        """
        Get text or attribute value from elements matching an XPath expression.

        Args:
            xpath (str): XPath expression.
            pos (int, optional): position to return when no slicing is used. Defaults to 0.
            iloc (int | None, optional): single index to extract. Defaults to None.
            iloc_from (int | None, optional): start index for slicing. Defaults to None.
            iloc_to (int | None, optional): end index for slicing. Defaults to None.
            join_str (str | None, optional): separator to join all extracted strings. Defaults to None.
            attribute (str | None, optional): attribute name to read instead of text. Defaults to None.
            element (_type_, optional): lxml element to query; uses self.page if not provided. Defaults to None.

        Returns:
            str | None: extracted string, or None if nothing found.
        """
        if not hasattr(self, "page"):
            self.page = self.request_url_page()

        base = element if element is not None else self.page
        elements = base.xpath(xpath)

        if not elements:
            return None

        def extract(e):
            if isinstance(e, etree._Element):
                if attribute:
                    return trim(e.get(attribute, ""))
                return trim(e.text) if e.text else None
            return trim(str(e)) if e else None

        extracted = [extract(e) for e in elements if extract(e)]

        if isinstance(iloc, int):
            return extracted[iloc] if iloc < len(extracted) else None
        if isinstance(iloc_from, int) and isinstance(iloc_to, int):
            extracted = extracted[iloc_from:iloc_to]
        elif isinstance(iloc_to, int):
            extracted = extracted[:iloc_to]
        elif isinstance(iloc_from, int):
            extracted = extracted[iloc_from:]

        if join_str:
            return join_str.join(extracted)
        try:
            return extracted[pos]
        except IndexError:
            return None

    def get_elements_by_xpath(self, xpath: str, element=None) -> list[etree._Element]:
        """
        Return raw lxml elements matching an XPath expression.

        Args:
            xpath (str): XPath expression.
            element (_type_, optional): lxml element to query; uses self.page if not provided. Defaults to None.

        Returns:
            list[etree._Element]: list of matching lxml elements.
        """
        base = element if element is not None else self.page
        try:
            return cast(list[etree._Element], base.xpath(xpath))
        except Exception as e:
            msg = f"xpath element extraction error '{xpath}': {e}"
            raise ValueError(msg) from e

    def raise_exception_if_not_found(self, xpath: str) -> None:
        """
        Raise HTTP 404 if the XPath returns no content.

        Args:
            xpath (str): XPath expression to check.
        """
        if not self.get_text_by_xpath(xpath):
            raise HTTPException(
                status_code=404,
                detail=f"invalid request (url: {self.URL})",
            )
