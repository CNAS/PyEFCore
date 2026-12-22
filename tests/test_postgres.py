"""真实 PostgreSQL 上的端到端测试。

与 ``test_migrator.py`` 的分工
-----------------------------
那边全部跑 SQLite，用 ``sqlite3`` 直接读结果；这里跑 PostgreSQL，
走的是**完全不同的方言路径**（原生 ``ALTER`` 而不是重建整表）。
两条路径都必须验证：SQLite 的重建逻辑最容易丢数据，
PostgreSQL 的原生 ALTER 逻辑最容易在"约束名 / 大小写 / 事务"上出错。

没有可用实例时整体跳过（``PYEFCORE_TEST_PG_URL`` 未设置）。
**这个夹具会 ``drop schema public cascade``，只能指向专用测试库。**

为什么这里不断言生成的 SQL 文本
------------------------------
SQL 文本由 ``test_sql.py`` 覆盖（纯渲染，不需要库）。这里只断言
"落了什么结构、数据还在不在、历史表怎么变" —— 那才是真库能证明的东西。
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from conftest import HISTORY_TABLE
from pyefcore.config import Settings
from pyefcore.model import ColumnSnapshot, Snapshot, TableSnapshot
from pyefcore.migrator import Migrator
from pyefcore.ops import (
    AddColumn,
    AddUniqueConstraint,
    AlterColumn,
    ColumnSpec,
    CreateTable,
    DropColumn,
    UniqueConstraintOp,
)
from pyefcore.script import Script, write


def _col(name: str, type_: str = "INTEGER", **kw) -> ColumnSnapshot:
    return ColumnSnapshot(name=name, type=type_, **kw)


def _table(name: str, *columns: ColumnSnapshot, **kw) -> TableSnapshot:
    return TableSnapshot(name=name, columns=columns, **kw)


def _snap(*tables: TableSnapshot) -> Snapshot:
    return Snapshot(tables={t.name: t for t in tables})


V1 = _snap(
    _table(
        "author",
        _col("id", primary_key=True),
        _col("name", "VARCHAR(50)", nullable=False),
    )
)
V2 = _snap(
    _table(
        "author",
        _col("id", primary_key=True),
        _col("name", "VARCHAR(50)", nullable=False),
        _col("email", "VARCHAR(120)", nullable=True),
    )
)


@pytest.fixture()
def pg(clean_pg: str, tmp_path):
    """干净的 PostgreSQL 库 + 迁移目录。"""
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    engine = create_engine(clean_pg, future=True)
    try:
        yield engine, versions
    finally:
        engine.dispose()


def _migrator(engine, versions) -> Migrator:
    return Migrator(
        engine,
        versions,
        settings=Settings(),
        product_version="0.2.0",
    )


def _script(revision, down, ops_up, ops_down, before, after) -> Script:
    return Script(
        revision=revision,
        down_revision=down,
        title=f"t_{revision.lower()}",
        upgrade_ops=ops_up,
        downgrade_ops=ops_down,
        before=before,
        after=after,
    )


def _columns(engine, table: str) -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "select column_name from information_schema.columns "
                "where table_name = :t order by ordinal_position"
            ),
            {"t": table},
        ).fetchall()
    return [row[0] for row in rows]


def _constraint_names(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "select conname from pg_constraint "
                "where conrelid = cast(:t as regclass)"
            ),
            {"t": table},
        ).fetchall()
    return {row[0] for row in rows}


# --------------------------------------------------------------------------- #
# 基本闭环
# --------------------------------------------------------------------------- #
def test_create_table_and_history(pg) -> None:
    engine, versions = pg
    write(_script("V1", None, [CreateTable(
        table="author",
        columns=[
            ColumnSpec(name="id", type="INTEGER", primary_key=True),
            ColumnSpec(name="name", type="VARCHAR(50)", nullable=False),
        ],
    )], [], Snapshot(), V1), versions)

    result = _migrator(engine, versions).upgrade()
    assert result.ok, result.error
    assert [s.revision for s in result.steps] == ["V1"]

    assert _columns(engine, "author") == ["id", "name"]
    with engine.connect() as conn:
        rows = conn.execute(text(f'select "MigrationId" from "{HISTORY_TABLE}"')).fetchall()
    assert [row[0] for row in rows] == ["V1"]


def test_native_alter_keeps_data(pg) -> None:
    """PostgreSQL 走原生 ``ALTER TABLE ADD COLUMN``，行数据必须原样保留。"""
    engine, versions = pg
    write(_script("V1", None, [CreateTable(
        table="author",
        columns=[
            ColumnSpec(name="id", type="INTEGER", primary_key=True),
            ColumnSpec(name="name", type="VARCHAR(50)", nullable=False),
        ],
    )], [], Snapshot(), V1), versions)
    write(_script("V2", "V1", [AddColumn(
        table="author", column="email", type="VARCHAR(120)", nullable=True,
    )], [DropColumn(table="author", column="email")], V1, V2), versions)

    migrator = _migrator(engine, versions)
    assert migrator.upgrade("V1").ok

    with engine.begin() as conn:
        conn.execute(text("insert into author (id, name) values (1, 'ada')"))

    result = migrator.upgrade()
    assert result.ok, result.error
    assert _columns(engine, "author") == ["id", "name", "email"]

    with engine.connect() as conn:
        rows = conn.execute(text("select id, name, email from author")).fetchall()
    assert rows == [(1, "ada", None)]


def test_downgrade_restores_structure_and_drops_history_row(pg) -> None:
    engine, versions = pg
    write(_script("V1", None, [CreateTable(
        table="author",
        columns=[
            ColumnSpec(name="id", type="INTEGER", primary_key=True),
            ColumnSpec(name="name", type="VARCHAR(50)", nullable=False),
        ],
    )], [], Snapshot(), V1), versions)
    write(_script("V2", "V1", [AddColumn(
        table="author", column="email", type="VARCHAR(120)", nullable=True,
    )], [DropColumn(table="author", column="email")], V1, V2), versions)

    migrator = _migrator(engine, versions)
    assert migrator.upgrade().ok
    assert migrator.downgrade("V1").ok

    assert _columns(engine, "author") == ["id", "name"]
    assert migrator.applied() == ["V1"]


# --------------------------------------------------------------------------- #
# 约束（PG 原生 ADD CONSTRAINT，与 SQLite 的重建路径完全不同）
# --------------------------------------------------------------------------- #
def test_add_unique_constraint_in_place(pg) -> None:
    engine, versions = pg
    write(_script("V1", None, [CreateTable(
        table="author",
        columns=[
            ColumnSpec(name="id", type="INTEGER", primary_key=True),
            ColumnSpec(name="name", type="VARCHAR(50)", nullable=False),
            ColumnSpec(name="email", type="VARCHAR(120)", nullable=True),
        ],
    )], [], Snapshot(), V1), versions)

    unique = UniqueConstraintOp(name="uq_author_email", columns=["email"])
    write(_script("V2", "V1", [AddUniqueConstraint(table="author", unique=unique)],
                  [], V1, V2), versions)

    migrator = _migrator(engine, versions)
    result = migrator.upgrade()
    assert result.ok, result.error
    assert "uq_author_email" in _constraint_names(engine, "author")

    # 唯一约束真的生效：重复值必须被拒
    with engine.begin() as conn:
        conn.execute(text("insert into author (id, name, email) values (1, 'a', 'x@y')"))
    with pytest.raises(Exception):
        with engine.begin() as conn:
            conn.execute(text("insert into author (id, name, email) values (2, 'b', 'x@y')"))


def test_alter_type_changes_column(pg) -> None:
    """``ALTER COLUMN TYPE`` 是 PG 独有的能力，SQLite 上只能重建表。"""
    engine, versions = pg
    write(_script("V1", None, [CreateTable(
        table="author",
        columns=[
            ColumnSpec(name="id", type="INTEGER", primary_key=True),
            ColumnSpec(name="name", type="VARCHAR(50)", nullable=False),
        ],
    )], [], Snapshot(), V1), versions)

    widened = _snap(
        _table(
            "author",
            _col("id", primary_key=True),
            _col("name", "VARCHAR(200)", nullable=False),
        )
    )
    write(_script("V2", "V1", [AlterColumn(
        table="author", column="name", type="VARCHAR(200)", old_type="VARCHAR(50)",
    )], [AlterColumn(
        table="author", column="name", type="VARCHAR(50)", old_type="VARCHAR(200)",
    )], V1, widened), versions)

    migrator = _migrator(engine, versions)
    result = migrator.upgrade()
    assert result.ok, result.error

    with engine.connect() as conn:
        length = conn.execute(
            text(
                "select character_maximum_length from information_schema.columns "
                "where table_name = 'author' and column_name = 'name'"
            )
        ).scalar()
    assert length == 200


# --------------------------------------------------------------------------- #
# 事务原子性（这是自研的核心卖点，必须在真库上验证）
# --------------------------------------------------------------------------- #
def test_failed_migration_leaves_no_history_row(pg) -> None:
    """DDL 执行失败时，历史行不能留下 —— 两者必须同生共死。"""
    engine, versions = pg
    write(_script("V1", None, [CreateTable(
        table="author",
        columns=[ColumnSpec(name="id", type="INTEGER", primary_key=True)],
    )], [], Snapshot(), V1), versions)

    # 对不存在的表加列：DDL 必然失败
    write(_script("V2", "V1", [AddColumn(
        table="no_such_table", column="x", type="INTEGER",
    )], [], V1, V2), versions)

    result = _migrator(engine, versions).upgrade()
    assert not result.ok

    with engine.connect() as conn:
        rows = conn.execute(text(f'select "MigrationId" from "{HISTORY_TABLE}"')).fetchall()
    # V1 成功记了，V2 失败不能记
    assert [row[0] for row in rows] == ["V1"]


def test_failed_downgrade_keeps_history_row(pg) -> None:
    """回退失败时不能把历史行删掉 —— 否则库会认为"未应用"，而结构其实没退。"""
    engine, versions = pg
    write(_script("V1", None, [CreateTable(
        table="author",
        columns=[ColumnSpec(name="id", type="INTEGER", primary_key=True)],
    )], [], Snapshot(), V1), versions)
    # 回退操作指向不存在的表
    write(_script("V2", "V1", [AddColumn(
        table="author", column="x", type="INTEGER",
    )], [DropColumn(table="no_such_table", column="x")], V1, V2), versions)

    migrator = _migrator(engine, versions)
    assert migrator.upgrade().ok
    assert not migrator.downgrade("V1").ok
    assert migrator.applied() == ["V1", "V2"]


# --------------------------------------------------------------------------- #
# 离线导出在 PG 方言下也可执行
# --------------------------------------------------------------------------- #
def test_exported_pg_sql_is_executable(pg, tmp_path) -> None:
    engine, versions = pg
    write(_script("V1", None, [CreateTable(
        table="author",
        columns=[
            ColumnSpec(name="id", type="INTEGER", primary_key=True),
            ColumnSpec(name="name", type="VARCHAR(50)", nullable=False),
        ],
    )], [], Snapshot(), V1), versions)

    # 离线渲染：不传 engine，只给方言名
    offline = Migrator(
        None, versions, settings=Settings(), dialect_name="postgresql"
    )
    sql = offline.script()
    assert "CREATE TABLE" in sql.upper()

    # 把导出的 SQL 原样丢给真库执行。
    # 注意：不能简单地按 ";" 切分后跳过"以 -- 开头"的段 —— 每段的开头是
    # ``-- V1: t_v1`` 这样的注释行，去掉注释前它确实以 ``--`` 开头，
    # 那样会把紧跟其后的 CREATE TABLE 一起跳掉。
    with engine.begin() as conn:
        conn.execute(text(sql))

    assert _columns(engine, "author") == ["id", "name"]
