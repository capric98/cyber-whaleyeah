"""Texts that are too long for Telegram, on a service like https://shz.al/."""

import httpx


async def upload(text: str, title: str, *, address: str, http: httpx.AsyncClient) -> str:
    """Put a text on the service for three days, and return a link that shows it as a formatted page."""
    if len(title) > 40:
        title = title[:36] + "..."
    response = await http.post(address, files={"c": f"# {title}\n{text}", "e": "3d", "p": "true"}, timeout=10)
    response.raise_for_status()
    # Not "manageUrl", which contains the password to edit the paste.
    folder, _, name = response.json()["url"].rpartition("/")
    return f"{folder}/a/{name}"
