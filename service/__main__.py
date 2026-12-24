"""``python -m service``: serve on GEMA_SERVICE_HOST:GEMA_SERVICE_PORT."""

from __future__ import annotations

import logging
import os

import uvicorn

from service.app import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(
        create_app(),
        host=os.environ.get("GEMA_SERVICE_HOST", "127.0.0.1"),
        port=int(os.environ.get("GEMA_SERVICE_PORT", "8080")),
        access_log=False,
        log_config=None,
    )


if __name__ == "__main__":
    main()
