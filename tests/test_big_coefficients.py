"""大整数系数修复的回归测试。

覆盖:
- 登记权重限定有符号 64 位,越界 422;
- 试算产出越界(超 int64)分子 / 分母时不再 500,精确存储与往返;
- 试算 / 查询 / 签发三个接口返回同一组精确系数;
- 写库中途失败时事务回滚,库中只保留此前完整的方案;
- 旧版 INTEGER 卷在线迁移:编号 / 系数 / 签发状态保留,中断可重试。
"""
from __future__ import annotations

import sqlite3
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient

from app import db as dbmod
from app.main import app

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1


# ------------------------------------------------------------------ 辅助


def _big_scenario(client, k=4_000_000_000):
    """旧图 {E1:k, E2:2} 离线;候选 A={E1:k,E2:1}、B={E1:1,E2:k}。

    det = k^2-1,系数(k^2-2)/(k^2-1) 与 k/(k^2-1),k=4e9 时分子分母均超 int64。
    所有权重都在有符号 64 位内。
    """
    gid = client.post("/grids", json={"name": "big"}).json()["id"]
    client.post(f"/grids/{gid}/exposures", json={"labels": ["E1", "E2"]})
    client.post(
        f"/grids/{gid}/images",
        json={"name": "old", "kind": "stack", "readable": False,
              "weights": {"E1": k, "E2": 2}},
    )
    client.post(
        f"/grids/{gid}/images",
        json={"name": "A", "kind": "stack", "weights": {"E1": k, "E2": 1}},
    )
    client.post(
        f"/grids/{gid}/images",
        json={"name": "B", "kind": "stack", "weights": {"E1": 1, "E2": k}},
    )
    images = client.get(f"/grids/{gid}/images").json()["images"]
    old_id = next(i["id"] for i in images if i["name"] == "old")
    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old_id, "bad_exposures": []},
    )
    assert r.status_code == 201, r.text
    return images, r.json()


def _exact_combination(images, terms) -> dict[str, Fraction]:
    weights = {i["id"]: i["weights"] for i in images}
    total: dict[str, Fraction] = {}
    for t in terms:
        coef = Fraction(t["numerator"], t["denominator"])
        assert t["coefficient"] == str(coef)
        for label, w in weights[t["image_id"]].items():
            total[label] = total.get(label, Fraction(0)) + coef * w
    return {k: v for k, v in total.items() if v != 0}


# ------------------------------------------------------------------ 输入契约


def test_weights_must_fit_int64(client):
    gid = client.post("/grids", json={"name": "g"}).json()["id"]
    client.post(f"/grids/{gid}/exposures", json={"labels": ["E1"]})
    for bad in (INT64_MAX + 1, INT64_MIN - 1, 10**40):
        r = client.post(
            f"/grids/{gid}/images",
            json={"name": f"x-{bad}", "kind": "stack", "weights": {"E1": bad}},
        )
        assert r.status_code == 422, r.text
    # 边界值合法
    r = client.post(
        f"/grids/{gid}/images",
        json={"name": "edge", "kind": "stack", "weights": {"E1": INT64_MAX}},
    )
    assert r.status_code == 201, r.text


# ------------------------------------------------------- 越界系数:存得下、读得准


def test_oversized_coefficients_stored_exactly(client):
    images, plan = _big_scenario(client)
    terms = plan["terms"]
    # 至少一个分子或分母超出有符号 64 位(这正是旧版 500 的触发条件)
    assert any(
        not (INT64_MIN <= t["numerator"] <= INT64_MAX)
        or not (INT64_MIN <= t["denominator"] <= INT64_MAX)
        for t in terms
    )
    # 精确性:逐曝光组合必须等于旧图目标权重
    assert _exact_combination(images, terms) == {
        "E1": Fraction(4_000_000_000),
        "E2": Fraction(2),
    }


