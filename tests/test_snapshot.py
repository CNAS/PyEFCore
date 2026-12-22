"""模型快照的测试。

锁三件事：
1. ``MetaData`` → 快照，只抽数据库看得见的（导航属性不进快照）
2. JSON 往返无损，**包括列顺序**
3. 无名约束被明确拒绝，而不是生成一堆错误的迁移
"""

from __future__ import annotations

import pytest
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
)

from pyefcore.model import DEFAULT_NAMING_CONVENTION, Snapshot


def _metadata(*, named: bool = True) -> MetaData:
    md = MetaData(naming_convention=DEFAULT_NAMING_CONVENTION) if named else MetaData()
    Table(
        "author",
        md,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False),
        Column("email", String(100)),
        UniqueConstraint("email"),
        comment="作者",
    )
    Table(
        "book",
        md,
        Column("id", Integer, primary_key=True),
        Column("title", String(80), nullable=False),
        Column("author_id", Integer, ForeignKey("author.id", ondelete="CASCADE")),
        CheckConstraint("id > 0", name="id_positive"),
        Index("ix_book_title", "title"),
    )
    return md


class TestExtraction:
    def test_captures_tables_and_columns(self) -> None:
        snap = Snapshot.from_metadata(_metadata())
        assert sorted(snap.tables) == ["author", "book"]

        author = snap.table("author")
        assert author is not None
        assert author.column_names == ("id", "name", "email")
        assert author.column("name").nullable is False
        assert author.comment == "作者"

    def test_captures_foreign_key_details(self) -> None:
        snap = Snapshot.from_metadata(_metadata())
        book = snap.table("book")
        assert len(book.foreign_keys) == 1
        fk = book.foreign_keys[0]
        assert fk.name == "fk_book_author_id_author"
        assert fk.columns == ["author_id"]
        assert fk.referred_table == "author"
        assert fk.referred_columns == ["id"]
        # ondelete 必须保留：它改变删除父行时的行为
        assert fk.ondelete == "CASCADE"

    def test_captures_unique_check_and_index(self) -> None:
        snap = Snapshot.from_metadata(_metadata())
        author = snap.table("author")
        assert [u.name for u in author.unique_constraints] == ["uq_author_email"]

        book = snap.table("book")
        assert [c.name for c in book.check_constraints] == ["ck_book_id_positive"]
        assert [i.name for i in book.indexes] == ["ix_book_title"]

    def test_autoincrement_is_not_true_for_every_column(self) -> None:
        """``Column.autoincrement`` 默认是字符串 ``"auto"``。

        直接用 ``bool()`` 会把每一列都标成自增，这个坑必须锁住。
        """
        snap = Snapshot.from_metadata(_metadata())
        for table in snap.tables.values():
            for col in table.columns:
                assert col.autoincrement is False, f"{table.name}.{col.name} 被误标为自增"

    def test_empty_metadata(self) -> None:
        snap = Snapshot.from_metadata(MetaData())
        assert snap.is_empty()


class TestRoundtrip:
    def test_json_roundtrip_is_lossless(self) -> None:
        snap = Snapshot.from_metadata(_metadata())
        assert Snapshot.from_json(snap.to_json()) == snap

    def test_column_order_is_preserved(self) -> None:
        """列顺序有语义，不能因为 JSON 排序就丢掉。

        用字典存列 + ``sort_keys=True`` 会让 email 排到 id 前面，
        反序列化后的快照与原快照不等。
        """
        snap = Snapshot.from_metadata(_metadata())
        restored = Snapshot.from_json(snap.to_json())
        assert restored.table("author").column_names == ("id", "name", "email")
        assert restored.table("book").column_names == ("id", "title", "author_id")

    def test_unknown_version_rejected(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            Snapshot.from_dict({"version": 999, "tables": {}})
        assert "版本" in str(excinfo.value)

    def test_empty_snapshot_roundtrip(self) -> None:
        snap = Snapshot()
        assert Snapshot.from_json(snap.to_json()) == snap


class TestNamingRequirement:
    def test_unnamed_constraints_rejected(self) -> None:
        """无名外键会让每次 diff 都判成"删掉再建"，必须提前拦住。"""
        with pytest.raises(ValueError) as excinfo:
            Snapshot.from_metadata(_metadata(named=False))
        message = str(excinfo.value)
        assert "naming_convention" in message

    def test_named_constraints_accepted(self) -> None:
        Snapshot.from_metadata(_metadata(named=True))  # 不该抛错


class TestServerDefaultKinds:
    """``server_default`` 必须区分**字面量**与**SQL 表达式**。

    这是一个真实缺陷的回归测试：直接 ``str(arg)`` 会把 ``func.now()``
    变成裸文本 ``now()``，回填时按字面量加引号，DDL 就成了
    ``DEFAULT 'now()'``。建表时间被固化成常量 —— 隔几秒插两行，
    时间完全相同。真实 PG 上复现过。
    """

    def _snapshot_of(self, *columns):
        from sqlalchemy import MetaData, Table

        md = MetaData(naming_convention=DEFAULT_NAMING_CONVENTION)
        Table("t", md, *columns)
        return Snapshot.from_metadata(md)

    def test_function_default_kept_as_expression(self) -> None:
        """``func.now()`` 存成 ``now()``（表达式），不能带引号。"""
        from sqlalchemy import Column, Integer, func

        snap = self._snapshot_of(
            Column("id", Integer, primary_key=True),
            Column("created", Integer, server_default=func.now()),
        )
        stored = snap.table("t").column("created").server_default
        assert stored == "now()"
        assert "'" not in stored

    def test_string_default_gets_quoted(self) -> None:
        """字符串字面量必须补引号，否则 ``new`` 会被当标识符。"""
        from sqlalchemy import Column, Integer, String

        snap = self._snapshot_of(
            Column("id", Integer, primary_key=True),
            Column("status", String(10), server_default="new"),
        )
        assert snap.table("t").column("status").server_default == "'new'"

    def test_already_quoted_string_not_double_quoted(self) -> None:
        """用户自己写了引号时不能重复加，否则变成 ``'''new'''``。"""
        from sqlalchemy import Column, Integer, String

        snap = self._snapshot_of(
            Column("id", Integer, primary_key=True),
            Column("status", String(10), server_default="'new'"),
        )
        assert snap.table("t").column("status").server_default == "'new'"

    def test_text_expression_preserved(self) -> None:
        """``text()`` 包着的表达式原样保留。"""
        from sqlalchemy import Column, DateTime, Integer, text

        snap = self._snapshot_of(
            Column("id", Integer, primary_key=True),
            Column("ts", DateTime, server_default=text("CURRENT_TIMESTAMP")),
        )
        assert snap.table("t").column("ts").server_default == "CURRENT_TIMESTAMP"
