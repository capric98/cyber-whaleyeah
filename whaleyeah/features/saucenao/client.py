"""Asks saucenao.com where a picture comes from."""

from dataclasses import dataclass
from typing import Any

import httpx


_URL = "https://saucenao.com/search.php"
_TIMEOUT = 5.0  # seconds
_PARAMETERS = {
    "testmode": 0,
    "db": 999,  # all databases
    "numres": 6,
    "hide": 0,  # show explicit pictures too
    "frame": 1,
    "bgcolor": "none",
    "output_type": 2,  # JSON
}
# Where the databases name the author, the best one first.
_AUTHOR_KEYS = (
    "author", "author_name", "member_name", "pawoo_user_username", "twitter_user_handle", "company", "creator",
)


class SauceNaoError(Exception):
    """The web service did not search for the picture."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Match:
    """A picture that looks similar. What the web service does not know is empty."""

    database: str  # and often the name of the picture there
    author: str
    address: str


async def find_matches(http: httpx.AsyncClient, api_key: str | None, file_name: str, picture: bytes) -> list[Match]:
    """Return similar pictures, the most similar one first. The web service gets to see the name of the file."""
    parameters = _PARAMETERS if api_key is None else {"api_key": api_key, **_PARAMETERS}
    response = await http.post(_URL, params=parameters, files={"file": (file_name, picture)}, timeout=_TIMEOUT)
    if response.status_code != 200:
        raise SauceNaoError(_failure(response))
    answer = response.json()
    if reason := _refusal(answer["header"], is_anonymous=api_key is None):
        raise SauceNaoError(reason)
    results = answer["results"] or []
    results.sort(key=lambda result: float(result["header"]["similarity"]), reverse=True)
    return [
        Match(
            database=result["header"]["index_name"], author=_author(result["data"]), address=_address(result["data"]),
        )
        for result in results
    ]


# Both as in https://saucenao.com/tools/examples/api/identify_images_v1.1.py
def _failure(response: httpx.Response) -> str:
    match response.status_code:
        case 403:
            return "Invalid API key"
        case 413:
            return "File is too large"
        case 429:
            is_daily = "Daily" in response.json()["header"]["message"]
            return "24 hours limit reached" if is_daily else "30 seconds limit reached"
        case code:
            return f"Server returned status code {code}"


def _refusal(header: dict[str, Any], *, is_anonymous: bool) -> str | None:
    """Return why the web service did not search, or None if it did."""
    if header["status"] < 0:
        return "Unknown client error, status < 0"
    if header["status"] > 0:
        return "Unknown API error, status > 0"
    if int(header["user_id"]) < 0:
        return "Unknown API error, user_id < 0"
    if int(header["user_id"]) == 0 and not is_anonymous:  # It searched, but as if there were no key.
        return "Invalid API key"
    if header["short_remaining"] < 0:
        return "30 seconds limit reached"
    if header["long_remaining"] < 0:
        return "24 hours limit reached"
    return None


def _author(data: dict[str, Any]) -> str:
    for key in _AUTHOR_KEYS:
        match data.get(key):
            case str(name) | [str(name), *_] if name:
                return name
    return ""


def _address(data: dict[str, Any]) -> str:
    match data:
        case {"ext_urls": [str(address), *_]} if address.startswith(("http://", "https://")):
            return address
        case {"getchu_id": number}:
            return f"http://www.getchu.com/soft.phtml?id={number}"
    return ""
