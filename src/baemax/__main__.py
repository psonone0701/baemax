"""Command line: ``python -m baemax module:app --port 8000``."""

import argparse
import importlib
import os
import sys


def load_app(spec):
    module_name, _, attribute = spec.partition(":")
    sys.path.insert(0, os.getcwd())
    module = importlib.import_module(module_name)
    app = getattr(module, attribute or "app", None)
    if app is None:
        raise SystemExit(f"baemax: {module_name!r} has no attribute {attribute or 'app'!r}")
    return app


def main(argv=None):
    parser = argparse.ArgumentParser(prog="baemax", description="Run a baemax app.")
    parser.add_argument("app", help="where the app is, as module:attribute (attribute defaults to 'app')")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--threads", type=int, default=None,
                        help="fixed number of worker threads (default: adaptive)")
    parser.add_argument("--max-threads", type=int, default=None,
                        help="upper limit of the adaptive thread pool")
    parser.add_argument("--access-log", action="store_true", help="log every request to stderr")
    parser.add_argument("--debug", action="store_true", help="show tracebacks in error responses")
    args = parser.parse_args(argv)

    app = load_app(args.app)
    app.run(args.host, args.port, debug=args.debug or None, threads=args.threads,
            max_threads=args.max_threads, access_log=args.access_log)


if __name__ == "__main__":
    main()
