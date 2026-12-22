"""迁移操作对象的测试。

这组测试锁三件事：
1. 构造时校验（写错立刻报错，不是执行到一半才炸）
2. JSON 往返无损（迁移脚本与快照都靠它）
3. ``inverse()`` 语义正确（降级怎么写由操作自己决定）
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from pyefcore import ops


def _all_ops():
    """覆盖面尽可能全的一组操作，用于往返测试。"""
    fk = ops.ForeignKey(
        name="fk_book_author_id_author",
        columns=["author_id"],
        referred_table="author",
        referred_columns=["id"],
        ondelete="CASCADE",
    )
    return [
        ops.CreateTable(
            table="author",
            columns=[
                ops.ColumnSpec(name="id", type="INTEGER", primary_key=True, nullable=False),
                ops.ColumnSpec(name="name", type="VARCHAR(50)", nullable=False),
            ],
            comment="作者",
        ),
        ops.DropTable(table="obsolete"),
        ops.RenameTable(table="old_name", new_name="new_name"),
        ops.AddColumn(table="author", column="email", type="VARCHAR(100)"),
        ops.DropColumn(table="author", column="legacy"),
        ops.AlterColumn(
            table="author",
            column="name",
            type="VARCHAR(80)",
            nullable=False,
            old_type="VARCHAR(50)",
            old_nullable=False,
        ),
        ops.RenameColumn(table="author", column="name", new_name="full_name"),
        ops.AddForeignKey(table="book", foreign_key=fk),
        ops.DropForeignKey(table="book", foreign_key=fk),
        ops.AddUniqueConstraint(
            table="author", unique=ops.UniqueConstraintOp(name="uq_author_email", columns=["email"])
        ),
        ops.DropUniqueConstraint(
            table="author", unique=ops.UniqueConstraintOp(name="uq_author_email", columns=["email"])
        ),
        ops.AddCheckConstraint(
            table="author", check=ops.CheckConstraintOp(name="ck_author_age", sqltext="age > 0")
        ),
        ops.DropCheckConstraint(
            table="author", check=ops.CheckConstraintOp(name="ck_author_age", sqltext="age > 0")
        ),
        ops.CreateIndex(
            table="author", index=ops.IndexOp(name="ix_author_email", columns=["email"])
        ),
        ops.DropIndex(
            table="author", index=ops.IndexOp(name="ix_author_email", columns=["email"])
        ),
    ]


def test_json_roundtrip_is_lossless() -> None:
    """序列化再反序列化必须得到完全相同的对象。"""
    original = _all_ops()
    restored = ops.load(json.loads(json.dumps(ops.dump(original))))
    assert restored == original


def test_registry_covers_every_operation() -> None:
    """每个操作类都要能按名字找回来，否则脚本反序列化会漏。"""
    for op in _all_ops():
        assert type(op).__name__ in ops.REGISTRY
        assert isinstance(ops.operation_class(type(op).__name__), type)


class TestValidation:
    """非法输入必须在构造时就报错。"""

    def test_empty_table_name(self) -> None:
        with pytest.raises(ValidationError):
            ops.CreateTable(table="", columns=[ops.ColumnSpec(name="i", type="INTEGER")])

    def test_table_needs_at_least_one_column(self) -> None:
        with pytest.raises(ValidationError):
            ops.CreateTable(table="t", columns=[])

    def test_unknown_field_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ops.AddColumn(table="t", column="c", type="INTEGER", typo=1)

    def test_constraint_without_name_rejected(self) -> None:
        """无名约束无法做迁移，必须在构造时拦住。"""
        with pytest.raises(ValidationError):
            ops.ForeignKey(columns=["a"], referred_table="b", referred_columns=["id"])

    def test_swap_renamed_table_direction(self) -> None:
        with pytest.raises(ValidationError):
            ops.RenameTable(table="a", new_name="")


def test_operation_is_immutable() -> None:
    """生成后不允许改：改了会让实际执行的与记录的不一致。"""
    op = ops.AddColumn(table="t", column="c", type="INTEGER")
    with pytest.raises(ValidationError):
        op.column = "x"


def test_unknown_operation_type_is_actionable() -> None:
    with pytest.raises(ValueError) as excinfo:
        ops.load([{"op": "NoSuchOp"}])
    message = str(excinfo.value)
    assert "NoSuchOp" in message
    # 报错里要列出已注册的类型，否则用户无从下手
    assert "CreateTable" in message


def test_payload_must_be_mapping() -> None:
    with pytest.raises(ValueError):
        ops.load(["not-a-dict"])


class TestInverse:
    """降级方向由操作自己给出，不靠调用方猜。"""

    def test_create_table_inverts_to_drop(self) -> None:
        op = ops.CreateTable(table="t", columns=[ops.ColumnSpec(name="i", type="INTEGER")])
        assert op.inverse() == ops.DropTable(table="t")

    def test_add_column_inverts_to_drop(self) -> None:
        op = ops.AddColumn(table="t", column="c", type="INTEGER")
        assert op.inverse() == ops.DropColumn(table="t", column="c")

    def test_rename_column_inverts_itself(self) -> None:
        op = ops.RenameColumn(table="t", column="a", new_name="b")
        assert op.inverse() == ops.RenameColumn(table="t", column="b", new_name="a")

    def test_rename_table_inverts_itself(self) -> None:
        op = ops.RenameTable(table="a", new_name="b")
        assert op.inverse() == ops.RenameTable(table="b", new_name="a")

    def test_drop_table_is_irreversible(self) -> None:
        """删表不能假装可回退——数据不会因为 inverse 回来。"""
        assert ops.DropTable(table="t").inverse() is None

    def test_alter_column_without_old_values_is_irreversible(self) -> None:
        op = ops.AlterColumn(table="t", column="c", type="VARCHAR(80)")
        assert op.inverse() is None

    def test_alter_column_inverts_with_old_values(self) -> None:
        op = ops.AlterColumn(
            table="t",
            column="c",
            type="VARCHAR(80)",
            old_type="VARCHAR(50)",
            old_nullable=True,
            nullable=False,
        )
        inverse = op.inverse()
        assert isinstance(inverse, ops.AlterColumn)
        assert inverse.type == "VARCHAR(50)"
        assert inverse.nullable is True
        # 再反一次应回到原状
        assert inverse.inverse() == op


def test_render_is_human_readable() -> None:
    op = ops.RenameColumn(table="author", column="name", new_name="full_name")
    assert "author.name" in op.render()
    assert "full_name" in op.render()
