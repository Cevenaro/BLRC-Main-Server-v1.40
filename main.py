"""BLR 1.40 main server. Usage: python main.py [config.toml]"""
import asyncio
import sys
from pathlib import Path

from blr.app import run

if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("config.toml")
    try:
        asyncio.run(run(path))
    except KeyboardInterrupt:
        pass
