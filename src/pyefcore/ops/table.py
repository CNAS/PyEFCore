"""表级操作：建表、删表、改表名。"""

from __future__ import annotations

from pydantic import Field

from pyefcore.ops.base import MigrationOperation, TableOperation


class ColumnSpec(MigrationOperation):
    """建表时对一列的完整描述。

    单独成型是为了让 ``CreateTable`` 的入参可校验：
    类型写错、``not null`` 与 ``default`` 冲突，都在构造时就发现。
    """

    name: str = Field(min_length=1)
    #: 类型的规范字符串，如 ``VARCHAR(50)`` / ``INTEGER``。
    #: 存字符串而非 TypeEngine 对象：快照要能序列化成 JSON。
    type: str = Field(min_length=1)
    nullable: bool = True
    primary_key: bool = False
    autoincrement: bool | str = False
    #: 服务端默认值的 SQL 文本，如 ``'now()'``、``'0'``。
    server_default: str | None = None

    def inverse(self) -> MigrationOperation | None:
        return None  # 列规格本身不是独立操作，不需要反向


class CreateTable(TableOperation):
    """建表。"""

    columns: list[ColumnSpec] = Field(min_length=1)
    #: 复合主键的列名；单列主键可留空，由 ``ColumnSpec.primary_key`` 表达。
    primary_key: list[str] = Field(default_factory=list)
    comment: str | None = None

    def inverse(self) -> MigrationOperation:
        return DropTable(table=self.table, schema_name=self.schema_name)

    def render(self) -> str:
        return f"建表 {self.qualified}（{len(self.columns)} 列）"


class DropTable(TableOperation):
    """删表。

    **不可逆**：表里的数据不会因为 ``inverse()`` 而回来。
    调用方必须显式处理 ``None``，不能假设"删了还能回退"。
    """

    def inverse(self) -> MigrationOperation | None:
        return None

    def render(self) -> str:
        return f"删表 {self.qualified}"


class RenameTable(TableOperation):
    """改表名。"""

    #: 新表名。``table`` 存的是旧名。
    new_name: str = Field(min_length=1)

    def inverse(self) -> MigrationOperation:
        return RenameTable(
            table=self.new_name, new_name=self.table, schema_name=self.schema_name
        )

    def render(self) -> str:
        return f"改表名 {self.qualified} → {self.new_name}"
