import asyncio
import sys

from sqlalchemy import text

from app.db import (
    AsyncSessionLocal,
    close_async_db,
)


async def main():

    print(
        "Event loop:",
        type(asyncio.get_running_loop()).__name__
    )

    try:
        async with AsyncSessionLocal() as db:

            result = await db.execute(
                text("SELECT 1")
            )

            print(
                "Database response:",
                result.scalar_one(),
            )

            print(
                "Async database connected successfully!"
            )

    finally:
        await close_async_db()


if __name__ == "__main__":

    if sys.platform == "win32":

        asyncio.run(
            main(),
            loop_factory=asyncio.SelectorEventLoop,
        )

    else:
        asyncio.run(main())