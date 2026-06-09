"""
SQL Server connection pool and query execution.
"""

import time
import threading
import pymssql
from app.core.config import settings
from app.core.logger import get_logger

logger = get_logger("db")

config = {
    "server":   settings.DB_SERVER,
    "database": settings.DB_NAME,
    "user":     settings.DB_USER,
    "password": settings.DB_PASSWORD,
    "port":     settings.DB_PORT,
    "login_timeout":   30,
    "timeout":         300,
}

_pool = None
_is_connecting = False
_lock = threading.Lock()


def get_pool():
    global _pool, _is_connecting

    if _pool is not None:
        try:
            cursor = _pool.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            cursor.close()
            return _pool
        except Exception:
            _pool = None

    with _lock:
        if _is_connecting:
            pass
        
        if _pool is not None:
            try:
                cursor = _pool.cursor()
                cursor.execute("SELECT 1")
                cursor.fetchone()
                cursor.close()
                return _pool
            except Exception:
                try:
                    _pool.close()
                except Exception:
                    pass
                _pool = None

        _is_connecting = True
        logger.info(f"Connecting to SQL Server → {config['server']}:{config['port']}/{config['database']}")

        conn_params = {
            "server": config["server"],
            "database": config["database"],
            "port": config["port"],
            "login_timeout": config["login_timeout"],
            "timeout": config["timeout"],
            "as_dict": True,
        }
        if config.get("user") and config["user"].strip():
            conn_params["user"] = config["user"]
            if config.get("password"):
                conn_params["password"] = config["password"]

        try:
            _pool = pymssql.connect(**conn_params)
            logger.info(f"[OK] SQL Server connected → {config['server']}:{config['port']}/{config['database']}")
            _is_connecting = False
            return _pool

        except Exception as err:
            _is_connecting = False
            _pool = None
            logger.error(f"DB Connection Error: {err}")
            raise err


def execute_query(query_text, timeout_ms=300000, retries=2):
    for attempt in range(retries + 1):
        try:
            conn = get_pool()
            cursor = conn.cursor(as_dict=True)
            timeout_sec = max(1, timeout_ms // 1000)

            try:
                session_cursor = conn.cursor()
                session_cursor.execute(
                    "SET NOCOUNT ON; SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED; SET ARITHABORT ON;"
                )
                session_cursor.close()
            except Exception:
                pass

            cursor.execute(query_text)
            rows = cursor.fetchall()
            cursor.close()

            return rows

        except Exception as err:
            err_msg = str(err)
            is_conn_err = any(s in err_msg for s in [
                "Connection is closed",
                "Failed to connect",
                "ECONNRESET",
                "ETIMEDOUT",
                "socket hang up",
                "Adaptive Server connection failed",
                "Net-Lib error",
                "Connection reset",
                "connection timed out",
            ])

            if is_conn_err and attempt < retries:
                logger.warning(f"DB reconnecting (attempt {attempt + 1}/{retries})...")
                global _pool
                _pool = None
                time.sleep(1 * (attempt + 1))
                continue
            logger.error(f"DB query failed: {err_msg}")
            raise err


def connect_db():
    return get_pool()
