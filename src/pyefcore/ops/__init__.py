"""迁移操作的公开入口。

``REGISTRY`` 是"类型名 → 操作类"的索引，供迁移脚本反序列化用。
注册在这里集中完成，避免各子模块互相 import 造成循环。
"""

from __future__ import annotations

from pyefcore.ops.base import (
    ColumnOperation,
    MigrationOperation,
    TableOperation,
    dump,
    load,
    operation_class,
)
from pyefcore.ops.column import (
    AddColumn,
    AlterColumn,
    DropColumn,
    RenameColumn,
)
from pyefcore.ops.index import (
    AddCheckConstraint,
    AddForeignKey,
    AddUniqueConstraint,
    CheckConstraintOp,
    CreateIndex,
    DropCheckConstraint,
    DropForeignKey,
    DropIndex,
    DropUniqueConstraint,
    ForeignKey,
    IndexOp,
    UniqueConstraintOp,
)
from pyefcore.ops.table import ColumnSpec, CreateTable, DropTable, RenameTable

#: 类型名 → 操作类。用于把 JSON 还原成操作对象。
REGISTRY: dict[str, type[MigrationOperation]] = {
    cls.__name__: cls
    for cls in (
        CreateTable,
        DropTable,
        RenameTable,
        AddColumn,
        DropColumn,
        AlterColumn,
        RenameColumn,
        AddForeignKey,
        DropForeignKey,
        AddUniqueConstraint,
        DropUniqueConstraint,
        AddCheckConstraint,
        DropCheckConstraint,
        CreateIndex,
        DropIndex,
    )
}

__all__ = [
    # 基类与工具
    "MigrationOperation",
    "TableOperation",
    "ColumnOperation",
    "REGISTRY",
    "dump",
    "load",
    "operation_class",
    # 表
    "ColumnSpec",
    "CreateTable",
    "DropTable",
    "RenameTable",
    # 列
    "AddColumn",
    "DropColumn",
    "AlterColumn",
    "RenameColumn",
    # 约束与索引
    "ForeignKey",
    "UniqueConstraintOp",
    "CheckConstraintOp",
    "IndexOp",
    "AddForeignKey",
    "DropForeignKey",
    "AddUniqueConstraint",
    "DropUniqueConstraint",
    "AddCheckConstraint",
    "DropCheckConstraint",
    "CreateIndex",
    "DropIndex",
]
