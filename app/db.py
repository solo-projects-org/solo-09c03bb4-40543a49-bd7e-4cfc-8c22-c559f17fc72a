"""SQLite 存取层:连接管理、建表与旧卷在线迁移。

历史问题:``plan_terms.num/den`` 曾声明为 SQLite ``INTEGER``,只能存有符号 64 位
整数;但 ``fractions.Fraction`` 约分后的分子 / 分母无界,登记权重虽都在 int64 内,
组合求解后仍可能得到越界系数,写库时触发 ``OverflowError``(接口 500)。

修复方式:方案系数的分子 / 分母改为 **十进制文本(TEXT)** 存储,任意精度整数都能
精确保存、原样读回;响应模型中的 ``numerator`` / ``denominator`` 仍为 JSON 整数、
``coefficient`` 仍为分数字符串,类型与格式不变。

对旧版本写出的 SQLite 卷在启动时做一次性、可重试的在线迁移:重建 ``plan_terms``
为 TEXT 列并逐行搬运旧整数,全程单事务,中断后旧卷原样保留、可直接重试。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

# 当前 schema 版本(写在 PRAGMA user_version 中,仅用于识别迁移进度)
SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS grids (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS exposures (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id INTEGER NOT NULL REFERENCES grids (id),
    label   TEXT NOT NULL,
    UNIQUE (grid_id, label)
);

CREATE TABLE IF NOT EXISTS images (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id  INTEGER NOT NULL REFERENCES grids (id),
    name     TEXT NOT NULL,
    kind     TEXT NOT NULL CHECK (kind IN ('original', 'stack')),
    readable INTEGER NOT NULL DEFAULT 1,
    UNIQUE (grid_id, name)
);

CREATE TABLE IF NOT EXISTS image_weights (
    image_id    INTEGER NOT NULL REFERENCES images (id) ON DELETE CASCADE,
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    weight      INTEGER NOT NULL CHECK (weight != 0),
    PRIMARY KEY (image_id, exposure_id)
);

CREATE TABLE IF NOT EXISTS plans (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id      INTEGER NOT NULL REFERENCES grids (id),
    old_image_id INTEGER NOT NULL REFERENCES images (id),
    status       TEXT NOT NULL DEFAULT 'computed' CHECK (status IN ('computed', 'issued')),
    created_at   TEXT NOT NULL,
    issued_at    TEXT
);

CREATE TABLE IF NOT EXISTS plan_bad_exposures (
    plan_id     INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    PRIMARY KEY (plan_id, exposure_id)
);

-- 分子 / 分母用十进制文本存储,容纳任意精度整数;den 恒正由应用层保证
-- (Fraction.denominator 恒为正),不再使用受 64 位限制的 INTEGER 列与 CHECK。
CREATE TABLE IF NOT EXISTS plan_terms (
    plan_id  INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    image_id INTEGER NOT NULL REFERENCES images (id),
    num      TEXT NOT NULL,
    den      TEXT NOT NULL,
    PRIMARY KEY (plan_id, image_id)
);
"""


def database_path() -> str:
    return os.environ.get("DATABASE_PATH", "app.db")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(database_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    """事务性会话:正常退出提交,异常回滚,始终关闭连接。"""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _table_columns(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    return {
        r["name"]: (r["type"] or "").upper()
        for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _migrate_plan_terms_to_text(conn: sqlite3.Connection) -> None:
    """把旧版 INTEGER 版 ``plan_terms`` 重建为 TEXT 版并搬运数据。

    单事务执行;调用方负责包在事务里。重建期间临时关闭外键,完成后用
    ``foreign_key_check`` 复核,任一异常都会整体回滚,旧表原样保留。
    """
    cols = _table_columns(conn, "plan_terms")
    if not cols or (cols.get("num") == "TEXT" and cols.get("den") == "TEXT"):
        return  # 不存在(全新库,SCHEMA 已建 TEXT 版)或已是新版

    # 中断恢复:若上一轮留下半成品牌,先清掉再重来(正常路径下这些表不存在)
    conn.execute("DROP TABLE IF EXISTS plan_terms_new")
    conn.execute("DROP TABLE IF EXISTS plan_terms_old")

    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("ALTER TABLE plan_terms RENAME TO plan_terms_old")
        conn.execute(
            """
            CREATE TABLE plan_terms (
                plan_id  INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
                image_id INTEGER NOT NULL REFERENCES images (id),
                num      TEXT NOT NULL,
                den      TEXT NOT NULL,
                PRIMARY KEY (plan_id, image_id)
            )
            """
        )
        # 旧值为 int64 整数,CAST 成十进制文本;读出时再 int() 还原,精度无损
        conn.execute(
            """
            INSERT INTO plan_terms (plan_id, image_id, num, den)
            SELECT plan_id, image_id, CAST(num AS TEXT), CAST(den AS TEXT)
            FROM plan_terms_old
            """
        )
        conn.execute("DROP TABLE plan_terms_old")
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise sqlite3.IntegrityError(
                f"迁移后外键复核失败: {violations!r}"
            )
    finally:
        # 外键开关是连接级状态,迁移连接关闭即失效;这里显式恢复
        conn.execute("PRAGMA foreign_keys = ON")


def init_db() -> None:
    """建表并把旧版本卷升级到当前 schema(可安全重试)。"""
    path = database_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    # 迁移专用连接:foreign_keys 需在事务外切换,故与普通会话分开
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        # 先识别旧卷:旧版 plan_terms 的 num/den 为 INTEGER,需在 SCHEMA 的
        # CREATE TABLE IF NOT EXISTS 之前判断,避免新旧同名表并存
        legacy_terms = False
        cols = _table_columns(conn, "plan_terms")
        if cols and not (cols.get("num") == "TEXT" and cols.get("den") == "TEXT"):
            legacy_terms = True

        # 建齐缺失的表(全新库直接得到 TEXT 版 plan_terms)
        conn.executescript(SCHEMA)
        conn.commit()

        # 再做旧卷迁移;DDL 与数据搬运在同一事务内,中断整体回滚
        if legacy_terms:
            conn.execute("BEGIN")
            _migrate_plan_terms_to_text(conn)
            conn.commit()
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
