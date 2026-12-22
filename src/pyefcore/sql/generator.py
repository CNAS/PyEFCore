"""操作列表 → SQLAlchemy 可执行对象。

设计边界
--------
这一层**只翻译单条操作**，不决定"方言上能不能这么干"。例如
``AddUniqueConstraint`` 在这里就是一条 ``ALTER TABLE ... ADD CONSTRAINT``，
它在 SQLite 上跑不通是方言层的事（见 ``pyefcore.sql.dialect``）。

这样分的理由：EF Core 也是 ``IMigrationsSqlGenerator`` 逐条翻译、
由 provider 覆盖具体实现。翻译与方言策略混在一起，两边都难改。

为什么要拿"目标快照"
--------------------
SQLite 重建表时必须知道**改动之后这张表长什么样**（要建的新表结构）。
单条操作描述不了这一点，所以生成器接收本次迁移应达到的完整快照，
由方言层按需查询。``sqlalchemy`` 的构造一律从快照重建，保证离线导出
与在线执行走同一份代码。
"""

from __future__ import annotations

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    UniqueConstraint,
    text as sa_text,
)
from sqlalchemy.schema import AddConstraint, CreateIndex, CreateTable, DropConstraint, DropIndex
from sqlalchemy.schema import DropTable as SADropTable
from sqlalchemy.sql.ddl import DDLElement
from sqlalchemy.types import UserDefinedType
from sqlalchemy import types as sa_types

from pyefcore.model.snapshot import ColumnSnapshot, TableSnapshot
from pyefcore.ops import (
    ColumnSpec,
    CreateIndex as CreateIndexOp,
    CreateTable as CreateTableOp,
    DropIndex as DropIndexOp,
    DropTable,
    ForeignKey,
    IndexOp,
    MigrationOperation,
)

#: 类型名 → SQLAlchemy 类型类。``None`` 表示认不出，需要用 ``UserDefinedType`` 原样保留。
_TYPE_TABLE: dict[str, type] = {
    "INTEGER": sa_types.Integer,
    "INT": sa_types.Integer,
    "BIGINT": sa_types.BigInteger,
    "SMALLINT": sa_types.SmallInteger,
    "VARCHAR": sa_types.String,
    "CHARACTER VARYING": sa_types.String,
    "TEXT": sa_types.Text,
    "CHAR": sa_types.CHAR,
    "BOOLEAN": sa_types.Boolean,
    "BOOL": sa_types.Boolean,
    "DATE": sa_types.Date,
    "DATETIME": sa_types.DateTime,
    "TIMESTAMP": sa_types.DateTime,
    "TIMESTAMP WITHOUT TIME ZONE": sa_types.DateTime,
    "TIMESTAMP WITH TIME ZONE": sa_types.DateTime,
    "TIME": sa_types.Time,
    "NUMERIC": sa_types.Numeric,
    "DECIMAL": sa_types.Numeric,
    "REAL": sa_types.Float,
    "FLOAT": sa_types.Float,
    "DOUBLE PRECISION": sa_types.Float,
    "BLOB": sa_types.LargeBinary,
    "JSON": sa_types.JSON,
    "JSONB": sa_types.JSON,
    "UUID": sa_types.Uuid,
}


# --------------------------------------------------------------------------- #
# 类型
# --------------------------------------------------------------------------- #
def type_from_text(text: str):
    """类型字符串 → ``TypeEngine`` 实例。

    认不出来的类型原样保留（``UserDefinedType``）：宁可让数据库在 DDL 时
    报一个准确的错，也不要静默替换成别的类型把数据写坏。
    """
    raw = text.strip()
    upper = raw.upper()

    if "(" in upper and upper.endswith(")"):
        head, _, rest = upper.partition("(")
        args = [a.strip() for a in rest.rstrip(")").split(",") if a.strip()]
        cls = _TYPE_TABLE.get(head.strip())
        if cls is not None:
            try:
                return cls(*[int(a) for a in args])
            except (TypeError, ValueError):
                return cls()
    else:
        cls = _TYPE_TABLE.get(upper)
        if cls is not None:
            return cls()

    class _Raw(UserDefinedType):
        def get_col_spec(self, **kw) -> str:
            return raw

    return _Raw()


def type_class(name: str) -> type | None:
    """类型名 → 类型类；认不出返回 ``None``。"""
    return _TYPE_TABLE.get(name.strip().upper())


