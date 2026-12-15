"""Enable ``python -m kubetop`` (compatibility alias for ``python -m kutop``)."""

from kutop.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
