"""SQL 生成的测试。

锁三件事：
1. 同一份操作在 SQLite 与 PostgreSQL 上生成**不同**的 DDL（这正是分层的意义）
2. SQLite 重建表流程完整：建临时表 → 搬数据 → 删旧表 → 改名 → 重建索引
3. 重建时只搬共有列（改名的列不会被悄悄搬错）

这些断言直接对着 SQL 文本，不执行。执行路径由 ``test_migrator.py`` 覆盖。
"""

from __future__ import annotations

import pytest
from sqlalchemy.dialects import postgresql, sqlite

from pyefcore.model import ColumnSnapshot, Snapshot, TableSnapshot
from pyefcore.ops import (
    AddCheckConstraint,
    AddColumn,
    AddForeignKey,
    AddUniqueConstraint,
    AlterColumn,
    CheckConstraintOp,
    ColumnSpec,
    CreateIndex,
    CreateTable,
    DropColumn,
    ForeignKey,
    IndexOp,
    UniqueConstraintOp,
)
from pyefcore.sql import dialect_for


def _col(name: str, type_: str = "INTEGER", **kw) -> ColumnSnapshot:
    return ColumnSnapshot(name=name, type=type_, **kw)


def _table(name: str, *columns: ColumnSnapshot, **kw) -> TableSnapshot:
    return TableSnapshot(name=name, columns=columns, **kw)


def _snap(*tables: TableSnapshot) -> Snapshot:
    return Snapshot(tables={t.name: t for t in tables})


BASE = _snap(
    _table(
        "author",
        _col("id", primary_key=True, nullable=False),
        _col("name", "VARCHAR(50)", nullable=False),
        _col("email", "VARCHAR(100)"),
    )
)


def _render(ops, before, after, name: str) -> list[str]:
    d = dialect_for(None, name, dialect=_sqla_dialect(name))
    return d.render(ops, before=before, after=after)


def _sqla_dialect(name: str):
    return sqlite.dialect() if name == "sqlite" else postgresql.dialect()


def _joined(statements: list[str]) -> str:
    return "\n".join(statements)


# --------------------------------------------------------------------------- #
# 能力差距
# --------------------------------------------------------------------------- #
class TestDialectCapability:
    def test_sqlite_cannot_alter_constraint(self) -> None:
        """SQLite 没有 ADD CONSTRAINT。声明错了会让迁移在运行时报语法错。"""
        assert dialect_for(None, "sqlite").supports_alter_constraint is False
        assert dialect_for(None, "postgresql").supports_alter_constraint is True

    def test_unknown_dialect_rejected_with_supported_list(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            dialect_for(None, "mysql")
        assert "sqlite" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# 加列：两种方言都能原地做
# --------------------------------------------------------------------------- #
class TestAddColumn:
    def test_both_sqlite_and_pg_use_add_column(self) -> None:
        after = _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(50)", nullable=False),
                _col("email", "VARCHAR(100)"),
                _col("bio", "TEXT"),
            )
        )
        op = AddColumn(table="author", column="bio", type="TEXT")

        for name in ("sqlite", "postgresql"):
            sql = _joined(_render([op], BASE, after, name))
            assert "ADD COLUMN" in sql.upper(), name
            assert "bio" in sql, name
            assert "TEXT" in sql.upper(), name

    def test_not_null_with_default_is_rendered(self) -> None:
        after = _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(50)", nullable=False),
                _col("status", "VARCHAR(10)", nullable=False, server_default="'new'"),
            )
        )
        op = AddColumn(
            table="author", column="status", type="VARCHAR(10)",
            nullable=False, server_default="'new'",
        )
        sql = _joined(_render([op], BASE, after, "sqlite")).upper()
        assert "NOT NULL" in sql
        assert "DEFAULT" in sql