# --------------------------------------------------------------------------- #
# 列 / 表
# --------------------------------------------------------------------------- #
def build_column(spec: ColumnSpec) -> Column:
    """``ColumnSpec`` → ``Column``（加列与建表共用）。"""
    return Column(
        spec.name,
        type_from_text(spec.type),
        nullable=False if spec.primary_key else spec.nullable,
        primary_key=spec.primary_key,
        autoincrement=spec.autoincrement,
        server_default=_default_clause(spec.server_default),
    )


def build_snapshot_column(col: ColumnSnapshot) -> Column:
    """快照里的一列 → ``Column``。

    与 ``build_column`` 的区别只在于输入类型：快照是 diff 的产物，
    ``ColumnSpec`` 是操作对象的入参。两者渲染结果必须一致，
    否则"在线执行"与"从快照重建"会产生不同的 DDL。
    """
    return Column(
        col.name,
        type_from_text(col.type),
        nullable=False if col.primary_key else col.nullable,
        primary_key=col.primary_key,
        autoincrement=True if col.autoincrement else "auto",
        server_default=_default_clause(col.server_default),
    )


def _default_clause(value: str | None):
    """默认值文本 → SQLAlchemy 能正确渲染的 ``server_default``。

    **必须包 ``text()``，不能直接传字符串。** 传字符串时 SQLAlchemy 按
    字面量处理，会再套一层引号，于是 ``now()`` 变成 ``DEFAULT 'now()'`` ——
    表达式退化成常量，建表时间被固化。

    快照与操作对象里存的已经是"表达式文本"（字面量已带引号，见
    ``snapshot._default_text``），所以这里一律按表达式渲染：

    - ``"'new'"`` → ``DEFAULT 'new'``
    - ``"now()"`` → ``DEFAULT now()``
    - ``"0"``     → ``DEFAULT 0``
    """
    if value is None:
        return None
    return sa_text(value)


def build_table(
    table: TableSnapshot,
    *,
    name: str | None = None,
    metadata: MetaData | None = None,
    include_constraints: bool = False,
    include_indexes: bool = True,
) -> Table:
    """快照里的一张表 → SQLAlchemy ``Table``。

    ``name`` 用于 SQLite 重建表时给临时表改名；``include_constraints`` 为真时
    把外键、唯一、CHECK 一并挂上（重建表要用，因为重建后约束必须还在）。

    ``include_indexes=False`` 供重建表使用：索引要在**改名之后**再建，
    否则索引名会对着一张临时表，改名后索引仍叫原名但绑定关系容易出岔子。

    **主键放在表级**：单列主键也走 ``PrimaryKeyConstraint``，这样
    ``op.primary_key`` 与 ``Column.primary_key`` 两条来源不会打架。
    """
    md = metadata or MetaData()
    columns = [build_snapshot_column(c) for c in table.columns]

    constraints: list = []
    pk_cols = list(table.primary_key) or [c.name for c in table.columns if c.primary_key]
    if pk_cols:
        constraints.append(PrimaryKeyConstraint(*pk_cols))

    if include_constraints:
        for fk in table.foreign_keys:
            constraints.append(_fk_from_spec(fk, md))
        for uq in table.unique_constraints:
            constraints.append(UniqueConstraint(*uq.columns, name=uq.name))
        for ck in table.check_constraints:
            constraints.append(CheckConstraint(ck.sqltext, name=ck.name))

    built = Table(
        name or table.name,
        md,
        *columns,
        *constraints,
        comment=table.comment,
    )

    if include_indexes:
        for idx in table.indexes:
            _attach_index(built, idx)

    return built


def create_table_op(op: CreateTableOp) -> CreateTable:
    """``CreateTable`` 操作 → SQLAlchemy ``CreateTable``。

    外键与索引不塞进来：diff 会把它们作为独立操作追加，保证"被引用的表
    一定先建好"。建表时带上它们会让顺序失控。
    """
    md = MetaData()
    columns = [build_column(spec) for spec in op.columns]
    constraints: list = []
    if op.primary_key:
        constraints.append(PrimaryKeyConstraint(*op.primary_key))
    table = Table(op.table, md, *columns, *constraints, comment=op.comment)
    return CreateTable(table)


def drop_table_op(op: DropTable) -> SADropTable:
    return SADropTable(Table(op.table, MetaData()))


# --------------------------------------------------------------------------- #
# 约束 / 索引
# --------------------------------------------------------------------------- #
def _fk_from_spec(fk: ForeignKey, metadata: MetaData | None = None) -> ForeignKeyConstraint:
    """外键规格 → SQLAlchemy ``ForeignKeyConstraint``。

    被引用的表必须在**同一个 MetaData** 里存在，否则 SQLAlchemy 解析
    ``parent.id`` 时会抛 ``NoReferencedTableError``（它无法凭空知道
    ``parent.id`` 是什么类型的列）。这里建一张同名空壳表占位。
    """
    md = metadata or MetaData()
    _stub_table(fk.referred_table, fk.referred_columns, md=md, schema=fk.referred_schema)
    return ForeignKeyConstraint(
        list(fk.columns),
        [f"{fk.referred_table}.{col}" for col in fk.referred_columns],
        name=fk.name,
        ondelete=fk.ondelete,
        onupdate=fk.onupdate,
    )


