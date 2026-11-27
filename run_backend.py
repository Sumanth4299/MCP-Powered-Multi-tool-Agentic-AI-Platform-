"""Start the API on http://127.0.0.1:8000  (python run_backend.py  or  start_backend.bat).

Why not just `uvicorn ...`? Async psycopg (PostgreSQL) on Windows needs the *selector* event
loop, and newer uvicorn versions pick the Proactor loop unless --reload is used. Creating the
loop ourselves works on every uvicorn/Python version and on Linux/macOS too.
"""
import asyncio
import sys

import uvicorn


def main() -> None:
    config = uvicorn.Config("backend.main:app", host="127.0.0.1", port=8000, log_level="info")
    server = uvicorn.Server(config)

    if sys.platform == "win32":
        if sys.version_info >= (3, 12):
            asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
        else:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            asyncio.run(server.serve())
    else:
        asyncio.run(server.serve())


if __name__ == "__main__":
    main()
