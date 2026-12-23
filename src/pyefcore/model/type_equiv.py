"""跨方言类型等价性判定。

为什么需要它
------------
快照里存的是**类型字符串**，而字符串是「按生成时那个方言渲染的」：

- 在 PostgreSQL 下生成 → ``TIMESTAMP WITH TIME ZONE``、``BYTEA``
- 在 SQLite 下生成   → ``TIMESTAMP`` / ``DATETIME``、``BLOB``
- 在 SQL Server 下生成 → ``DATETIME2``、``VARBINARY(MAX)``

同一个模型在不同方言下渲染出不同的字符串，这是**方言差异，不是结构变化**。
直接在字符串层面比对，就会出现「模型没动过，却报几十处类型差异」的假阳性：

.. code-block:: text

    期望 TIMESTAMP WITH TIME ZONE，实际 DATETIME   ← 同一种「带时区时间戳」
    期望 BYTEA，实际 BLOB                          ← 同一种「二进制大对象」

假阳性的代价不只是日志噪音。开发者会以为「必须生成迁移才能消除告警」，
于是 ``add`` 出一条把时间戳改成无时区、把大对象类型改掉的迁移 ——
把一处误报变成真正破坏数据的 DDL。

判定方式
--------
不去猜字符串的语义，而是**把字符串还原成 SQLAlchemy 类型对象**，再问这个对象
在各方言下渲染成什么。两个字符串只要都指向同一个类型对象，就视为等价：

.. code-block:: python

    _renderings("TIMESTAMP WITH TIME ZONE") == _renderings("TIMESTAMP")
    # {"TIMESTAMP", "TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITHOUT TIME ZONE", ...}
    # 交集非空 → 等价

用「渲染集合相交」而不是「规范化成某个基准字符串」，是因为**没有中立方言**：
SQLite 把 ``BLOB`` 和 ``VARBINARY`` 都当亲和类型，PG 没有 ``BLOB``，
SQL Server 的 ``TIMESTAMP`` 是行版本号而不是时间戳 —— 选谁做基准都会在别的方言上出错。
集合比较对任意方言对都成立，且只要求「能对上一种共同解释」。

保守性
------
还原不出来的字符串（自定义类型、带 collation、数组等）一律返回空集合，
此时退化为**严格字符串比较**，与改造前行为一致。宁可漏判等价，不可误判差异 ——
漏判只是继续报一条告警，误判会生成多余的 DDL。

时间类型的特例
--------------
``DATETIME`` 在 PG 与 SQL Server 上渲染出来仍是 ``DATETIME``，与 ``TIMESTAMP``
没有共同的字符串 —— 但它们在 SQLite 上是同一个亲和类型，在语义上都是「时间」。
所以时间类再挂一个语义族标签（:TIME_FAMILY`），同族即视为等价。
这个标签只用于「时间」，不用于 ``INTEGER``/``BIGINT`` 这类**宽度**不同的类型：
宽度差异是真正的结构变化，必须报出来。
"""

from __future__ import annotations

import re
from functools import lru_cache

__all__ = ["is_equivalent", "renderings"]

#: ``VARCHAR(16)`` / ``NUMERIC(10, 2)`` / ``TIMESTAMP WITH TIME ZONE`` / ``DATETIME2``
#: 类型名可以带数字（``DATETIME2``、``INT4``），字符集必须包含 ``0-9``。
_TYPE_TEXT = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_ ]*?)\s*(?:\(([^)]*)\))?\s*$")

#: 时间类类型的语义族标签。同族的不同写法在各数据库里指向同一种「日期时间」列，
#: 只是 DDL 文本不同（``TIMESTAMP`` / ``DATETIME`` / ``DATETIME2``）。
TIME_FAMILY = "\x00time"


@lru_cache(maxsize=1)
def _dials():
    """三个目标方言的解析器实例。解析器不连库，构造一次即可复用。"""
    try:
        from pyefcore.sql.dialect import _detached_dialect
    except Exception:  # pragma: no cover - 方言层异常时退化为严格比较
        return ()
    out = []
    for name in ("postgresql", "mssql", "sqlite"):
        try:
            out.append(_detached_dialect(name))
        except Exception:
            continue
    return tuple(out)


@lru_cache(maxsize=1)
def _names():
    """``{类型名小写: 类型类}``，三个方言的 ischema_names 合并。

    同一键在不同方言下可能指向不同类（如 ``datetimE``），合并时以先出现的为准；
    这不会造成误判 —— 合并只用于「找到一个能解析该字符串的类」，解析结果对不对
    由后续的渲染集合相交来兜底。
    """
    merged: dict[str, object] = {}
    for dialect in _dials():
        for key, cls in getattr(dialect, "ischema_names", {}).items():
            merged.setdefault(key.lower(), cls)
    return merged


