import httpx


def make_client(base_url: str, headers: dict[str, str], timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, headers=headers, timeout=timeout)
