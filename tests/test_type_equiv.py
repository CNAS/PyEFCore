"""跨方言类型等价判定的测试。

锁三件事：
1. **方言差异不算变更** —— 同一模型在 PG 下 ``TIMESTAMP WITH TIME ZONE``、
   在 SQLite 下 ``DATETIME``，比对结果必须是「无变化」
2. **真实类型变化照样报** —— 宽度、精度、整型大小不同不能因为「同类」被吞掉
3. 还原失败时退化为严格字符串比较，不误判为等价
"""

from __future__ import annotations

import pytest

from pyefcore.model import ColumnSnapshot, Snapshot, TableSnapshot
from pyefcore.model.diff import ModelDiffer
from pyefcore.model.type_equiv import is_equivalent


def _col(name: str, type_: str) -> ColumnSnapshot:
    return ColumnSnapshot(name=name, type=type_)


def _snap(type_: str) -> Snapshot:
    table = TableSnapshot(name="t", columns=(_col("c", type_),))
    return Snapshot(tables={"t": table})


class TestEquivalent:
    """应当判为「同一种类型」的写法。"""

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            ("TIMESTAMP WITH TIME ZONE", "DATETIME"),
            ("TIMESTAMP WITH TIME ZONE", "TIMESTAMP"),
            ("TIMESTAMP WITHOUT TIME ZONE", "DATETIME"),
            ("DATETIME2", "TIMESTAMP"),
            ("DATETIME2", "DATETIME"),
            ("BYTEA", "BLOB"),
            ("BYTEA", "VARBINARY(MAX)"),
            ("VARBINARY(MAX)", "BLOB"),
            ("VARCHAR(16)", "VARCHAR(16)"),
            ("INTEGER", "INTEGER"),
            ("TEXT", "TEXT"),
        ],
    )
    def test_equivalent(self, left: str, right: str) -> None:
        assert is_equivalent(left, right)
        # 对称性：判定不能依赖参数顺序
        assert is_equivalent(right, left)


class TestNotEquivalent:
    """必须报出来的真实结构变化。"""

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            ("VARCHAR(16)", "VARCHAR(32)"),
            ("VARCHAR(16)", "NVARCHAR(16)"),
            ("INTEGER", "BIGINT"),
            ("NUMERIC(10, 2)", "NUMERIC(10, 4)"),
            ("TEXT", "NVARCHAR(MAX)"),
            ("BOOLEAN", "BIT"),
        ],
    )
    def test_not_equivalent(self, left: str, right: str) -> None:
        assert not is_equivalent(left, right)


class TestUnknownTypes:
    """还原不出来的字符串退化为严格比较，不得被判为等价。"""

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            ("CUSTOM_ENUM", "OTHER_ENUM"),
            ("VARCHAR(16) COLLATE NOCASE", "VARCHAR(16)"),
            ("JSONB", "TEXT"),
        ],
    )
    def test_unknown_not_equivalent(self, left: str, right: str) -> None:
        assert not is_equivalent(left, right)

    def test_same_unknown_is_equivalent(self) -> None:
        # 相同字符串永远等价，哪怕还原不出来
        assert is_equivalent("CUSTOM_ENUM", "CUSTOM_ENUM")

    def test_none_handling(self) -> None:
        assert is_equivalent(None, None)
        assert not is_equivalent(None, "DOCUMENTED")


class TestModelDifferIntegration:
    """差异比较必须走等价判定，而不是裸字符串比较。"""

    def test_dialect_difference_produces_no_ops(self) -> None:
        ops = ModelDiffer().compare(_snap("TIMESTAMP WITH TIME ZONE"), _snap("DATETIME"))
        assert ops == []

    def test_blob_difference_produces_no_ops(self) -> None:
        ops = ModelDiffer().compare(_snap("BYTEA"), _snap("BLOB"))
        assert ops == []

    def test_real_type_change_still_reported(self) -> None:
        ops = ModelDiffer().compare(_snap("VARCHAR(16)"), _snap("VARCHAR(32)"))
        assert len(ops) == 1
        assert type(ops[0]).__name__ == "AlterColumn"
        assert ops[0].old_type == "VARCHAR(16)"
        assert ops[0].type == "VARCHAR(32)"