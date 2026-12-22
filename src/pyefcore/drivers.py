"""数据库支持范围与驱动包对应关系。

支持哪些数据库
--------------
只有两个：**SQLite** 和 **PostgreSQL**。

这是刻意的取舍，不是还没做。理由：

- SQLite 与 PostgreSQL 的 DDL 能力差异最大（一个要 batch 重建、一个有原生
  ``ALTER``），把这两条路径都跑通了，其余方言基本是它们的子集或变体
- 没在真实实例上验证过的方言不声明支持 —— 声明了就得对它负责，
  "应该能跑"和"跑通过了"是两回事

其它方言不阻止使用，但会给出明确提示（见 ``check_supported``），
而不是让人在迁移跑到一半时看到一句陌生的 SQLAlchemy 报错。

驱动怎么配
----------
Alembic 与本包的历史表都走**同步**连接，所以同步驱动是必需的：

============  ==========================  ==================================
数据库         驱动                         安装命令
============  ==========================  ==================================
SQLite        内置 ``sqlite3``（无需安装）   ——
PostgreSQL    ``psycopg2-binary``          ``pip install pyefcore[postgres]``
============  ==========================  ==================================

项目本身的模型层如果跑异步（FastAPI + asyncpg），**不需要**为此装两套逻辑：
本包会把 ``postgresql+asyncpg://`` 自动换成 ``postgresql+psycopg2://``
再读写历史表（见 ``sync_url``）。但 psycopg2 仍然得装上 ——
它是同步连接的那一端。
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass

#: 官方支持、且在真实实例上验证过的方言。
SUPPORTED_DIALECTS = ("sqlite", "postgresql")

#: 方言 → 别名。SQLAlchemy 里 ``postgres`` 与 ``postgresql`` 是同一个东西。
_ALIASES = {
    "postgres": "postgresql",
    "postgresql+psycopg2": "postgresql",
    "postgresql+psycopg": "postgresql",
    "postgresql+asyncpg": "postgresql",
    "sqlite+aiosqlite": "sqlite",
    "sqlite+pysqlite": "sqlite",
}


def _module_available(name: str) -> bool:
    """导入名对应的包在不在。

    只查 spec，**不 import**：``import psycopg2`` 在缺 libpq 的机器上会抛
    ImportError 之外的东西，查 spec 更安全。
    """
    if not name:
        return True  # 标准库或不需要驱动的场合
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


@dataclass(frozen=True)
class Driver:
    """一个数据库方言对应的 Python 驱动包。"""

    dialect: str
    #: 导入名（``import`` 里用的名字）
    module: str
    #: 安装到 PyPI 的包名
    package: str
    #: 本包的 extra，``None`` 表示无需安装
    extra: str | None
    note: str = ""
    #: 同样能用、但不由本包 extra 安装的备选同步驱动。
    #: SQLAlchemy 2.x 对裸 ``postgresql://`` 默认选 psycopg3，用户机器上
    #: 装的是它而不是 psycopg2 完全合法，不该被判成"缺驱动"。
    alternates: tuple[str, ...] = ()

    @property
    def install_hint(self) -> str:
        if self.extra is None:
            return f"pip install {self.package}"
        return f"pip install pyefcore[{self.extra}]"

    def is_installed(self) -> bool:
        return any(_module_available(name) for name in (self.module, *self.alternates))


#: 每种方言需要的同步驱动。SQLite 的 ``sqlite3`` 是标准库，不需要安装。
DRIVERS: dict[str, Driver] = {
    "sqlite": Driver(
        dialect="sqlite",
        module="sqlite3",
        package="（标准库自带）",
        extra=None,
        note="Python 自带 sqlite3，无需安装",
    ),
    "postgresql": Driver(
        dialect="postgresql",
        module="psycopg2",
        package="psycopg2-binary",
        extra="postgres",
        note="Alembic 与历史表都走同步连接，必须有同步驱动",
        alternates=("psycopg",),
    ),
}

#: 认得但不支持的方言 → 该提示什么。
_UNSUPPORTED = {
    "mssql": "SQL Server",
    "mysql": "MySQL / MariaDB",
    "mariadb": "MySQL / MariaDB",
    "oracle": "Oracle",
    "cockroachdb": "CockroachDB",
}

#: 异步驱动名。出现在 URL 里说明用户是给业务查询写的，历史表要换掉它。
ASYNC_DRIVERS = frozenset({"asyncpg", "aiosqlite", "aiomysql", "asyncmy", "aioodbc"})

#: 方言 → 历史表该用的同步驱动（按优先级）。``engine._sync_url`` 只查这张表。
#: 空元组表示"不带 +驱动"，用标准库默认。
SYNC_DRIVERS = {
    "sqlite": (),  # 标准库 sqlite3
    "postgresql": ("psycopg2", "psycopg"),
}


def sync_url(url: str) -> str:
    """把任意方言/驱动组合的 URL 换成历史表能用的同步 URL。

    已实测的两种：

    - ``sqlite+aiosqlite:///x.db`` → ``sqlite:///x.db``
      （aiosqlite 没有对应的同步驱动，直接回落标准库 sqlite3）
    - ``postgresql+asyncpg://...`` → ``postgresql+psycopg2://...``

    ``postgres://`` 这种 SQLAlchemy 不认的别名也在这里归一成
    ``postgresql+<驱动>://``——否则 ``create_engine`` 会报 "Can't load plugin"，
    而用户只是写了个 PostgreSQL 的惯用简写。

    **裸 URL 的驱动选择**：SQLAlchemy 2.x 对 ``postgresql://`` 的默认驱动是
    psycopg3。若直接把 URL 补成 ``+psycopg2``，只装了 psycopg3 的环境会从
    "本来能跑"变成"缺驱动"。所以按"已装的优先、否则按本包声明"挑：
    psycopg2 在就写 psycopg2，不在但 psycopg 在就写 psycopg。

    范围外的方言保持原样：不做猜测，让 SQLAlchemy 自己按原 URL 处理，
    免得把用户本来自洽的配置改坏。
    """
    if "://" not in url:
        return url

    scheme, _, rest = url.partition("://")
    base, _, explicit_driver = scheme.partition("+")
    base = _ALIASES.get(base.lower(), base.lower())
    explicit_driver = explicit_driver.lower()

    if base not in SYNC_DRIVERS:
        return url

    # 用户显式写了同步驱动：尊重它，一个字符都不改
    if explicit_driver and explicit_driver not in ASYNC_DRIVERS:
        return url

    candidates = SYNC_DRIVERS[base]
    if not candidates:
        # SQLite：异步驱动换成标准库 sqlite3，其余（pysqlite 等）原样不动
        return f"sqlite://{rest}" if explicit_driver else url

    for name in candidates:
        if _module_available(name):
            return f"{base}+{name}://{rest}"
    # 一个都没装：按声明默认给 psycopg2，后续 missing_driver 会给出安装提示
    return f"{base}+{candidates[0]}://{rest}"


def dialect_of(url: str) -> str:
    """从连接串里取方言名（去掉 ``+driver`` 后缀与别名归一）。

    ``postgresql+asyncpg://...`` → ``postgresql``；``sqlite:///x.db`` → ``sqlite``。
    """
    scheme = url.split("://", 1)[0].strip().lower() if "://" in url else url.strip().lower()
    if scheme in _ALIASES:
        return _ALIASES[scheme]
    return scheme.split("+", 1)[0]


def driver_for(url: str) -> Driver | None:
    """该 URL 需要的同步驱动；不需要（或方言不支持）时返回 ``None``。"""
    return DRIVERS.get(dialect_of(url))


def is_supported(url: str) -> bool:
    return dialect_of(url) in SUPPORTED_DIALECTS


def check_supported(url: str) -> str | None:
    """检查方言是否在支持范围内，返回提示文案（``None`` 表示没问题）。

    不抛异常：调用方可能只是想打印一行"这个库没验证过"，不该中断迁移。
    真正缺驱动时的硬失败在 ``missing_driver``。
    """
    dialect = dialect_of(url)
    if dialect in SUPPORTED_DIALECTS:
        return None
    label = _UNSUPPORTED.get(dialect, dialect)
    supported = " / ".join(SUPPORTED_DIALECTS)
    return (
        f"方言 {label}（{dialect}）不在验证范围内，仅 {supported} 经过完整测试。"
        f"继续使用通常没问题，但遇到方言特有的 DDL 差异需自行处理。"
    )


def missing_driver(url: str) -> str | None:
    """该 URL 需要的驱动没装时，返回可直接复制的安装提示。

    这是硬错误：驱动缺失时连接必然失败，早一点给出人能看懂的提示，
    好过让 SQLAlchemy 抛 ``NoSuchModuleError: Can't load plugin``。
    """
    driver = driver_for(url)
    if driver is None or driver.is_installed():
        return None
    return (
        f"{driver.dialect} 需要驱动 {driver.package}（导入名 {driver.module}），当前未安装。\n"
        f"安装：{driver.install_hint}\n"
        f"说明：{driver.note}"
    )


def all_drivers() -> list[Driver]:
    """支持范围内所有方言的驱动，用于文档与 ``pyefcore doctor`` 之类的展示。"""
    return [DRIVERS[name] for name in SUPPORTED_DIALECTS if name in DRIVERS]
