import os
import time

import psycopg
from psycopg.rows import dict_row

from nimbus import ROOT


def database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL не задан")
    return url


def connect():
    return psycopg.connect(database_url(), row_factory=dict_row, connect_timeout=3)


def wait_database(attempts=40):
    last = None
    for _ in range(attempts):
        try:
            with connect() as conn:
                conn.execute("SELECT 1")
            return
        except Exception as exc:
            last = exc
            time.sleep(1)
    raise RuntimeError(f"PostgreSQL недоступен: {last}")


def init_schema():
    sql = (ROOT / "sql" / "001_init.sql").read_text(encoding="utf-8")
    with connect() as conn:
        conn.execute(sql)
        conn.commit()
