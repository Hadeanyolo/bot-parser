from httpx import AsyncClient

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 "
    "Safari/537.36 Edg/131.0.0.0",
    "Referer": "https://www.bilibili.com",
}

async def _check_status(response):
    response.raise_for_status()


def create_client():
    return AsyncClient(
        timeout=30.0,
        verify=True,
        trust_env=True,
        headers=HEADERS,
        event_hooks={"response": [_check_status]},
    )


CLIENT = create_client()


__all__ = ["CLIENT"]
