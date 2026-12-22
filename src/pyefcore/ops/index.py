"""约束与索引操作：外键、唯一、CHECK、索引。

为什么这些必须有名字
--------------------
实测（SQLAlchemy 2.1.9）：不给 ``naming_convention`` 时，外键、唯一约束、
主键的 ``name`` 全是 ``None``。无名约束**无法做迁移**：

1. diff 认不出"同一个约束" —— 两次都是 None，只能判定全删全建
2. ``ALTER TABLE ADD CONSTRAINT`` 语法要求给名字

所以这些操作的 ``name`` 是必填项。名字由 ``naming_convention`` 生成，
不靠数据库自动命名。
"""

from __future__ import annotations

from pydantic import Field

from pyefcore.ops.base import MigrationOperation, TableOperation


class ForeignKey(MigrationOperation):
    """一条外键的完整描述。"""

    name: str = Field(min_length=1)
    columns: list[str] = Field(min_length=1)
    referred_table: str = Field(min_length=1)
    referred_columns: list[str] = Field(min_length=1)
    referred_schema: str | None = None
    ondelete: str | None = None
    onupdate: str | None = None

    def inverse(self) -> MigrationOperation | None:
        return None  # 由 AddForeignKey / DropForeignKey 承载


class AddForeignKey(TableOperation):
    """加外键。"""

    foreign_key: ForeignKey

    def inverse(self) -> MigrationOperation:
        return DropForeignKey(
            table=self.table,
            schema_name=self.schema_name,
            foreign_key=self.foreign_key,
        )

    def render(self) -> str:
        cols = ", ".join(self.foreign_key.columns)
        return f"加外键 {self.foreign_key.name}（{self.qualified}.{cols}）"


class DropForeignKey(TableOperation):
    """删外键。

    保留 ``foreign_key`` 的完整描述（而非只留名字）：SQLite 重建表时
    需要知道删掉这一条后剩下的外键有哪些。
    """

    foreign_key: ForeignKey

    def inverse(self) -> MigrationOperation:
        return AddForeignKey(
            table=self.table,
            schema_name=self.schema_name,
            foreign_key=self.foreign_key,
        )

    def render(self) -> str:
        return f"删外键 {self.foreign_key.name}"


class UniqueConstraintOp(MigrationOperation):
    """一条唯一约束。"""

    name: str = Field(min_length=1)
    columns: list[str] = Field(min_length=1)

    def inverse(self) -> MigrationOperation | None:
        return None


class AddUniqueConstraint(TableOperation):
    """加唯一约束。"""

    unique: UniqueConstraintOp

    def inverse(self) -> MigrationOperation:
        return DropUniqueConstraint(
            table=self.table, schema_name=self.schema_name, unique=self.unique
        )

    def render(self) -> str:
        return f"加唯一约束 {self.unique.name}"


class DropUniqueConstraint(TableOperation):
    """删唯一约束。"""

    unique: UniqueConstraintOp

    def inverse(self) -> MigrationOperation:
        return AddUniqueConstraint(
            table=self.table, schema_name=self.schema_name, unique=self.unique
        )

    def render(self) -> str:
        return f"删唯一约束 {self.unique.name}"


class CheckConstraintOp(MigrationOperation):
    """一条 CHECK 约束。"""

    name: str = Field(min_length=1)
    #: 约束表达式的 SQL 文本，如 ``age > 0``。
    sqltext: str = Field(min_length=1)

    def inverse(self) -> MigrationOperation | None:
        return None


class AddCheckConstraint(TableOperation):
    """加 CHECK 约束。"""

    check: CheckConstraintOp

    def inverse(self) -> MigrationOperation:
        return DropCheckConstraint(
            table=self.table, schema_name=self.schema_name, check=self.check
        )

    def render(self) -> str:
        return f"加 CHECK {self.check.name}"


class DropCheckConstraint(TableOperation):
    """删 CHECK 约束。"""

    check: CheckConstraintOp

    def inverse(self) -> MigrationOperation:
        return AddCheckConstraint(
            table=self.table, schema_name=self.schema_name, check=self.check
        )

    def render(self) -> str:
        return f"删 CHECK {self.check.name}"


class IndexOp(MigrationOperation):
    """一个索引。"""

    name: str = Field(min_length=1)
    columns: list[str] = Field(min_length=1)
    unique: bool = False
    #: 部分索引的条件 SQL（PostgreSQL 支持，SQLite 也支持）。
    where: str | None = None

    def inverse(self) -> MigrationOperation | None:
        return None


class CreateIndex(TableOperation):
    """建索引。"""

    index: IndexOp

    def inverse(self) -> MigrationOperation:
        return DropIndex(
            table=self.table, schema_name=self.schema_name, index=self.index
        )

    def render(self) -> str:
        kind = "唯一索引" if self.index.unique else "索引"
        return f"建{kind} {self.index.name}"


class DropIndex(TableOperation):
    """删索引。"""

    index: IndexOp

    def inverse(self) -> MigrationOperation:
        return CreateIndex(
            table=self.table, schema_name=self.schema_name, index=self.index
        )

    def render(self) -> str:
        return f"删索引 {self.index.name}"
