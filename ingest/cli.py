"""ingest CLI: version transitions of real repositories -> verified coding tasks.

chain: discover -> collect -> extract -> match -> build -> synth -> synth-export
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys

from ingest.chain.cli import register_chain
from ingest.utils.progress import TqdmLoggingHandler


def _configure_logging(verbose: bool) -> None:
    """The terminal shows the pool's status lines and WARNING+ of everything else; -v adds module INFO."""
    handler = TqdmLoggingHandler()
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, handlers=[handler], force=True)
    pool_handler = TqdmLoggingHandler()
    pool_handler.setFormatter(logging.Formatter('%(asctime)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
    pool_logger = logging.getLogger('ingest.pool')
    pool_logger.handlers.clear()
    pool_logger.addHandler(pool_handler)
    pool_logger.setLevel(logging.INFO)
    pool_logger.propagate = False


def _interrupt(signum: int, frame: object) -> None:
    """Ctrl-C/SIGTERM reach only this process: agents run in their own sessions, so kill them before the pools join."""
    from ingest.scaffolds.runner import terminate_agents
    terminate_agents()
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='ingest', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('-v', '--verbose', action='store_true',
                        help='also print module INFO logs to the terminal (default: status lines + WARNING+ only)')
    subparsers = parser.add_subparsers(dest='command', required=True)
    register_chain(subparsers)
    args = parser.parse_args(argv)
    _configure_logging(args.verbose)
    signal.signal(signal.SIGINT, _interrupt)
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print('\nInterrupted.', file=sys.stderr)
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
