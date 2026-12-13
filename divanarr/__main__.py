import logging
import sys

import uvicorn

from divanarr.config import load_settings
from divanarr.web.app import create_app


def _app_logging() -> None:
    """Show the app's own INFO lines; other libraries keep Python's WARNING default."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
    app_logger = logging.getLogger("divanarr")
    app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)


def main() -> None:
    _app_logging()
    settings = load_settings()
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=settings.port,
        server_header=False,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
