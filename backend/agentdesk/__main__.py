"""``python -m agentdesk`` — run the backend on 127.0.0.1:8765."""

from __future__ import annotations

import argparse
import logging
import os
import sys

if sys.version_info < (3, 10):  # noqa: UP036 - deliberate runtime guard: this file
    # must stay importable on the 3.9 that ships with macOS, to print advice not a crash.
    sys.stderr.write(
        f"GrokPot needs Python 3.10 or newer; this is Python {sys.version.split()[0]} "
        f"({sys.executable}).\n"
        "Install one with `brew install python@3.12`, then recreate the venv:\n"
        "  cd backend && rm -rf .venv && python3.12 -m venv .venv && "
        ".venv/bin/pip install -r requirements.txt\n"
    )
    raise SystemExit(1)

import uvicorn  # noqa: E402

from . import config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentdesk", description="Run the GrokPot backend.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8765, help="Port (default 8765).")
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Where settings.json, agentdesk.db and workspaces live "
        "(default $AGENTDESK_DATA_DIR or ~/.agentdesk).",
    )
    parser.add_argument("--log-level", default="info", help="uvicorn log level (default info).")
    args = parser.parse_args(argv)

    if args.data_dir:
        os.environ["AGENTDESK_DATA_DIR"] = str(args.data_dir)
    data_dir = config.set_data_dir(args.data_dir or os.environ.get("AGENTDESK_DATA_DIR"))

    # v3 §14: the auth middleware needs to know what we bound to. uvicorn does not
    # expose it to the app, so pass it along here.
    os.environ["AGENTDESK_HOST"] = str(args.host)

    logging.basicConfig(level=args.log_level.upper(), format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("agentdesk").info("Data directory: %s", data_dir)

    from .app import app, warn_if_exposed

    warn_if_exposed(args.host)

    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
