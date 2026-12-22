"""列级操作：加列、删列、改列、改名。"""

from __future__ import annotations

from pydantic import Field

from pyefcore.ops.base import ColumnOperation, MigrationOperation


class AddColumn(ColumnOperation):
    """加一列。"""

    #: 类型规范字符串，如 ``VARCHAR(50)``。
    type: str = Field(min_length=1)
    nullable: bool = True
    server_default: str | None = None

    def inverse(self) -> MigrationOperation:
        return DropColumn(
            table=self.table, column=self.column, schema_name=self.schema_name
        )

    def render(self) -> str:
        return f"加列 {self.qualified}.{self.column} {self.type}"


class DropColumn(ColumnOperation):
    """删一列。不可逆。"""

    def inverse(self) -> MigrationOperation | None:
        return None

    def render(self) -> str:
        return f"删列 {self.qualified}.{self.column}"


class AlterColumn(ColumnOperation):
    """改列的类型 / 可空 / 默认值。

    三个字段都可选，只改给了值的那些。``inverse`` 需要调用方补上
    "改之前是什么"——操作对象自己不知道旧值，所以这里要求显式传入。
    """

    type: str | None = None
    nullable: bool | None = None
    server_default: str | None = None
    #: 撤销时使用的旧值。diff 阶段会填好，手写迁移时可留空。
    old_type: str | None = None
    old_nullable: bool | None = None
    old_server_default: str | None = None

    def inverse(self) -> MigrationOperation | None:
        """把新旧对调，得到反向操作。

        旧值缺失时返回 ``None``：不知道改之前是什么，就不能假装能改回去。
        """
        if self.old_type is None and self.old_nullable is None and self.old_server_default is None:
            return None
        return AlterColumn(
            table=self.table,
            column=self.column,
            schema_name=self.schema_name,
            type=self.old_type,
            nullable=self.old_nullable,
            server_default=self.old_server_default,
            old_type=self.type,
            old_nullable=self.nullable,
            old_server_default=self.server_default,
        )

    def render(self) -> str:
        parts = []
        if self.type:
            parts.append(f"类型→{self.type}")
        if self.nullable is not None:
            parts.append("可空" if self.nullable else "非空")
        if self.server_default is not None:
            parts.append(f"默认→{self.server_default}")
        return f"改列 {self.qualified}.{self.column} {' '.join(parts)}".strip()


class RenameColumn(ColumnOperation):
    """改列名。

    这是 0.1.x 花 664 行 ``renames.py`` 想做的事。有了操作对象，
    它就是一条普通操作——不需要任何启发式猜测。
    """

    #: 新列名。``column`` 存的是旧名。
    new_name: str = Field(min_length=1)

    def inverse(self) -> MigrationOperation:
        return RenameColumn(
            table=self.table,
            column=self.new_name,
            new_name=self.column,
            schema_name=self.schema_name,
        )

    def render(self) -> str:
        return f"改列名 {self.qualified}.{self.column} → {self.new_name}"
