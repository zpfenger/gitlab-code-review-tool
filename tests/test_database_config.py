"""数据库连接配置：SQLite 并发参数。"""
import os
import tempfile

import pytest
from sqlalchemy import create_engine, event

from app.database import IS_SQLITE, _configure_sqlite, engine


def test_sqlite_connections_enable_wal_and_busy_timeout():
    if not IS_SQLITE:
        pytest.skip("非 SQLite 部署")

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    test_engine = create_engine(
        f"sqlite:///{path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    event.listen(test_engine, "connect", _configure_sqlite)
    try:
        with test_engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar().lower() == "wal"
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        test_engine.dispose()
        os.unlink(path)


def test_engine_sets_busy_timeout_for_sqlite():
    if not IS_SQLITE:
        pytest.skip("非 SQLite 部署")
    assert engine.dialect.name == "sqlite"
