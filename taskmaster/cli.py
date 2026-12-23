import argparse
import sys

from taskmaster import __version__
from taskmaster.config import ConfigError, load_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="taskmaster",
        description="A supervisor-like job control daemon.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        metavar="PATH",
        help="configuration file",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.config is None:
        parser.print_help()
        return 0
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"taskmaster: config error: {exc}", file=sys.stderr)
        return 2
    # Phase 1 only validates the configuration. Later phases hand ``config`` to
    # the supervisor and start the daemon/foreground loop here.
    print(f"taskmaster: configuration OK ({len(config.programs)} program(s))")
    return 0