# --------------------------------------------------------------------------- #
# 改类型：SQLite 重建，PG 原地
# --------------------------------------------------------------------------- #
class TestAlterColumn:
    def _after(self) -> Snapshot:
        return _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(80)", nullable=False),
                _col("email", "VARCHAR(100)"),
            )
        )

    def test_pg_uses_native_alter_type(self) -> None:
        op = AlterColumn(
            table="author", column="name", type="VARCHAR(80)",
            old_type="VARCHAR(50)",
        )
        sql = _joined(_render([op], BASE, self._after(), "postgresql")).upper()
        assert "ALTER COLUMN" in sql
        assert "TYPE VARCHAR(80)" in sql
        assert "CREATE TABLE" not in sql

    def test_sqlite_rebuilds_instead_of_alter(self) -> None:
        """SQLite 上没有 ``ALTER COLUMN``，必须走重建。"""
        op = AlterColumn(
            table="author", column="name", type="VARCHAR(80)",
            old_type="VARCHAR(50)",
        )
        sql = _joined(_render([op], BASE, self._after(), "sqlite")).upper()
        assert "ALTER COLUMN" not in sql
        assert "CREATE TABLE" in sql
        assert "DROP TABLE" in sql
        assert "RENAME TO" in sql

    def test_sqlite_rebuild_copies_only_shared_columns(self) -> None:
        """重建时只搬两边都有的列；改名后的新列不会被当成旧列来搬。

        SQLAlchemy 只对保留字与非小写标识符加引号，所以这里比对裸列名。
        """
        before = _snap(_table("t", _col("id", primary_key=True), _col("old_name", "TEXT")))
        after = _snap(
            _table(
                "t",
                _col("id", primary_key=True),
                _col("new_name", "VARCHAR(20)"),
            )
        )
        op = AlterColumn(table="t", column="new_name", type="VARCHAR(20)")
        sql = _joined(_render([op], before, after, "sqlite"))

        insert_line = next(line for line in sql.splitlines() if line.startswith("INSERT INTO"))
        assert "id" in insert_line
        assert "old_name" not in insert_line
        assert "new_name" not in insert_line


# --------------------------------------------------------------------------- #
# 约束：SQLite 只能重建
# --------------------------------------------------------------------------- #
class TestConstraints:
    def _after(self) -> Snapshot:
        return _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(50)", nullable=False),
                _col("email", "VARCHAR(100)"),
                unique_constraints=(
                    UniqueConstraintOp(name="uq_author_email", columns=["email"]),
                ),
            )
        )

    def test_pg_adds_constraint_in_place(self) -> None:
        op = AddUniqueConstraint(
            table="author", unique=UniqueConstraintOp(name="uq_author_email", columns=["email"])
        )
        sql = _joined(_render([op], BASE, self._after(), "postgresql")).upper()
        assert "ADD CONSTRAINT" in sql
        assert "UQ_AUTHOR_EMAIL" in sql

    def test_sqlite_rebuilds_and_keeps_constraint(self) -> None:
        op = AddUniqueConstraint(
            table="author", unique=UniqueConstraintOp(name="uq_author_email", columns=["email"])
        )
        sql = _joined(_render([op], BASE, self._after(), "sqlite"))
        assert "ADD CONSTRAINT" not in sql.upper()
        # 新表定义里必须带这条约束，否则"加了约束"这件事在重建后消失
        assert "uq_author_email" in sql


# --------------------------------------------------------------------------- #
# 重建：合并与顺序
# --------------------------------------------------------------------------- #
class TestRebuildMerging:
    def test_multiple_changes_on_one_table_rebuild_once(self) -> None:
        """一张表上改三处，只应搬一次数据。"""
        after = _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(80)", nullable=False),
                _col("note", "TEXT"),
                check_constraints=(CheckConstraintOp(name="ck_author_id", sqltext="id > 0"),),
            )
        )
        ops = [
            AlterColumn(table="author", column="name", type="VARCHAR(80)", old_type="VARCHAR(50)"),
            DropColumn(table="author", column="email"),
            AddCheckConstraint(
                table="author",
                check=CheckConstraintOp(name="ck_author_id", sqltext="id > 0"),
            ),
        ]
        sql = _joined(_render(ops, BASE, after, "sqlite"))
        assert sql.upper().count("INSERT INTO") == 1, "同一张表被重建了多次"

    def test_indexes_recreated_after_rename(self) -> None:
        """索引必须在改名之后重建，否则索引绑的还是临时表名。"""
        before = _snap(
            _table(
                "author",
                _col("id", primary_key=True),
                _col("email", "TEXT"),
                indexes=(IndexOp(name="ix_author_email", columns=["email"]),),
            )
        )
        after = _snap(
            _table(
                "author",
                _col("id", primary_key=True),
                _col("email", "VARCHAR(200)"),
                indexes=(IndexOp(name="ix_author_email", columns=["email"]),),
            )
        )
        op = AlterColumn(table="author", column="email", type="VARCHAR(200)", old_type="TEXT")
        sql = _joined(_render([op], before, after, "sqlite"))
        rename_at = sql.upper().index("RENAME TO")
        index_at = sql.upper().index("CREATE INDEX")
        assert index_at > rename_at, "索引建在了改名之前，会绑到临时表上"

    def test_drop_column_covered_by_rebuild_is_not_executed_twice(self) -> None:
        """重建已经覆盖了删列，不应再单独执行一次 DROP COLUMN。"""
        after = _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(80)", nullable=False),
            )
        )
        ops = [
            AlterColumn(table="author", column="name", type="VARCHAR(80)", old_type="VARCHAR(50)"),
            DropColumn(table="author", column="email"),
        ]
        sql = _joined(_render(ops, BASE, after, "sqlite")).upper()
        assert "DROP COLUMN" not in sql


