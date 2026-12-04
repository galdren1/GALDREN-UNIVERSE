"""Telegram polling entry point for GALDREN."""

import asyncio
import logging

from galdren.telegram.app import main

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
