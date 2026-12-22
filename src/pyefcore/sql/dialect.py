"""方言差异：同一份操作在不同数据库上生成不同 DDL。

为什么必须分开
--------------
SQLite 与 PostgreSQL 的 ALTER 能力差距很大：

- PostgreSQL：几乎什么都能 ``ALTER TABLE`` 原地改
- SQLite：只支持 ``ADD COLUMN`` / ``RENAME`` / ``DROP COLUMN``(3.35+)，
  改类型、改可空、加约束**统统要重建整张表**

硬把它们塞进一套通用逻辑，要么 SQLite 上跑不通，要么 PostgreSQL 上性能极差。

为什么需要"前后两份快照"
------------------------
重建表要把数据搬过去，而"搬哪几列"取决于**旧结构**。单条操作描述不了
旧结构 —— 它有几列、叫什么，只有上一版模型知道。所以方言层的入口是

    plan(ops, before=..., after=...)

``before`` 是本次迁移之前的模型，``after`` 是执行之后应达到的模型。
这与 EF Core 的做法一致：每个迁移文件内嵌一份模型快照（Designer），
前一份快照就是上一次迁移的。

两条路径同一份语句
------------------
``render``（离线导出）与 ``apply``（在线执行）都调用 ``plan``，
所以导出的 SQL 与实际执行的 DDL 不可能不一致。
"""

from __future__ import annotations

from sqlalchemy import Column, MetaData, Table
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.schema import AddConstraint, CreateColumn, DropConstraint
from sqlalchemy.sql.ddl import DDLElement

from pyefcore.model.snapshot import Snapshot
from pyefcore.ops import (
    AddCheckConstraint,
    AddColumn,
    AddForeignKey,
    AddUniqueConstraint,
    AlterColumn,
    CreateIndex as CreateIndexOp,
    CreateTable as CreateTableOp,
    DropCheckConstraint,
    DropColumn,
    DropForeignKey,
    DropIndex as DropIndexOp,
    DropTable,
    DropUniqueConstraint,
    MigrationOperation,
    RenameColumn,
    RenameTable,
)
from pyefcore.sql import generator

#: ``plan`` 的一项：可以直接执行/渲染的 SQLAlchemy 构造，或一段 SQL 文本。
Statement = DDLElement | str