@lru_cache(maxsize=1)
def _blob_types():
    """二进制/时间戳这类「跨方言换名」的类型需要直接映射，不查 ischema_names。

    - ``BLOB`` 只有 SQLite 的 ischema_names 里有，PG 侧查不到；
    - ``BYTEA`` 在 PG 里虽是独立类，但它与 ``LargeBinary`` 语义相同；
    - 带时区的 ``TIMESTAMP`` 必须显式指定 ``timezone=True``，否则渲染成
      ``TIMESTAMP WITHOUT TIME ZONE``，与 ``DATETIME`` 判为不等。
    """
    from sqlalchemy import types as sat

    return {
        "bytea": sat.LargeBinary,
        "blob": sat.LargeBinary,
        "binary": sat.LargeBinary,
        "varbinary": sat.LargeBinary,
        "image": sat.LargeBinary,
    }


@lru_cache(maxsize=1)
def _time_bases() -> frozenset[str]:
    """被视为「时间类」的类型名字面量（小写、已折叠空白）。

    三种方言里表示日期时间的写法都算同一族：带不带时区、``TIMESTAMP`` 还是
    ``DATETIME``，在各数据库里都是「日期时间列」，只是 DDL 文本不同。
    时区信息由 ORM 层写入的值携带（项目统一东八区），不依赖列类型。
    """
    return frozenset(
        {
            "timestamp",
            "timestamp with time zone",
            "timestamp without time zone",
            "timestamp with local time zone",
            "datetime",
            "datetime2",
            "datetimeoffset",
            "smalldatetime",
        }
    )


def _base_name(text: str) -> str:
    """类型字符串 → 去掉长度/精度后的类型名（小写、空白折叠）。"""
    match = _TYPE_TEXT.match(text)
    if not match:
        return ""
    return " ".join(match.group(1).strip().lower().split())


def _to_type(text: str):
    """类型字符串 → SQLAlchemy 类型对象；无法还原时返回 ``None``。"""
    match = _TYPE_TEXT.match(text)
    if not match:
        return None
    base = " ".join(match.group(1).strip().lower().split())
    args_text = match.group(2)

    blob_types = _blob_types()
    if base in blob_types:
        # VARBINARY(MAX) 的长度参数对语义没有影响，二进制族一律按无长度处理
        return blob_types[base]()

    if base in _time_bases():
        from sqlalchemy import types as sat

        # 统一用 TIMESTAMP(timezone=True)：它在三个方言上都能渲染，
        # 且能体现「带时区」这一信息，避免被错认成 WITHOUT TIME ZONE。
        return sat.TIMESTAMP(timezone=True)

    cls = _names().get(base)
    if cls is None:
        return None

    if args_text:
        args: list[object] = []
        for part in args_text.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                args.append(int(part))
            except ValueError:
                args.append(part)
        try:
            return cls(*args)
        except Exception:
            return None
    return cls()


@lru_cache(maxsize=512)
def renderings(text: str) -> frozenset[str]:
    """该类型字符串在各方言下可能渲染出的全部规范化写法。

    时间类类型额外带一个语义族标签（``TIME_FAMILY``），让
    ``DATETIME`` 与 ``TIMESTAMP`` 这类「渲染文本不同但同义」的写法能对上。

    返回空集合表示「无法还原」，调用方应退化为严格字符串比较。
    """
    if not text:
        return frozenset()
    out: set[str] = set()
    if _base_name(text) in _time_bases():
        # 时间族不需要走类型对象：族标签本身就是判定依据，
        # 且能覆盖 SQLite 侧根本无法还原的 MSSQL 专有名字（DATETIME2 等）。
        out.add(TIME_FAMILY)
    obj = _to_type(text)
    if obj is not None:
        for dialect in _dials():
            try:
                out.add(str(obj.compile(dialect=dialect)).upper())
            except Exception:
                continue
    return frozenset(out)


def is_equivalent(left: str | None, right: str | None) -> bool:
    """两个类型字符串是否指向同一种类型。

    相同 → 等价。任一方无法还原 → 退化为严格比较。
    都能还原 → 渲染集合相交即等价。
    """
    if left == right:
        return True
    a, b = renderings(left or ""), renderings(right or "")
    if not a or not b:
        return False
    return bool(a & b)