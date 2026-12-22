"""MariaDB 連線池與游標。"""

import threading
import time
from contextlib import contextmanager

from mysql.connector import Error, pooling

import bot_logging
import config


def safe_db_call(operation):
    """Cleanup on a dropped connection must not hide the original failure."""
    try:
        operation()
    except Error:
        bot_logging.logger.warning("資料庫資源清理失敗", exc_info=True)


def close_db_resources(cursor, connection):
    if cursor is not None:
        safe_db_call(cursor.close)
    if connection is not None:
        safe_db_call(connection.close)


@contextmanager
def database_cursor(*, write=False, dictionary=False):
    connection = get_db_connection()
    if connection is None:
        raise Error("無法連接資料庫")
    cursor = None
    try:
        cursor = connection.cursor(dictionary=dictionary, buffered=True)
        yield cursor
        if write:
            connection.commit()
    except Exception:
        if write:
            safe_db_call(connection.rollback)
        raise
    finally:
        close_db_resources(cursor, connection)


db_pool = None
DB_POOL_RETRY_SECONDS = 30
_pool_lock = threading.Lock()
_pool_requested = False
_pool_failed_at = None


def _create_pool():
    """Create the pool. The caller must hold _pool_lock."""
    global db_pool, _pool_failed_at
    try:
        db_pool = pooling.MySQLConnectionPool(
            pool_name="twilight_pool",
            pool_size=10,
            pool_reset_session=True,
            **config.DB_CONFIG
        )
        _pool_failed_at = None
        bot_logging.logger.info("✅ 資料庫連接池建立成功")
    except Error as e:
        bot_logging.logger.error(f"❌ 資料庫連接池建立失敗: {e}")
        db_pool = None
        _pool_failed_at = time.monotonic()


def initialize_database():
    global _pool_requested
    with _pool_lock:
        _pool_requested = True
        _create_pool()


def _retry_pool():
    """Retry a failed startup pool, at most once per cooldown period."""
    # Do not queue other worker threads behind an attempt that may time out.
    if not _pool_requested or not _pool_lock.acquire(blocking=False):
        return db_pool
    try:
        if db_pool is None and (_pool_failed_at is None
                                or time.monotonic() - _pool_failed_at >= DB_POOL_RETRY_SECONDS):
            _create_pool()
        return db_pool
    finally:
        _pool_lock.release()


# --- 資料庫連接函數 ---
def get_db_connection():
    """從連接池獲取資料庫連接"""
    pool = db_pool or _retry_pool()
    if not pool:
        return None
    try:
        return pool.get_connection()
    except Error as e:
        bot_logging.logger.error(f"❌ 從連接池獲取資料庫連接失敗: {e}")
        return None
