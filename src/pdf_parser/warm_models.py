"""Optional Docker build helper for validating and preloading Docling model assets."""

from .config import get_settings
from .docling_engine import DoclingEngine


def main() -> None:
    import asyncio

    asyncio.run(DoclingEngine(get_settings()).startup())


if __name__ == "__main__":
    main()
