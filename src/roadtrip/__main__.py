"""Allow ``python -m roadtrip`` in addition to the ``roadtrip`` console script."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
