"""模型快照：把 ``MetaData`` 抽成可比较、可序列化的结构。

它对应 EF Core 的 ``ModelSnapshot``，是整个自研方案的地基。

为什么需要快照
--------------
没有快照，diff 只能拿"当前模型"比"库里实际结构"，必须连库。这会带来两个
后果：

1. **生成迁移必须连库**，CI 里跑不了，也不安全（连的是生产库怎么办）
2. **改名无法识别**：库里叫 ``title``、模型里叫 ``subject``，从结构上看就是
   "少一列、多一列"，只能生成 add + drop，有数据的表直接失败

快照把"上次模型长什么样"固化成一个文件签进仓库，diff 变成两个纯数据的比较，
两个问题一起消失。

只抽数据库看得见的
------------------
``relationship()`` 导航属性、``back_populates``、``lazy=`` 策略、``Mapped[]``
类型注解——这些**一律不进快照**。它们只影响查询，不产生任何 DDL。EF Core 的
``ModelSnapshot`` 同样不记录导航属性。

这条很容易被误解成"加了 relationship 就要迁移"。正确行为是：``add`` 之后
发现快照没变化，直接提示"模型一致，无需生成迁移"。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from pyefcore.ops import (
    CheckConstraintOp,
    ColumnSpec,
    ForeignKey,
    IndexOp,
    UniqueConstraintOp,
)

#: 快照格式版本。结构变了才动这个数字，用于拒绝读旧格式。
SNAPSHOT_VERSION = 1


@dataclass(frozen=True)
class ColumnSnapshot:
    """一列的结构。"""

    name: str
    type: str
    nullable: bool = True
    primary_key: bool = False
    autoincrement: bool = False
    server_default: str | None = None
    comment: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": self.type,
            "nullable": self.nullable,
            "primary_key": self.primary_key,
        }
        # 只写非默认值：快照要能一眼看出差异，冗余字段会淹没重点
        if self.autoincrement:
            out["autoincrement"] = True
        if self.server_default is not None:
            out["server_default"] = self.server_default
        if self.comment is not None:
            out["comment"] = self.comment
        return out

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> "ColumnSnapshot":
        return cls(
            name=name,
            type=raw["type"],
            nullable=raw.get("nullable", True),
            primary_key=raw.get("primary_key", False),
            autoincrement=raw.get("autoincrement", False),
            server_default=raw.get("server_default"),
            comment=raw.get("comment"),
        )


@dataclass(frozen=True)
class TableSnapshot:
    """一张表的结构。"""

    name: str
    columns: tuple[ColumnSnapshot, ...] = ()
    primary_key: tuple[str, ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()
    unique_constraints: tuple[UniqueConstraintOp, ...] = ()
    check_constraints: tuple[CheckConstraintOp, ...] = ()
    indexes: tuple[IndexOp, ...] = ()
    comment: str | None = None

    def column(self, name: str) -> ColumnSnapshot | None:
        for col in self.columns:
            if col.name == name:
                return col
        return None

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            # 列必须是有序列表而非字典：列顺序在数据库里是有意义的
            # （``SELECT *`` 的结果顺序、部分 DDL 都依赖它），
            # 而 ``json.dumps(sort_keys=True)`` 会把字典键按字母重排。
            "columns": [{"name": c.name, **c.to_dict()} for c in self.columns],
        }
        if self.primary_key:
            out["primary_key"] = list(self.primary_key)
        if self.foreign_keys:
            out["foreign_keys"] = [fk.model_dump() for fk in self.foreign_keys]
        if self.unique_constraints:
            out["unique_constraints"] = [u.model_dump() for u in self.unique_constraints]
        if self.check_constraints:
            out["check_constraints"] = [c.model_dump() for c in self.check_constraints]
        if self.indexes:
            out["indexes"] = [i.model_dump() for i in self.indexes]
        if self.comment is not None:
            out["comment"] = self.comment
        return out

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> "TableSnapshot":
        return cls(
            name=name,
            columns=tuple(
                ColumnSnapshot.from_dict(spec["name"], spec)
                for spec in (raw.get("columns") or ())
            ),
            primary_key=tuple(raw.get("primary_key") or ()),
            foreign_keys=tuple(ForeignKey(**fk) for fk in raw.get("foreign_keys") or ()),
            unique_constraints=tuple(
                UniqueConstraintOp(**u) for u in raw.get("unique_constraints") or ()
            ),
            check_constraints=tuple(
                CheckConstraintOp(**c) for c in raw.get("check_constraints") or ()
            ),
            indexes=tuple(IndexOp(**i) for i in raw.get("indexes") or ()),
            comment=raw.get("comment"),
        )


@dataclass(frozen=True)
class Snapshot:
    """整个数据库模型的快照。"""

    tables: dict[str, TableSnapshot] = field(default_factory=dict)
    version: int = SNAPSHOT_VERSION

    def table(self, name: str) -> TableSnapshot | None:
        return self.tables.get(name)

    def is_empty(self) -> bool:
        return not self.tables

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "tables": {name: t.to_dict() for name, t in sorted(self.tables.items())},
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Snapshot":
        version = raw.get("version", SNAPSHOT_VERSION)
        if version != SNAPSHOT_VERSION:
            raise ValueError(
                f"快照格式版本不匹配：文件是 {version}，本程序支持 {SNAPSHOT_VERSION}。\n"
                "这是破坏性升级，旧快照无法读取；请删除快照与脚本后重新生成。"
            )
        return cls(
            tables={
                name: TableSnapshot.from_dict(name, spec)
                for name, spec in (raw.get("tables") or {}).items()
            },
            version=version,
        )

    @classmethod
    def from_json(cls, text: str) -> "Snapshot":
        return cls.from_dict(json.loads(text))

    # ---- 从 SQLAlchemy MetaData 抽取 ----------------------------------------
    @classmethod
    def from_metadata(cls, metadata, *, dialect=None) -> "Snapshot":
        """把 SQLAlchemy ``MetaData`` 抽成快照。

        ``dialect`` 决定类型字符串怎么渲染：``Integer`` 在 SQLite 与 PostgreSQL
        上都叫 INTEGER，但 ``BigInteger`` 两边不同。传 ``None`` 时用通用渲染。
        """
        # 先让所有 mapper 完成 configure：``relationship(secondary="book_tag")``
        # 里的 secondary 表只有在这一步之后才会落进 metadata。
        cls._ensure_mappers_configured(metadata)

        tables: dict[str, TableSnapshot] = {}
        for name, table in metadata.tables.items():
            tables[name] = cls._table_snapshot(table, dialect)

        return cls(tables=tables)

    # ---- 内部 ---------------------------------------------------------------
    @staticmethod
    def _ensure_mappers_configured(metadata) -> None:
        """触发 ORM mapper configure，让 ``secondary`` 关联表进 metadata。

        ``sqlalchemy.orm.configure_mappers()`` 是全局的，只管默认 registry 里
        的类。这里吞掉异常：纯 Core 用法（没有 ORM 类）本来就不需要它。
        """
        try:
            from sqlalchemy.orm import configure_mappers

            configure_mappers()
        except Exception:
            pass

    @staticmethod
    def _table_snapshot(table, dialect) -> TableSnapshot:
        from sqlalchemy import CheckConstraint, UniqueConstraint

        # 先查约束名：无名约束会在这里被 Pydantic 以 "Input should be a valid
        # string" 这种对用户毫无指向性的方式拒绝，得换成能照做的提示。
        Snapshot._require_names(table)

        columns = tuple(
            ColumnSnapshot(
                name=col.name,
                type=_type_text(col.type, dialect),
                nullable=bool(col.nullable),
                primary_key=bool(col.primary_key),
                autoincrement=_autoincrement(col),
                server_default=_default_text(col.server_default),
                comment=getattr(col, "comment", None),
            )
            for col in table.columns
        )

        # 主键：单列时 Column.primary_key 已经表达了，这里只在复合主键时记录
        pk = tuple(c.name for c in table.primary_key.columns)
        primary_key = pk if len(pk) > 1 else ()

        foreign_keys = tuple(
            ForeignKey(
                name=fk.name,
                columns=[c.name for c in fk.columns],
                referred_table=fk.referred_table.name,
                referred_columns=[el.column.name for el in fk.elements],
                referred_schema=fk.referred_table.schema,
                ondelete=fk.ondelete,
                onupdate=fk.onupdate,
            )
            for fk in table.foreign_key_constraints
        )

        uniques = tuple(
            UniqueConstraintOp(name=c.name, columns=[col.name for col in c.columns])
            for c in table.constraints
            if isinstance(c, UniqueConstraint)
            # 主键约束在 SQLAlchemy 里也是 UniqueConstraint 的子类？不是，
            # 但 SQLite 的主键会反映成 unique，这里只认显式命名的唯一约束
            and c.name is not None
        )

        checks = tuple(
            CheckConstraintOp(name=c.name, sqltext=str(c.sqltext))
            for c in table.constraints
            if isinstance(c, CheckConstraint) and c.name is not None
        )

        indexes = tuple(
            IndexOp(
                name=idx.name,
                columns=[col.name for col in idx.columns],
                unique=bool(idx.unique),
                where=_where_text(idx),
            )
            for idx in table.indexes
            if idx.name is not None
        )

        return TableSnapshot(
            name=table.name,
            columns=columns,
            primary_key=primary_key,
            foreign_keys=foreign_keys,
            unique_constraints=uniques,
            check_constraints=checks,
            indexes=indexes,
            comment=getattr(table, "comment", None),
        )

    @staticmethod
    def _require_names(table) -> None:
        """约束必须有名字，否则无法做可靠的迁移。

        实测：不给 ``naming_convention`` 时，外键/唯一/主键的名字全是 ``None``。
        无名约束在两次快照之间无法识别为同一个，每次 diff 都会判成"删掉再建"。

        这一步要在构造 ``ForeignKey`` 之前做——否则用户看到的会是
        Pydantic 的 ``Input should be a valid string``，完全猜不到该怎么办。
        """
        problems: list[str] = []

        for fk in table.foreign_key_constraints:
            if not fk.name:
                cols = "/".join(c.name for c in fk.columns)
                problems.append(f"{table.name}: 外键 {cols} 没有名字")

        from sqlalchemy import UniqueConstraint

        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint) and not constraint.name:
                cols = "/".join(c.name for c in constraint.columns)
                problems.append(f"{table.name}: 唯一约束 {cols} 没有名字")

        if problems:
            detail = "\n  ".join(problems)
            raise ValueError(
                "模型里的约束缺少名字，无法生成可靠的迁移：\n"
                f"  {detail}\n\n"
                "修法：给 MetaData 指定 naming_convention：\n"
                "    from pyefcore.model import DEFAULT_NAMING_CONVENTION\n"
                "    class Base(DeclarativeBase):\n"
                "        metadata = MetaData(naming_convention=DEFAULT_NAMING_CONVENTION)\n"
                "原因：无名约束在两次快照之间无法识别为同一个，"
                "会导致每次 add 都把外键/唯一约束删掉重建。"
            )

#: 推荐的命名约定。``pyefcore init`` 会把它写进生成的项目骨架里。
DEFAULT_NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _autoincrement(column) -> bool:
    """``Column.autoincrement`` → bool。

    SQLAlchemy 的默认值是字符串 ``"auto"``（表示"看情况"），
    直接 ``bool()`` 会把它当成 ``True``，导致快照里**每一列**都被标成自增。
    只有显式写 ``True`` 才算真自增。
    """
    value = column.autoincrement
    return value is True


def _type_text(type_, dialect) -> str:
    """类型 → 规范字符串。

    有方言时按该方言渲染（``Integer`` 在 PostgreSQL 上可能带 BIGSERIAL 之类
    的变体）；没有方言时用通用渲染，仅用于离线展示与比较。
    """
    try:
        if dialect is not None:
            return str(type_.compile(dialect=dialect)).upper()
        return str(type_).upper()
    except Exception:
        return type(type_).__name__.upper()


def _default_text(default) -> str | None:
    """``server_default`` → SQL 表达式文本。

    这个函数的产出必须能被 ``text()`` 原样渲染回同样的 DDL，所以要做两件事：
    取掉 ``DefaultClause`` 那层壳，以及**区分字面量与表达式**。

    为什么不能直接 ``str(arg)``
    ---------------------------
    SQLAlchemy 有两种 ``server_default``：

    - ``server_default="new"``：**字符串字面量**，DDL 要渲染成 ``DEFAULT 'new'``
    - ``server_default=func.now()``：**SQL 表达式**，DDL 要渲染成 ``DEFAULT now()``

    直接 ``str()`` 会把两者都变成裸文本，回填时按字符串字面量处理 ——
    ``func.now()`` 就退化成 ``DEFAULT 'now()'``，建表时间被固化成常量，
    而不是每行插入时取当前时间。真实 PG 上实测过：隔 3 秒插两行，
    两行时间完全相同。

    所以这里统一成**表达式文本**这一种语义：字符串字面量补上引号
    （``'new'``），表达式原样保留（``now()``）。下游一律用 ``text()`` 渲染，
    两种就都能还原。

    已经带引号的字符串（用户自己写了 ``"'new'"``）不再重复加引号。
    """
    if default is None:
        return None
    arg = getattr(default, "arg", default)

    # 字符串 / 数字这类字面量：需要引号才能被当成值而不是表达式
    if isinstance(arg, str):
        text = arg.replace("\n", " ").strip()
        if not text:
            return None
        if _looks_quoted(text):
            return text
        return "'" + text.replace("'", "''") + "'"

    text = str(arg).replace("\n", " ").strip()
    return text or None


def _looks_quoted(value: str) -> bool:
    """是不是已经写成 SQL 字符串字面量了（``'x'`` / ``"x"``）。"""
    if len(value) < 2:
        return False
    return value[0] == value[-1] and value[0] in ("'", '"')


def _where_text(index) -> str | None:
    """部分索引的 WHERE 条件。"""
    where = getattr(index, "dialect_options", {}) or {}
    for key, value in where.items():
        if isinstance(value, dict):
            text = value.get("where")
            if text is not None:
                return str(text)
    return None
