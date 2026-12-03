"""Authenticated, read-only access to the reporting platform."""

from pathlib import Path
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

LOGS_URL = "https://data.hopemobi.com/local/religion/report/event/logs"
TRUSTED_HOSTS = {"data.hopemobi.com", "sso.hopemobi.com"}
CONFIG_PATH = Path(__file__).with_name("config_local.py")


class PlatformError(RuntimeError):
    pass


class CredentialsRequired(PlatformError):
    pass


class SessionExpired(PlatformError):
    pass


class PermissionDenied(PlatformError):
    pass


class VerificationRequired(PlatformError):
    pass


class LoginRejected(PlatformError):
    pass


def requires_verification(value):
    """Recognize explicit challenges without exposing the response or any tokens."""
    if isinstance(value, dict):
        if any(value.get(key) is True for key in ("needVerify", "requiresVerification", "needEmailVerify")):
            return True
        value = " ".join(str(value.get(key, "")) for key in ("msg", "message", "error", "data"))
    value = str(value).lower()
    return any(marker in value for marker in (
        "浏览器环境变化", "邮件验证码", "邮箱验证码", "验证码验证", "需要验证码",
        "verification required", "verification code", "email verification", "need_verify",
    ))


def local_credentials():
    try:
        from .config_local import PASSWORD, USERNAME
    except ImportError:
        return "", ""
    return USERNAME, PASSWORD


def is_login_page(response):
    soup = BeautifulSoup(response.text, "html.parser")
    return soup.select_one("#username") is not None and soup.select_one("#password") is not None


class PlatformClient:
    def __init__(self, username=None, password=None):
        local_user, local_password = local_credentials()
        self.username = local_user if username is None else username
        self.password = local_password if password is None else password
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "HopeDataAnalysis/1.0"

    def close(self):
        self.session.close()

    def fetch_logs(self, directory, date, app_id, version=None, utc_offset=-8, user_type=None):
        from .capture import fetch_logs
        return fetch_logs(self, directory, date, app_id, version, utc_offset, user_type=user_type)

    def query(self, kind, filters):
        if kind not in {"logs", "events", "overview", "overview_local"}:
            raise ValueError("Unknown read-only report query.")
        url = LOGS_URL + "/query" if kind == "logs" else "https://data.hopemobi.com/local/religion/report/event/query"
        if kind == "overview":
            url = "https://data.hopemobi.com/history/religion/report/overview/query"
        elif kind == "overview_local":
            url = "https://data.hopemobi.com/local/religion/report/overview/query"
        for attempt in range(3):
            try:
                response = self.session.post(url, json=filters, timeout=(15, 300), allow_redirects=False)
                if response.status_code in {301, 302, 401, 403} or ("text/html" in response.headers.get("content-type", "") and is_login_page(response)):
                    raise PlatformError("Report session expired or report permission is missing.")
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, dict) or not isinstance(result.get("aaData"), list):
                    raise PlatformError("Unexpected query response; expected an aaData array.")
                return result
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)

    @staticmethod
    def filters(date, product_id="1113", version=None):
        return {"productIds": [str(product_id)], "startDate": date.replace("-", ""),
                "endDate": date.replace("-", ""), "eventIds": [], "countries": [],
                "versions": [version] if version else [], "osVersions": [], "userIds": [], "draw": 1}

    def _get(self, url, **kwargs):
        if urlparse(url).scheme != "https" or urlparse(url).hostname not in TRUSTED_HOSTS:
            raise PlatformError("Unexpected reporting platform URL; HTTPS and a known host are required.")
        response = self.session.get(url, timeout=(15, 90), **kwargs)
        if response.status_code == 401:
            raise SessionExpired("The reporting session has expired.")
        if response.status_code == 403:
            raise PermissionDenied("The account does not have permission for this report.")
        response.raise_for_status()
        return response

    def login(self):
        response = self._get(LOGS_URL)
        if requires_verification(response.text):
            raise VerificationRequired("The platform requires additional login verification.")
        if not is_login_page(response):
            if urlparse(response.url).hostname != "data.hopemobi.com":
                raise PlatformError("Unexpected login response; authentication could not be verified.")
            return response
        if not self.username or not self.password:
            raise CredentialsRequired(f"Set USERNAME and PASSWORD at the top of {CONFIG_PATH}")
        login_url = urljoin(response.url, "login")
        if urlparse(login_url).hostname != "sso.hopemobi.com" or urlparse(login_url).scheme != "https":
            raise PlatformError("Unexpected login destination.")
        result = self.session.post(
            login_url,
            json={"username": self.username, "password": self.password, "platform": "", "openId": ""},
            timeout=(15, 60),
            allow_redirects=False,
        )
        if requires_verification(result.text):
            raise VerificationRequired("The platform requires additional login verification.")
        result.raise_for_status()
        try:
            payload = result.json()
        except ValueError as exc:
            raise PlatformError("Login returned a non-JSON response.") from exc
        if not isinstance(payload, dict):
            raise PlatformError("Login returned an unexpected JSON structure.")
        if str(payload.get("code")) != "200" or not isinstance(payload.get("data"), str):
            if requires_verification(payload):
                raise VerificationRequired("The platform requires additional login verification.")
            raise LoginRejected("Login rejected. Check the local username, password and account permissions.")
        self._get(urljoin(login_url, payload["data"]))
        response = self._get(LOGS_URL)
        if requires_verification(response.text):
            raise VerificationRequired("The platform requires additional login verification.")
        if is_login_page(response) or urlparse(response.url).hostname != "data.hopemobi.com":
            raise PlatformError("Login did not establish access to the event-log page.")
        return response

    def discover(self, directory):
        """Retain the real query-page contract for adapter development and audits."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        response = self.login()
        (directory / "event_logs.html").write_text(response.text, encoding="utf-8")
        soup = BeautifulSoup(response.text, "html.parser")
        base = soup.select_one("base[href]")
        base_url = urljoin(response.url, base["href"]) if base else response.url
        count = 0
        skipped = []
        for script in soup.select("script[src]"):
            url = urljoin(base_url, script["src"])
            if urlparse(url).hostname not in TRUSTED_HOSTS or urlparse(url).scheme != "https":
                continue
            # Vendor libraries are unrelated to the query contract.
            if "/static/js/" not in urlparse(url).path:
                continue
            try:
                content = self._get(url)
            except requests.RequestException:
                skipped.append(urlparse(url).path)
                continue
            count += 1
            (directory / f"script_{count:02d}.js").write_text(content.text, encoding="utf-8")
        return {"page": str(directory / "event_logs.html"), "scripts": count, "unavailable_scripts": skipped}
