from __future__ import annotations

import pymysql
from pymysql.cursors import DictCursor

from .config import DBConfig


def connect(cfg: DBConfig, autocommit: bool = False) -> pymysql.connections.Connection:
    kwargs = dict(
        host=cfg.host,
        port=cfg.port,
        user=cfg.user,
        password=cfg.password,
        database=cfg.database,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=autocommit,
        connect_timeout=15,
        read_timeout=300,
        write_timeout=300,
    )
    if cfg.ssl_ca:
        kwargs["ssl"] = {"ca": cfg.ssl_ca}
    return pymysql.connect(**kwargs)
