"""迁移操作对象（对应 EF Core 的 ``MigrationOperation``）。

设计要点
--------
EF Core 用 C# 的 record 类型描述"要做什么"，本包用 **Pydantic 模型**：

- 构造时就校验，写错的字段立刻报错，而不是执行到一半才发现
- 天然可序列化成 JSON，能直接写进快照与迁移脚本
- 每个操作都有 ``inverse()``：降级怎么做由操作自己说，不靠调用方推断

**这些对象只描述结构，不含 SQL。** 翻译成 SQL 是 ``pyefcore.sql.generator``
的事，两者分开才能保证"同一份操作在不同方言下生成不同 SQL"。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class MigrationOperation(BaseModel):
    """所有迁移操作的基类。

    ``frozen`` 不让改：操作列表一旦生成就是本次迁移的"事实"，
    执行过程中被谁改了会导致实际执行的与记录的不一致。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    def inverse(self) -> "MigrationOperation | None":
        """返回撤销本操作所需的反向操作。

        返回 ``None`` 表示不可逆（例如删表且无法恢复数据）——
        调用方必须显式处理这种情况，不能假装能回退。
        """
        raise NotImplementedError(f"{type(self).__name__} 没有实现 inverse()")

    def render(self) -> str:
        """给人看的一行说明，用于 ``list`` / ``status`` 展示。"""
        return type(self).__name__


class TableOperation(MigrationOperation):
    """作用在整张表上的操作的共同父类。"""

    table: str = Field(min_length=1)
    schema_name: str | None = None

    @property
    def qualified(self) -> str:
        return f"{self.schema_name}.{self.table}" if self.schema_name else self.table


class ColumnOperation(TableOperation):
    """作用在某一列上的操作的共同父类。"""

    column: str = Field(min_length=1)


def operation_class(op_type: str) -> type[MigrationOperation]:
    """按类型名查操作类，供脚本反序列化用。

    注册表在 ``pyefcore.ops.__init__`` 里装配完毕后再调用才有结果，
    避免子模块互相 import 造成循环。
    """
    from pyefcore.ops import REGISTRY

    try:
        return REGISTRY[op_type]
    except KeyError as exc:
        known = ", ".join(sorted(REGISTRY)) or "(空)"
        raise ValueError(f"未知的迁移操作类型 {op_type!r}；已注册: {known}") from exc


def dump(ops: list[MigrationOperation]) -> list[dict[str, Any]]:
    """操作列表 → 纯 JSON 结构（写迁移脚本 / 快照用）。"""
    return [{"op": type(op).__name__, **op.model_dump()} for op in ops]


def load(raw: list[dict[str, Any]]) -> list[MigrationOperation]:
    """纯 JSON 结构 → 操作列表（执行迁移脚本用）。"""
    out: list[MigrationOperation] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(f"迁移操作必须是字典，收到 {type(item).__name__}")
        payload = dict(item)
        op_type = payload.pop("op", None)
        if not op_type:
            raise ValueError(f"迁移操作缺少 'op' 字段: {item!r}")
        out.append(operation_class(op_type)(**payload))
    return out
