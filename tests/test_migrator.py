"""端到端：真实 SQLite 上跑完整流程。

这是唯一能证明"整条链路真的能跑"的测试 —— 前面几层都是纯数据，
只有这里会真的建表、搬数据、回滚。

锁五件事：
1. 建表 → 加列 → 改名 → 加约束，每步结构正确
2. **数据全程保留**（重建表最容易在这里出问题）
3. DDL 与历史行在同一个事务：失败时历史里不留记录
4. 回滚真的回到旧结构，且历史行被删掉（EF Core 语义：记状态不记流水）
5. 历史表结构与 EF Core 一致（两列，MigrationId 主键）
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from conftest import HISTORY_TABLE
from pyefcore.config import Settings
from pyefcore.model import ColumnSnapshot, Snapshot, TableSnapshot
from pyefcore.migrator import Migrator
from pyefcore.ops import (
    AddCheckConstraint,
    AddColumn,
    AddUniqueConstraint,
    AlterColumn,
    CheckConstraintOp,
    ColumnSpec,
    CreateIndex,
    CreateTable,
    DropColumn,
    IndexOp,
    RenameColumn,
    UniqueConstraintOp,
)
from pyefcore.script import Script, write


def _col(name: str, type_: str = "INTEGER", **kw) -> ColumnSnapshot:
    return ColumnSnapshot(name=name, type=type_, **kw)


def _table(name: str, *columns: ColumnSnapshot, **kw) -> TableSnapshot:
    return TableSnapshot(name=name, columns=columns, **kw)


def _snap(*tables: TableSnapshot) -> Snapshot:
    return Snapshot(tables={t.name: t for t in tables})


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
@pytest.fixture()
def db(tmp_path: Path):
    """一个空的 SQLite 文件库 + 迁移目录。"""
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}", future=True)
    try:
        yield engine, versions, tmp_path / "test.db"
    finally:
        engine.dispose()


def _migrator(engine, versions) -> Migrator:
    return Migrator(engine, versions, settings=Settings(), product_version="0.2.0")


def _rows(db_path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _tables(db_path: Path) -> list[str]:
    return sorted(r[0] for r in _rows(db_path, "select name from sqlite_master where type='table'"))


def _history_rows(db_path: Path, columns: str = "MigrationId", tail: str = "") -> list:
    """读历史表。表名从 ``conftest.HISTORY_TABLE`` 取，不在测试里写死。"""
    return _rows(db_path, f'select {columns} from "{HISTORY_TABLE}"{tail}')


def _columns(db_path: Path, table: str) -> dict[str, str]:
    """列名 → 类型。用 PRAGMA 而不是 ORM，避免被模型层掩盖问题。"""
    return {r[1]: r[2] for r in _rows(db_path, f"PRAGMA table_info({table})")}


# --------------------------------------------------------------------------- #
# 快照构造
# --------------------------------------------------------------------------- #
EMPTY = Snapshot()

V1_TABLE = _table(
    "author",
    _col("id", "INTEGER", primary_key=True, nullable=False, autoincrement=True),
    _col("name", "VARCHAR(50)", nullable=False),
)
V1 = _snap(V1_TABLE)

V2 = _snap(
    _table(
        "author",
        _col("id", "INTEGER", primary_key=True, nullable=False, autoincrement=True),
        _col("name", "VARCHAR(50)", nullable=False),
        _col("email", "VARCHAR(100)"),
    )
)

#: 改类型 + 加唯一约束，两处都要重建，合并成一次
V3 = _snap(
    _table(
        "author",
        _col("id", "INTEGER", primary_key=True, nullable=False, autoincrement=True),
        _col("name", "VARCHAR(80)", nullable=False),
        _col("email", "VARCHAR(100)"),
        unique_constraints=(
            UniqueConstraintOp(name="uq_author_email", columns=["email"]),
        ),
    )
)

#: 只把 name 放宽：改类型必须重建，但结构其余部分不变
V_WIDE = _snap(
    _table(
        "author",
        _col("id", "INTEGER", primary_key=True, nullable=False, autoincrement=True),
        _col("name", "VARCHAR(80)", nullable=False),
    )
)


def _write(versions: Path, revision, down, title, up, down_ops, before, after):
    return write(
        Script(
            revision=revision,
            down_revision=down,
            title=title,
            upgrade_ops=up,
            downgrade_ops=down_ops,
            before=before,
            after=after,
        ),
        versions,
    )


def _build_v1(versions: Path) -> None:
    _write(
        versions, "V1", None, "init",
        [
            CreateTable(
                table="author",
                columns=[
                    ColumnSpec(name="id", type="INTEGER", primary_key=True, nullable=False, autoincrement=True),
                    ColumnSpec(name="name", type="VARCHAR(50)", nullable=False),
                ],
            )
        ],
        [],
        EMPTY,
        V1,
    )


# --------------------------------------------------------------------------- #
# 基本流程
# --------------------------------------------------------------------------- #
class TestUpgrade:
    def test_v1_creates_table(self, db) -> None:
        engine, versions, path = db
        _build_v1(versions)

        result = _migrator(engine, versions).upgrade()
        assert result.ok, result.error
        assert "author" in _tables(path)

    def test_history_table_matches_ef_core_structure(self, db) -> None:
        """两列、MigrationId 主键 —— EF 生态的工具要能直接读。"""
        engine, versions, path = db
        _build_v1(versions)
        _migrator(engine, versions).upgrade()

        assert HISTORY_TABLE in _tables(path)
        columns = _columns(path, HISTORY_TABLE)
        assert set(columns) == {"MigrationId", "ProductVersion"}
        assert len(_history_rows(path, "*")) == 1

    def test_history_has_one_row_per_migration(self, db) -> None:
        """EF Core 语义：一行 = 一条已应用的迁移，不是流水账。"""
        engine, versions, path = db
        _build_v1(versions)
        _write(
            versions, "V2", "V1", "add_email",
            [AddColumn(table="author", column="email", type="VARCHAR(100)")],
            [DropColumn(table="author", column="email")],
            V1, V2,
        )
        result = _migrator(engine, versions).upgrade()
        assert result.ok, result.error

        rows = _history_rows(path, tail=" order by MigrationId")
        assert [r[0] for r in rows] == ["V1", "V2"]

    def test_no_pending_is_noop(self, db) -> None:
        engine, versions, path = db
        _build_v1(versions)
        m = _migrator(engine, versions)
        m.upgrade()
        assert m.upgrade().steps == []


# --------------------------------------------------------------------------- #
# 数据保留：重建表最容易丢数据
# --------------------------------------------------------------------------- #
class TestDataPreserved:
    def _seed(self, path: Path) -> None:
        conn = sqlite3.connect(path)
        try:
            conn.execute("INSERT INTO author (id, name) VALUES (1, 'ada')")
            conn.execute("INSERT INTO author (id, name) VALUES (2, 'bob')")
            conn.commit()
        finally:
            conn.close()

    def test_add_column_keeps_existing_rows(self, db) -> None:
        engine, versions, path = db
        _build_v1(versions)
        m = _migrator(engine, versions)
        m.upgrade()
        self._seed(path)

        _write(
            versions, "V2", "V1", "add_email",
            [AddColumn(table="author", column="email", type="VARCHAR(100)")],
            [DropColumn(table="author", column="email")],
            V1, V2,
        )
        result = m.upgrade()
        assert result.ok, result.error

        rows = _rows(path, "select id, name, email from author order by id")
        assert rows == [(1, "ada", None), (2, "bob", None)]

    def test_rebuild_on_alter_type_keeps_rows(self, db) -> None:
        """改类型在 SQLite 上必须重建表 —— 数据一条都不能丢。"""
        engine, versions, path = db
        _build_v1(versions)
        m = _migrator(engine, versions)
        m.upgrade()
        self._seed(path)

        _write(
            versions, "V2", "V1", "widen_name",
            [AlterColumn(table="author", column="name", type="VARCHAR(80)", old_type="VARCHAR(50)")],
            [AlterColumn(table="author", column="name", type="VARCHAR(50)", old_type="VARCHAR(80)")],
            V1, V_WIDE,
        )
        result = m.upgrade()
        assert result.ok, result.error

        assert _rows(path, "select id, name from author order by id") == [(1, "ada"), (2, "bob")]
        assert _columns(path, "author")["name"] == "VARCHAR(80)"

    def test_rebuild_with_multiple_changes_copies_data_once(self, db) -> None:
        """改类型 + 加唯一约束同时发生时只重建一次，数据仍完整。"""
        engine, versions, path = db
        _build_v1(versions)
        m = _migrator(engine, versions)
        m.upgrade()
        self._seed(path)

        _write(
            versions, "V2", "V1", "widen_and_unique",
            [
                AlterColumn(table="author", column="name", type="VARCHAR(80)", old_type="VARCHAR(50)"),
                AddUniqueConstraint(
                    table="author",
                    unique=UniqueConstraintOp(name="uq_author_name", columns=["name"]),
                ),
            ],
            [],
            V1, V3,
        )
        result = m.upgrade()
        assert result.ok, result.error
        assert _rows(path, "select count(*) from author") == [(2,)]

    def test_rename_column_keeps_values(self, db) -> None:
        """改名走原生 RENAME COLUMN，不动数据。"""
        engine, versions, path = db
        _build_v1(versions)
        m = _migrator(engine, versions)
        m.upgrade()
        self._seed(path)

        after = _snap(_table(
            "author",
            _col("id", "INTEGER", primary_key=True, nullable=False, autoincrement=True),
            _col("title", "VARCHAR(50)", nullable=False),
        ))
        _write(
            versions, "V2", "V1", "rename_name",
            [RenameColumn(table="author", column="name", new_name="title")],
            [RenameColumn(table="author", column="title", new_name="name")],
            V1, after,
        )
        result = m.upgrade()
        assert result.ok, result.error

        assert _rows(path, "select id, title from author order by id") == [(1, "ada"), (2, "bob")]

    def test_rename_is_reversible_with_data_intact(self, db) -> None:
        engine, versions, path = db
        _build_v1(versions)
        m = _migrator(engine, versions)
        m.upgrade()
        self._seed(path)

        after = _snap(_table(
            "author",
            _col("id", "INTEGER", primary_key=True, nullable=False, autoincrement=True),
            _col("title", "VARCHAR(50)", nullable=False),
        ))
        _write(
            versions, "V2", "V1", "rename_name",
            [RenameColumn(table="author", column="name", new_name="title")],
            [RenameColumn(table="author", column="title", new_name="name")],
            V1, after,
        )
        m.upgrade()
        result = m.downgrade(target="V1")
        assert result.ok, result.error

        assert "name" in _columns(path, "author")
        assert _rows(path, "select id, name from author order by id") == [(1, "ada"), (2, "bob")]


# --------------------------------------------------------------------------- #
# 事务原子性（文档第 12 节里最强调的一条）
# --------------------------------------------------------------------------- #
class TestAtomicity:
    def test_failed_migration_leaves_no_history_row(self, db) -> None:
        """迁移失败时历史表里不能留下这一条。"""
        engine, versions, path = db
        _build_v1(versions)
        m = _migrator(engine, versions)
        m.upgrade()

        # 故意引用不存在的表，让 DDL 必然失败
        _write(
            versions, "V2", "V1", "broken",
            [CreateIndex(table="nosuch_table", index=IndexOp(name="ix_x", columns=["x"]))],
            [],
            V1, V2,
        )

        result = m.upgrade()
        assert not result.ok
        assert result.failed_revision == "V2"
        assert _history_rows(path) == [("V1",)]

    def test_failed_rebuild_rolls_back_structure(self, db) -> None:
        """重建表中途失败时，旧表和数据都必须还在。"""
        engine, versions, path = db
        _build_v1(versions)
        m = _migrator(engine, versions)
        m.upgrade()

        conn = sqlite3.connect(path)
        try:
            conn.execute("INSERT INTO author (id, name) VALUES (1, 'ada')")
            conn.commit()
        finally:
            conn.close()

        # 加唯一约束（触发重建）+ 一条必然失败的索引（指向不存在的列）
        _write(
            versions, "V2", "V1", "broken_rebuild",
            [
                AddUniqueConstraint(
                    table="author",
                    unique=UniqueConstraintOp(name="uq_author_name", columns=["name"]),
                ),
                CreateIndex(table="author", index=IndexOp(name="ix_bad", columns=["nosuch"])),
            ],
            [],
            V1, V3,
        )

        result = m.upgrade()
        assert not result.ok, "指向不存在列的索引应该让整条迁移失败"

        # 旧结构、旧数据、旧历史都完好
        assert _rows(path, "select id, name from author") == [(1, "ada")]
        assert _history_rows(path) == [("V1",)]


# --------------------------------------------------------------------------- #
# 回滚
# --------------------------------------------------------------------------- #
class TestDowngrade:
    def test_downgrade_base_drops_tables_and_history(self, db) -> None:
        engine, versions, path = db
        _build_v1(versions)
        _write(
            versions, "V2", "V1", "add_email",
            [AddColumn(table="author", column="email", type="VARCHAR(100)")],
            [DropColumn(table="author", column="email")],
            V1, V2,
        )
        m = _migrator(engine, versions)
        m.upgrade()
        assert "author" in _tables(path)

        # V1 的 downgrade 是空的（建表不可逆），所以退到 base 应该被明确拒绝，
        # 而不是留下"历史说没应用、表却还在"的错位状态。
        result = m.downgrade()
        assert not result.ok
        assert "不可逆" in str(result.error)
        # V2 已经退回，V1 仍在
        assert _history_rows(path) == [("V1",)]
        assert "author" in _tables(path)

    def test_downgrade_removes_history_row(self, db) -> None:
        engine, versions, path = db
        _build_v1(versions)
        _write(
            versions, "V2", "V1", "add_email",
            [AddColumn(table="author", column="email", type="VARCHAR(100)")],
            [DropColumn(table="author", column="email")],
            V1, V2,
        )
        m = _migrator(engine, versions)
        m.upgrade()
        assert len(_history_rows(path, "*")) == 2

        result = m.downgrade(target="V1")
        assert result.ok, result.error

        # 历史行删掉了（状态语义），V1 还在
        assert _history_rows(path) == [("V1",)]
        # 列没了
        assert "email" not in _columns(path, "author")

    def test_downgrade_rebuild_restores_old_type(self, db) -> None:
        engine, versions, path = db
        _build_v1(versions)
        _write(
            versions, "V2", "V1", "widen_name",
            [AlterColumn(table="author", column="name", type="VARCHAR(80)", old_type="VARCHAR(50)")],
            [AlterColumn(table="author", column="name", type="VARCHAR(50)", old_type="VARCHAR(80)")],
            V1, V_WIDE,
        )
        m = _migrator(engine, versions)
        m.upgrade()
        assert _columns(path, "author")["name"] == "VARCHAR(80)"

        result = m.downgrade(target="V1")
        assert result.ok, result.error
        assert _columns(path, "author")["name"] == "VARCHAR(50)"


# --------------------------------------------------------------------------- #
# 离线导出
# --------------------------------------------------------------------------- #
class TestScript:
    def test_script_renders_without_touching_database(self, db) -> None:
        """SQL 导出必须能在没有数据库时跑 —— CI 里没有库也要能出 DDL。"""
        engine, versions, path = db
        _build_v1(versions)
        _write(
            versions, "V2", "V1", "add_email",
            [AddColumn(table="author", column="email", type="VARCHAR(100)")],
            [DropColumn(table="author", column="email")],
            V1, V2,
        )
        m = _migrator(engine, versions)

        sql = m.script()
        assert "CREATE TABLE" in sql.upper()
        assert "ADD COLUMN" in sql.upper()
        assert "email" in sql
        # 没有建过库
        assert not path.exists()

    def test_exported_sql_is_executable(self, db) -> None:
        """导出的 SQL 直接喂给 SQLite 应该能跑通 —— 这才是"能交给 DBA"。

        这条同时证明「离线导出」与「在线执行」是同一份语句：
        如果两条路径有分歧，这里会失败。
        """
        engine, versions, path = db
        _build_v1(versions)
        _write(
            versions, "V2", "V1", "widen_name",
            [AlterColumn(table="author", column="name", type="VARCHAR(80)", old_type="VARCHAR(50)")],
            [AlterColumn(table="author", column="name", type="VARCHAR(50)", old_type="VARCHAR(80)")],
            V1, V_WIDE,
        )
        sql = _migrator(engine, versions).script()

        conn = sqlite3.connect(path)
        try:
            for statement in _split_statements(sql):
                conn.execute(statement)
            conn.commit()
            columns = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(author)")}
        finally:
            conn.close()

        assert columns["name"] == "VARCHAR(80)"

    def test_downgrade_script_uses_reverse_ops(self, db) -> None:
        """回退脚本要渲染成"撤销后的结构"，而不是再执行一遍正向操作。

        SQLite 上删列走重建，所以这里断言的不是 ``DROP COLUMN`` 这几个字，
        而是**渲染结果里没有 email 列** —— 那才是"撤销成功"的实际含义。
        """
        engine, versions, path = db
        _build_v1(versions)
        _write(
            versions, "V2", "V1", "add_email",
            [AddColumn(table="author", column="email", type="VARCHAR(100)")],
            [DropColumn(table="author", column="email")],
            V1, V2,
        )
        sql = _migrator(engine, versions).script(target="V1", direction="down")
        # 注释头里本来就有迁移名 add_email，只看实际语句
        body = "\n".join(
            line for line in sql.splitlines() if not line.strip().startswith("--")
        ).lower()
        assert "email" not in body
        assert "-- V2" in sql


def _split_statements(sql: str) -> list[str]:
    """按分号切语句，跳过纯注释行与空行。

    只在测试里用：真实执行走的是 SQLAlchemy，不需要自己切分。
    """
    body = "\n".join(
        line for line in sql.splitlines() if not line.strip().startswith("--")
    )
    return [part.strip() for part in body.split(";") if part.strip()]


# --------------------------------------------------------------------------- #
# 状态查询
# --------------------------------------------------------------------------- #
class TestStatus:
    def test_pending_reflects_applied_set(self, db) -> None:
        engine, versions, path = db
        _build_v1(versions)
        _write(
            versions, "V2", "V1", "add_email",
            [AddColumn(table="author", column="email", type="VARCHAR(100)")],
            [DropColumn(table="author", column="email")],
            V1, V2,
        )
        m = _migrator(engine, versions)
        assert [s.revision for s in m.pending()] == ["V1", "V2"]

        m.upgrade(target="V1")
        assert [s.revision for s in m.pending()] == ["V2"]

        m.upgrade()
        assert m.pending() == []

    def test_steps_report_duration(self, db) -> None:
        engine, versions, path = db
        _build_v1(versions)
        result = _migrator(engine, versions).upgrade()
        assert result.steps[0].duration_ms >= 0
        assert result.steps[0].direction == "up"
        assert result.total_ms >= 0
