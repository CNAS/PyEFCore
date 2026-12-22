"""PyEFCore — EF Core 风格的数据库迁移，DDL 与历史记录同一事务。

名字的由来
----------
命名方式参照 PySignalR：把一个 .NET 生态里成熟的概念带到 Python，
包名用 ``Py`` 前缀。此处带过来的是 **EF Core Migrations 的语义**：
一次迁移在库里留一行记录，逐条应用、逐条可查。

0.2.0 重写
----------
0.1.x 建在 Alembic 之上，只能记录"迁移已应用"，做不到
"迁移 DDL 与历史行在同一个事务里"——Alembic 管自己的事务，历史另开连接写，
于是存在"迁移生效了但没记上"的窗口。0.2.0 自研引擎，那个窗口消失。

**0.2.0 与 0.1.x 不兼容**：历史表从 ``__pyefcore_history``（流水账）
换成 ``__EFMigrationsHistory``（状态集合，与 EF Core 同名可互读），
旧表不会被读取也不会被自动清理。

**0.3.0 与 0.2.x 不兼容**：历史表默认名改为 ``__PyEFMigrationsHistory``。
列结构与 EF Core 完全相同（``MigrationId`` / ``ProductVersion``），
但表名带本包前缀，同库有 EF Core 项目时不会互相覆盖。
0.2.x 的库升级后必须 ``pyefcore stamp --to <最新版本>`` 过渡，
否则新表名是空的、``update`` 会重跑全部迁移并撞上"表已存在"。

迁移链路
--------
::

    MetaData ──→ Snapshot ──→ ModelDiffer ──→ 操作列表
                                                   │
                                    ┌──────────────┴──────────────┐
                                    ↓                             ↓
                            Dialect.render                Dialect.apply
                            （离线 SQL）                  （在线执行）
                                                                │
                                                         历史行同事务写入

快速开始
--------
::

    pip install pyefcore
    pyefcore init                       # 建 migrations/versions 与 pyefcore.toml
    pyefcore add V1                     # 模型 → 快照 → 生成迁移（不连库）
    pyefcore update                     # 执行，DDL 与历史行同事务
    pyefcore list                       # 看哪条已应用
    pyefcore script                     # 导出纯 SQL（不连库，交给 DBA 审）
"""

from __future__ import annotations

from pyefcore.__about__ import __version__

__all__ = [
    "__version__",
    "PyEFCoreError",
    "Migrator",
    "ModelDiffer",
    "Snapshot",
    "DEFAULT_NAMING_CONVENTION",
]

_LAZY = {
    "PyEFCoreError": "pyefcore.errors",
    "Migrator": "pyefcore.migrator",
    "ModelDiffer": "pyefcore.model.diff",
    # ``Snapshot`` 与 ``DEFAULT_NAMING_CONVENTION`` 在 ``pyefcore.model`` 的
    # ``__all__`` 里，但 ``model/__init__`` 本身不导出 ``ModelDiffer``。
    "Snapshot": "pyefcore.model",
    "DEFAULT_NAMING_CONVENTION": "pyefcore.model",
}


def __getattr__(name: str):
    """按需导入，避免 ``import pyefcore`` 就拉起 sqlalchemy / pydantic。"""
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(module), name)