def _stub_table(
    name: str,
    columns: list[str],
    *,
    md: MetaData | None = None,
    schema: str | None = None,
) -> Table:
    """建一张只含占位列的空壳表，用于承载外键 / 索引的列引用。

    只参与渲染，永远不会被创建。列类型用 ``Integer`` 占位：外键与索引的
    DDL 都不关心列类型，只有 ``CREATE TABLE`` 才需要真实类型，而那条路径
    走的是 ``build_table``（有完整快照）。
    """
    metadata = md or MetaData()
    key = f"{schema}.{name}" if schema else name
    if key in metadata.tables:
        return metadata.tables[key]
    names: list[str] = []
    for column in columns:
        if column not in names:
            names.append(column)
    return Table(
        name, metadata, *[Column(n, sa_types.Integer) for n in names], schema=schema
    )


def _attach_index(table: Table, index: IndexOp, types: dict[str, str] | None = None) -> Index:
    """把快照里的索引挂到 ``Table`` 上（重建表后要恢复索引）。

    ``table`` 里缺列时按 ``types`` 补占位列：``CreateIndex`` 只用到列名，
    但 SQLAlchemy 要求索引的每个列都能在表里找到，否则 ``KeyError``。
    """
    missing = [c for c in index.columns if c not in table.c]
    if missing:
        for name in missing:
            spec = (types or {}).get(name)
            table.append_column(Column(name, type_from_text(spec) if spec else sa_types.Integer))
    kwargs: dict = {}
    if index.where:
        # 两种方言的条件都写，渲染到另一个方言时 WHERE 才不会丢
        kwargs["postgresql_where"] = sa_text(index.where)
        kwargs["sqlite_where"] = sa_text(index.where)
    return Index(index.name, *[table.c[c] for c in index.columns], unique=index.unique, **kwargs)


def add_constraint(element) -> AddConstraint:
    """把约束挂到它所属的表上再包成 ``AddConstraint``。

    SQLAlchemy 要求约束必须 ``bind`` 到表才能渲染
    （否则抛 ``This constraint is not bound to a table``）。
    """
    return AddConstraint(element)


def drop_constraint(table: str, element) -> DropConstraint:
    """删除约束。``element`` 必须已绑定到表。"""
    return DropConstraint(element)


def create_index_op(op: CreateIndexOp, *, types: dict[str, str] | None = None) -> CreateIndex:
    """``CreateIndex`` 操作 → SQLAlchemy ``CreateIndex``。

    ``types`` 给出列类型（来自快照）。没有它也能渲染 ——
    ``CREATE INDEX`` 用不到列类型，占位列只为满足 SQLAlchemy 的绑定要求。
    """
    table = Table(op.table, MetaData())
    index = _attach_index(table, op.index, types)
    return CreateIndex(index)


def drop_index_op(op: DropIndexOp) -> DropIndex:
    """删索引只需要索引名 —— 索引可能已经不在了（比如列被删），
    绑表渲染会让 DDL 报 ``no such column``。
    """
    return DropIndex(Index(op.index.name))


def build_operation_element(op: MigrationOperation) -> DDLElement | None:
    """把操作翻成单个 SQLAlchemy 构造；方言层处理不了时返回 ``None``。

    这是"离线导出"与"在线执行"的唯一入口，两边都用它，
    所以导出的 SQL 与实际执行的 DDL 不可能不一致。
    """
    if isinstance(op, (CreateTableOp,)):
        return create_table_op(op)
    if isinstance(op, DropTable):
        return drop_table_op(op)
    if isinstance(op, CreateIndexOp):
        return create_index_op(op)
    if isinstance(op, DropIndexOp):
        return drop_index_op(op)
    return None


__all__ = [
    "AddConstraint",
    "CheckConstraint",
    "Column",
    "CreateIndex",
    "CreateTable",
    "DDLElement",
    "DropConstraint",
    "DropIndex",
    "SADropTable",
    "build_column",
    "build_operation_element",
    "build_snapshot_column",
    "build_table",
    "create_index_op",
    "create_table_op",
    "drop_constraint",
    "drop_index_op",
    "drop_table_op",
    "type_class",
    "type_from_text",
]
