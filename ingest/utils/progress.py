from __future__ import annotations

import logging
import sys

from tqdm import tqdm


class TqdmLoggingHandler(logging.Handler):
    """Route log records through tqdm.write so log lines never mangle an active bar."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            tqdm.write(self.format(record))
            sys.stdout.flush()  # stdout is block-buffered when piped
        except Exception:
            self.handleError(record)
