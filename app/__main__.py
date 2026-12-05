"""Allow ``python -m app`` to run the Coordinator."""

from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
