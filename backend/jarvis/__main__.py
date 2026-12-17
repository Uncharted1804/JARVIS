"""`python -m jarvis` (or `uv run python -m jarvis`): run the Bridge with uvicorn."""

from __future__ import annotations

import logging
import os
import sys

import uvicorn
from pydantic import ValidationError

from jarvis.config import Settings
from jarvis.redact import install_log_redaction


def main() -> int:
    level = os.environ.get("JARVIS_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_log_redaction()
    log = logging.getLogger("jarvis")

    try:
        settings = Settings()
    except ValidationError as e:
        for err in e.errors():
            loc = ".".join(str(p) for p in err["loc"])
            log.error("config error in %s: %s", loc, err["msg"])
        log.error("refusing to start")
        return 2

    from jarvis.app import create_app
    from jarvis.brain.factory import ProviderConfigError

    try:
        app = create_app(settings)
    except ProviderConfigError as e:
        log.error("config error: %s", e)
        log.error("refusing to start")
        return 2
    except OSError as e:
        log.error("could not load system prompt: %s", e)
        return 2

    log.info(
        "JARVIS Bridge on http://%s:%d (provider %s, model %s)",
        settings.host,
        settings.port,
        settings.llm.provider,
        settings.llm.model,
    )
    # log_config=None keeps our handlers (and the redaction filter) for uvicorn's loggers.
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None, ws_max_size=1_048_576)
    return 0


if __name__ == "__main__":
    sys.exit(main())
