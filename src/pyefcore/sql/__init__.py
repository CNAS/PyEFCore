"""SQL 生成：操作列表 → DDL。

两个子模块分工：

- ``generator``：单条操作 → SQLAlchemy 构造。只管翻译，不管方言差异。
- ``dialect``：方言策略。决定哪些操作要重建表、哪些能原地改。

使用方式::

    from pyefcore.sql import dialect_for

    d = dialect_for(engine)
    statements = d.render(ops, before=snapshot_v1, after=snapshot_v2)
    d.apply(connection, ops, before=snapshot_v1, after=snapshot_v2)
"""

from __future__ import annotations

from pyefcore.sql.dialect import Dialect, dialect_for

__all__ = ["Dialect", "dialect_for"]
