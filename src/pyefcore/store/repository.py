"""历史表：记录"哪些迁移已应用到库里"。

结构对齐 EF Core
-----------------
::

    CREATE TABLE "__PyEFMigrationsHistory" (
        "MigrationId"    VARCHAR(150) NOT NULL,
        "ProductVersion" VARCHAR(32)  NOT NULL,
        PRIMARY KEY ("MigrationId")
    )

一条迁移一行；回滚就是删掉那一行。**不是流水账**——没有 direction、
没有 duration_ms、没有自增 id。这与 0.1.x 的 ``__pyefcore_history`` 是
两种不同的语义，0.2.0 起不再兼容。

表名、schema、列名全部可配（见 ``pyefcore.config``）。**列结构**与 EF Core 一致
（同样是 ``MigrationId`` / ``ProductVersion`` 两列），但 0.3.0 起**表名默认带本包
前缀** ``__PyEFMigrationsHistory``：同一个库里如果同时有 EF Core 的项目，两边各自
记各自的迁移，不会因为表名相同而互相覆盖。

想和 EF Core 共用一张表就显式配置 ``history_table = "__EFMigrationsHistory"``，
列结构本来就是兼容的。

为什么行里要存 ProductVersion
------------------------------
EF Core 存的是执行迁移的那个 EF 版本，用于事后判断"这条迁移是哪个工具版本
产生的"。排查兼容性问题时这是唯一的线索，所以照抄。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import (
    Column,
    MetaData,
    String,
    Table,
    delete,
    insert,
    select,
)
from sqlalchemy.engine import Connection, Engine

from pyefcore.config import Settings
from pyefcore.errors import HistoryTableError

#: MigrationId 列宽。与 EF Core 一致（varchar(150)）。
MIGRATION_ID_LENGTH = 150
#: ProductVersion 列宽。与 EF Core 一致（varchar(32)）。
PRODUCT_VERSION_LENGTH = 32


@dataclass(frozen=True)
class HistoryRepository:
    """按配置读写某张历史表。"""

    settings: Settings

    # ---- 结构 -------------------------------------------------------------
    def table(self) -> Table:
        """当前配置对应的 SQLAlchemy ``Table`` 对象。

        每次现建而不是缓存：配置可以变（测试里会换表名），缓存会让
        "改了配置不生效"这个老问题以另一种形式复现。
        """
        metadata = MetaData()
        return Table(
            self.settings.history_table,
            metadata,
            Column(
                self.settings.migration_id_column,
                String(MIGRATION_ID_LENGTH),
                primary_key=True,
            ),
            Column(
                self.settings.product_version_column,
                String(PRODUCT_VERSION_LENGTH),
                nullable=False,
                default="",
            ),
            schema=self.settings.history_schema,
        )

    @property
    def id_column(self) -> str:
        return self.settings.migration_id_column

    def ensure(self, connection: Connection) -> None:
        """建表（幂等）。"""
        try:
            self.table().create(connection, checkfirst=True)
        except Exception as exc:  # pragma: no cover - 取决于具体驱动
            raise HistoryTableError(
                f"创建历史表 {self.settings.qualified_table} 失败: {exc}"
            ) from exc

    def exists(self, connection: Connection) -> bool:
        from sqlalchemy import inspect

        try:
            return inspect(connection).has_table(
                self.settings.history_table, schema=self.settings.history_schema
            )
        except Exception:
            return False

    # ---- 读写 -------------------------------------------------------------
    def applied(self, connection: Connection) -> list[str]:
        """已应用的迁移 id，按写入顺序（即应用顺序）返回。"""
        if not self.exists(connection):
            return []
        table = self.table()
        column = table.c[self.id_column]
        rows = connection.execute(select(column)).scalars().all()
        return list(rows)

    def is_applied(self, connection: Connection, migration_id: str) -> bool:
        return migration_id in set(self.applied(connection))

    def insert(self, connection: Connection, migration_id: str, product_version: str) -> None:
        """写入一条已应用记录。

        **必须与迁移 DDL 在同一个事务里**：否则会出现"迁移生效了但没记上"，
        下次会重跑一条已经执行过的迁移。
        """
        if len(migration_id) > MIGRATION_ID_LENGTH:
            raise HistoryTableError(
                f"迁移编号 {migration_id!r} 超过 {MIGRATION_ID_LENGTH} 字符，"
                "与 EF Core 的列宽不兼容。请缩短编号。"
            )
        table = self.table()
        try:
            connection.execute(
                insert(table).values(
                    {
                        self.id_column: migration_id,
                        self.settings.product_version_column: product_version[
                            :PRODUCT_VERSION_LENGTH
                        ],
                    }
                )
            )
        except Exception as exc:
            raise HistoryTableError(
                f"写入历史表 {self.settings.qualified_table} 失败: {exc}"
            ) from exc

    def remove(self, connection: Connection, migration_id: str) -> None:
        """删掉一条记录（回滚时用）。"""
        table = self.table()
        connection.execute(
            delete(table).where(table.c[self.id_column] == migration_id)
        )

    def clear(self, connection: Connection) -> None:
        """清空（``pyefcore clear`` / 测试清理用）。"""
        table = self.table()
        connection.execute(delete(table))

    def drop(self, engine: Engine) -> None:
        """删表（卸载用）。"""
        with engine.begin() as conn:
            self.table().drop(conn, checkfirst=True)


def repository_for(settings: Settings) -> HistoryRepository:
    return HistoryRepository(settings=settings)