def test_physical_storage_is_decimal_text(client):
    _, plan = _big_scenario(client)
    conn = sqlite3.connect(dbmod.database_path())
    try:
        rows = conn.execute(
            "SELECT num, den, typeof(num), typeof(den) FROM plan_terms"
            " ORDER BY image_id"
        ).fetchall()
    finally:
        conn.close()
    assert rows, "plan_terms 应有数据"
    for num, den, num_type, den_type in rows:
        assert num_type == "text" and den_type == "text"
        # 十进制文本可无损还原为 Python 任意精度整数
        assert int(num) == int(num) and int(den) > 0
    assert [(r[0], r[1]) for r in rows] == [
        (str(t["numerator"]), str(t["denominator"])) for t in plan["terms"]
    ]


def test_three_endpoints_return_identical_coefficients(client):
    images, plan = _big_scenario(client)
    plan_id = plan["id"]
    got = client.get(f"/plans/{plan_id}").json()
    issued = client.post(f"/plans/{plan_id}/issue").json()
    for payload in (got, issued):
        assert payload["terms"] == plan["terms"]
    # 签发后再查一次,三接口(试算响应/查询/签发后查询)系数完全一致
    again = client.get(f"/plans/{plan_id}").json()
    assert again["terms"] == plan["terms"]
    assert again["status"] == "issued"
    # 类型与格式沿用旧契约:分子分母为 JSON 整数,coefficient 为分数字符串
    t = plan["terms"][0]
    assert isinstance(t["numerator"], int) and isinstance(t["denominator"], int)
    assert isinstance(t["coefficient"], str)
    assert t["coefficient"] == str(Fraction(t["numerator"], t["denominator"]))
    # 签发接口同样满足精确组合
    assert _exact_combination(images, issued["terms"]) == {
        "E1": Fraction(4_000_000_000),
        "E2": Fraction(2),
    }


def test_plan_survives_restart(client, tmp_path, monkeypatch):
    images, plan = _big_scenario(client)
    plan_id = plan["id"]
    expected = plan["terms"]

    # 重新走一遍 lifespan(init_db),等价于进程重启后加载同一个 SQLite 卷
    monkeypatch.setenv("DATABASE_PATH", dbmod.database_path())
    with TestClient(app) as restarted:
        got = restarted.get(f"/plans/{plan_id}").json()
        assert got["status"] == "computed"
        assert got["terms"] == expected
        issued = restarted.post(f"/plans/{plan_id}/issue").json()
        assert issued["status"] == "issued"
        assert issued["terms"] == expected


# ------------------------------------------------- 写失败:只保留此前完整的方案


def test_failed_write_rolls_back_entire_plan(client, monkeypatch):
    images, first = _big_scenario(client)
    first_id = first["id"]
    gid = images[0]["grid_id"]
    old_id = next(i["id"] for i in images if i["name"] == "old")

    # 让试算事务中第二条 plan_terms 写入失败,验证整笔事务回滚
    real_connect = dbmod.connect

    class FlakyConnection:
        """只代理 execute:第二次写 plan_terms 时抛错;
        commit/rollback/close 等事务方法一律透传真实连接。"""

        def __init__(self, inner):
            self._inner = inner
            self._inserts = 0

        def execute(self, sql, parameters=()):
            if sql.lstrip().upper().startswith("INSERT INTO PLAN_TERMS"):
                self._inserts += 1
                if self._inserts == 2:
                    raise sqlite3.OperationalError("injected write failure")
            return self._inner.execute(sql, parameters)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(dbmod, "connect", lambda: FlakyConnection(real_connect()))
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post(
            f"/grids/{gid}/reconstructions",
            json={"old_image_id": old_id, "bad_exposures": []},
        )
        assert r.status_code == 500
    monkeypatch.setattr(dbmod, "connect", real_connect)

    # 库中只保留此前完整的方案:失败的新计划无编号、无残行;旧方案完好可查
    conn = sqlite3.connect(dbmod.database_path())
    try:
        plan_ids = [r[0] for r in conn.execute("SELECT id FROM plans ORDER BY id")]
        assert plan_ids == [first_id]
        term_count = conn.execute(
            "SELECT count(*) FROM plan_terms WHERE plan_id = ?", (first_id,)
        ).fetchone()[0]
        assert term_count == len(first["terms"])
    finally:
        conn.close()
    with TestClient(app) as c:
        got = c.get(f"/plans/{first_id}").json()
        assert got["terms"] == first["terms"]
        # 失败计划未占用编号:下一个新方案编号紧接旧方案
        r = c.post(
            f"/grids/{gid}/reconstructions",
            json={"old_image_id": old_id, "bad_exposures": []},
        )
        assert r.status_code == 201
        assert r.json()["id"] == first_id + 1


