"""PostgreSQL：几乎什么都能原地 ALTER。

这一层逻辑很少 —— 能力强反而没什么可写的。它存在的意义是把
"PostgreSQL 支持原地 ALTER"**显式声明**出来，让 ``dialect.py`` 的默认
实现被用上，同时给 PG 专有语法留一个落点。
"""

from __future__ import annotations

from pyefcore.sql.dialect import Dialect

#: 需要在事务外关闭外键检查的方言。PG 的约束是事务性的，不需要。
needs_foreign_keys_off = False


class PostgresDialect(Dialect):
    """PostgreSQL 方言。"""

    name = "postgresql"

    supports_alter_column = True
    supports_alter_constraint = True
    supports_drop_column = True

    #: PG 的 ``ALTER TABLE`` 是事务性 DDL，没有 PRAGMA 这类事务外设置。
    needs_foreign_keys_off = False


__all__ = ["PostgresDialect"]