class Dialect:
    """一种数据库方言的 DDL 能力。

    子类按需覆盖能力开关与钩子，不必重写整个 ``plan``：建表、建索引、
    加列、改名在两种方言上语法相同，差别只在"能不能原地 ALTER"。
    """

    #: 方言名，用于日志、错误提示与 ``sqlalchemy.dialects`` 查找。
    name = "base"

    #: 能否原地改列的类型 / 可空 / 默认值。
    supports_alter_column = False
    #: 能否原地加减外键 / 唯一 / CHECK 约束。
    supports_alter_constraint = False
    #: 能否原地删列。
    supports_drop_column = False

    def __init__(self, engine: Engine | None = None, *, dialect=None) -> None:
        """:param engine: 在线执行时的引擎。
        :param dialect: 纯渲染用的 SQLAlchemy 方言对象（``script`` 不连库）。
        """
        self.engine = engine
        self._dialect = dialect

    # ---- 方言对象与标识符 --------------------------------------------
    @property
    def render_dialect(self):
        """渲染用的 SQLAlchemy 方言。

        优先用显式传入的（离线导出），其次从 engine 取（在线执行）。
        两者都没有时抛错 —— 猜一个方言会生成错误的 SQL，比报错更糟。
        """
        if self._dialect is not None:
            return self._dialect
        if self.engine is not None:
            return self.engine.dialect
        raise ValueError(
            f"{type(self).__name__} 缺少方言对象：渲染 SQL 需要 engine 或 dialect 其中之一"
        )

    def quote(self, identifier: str) -> str:
        """给标识符加引号。保留字（``order``、``user``）不加引号会直接语法错。"""
        return self.render_dialect.identifier_preparer.quote(identifier)

    def qualified(self, name: str, schema: str | None = None) -> str:
        """``schema.name``，任一段缺失就退化。"""
        if not schema:
            return self.quote(name)
        return f"{self.render_dialect.identifier_preparer.quote_schema(schema)}.{self.quote(name)}"

    # ---- 入口 ---------------------------------------------------------
    def plan(
        self,
        ops: list[MigrationOperation],
        *,
        before: Snapshot,
        after: Snapshot,
    ) -> list[Statement]:
        """操作列表 → 可执行语句列表。

        基类实现逐条翻译；能力不足的方言在这里改成"合并成一次重建"。
        """
        statements: list[Statement] = []
        for op in ops:
            statements.extend(self.statement_for(op, before=before, after=after))
        return statements

    def render(
        self,
        ops: list[MigrationOperation],
        *,
        before: Snapshot,
        after: Snapshot,
    ) -> list[str]:
        """渲染成 SQL 文本（``pyefcore script`` 用，不连库）。"""
        d = self.render_dialect
        out: list[str] = []
        for statement in self.plan(ops, before=before, after=after):
            if isinstance(statement, str):
                out.append(statement)
            else:
                out.append(str(statement.compile(dialect=d)).strip())
        return out

    def apply(
        self,
        connection: Connection,
        ops: list[MigrationOperation],
        *,
        before: Snapshot,
        after: Snapshot,
    ) -> None:
        """按顺序执行。调用方负责事务边界。"""
        from sqlalchemy import text

        for statement in self.plan(ops, before=before, after=after):
            if isinstance(statement, str):
                connection.execute(text(statement))
            else:
                connection.execute(statement)

    # ---- 单条操作 -----------------------------------------------------
    def statement_for(
        self,
        op: MigrationOperation,
        *,
        before: Snapshot,
        after: Snapshot,
    ) -> list[Statement]:
        """一条操作 → 若干条语句。"""
        d = self.render_dialect

        if isinstance(op, CreateTableOp):
            return [generator.create_table_op(op)]

        if isinstance(op, DropTable):
            return [generator.drop_table_op(op)]

        if isinstance(op, RenameTable):
            return [
                f"ALTER TABLE {self.qualified(op.table, op.schema_name)} "
                f"RENAME TO {self.quote(op.new_name)}"
            ]

        if isinstance(op, AddColumn):
            column = Column(
                op.column,
                generator.type_from_text(op.type),
                nullable=op.nullable,
                server_default=generator._default_clause(op.server_default),
            )
            # 先把列绑到临时表，``CreateColumn`` 才能渲染出完整定义
            Table(op.table, MetaData(), column)
            return [
                f"ALTER TABLE {self.qualified(op.table, op.schema_name)} ADD COLUMN "
                f"{CreateColumn(column).compile(dialect=d).string}"
            ]

        if isinstance(op, RenameColumn):
            return [
                f"ALTER TABLE {self.qualified(op.table, op.schema_name)} "
                f"RENAME COLUMN {self.quote(op.column)} TO {self.quote(op.new_name)}"
            ]

        if isinstance(op, AlterColumn):
            return self._alter_column(op, before=before, after=after)

        if isinstance(op, DropColumn):
            return self._drop_column(op, before=before, after=after)

        if isinstance(op, CreateIndexOp):
            return [generator.create_index_op(op)]

        if isinstance(op, DropIndexOp):
            return [generator.drop_index_op(op)]

        if isinstance(op, (AddForeignKey, AddUniqueConstraint, AddCheckConstraint)):
            return self._add_constraint(op, before=before, after=after)

        if isinstance(op, (DropForeignKey, DropUniqueConstraint, DropCheckConstraint)):
            return self._drop_constraint(op, before=before, after=after)

        raise ValueError(f"方言 {self.name} 不认识操作 {type(op).__name__}")

    # ---- 钩子：默认按 PostgreSQL 的能力实现 ----------------------------
    def _alter_column(
        self, op: AlterColumn, *, before: Snapshot, after: Snapshot
    ) -> list[Statement]:
        """改类型 / 可空 / 默认值。"""
        if not self.supports_alter_column:
            return self._rebuild_table(op.table, before=before, after=after, reason=f"改列 {op.column}")

        d = self.render_dialect
        table = self.qualified(op.table, op.schema_name)
        column = self.quote(op.column)
        out: list[Statement] = []

        if op.type is not None:
            out.append(
                f"ALTER TABLE {table} ALTER COLUMN {column} TYPE "
                f"{str(generator.type_from_text(op.type).compile(dialect=d)).strip()}"
            )
        if op.nullable is not None:
            action = "DROP NOT NULL" if op.nullable else "SET NOT NULL"
            out.append(f"ALTER TABLE {table} ALTER COLUMN {column} {action}")
        if op.server_default is not None:
            # 默认值文本里可能带引号（字面量）或就是表达式（now()），
            # 拼进 DDL 时原样输出，不能让它再被引号包一层
            out.append(
                f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT {op.server_default}"
            )
        elif op.old_server_default is not None:
            # 去掉默认值：``server_default`` 与 ``old_server_default`` 都是 None
            # 才是"没改"，这里只处理"原来有、现在没有"
            out.append(f"ALTER TABLE {table} ALTER COLUMN {column} DROP DEFAULT")
        return out

    def _drop_column(
        self, op: DropColumn, *, before: Snapshot, after: Snapshot
    ) -> list[Statement]:
        if not self.supports_drop_column:
            return self._rebuild_table(op.table, before=before, after=after, reason=f"删列 {op.column}")
        return [
            f"ALTER TABLE {self.qualified(op.table, op.schema_name)} "
            f"DROP COLUMN {self.quote(op.column)}"
        ]

    def _add_constraint(
        self, op, *, before: Snapshot, after: Snapshot
    ) -> list[Statement]:
        if not self.supports_alter_constraint:
            return self._rebuild_table(op.table, before=before, after=after, reason=f"加约束 {op.render()}")
        return [AddConstraint(_constraint_element(op, bound=True))]

    def _drop_constraint(
        self, op, *, before: Snapshot, after: Snapshot
    ) -> list[Statement]:
        if not self.supports_alter_constraint:
            return self._rebuild_table(op.table, before=before, after=after, reason=f"删约束 {op.render()}")
        return [DropConstraint(_constraint_element(op, bound=False))]

    # ---- 钩子：重建表------------------------------------------------
    def _rebuild_table(
        self, table: str, *, before: Snapshot, after: Snapshot, reason: str
    ) -> list[Statement]:
        """原地 ALTER 做不到时的兜底。

        基类**直接报错**而不是静默跳过：一个悄悄什么都没做的迁移，比一条
        明确的"这个方言做不到"危险得多。
        """
        raise NotImplementedError(
            f"方言 {self.name} 不支持{reason}，且没有实现重建表流程。"
            "请改用支持该操作的方言，或把变更拆成新建表 + 迁移数据。"
        )