# ----------------------------------------------------------- 旧卷在线迁移


LEGACY_SCHEMA = """
CREATE TABLE grids (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE);
CREATE TABLE exposures (id INTEGER PRIMARY KEY AUTOINCREMENT, grid_id INTEGER NOT NULL,
    label TEXT NOT NULL, UNIQUE (grid_id, label));
CREATE TABLE images (id INTEGER PRIMARY KEY AUTOINCREMENT, grid_id INTEGER NOT NULL,
    name TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('original','stack')),
    readable INTEGER NOT NULL DEFAULT 1, UNIQUE (grid_id, name));
CREATE TABLE image_weights (image_id INTEGER NOT NULL, exposure_id INTEGER NOT NULL,
    weight INTEGER NOT NULL CHECK (weight != 0), PRIMARY KEY (image_id, exposure_id));
CREATE TABLE plans (id INTEGER PRIMARY KEY AUTOINCREMENT, grid_id INTEGER NOT NULL,
    old_image_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'computed'
    CHECK (status IN ('computed','issued')), created_at TEXT NOT NULL, issued_at TEXT);
CREATE TABLE plan_bad_exposures (plan_id INTEGER NOT NULL, exposure_id INTEGER NOT NULL,
    PRIMARY KEY (plan_id, exposure_id));
CREATE TABLE plan_terms (plan_id INTEGER NOT NULL, image_id INTEGER NOT NULL,
    num INTEGER NOT NULL, den INTEGER NOT NULL CHECK (den > 0),
    PRIMARY KEY (plan_id, image_id));
"""