# --------------------------------------------------------------------------- #
# 建表与索引
# --------------------------------------------------------------------------- #
class TestCreate:
    def test_create_table_includes_columns_and_pk(self) -> None:
        from pyefcore.ops import ColumnSpec, CreateTable as CreateTableOp

        op = CreateTableOp(
            table="gadget",
            columns=[
                ColumnSpec(name="id", type="INTEGER", primary_key=True, nullable=False),
                ColumnSpec(name="label", type="VARCHAR(30)", nullable=False),
            ],
        )
        sql = _joined(_render([op], Snapshot(), Snapshot(), "sqlite")).upper()
        assert "CREATE TABLE GADGET" in sql or 'CREATE TABLE "GADGET"' in sql
        assert "PRIMARY KEY" in sql

    def test_create_index_with_where(self) -> None:
        op = CreateIndex(
            table="author",
            index=IndexOp(name="ix_author_email", columns=["email"], where="email IS NOT NULL"),
        )
        sql = _joined(_render([op], BASE, BASE, "sqlite")).upper()
        assert "CREATE INDEX" in sql
        assert "WHERE" in sql


# --------------------------------------------------------------------------- #
# 外键
# --------------------------------------------------------------------------- #
class TestForeignKey:
    def test_pg_add_foreign_key_renders_reference(self) -> None:
        after = _snap(
            _table("parent", _col("id", primary_key=True)),
            _table(
                "child",
                _col("id", primary_key=True),
                _col("parent_id"),
                foreign_keys=(
                    ForeignKey(
                        name="fk_child_parent_id_parent",
                        columns=["parent_id"],
                        referred_table="parent",
                        referred_columns=["id"],
                        ondelete="CASCADE",
                    ),
                ),
            ),
        )
        before = _snap(
            _table("parent", _col("id", primary_key=True)),
            _table("child", _col("id", primary_key=True), _col("parent_id")),
        )
        op = AddForeignKey(
            table="child",
            foreign_key=ForeignKey(
                name="fk_child_parent_id_parent",
                columns=["parent_id"],
                referred_table="parent",
                referred_columns=["id"],
                ondelete="CASCADE",
            ),
        )
        sql = _joined(_render([op], before, after, "postgresql")).upper()
        assert "FOREIGN KEY" in sql
        assert "REFERENCES PARENT" in sql
        assert "ON DELETE CASCADE" in sql


# --------------------------------------------------------------------------- #
# 默认值：字面量 vs SQL 表达式
# --------------------------------------------------------------------------- #
class TestServerDefaultRendering:
    """默认值渲染必须区分字面量与表达式。

    回归一个在真实 PostgreSQL 上复现过的缺陷：``server_default=func.now()``
    被渲染成 ``DEFAULT 'now()'`` —— 建表时间固化成常量，隔 3 秒插两行
    时间完全相同，``now()`` 完全失效。

    两个来源都要覆盖：``CreateTable``（从快照重建）与 ``AddColumn``（加列）。
    """

    def test_create_table_renders_function_default_as_expression(self) -> None:
        after = _snap(
            _table(
                "event",
                _col("id", primary_key=True, nullable=False),
                _col("created", "TIMESTAMP", server_default="now()"),
            )
        )
        sql = _joined(_render([CreateTable(table="event", columns=[
            ColumnSpec(name="id", type="INTEGER", primary_key=True, nullable=False),
            ColumnSpec(name="created", type="TIMESTAMP", server_default="now()"),
        ])], _snap(), after, "postgresql"))
        assert "DEFAULT now()" in sql
        # 关键断言：不能被包成字符串字面量
        assert "'now()'" not in sql

    def test_create_table_renders_string_default_quoted(self) -> None:
        after = _snap(
            _table(
                "event",
                _col("id", primary_key=True, nullable=False),
                _col("status", "VARCHAR(10)", server_default="'new'"),
            )
        )
        sql = _joined(_render([CreateTable(table="event", columns=[
            ColumnSpec(name="id", type="INTEGER", primary_key=True, nullable=False),
            ColumnSpec(name="status", type="VARCHAR(10)", server_default="'new'"),
        ])], _snap(), after, "postgresql"))
        assert "DEFAULT 'new'" in sql
        # 不能变成 '''new'''
        assert "'''new'''" not in sql

    def test_add_column_renders_function_default_as_expression(self) -> None:
        before = _snap(_table("event", _col("id", primary_key=True, nullable=False)))
        after = _snap(
            _table(
                "event",
                _col("id", primary_key=True, nullable=False),
                _col("created", "TIMESTAMP", server_default="now()"),
            )
        )
        op = AddColumn(table="event", column="created", type="TIMESTAMP",
                       server_default="now()")
        sql = _joined(_render([op], before, after, "postgresql"))
        assert "DEFAULT now()" in sql
        assert "'now()'" not in sql