# --------------------------------------------------------------------------- #
# 约束构造（两种方言共用）
# --------------------------------------------------------------------------- #
def _constraint_element(op, *, bound: bool):
    """加/删约束操作 → 已绑定到表的 SQLAlchemy 约束对象。

    ``bound=True``（ADD）给完整定义；``bound=False``（DROP）只给名字 ——
    删除时旧定义的列可能已经变了，带上旧定义会渲染出错误的语句。

    SQLAlchemy 要求约束 ``bind`` 到表才能渲染（否则抛
    ``This constraint is not bound to a table``），所以这里给宿主表建
    一张只含同名占位列的空壳表。外键还要额外把**被引用表**也放进同一个
    ``MetaData``，否则解析 ``parent.id`` 时抛 ``NoReferencedTableError``。
    """
    from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

    schema = getattr(op, "schema_name", None)

    if isinstance(op, (AddForeignKey, DropForeignKey)):
        fk = op.foreign_key
        host = generator._stub_table(op.table, fk.columns, schema=schema)

        if bound:
            generator._stub_table(
                fk.referred_table,
                fk.referred_columns,
                md=host.metadata,
                schema=fk.referred_schema,
            )
            element = ForeignKeyConstraint(
                list(fk.columns),
                [f"{fk.referred_table}.{col}" for col in fk.referred_columns],
                name=fk.name,
                ondelete=fk.ondelete,
                onupdate=fk.onupdate,
            )
        else:
            element = ForeignKeyConstraint([], [], name=fk.name)

        host.append_constraint(element)
        return element

    if isinstance(op, (AddUniqueConstraint, DropUniqueConstraint)):
        uq = op.unique
        element = UniqueConstraint(*([] if not bound else uq.columns), name=uq.name)
        generator._stub_table(op.table, uq.columns, schema=schema).append_constraint(element)
        return element

    check = op.check
    element = CheckConstraint(check.sqltext if bound else "", name=check.name)
    generator._stub_table(op.table, (), schema=schema).append_constraint(element)
    return element


# --------------------------------------------------------------------------- #
# 选择实现
# --------------------------------------------------------------------------- #
def dialect_for(engine: Engine | None, name: str | None = None, *, dialect=None) -> Dialect:
    """按方言名或 engine 选实现。

    只有 SQLite 与 PostgreSQL 有实现，其余直接报错并说明支持范围 ——
    半吊子的通用实现会在执行到一半时留下半截结构，比一开始就拒绝更糟。

    **只给名字时的方言对象**：``script`` 不连库，但渲染 SQL 需要一个
    SQLAlchemy 方言对象（决定引号规则、类型名、字面量格式）。这里用
    ``sqlalchemy.dialects.registry`` 直接构造一个，不带连接 ——
    否则离线导出会在 ``render_dialect`` 上抛"缺少方言对象"，
    而那正是 ``script`` 唯一要做的事。
    """
    if name is None:
        if engine is None:
            raise ValueError("dialect_for 需要 engine 或 name 其中之一")
        name = engine.dialect.name

    normalized = name.split("+")[0].lower()
    normalized = {"postgres": "postgresql"}.get(normalized, normalized)

    if dialect is None and engine is None:
        dialect = _detached_dialect(normalized)

    if normalized == "postgresql":
        from pyefcore.sql.postgres import PostgresDialect

        return PostgresDialect(engine, dialect=dialect)
    if normalized == "sqlite":
        from pyefcore.sql.sqlite import SQLiteDialect

        return SQLiteDialect(engine, dialect=dialect)

    from pyefcore import drivers

    supported = " / ".join(drivers.SUPPORTED_DIALECTS)
    raise ValueError(f"方言 {normalized!r} 不受支持，仅 {supported} 经过完整测试。")


def _detached_dialect(name: str):
    """不连库构造一个 SQLAlchemy 方言对象。

    只用于渲染。``registry.load`` 会 import 对应的 SQLAlchemy 方言类，
    但不建立任何连接，所以离线也能用。
    """
    from sqlalchemy.dialects import registry

    try:
        return registry.load(name)()
    except Exception as exc:  # noqa: BLE001 - 缺驱动时 load 会抛各种异常
        raise ValueError(
            f"无法为方言 {name!r} 构造渲染用的方言对象：{type(exc).__name__}: {exc}\n"
            f"通常是因为缺驱动包，装一下即可（见 pyefcore[postgres]）。"
        ) from exc


__all__ = ["Dialect", "Statement", "dialect_for"]