def _build_legacy_volume(path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.execute("INSERT INTO grids (id, name) VALUES (1, 'legacy-field')")
    conn.execute("INSERT INTO exposures (id, grid_id, label) VALUES (1,1,'E1')")
    conn.execute("INSERT INTO exposures (id, grid_id, label) VALUES (2,1,'E2')")
    conn.execute("INSERT INTO images (id, grid_id, name, kind, readable)"
                 " VALUES (1,1,'old','stack',0)")
    conn.execute("INSERT INTO images (id, grid_id, name, kind, readable)"
                 " VALUES (2,1,'A','stack',1)")
    conn.execute("INSERT INTO images (id, grid_id, name, kind, readable)"
                 " VALUES (3,1,'B','stack',1)")
    conn.execute("INSERT INTO image_weights VALUES (1,1,3),(1,2,1),"
                 "(2,1,2),(2,2,2),(3,2,1)")
    conn.execute("INSERT INTO plans (id, grid_id, old_image_id, status, created_at, issued_at)"
                 " VALUES (1,1,1,'issued','2026-01-01T00:00:00+00:00',"
                 "'2026-01-02T00:00:00+00:00')")
    conn.execute("INSERT INTO plans (id, grid_id, old_image_id, status, created_at)"
                 " VALUES (2,1,1,'computed','2026-01-03T00:00:00+00:00')")
    conn.execute("INSERT INTO plan_bad_exposures VALUES (1,2),(2,2)")
    conn.execute("INSERT INTO plan_terms VALUES (1,2,3,2),(1,3,-3,1),"
                 "(2,2,3,2),(2,3,-3,1)")
    conn.commit()
    conn.close()


def test_legacy_volume_migrates_and_preserves(tmp_path, monkeypatch):
    db_file = tmp_path / "legacy.db"
    _build_legacy_volume(str(db_file))
    monkeypatch.setenv("DATABASE_PATH", str(db_file))

    with TestClient(app) as c:
        p1 = c.get("/plans/1").json()
        assert p1["status"] == "issued"  # 签发状态保留
        assert [(t["image_name"], t["numerator"], t["denominator"], t["coefficient"])
                for t in p1["terms"]] == [
                    ("A", 3, 2, "3/2"), ("B", -3, 1, "-3")]
        p2 = c.get("/plans/2").json()
        assert p2["status"] == "computed" and p2["terms"] == p1["terms"]
        # 原编号、原规则:已签发幂等;未签发且用图可读 → 可签发
        assert c.post("/plans/1/issue").json()["status"] == "issued"
        assert c.post("/plans/2/issue").json()["status"] == "issued"

    conn = sqlite3.connect(str(db_file))
    try:
        cols = [r[2] for r in conn.execute("PRAGMA table_info(plan_terms)")]
        assert cols == ["INTEGER", "INTEGER", "TEXT", "TEXT"]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT count(*) FROM plan_terms").fetchone()[0] == 4
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    # 再次启动:迁移幂等
    with TestClient(app) as c:
        assert c.get("/plans/1").json()["terms"][0]["coefficient"] == "3/2"


def test_migration_is_retryable_after_interruption(tmp_path, monkeypatch):
    db_file = tmp_path / "interrupt.db"
    _build_legacy_volume(str(db_file))
    monkeypatch.setenv("DATABASE_PATH", str(db_file))

    real_migrate = dbmod._migrate_plan_terms_to_text

    class _Boom(Exception):
        pass

    def boom(conn):
        real_migrate(conn)
        raise _Boom("simulated crash before commit")

    monkeypatch.setattr(dbmod, "_migrate_plan_terms_to_text", boom)
    with pytest.raises(_Boom):
        dbmod.init_db()
    monkeypatch.setattr(dbmod, "_migrate_plan_terms_to_text", real_migrate)

    # 中断后旧卷原样保留
    conn = sqlite3.connect(str(db_file))
    try:
        cols = [r[2] for r in conn.execute("PRAGMA table_info(plan_terms)")]
        assert cols == ["INTEGER", "INTEGER", "INTEGER", "INTEGER"]
        rows = conn.execute(
            "SELECT plan_id, image_id, num, den FROM plan_terms ORDER BY 1,2"
        ).fetchall()
        assert rows == [(1, 2, 3, 2), (1, 3, -3, 1), (2, 2, 3, 2), (2, 3, -3, 1)]
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "plan_terms_old" not in names
    finally:
        conn.close()

    # 同一卷重试 → 迁移成功,数据无损
    dbmod.init_db()
    with TestClient(app) as c:
        p1 = c.get("/plans/1").json()
        assert p1["status"] == "issued"
        assert [(t["numerator"], t["denominator"]) for t in p1["terms"]] == [
            (3, 2), (-3, 1)]


def test_migration_when_only_legacy_plan_terms_exists(tmp_path, monkeypatch):
    """残缺旧卷:仅有 INTEGER 版 plan_terms、缺其余表,也应干净迁移、不产生同名表。"""
    db_file = tmp_path / "partial.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE grids (id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE);
        CREATE TABLE plan_terms (plan_id INTEGER NOT NULL, image_id INTEGER NOT NULL,
            num INTEGER NOT NULL, den INTEGER NOT NULL,
            PRIMARY KEY (plan_id, image_id));
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(db_file))

    dbmod.init_db()
    conn = sqlite3.connect(str(db_file))
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        assert names.count("plan_terms") == 1
        cols = [r[2] for r in conn.execute("PRAGMA table_info(plan_terms)")]
        assert cols == ["INTEGER", "INTEGER", "TEXT", "TEXT"]
        # 其余新表也已补齐
        for table in ("grids", "exposures", "images", "image_weights",
                      "plans", "plan_bad_exposures"):
            assert table in names
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
