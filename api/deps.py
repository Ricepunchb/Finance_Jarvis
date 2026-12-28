"""FastAPI 공통 의존성 헬퍼."""
from core import db


async def with_conn(fn, *args, **kwargs):
    """단기 SQLite 커넥션을 열어 `fn(conn, ...)`을 실행하고 항상 닫는다."""
    conn = await db.get_connection()
    try:
        return await fn(conn, *args, **kwargs)
    finally:
        await conn.close()
