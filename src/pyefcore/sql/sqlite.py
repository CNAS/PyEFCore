"""SQLite：原地 ALTER 能力有限，多数改结构要重建整张表。

为什么必须重建
--------------
SQLite 只支持 ``ADD COLUMN`` / ``RENAME COLUMN`` / ``RENAME TO``。
改类型、改可空、加减约束**没有对应语法** —— ``ALTER TABLE ... ALTER COLUMN``
在 SQLite 上是语法错误。

重建流程（SQLite 官方文档 "Making Other Kinds Of Table Schema Changes"）：

1. ``PRAGMA foreign_keys=OFF``（必须在事务外设置）
2. 建新表，临时名
3. ``INSERT INTO 新表 SELECT 共有列 FROM 旧表``
4. ``DROP TABLE 旧表``
5. ``ALTER TABLE 新表 RENAME TO 原名``
6. 重建索引
7. ``PRAGMA foreign_key_check``，有悬空引用就整体回滚
8. ``PRAGMA foreign_keys=ON``

为什么不用 SQLAlchemy 的 ``batch_alter_table``
---------------------------------------------
它要用**活库反射**才知道旧表有几列。本包的 ``script`` 命令必须能离线导出
SQL（不连库），一旦依赖反射，离线导出就直接不可用。按快照自己生成，
在线与离线走同一份代码。

为什么同一张表只重建一次
------------------------
加约束、改类型、删列可能同时落在一张表上（``add V2`` 常常一次改好几处）。
每处各重建一遍要重复搬数据，大表上代价不可接受。合并成一次，
搬一遍数据就达到最终结构。

为什么改了名的表不参与重建
--------------------------
``RENAME`` 在 SQLite 上有原生语法，改名后旧表已经不存在了。此时再按
旧名字找结构会找不到，重建会退化成"什么都不做"。改名保持原样执行，
重建只针对名字没变的表。
"""

from __future__ import annotations

from pyefcore.model.snapshot import Snapshot, TableSnapshot
from pyefcore.ops import (
    AddCheckConstraint,
    AddColumn,
    AddForeignKey,
    AddUniqueConstraint,
    AlterColumn,
    CreateIndex,
    CreateTable as CreateTableOp,
    DropCheckConstraint,
    DropColumn,
    DropForeignKey,
    DropIndex,
    DropUniqueConstraint,
    MigrationOperation,
    RenameColumn,
    RenameTable,
)
from pyefcore.sql import generator
from pyefcore.sql.dialect import Dialect, Statement

#: 重建期间的临时表名前缀。带前缀是为了不与用户表撞名。
_TEMP_PREFIX = "__pyefcore_rebuild_"

#: 这些操作在 SQLite 上没有原生语法，必须重建表。
#: ``AddColumn`` 有 ``ADD COLUMN``，但**非空表加 NOT NULL 且无默认值**会失败
#: （实测报 ``Cannot add a NOT NULL column with default value NULL``），
#: 这种情况交给 ``plan`` 里的降级判断处理，不放进这张表。
_REBUILD_OPS = (
    AlterColumn,
    DropColumn,
    AddForeignKey,
    DropForeignKey,
    AddUniqueConstraint,
    DropUniqueConstraint,
    AddCheckConstraint,
    DropCheckConstraint,
)

#: 重建时会顺带覆盖的操作：重建后结构直接就是 ``after``，这些不必单独执行。
_COVERED_BY_REBUILD = (AddColumn, CreateIndex, DropIndex)


def _covered_by_rebuild(op: MigrationOperation, after: Snapshot) -> bool:
    """这条操作的效果是否已经被重建表覆盖？

    关键区别：
    - ``AddColumn`` / ``CreateIndex``：重建出来的新表**已经**有这个列 / 索引，
      再单独执行一次会报"重复"。→ 覆盖
    - ``CreateIndex`` 如果索引不在 ``after`` 快照里（比如它本身是无效的操作），
      重建不会产生它，必须照常执行让它如实失败 → 不覆盖

    这个判断不能一概而论：早期实现对所有 ``CreateIndex`` 一律跳过，
    于是"指向不存在列的索引"这类错误被静默吞掉，迁移报成功、结构却是错的。
    """
    table = after.table(getattr(op, "table", ""))
    if table is None:
        # 表不在目标快照里（本次删表）：重建不会发生，操作要照常执行
        return False

    if isinstance(op, AddColumn):
        return any(c.name == op.column for c in table.columns)

    if isinstance(op, CreateIndex):
        return any(i.name == op.index.name for i in table.indexes)

    if isinstance(op, DropIndex):
        return not any(i.name == op.index.name for i in table.indexes)

    return False


class SQLiteDialect(Dialect):
    """SQLite 方言。"""

    name = "sqlite"

    supports_alter_column = False
    # SQLite 没有 ``ADD CONSTRAINT``（SQLAlchemy 能渲染，但执行报语法错），
    # 所以这里必须是 False —— 猜错会让迁移在运行时报错。
    supports_alter_constraint = False
    # 3.35+ 支持 DROP COLUMN，但它对被索引/约束引用的列处理很脆；
    # 重建更稳，代价是大表慢一点。宁可慢，也不要留半截结构。
    supports_drop_column = False

    #: 需要在事务外关闭外键检查（SQLite 的 ``PRAGMA foreign_keys`` 在事务内
    #: 设置是静默无效的，这点必须由执行层特殊对待）。
    needs_foreign_keys_off = True

    # ---- 入口 -------------------------------------------------------
    def plan(
        self,
        ops: list[MigrationOperation],
        *,
        before: Snapshot,
        after: Snapshot,
    ) -> list[Statement]:
        """需要重建表的操作按表合并，其余照常逐条翻译。

        新建的表走另一条路：它没有旧结构可重建，而 ``CreateTable`` 只建列与主键，
        约束 / 索引在 diff 里是后续独立操作。SQLite 没有 ``ADD CONSTRAINT``，
        这些操作落不到 native ALTER 上，曾经被"合并进重建"的逻辑静默吞掉
        （``_rebuild`` 找不到旧表就返回空），结果表建出来了、唯一约束和索引全丢。
        所以本次新建的表统一由 :meth:`_create_full` 一次建出最终形态。
        """
        created = self._created_tables(ops, before=before, after=after)
        # 新建的表不参与"重建"：它没有旧结构，重建分支只会返回空
        rebuild = self._rebuild_set(ops) - created
        # 每张表本次有哪些列改了名：重建搬数据时要按旧名取、写进新列
        renames = _renames_by_table(ops)
        statements: list[Statement] = []
        done: set[str] = set()

        for op in ops:
            table = getattr(op, "table", None)

            if table in created:
                # 本次新建的表：所有操作都已由一次 _create_full 覆盖，
                # 第一条 CreateTable 处统一产出，后续约束 / 索引不再单独执行。
                if isinstance(op, CreateTableOp) and table not in done:
                    done.add(table)
                    statements.extend(self._create_full(table, after))
                continue

            if table in rebuild:
                # 这张表的全部结构变更由一次重建承担。``RenameColumn`` 也走
                # 这条分支：它可能排在 ``AlterColumn`` 前面，若先执行原生
                # RENAME COLUMN，重建语句里的 ``SELECT 旧列名`` 就找不到列了
                # （实测报 ``no such column``）。
                if isinstance(op, (_REBUILD_OPS, RenameColumn)):
                    if table not in done:
                        done.add(table)
                        statements.extend(
                            self._rebuild(
                                table,
                                before=before,
                                after=after,
                                renames=renames.get(table),
                            )
                        )
                    continue
                if _covered_by_rebuild(op, after):
                    # 重建后的结构已包含这条操作的效果，再执行一遍会冲突
                    continue

            statements.extend(self.statement_for(op, before=before, after=after))

        # 兜底：只出现 AddColumn 也要重建的表（见 ``_rebuild_set``）
        for table in rebuild - done:
            statements.extend(
                self._rebuild(
                    table, before=before, after=after, renames=renames.get(table)
                )
            )

        return statements

    def _rebuild_set(self, ops: list[MigrationOperation]) -> set[str]:
        """哪些表的改动必须靠重建完成。

        除明确的 ``_REBUILD_OPS`` 外，还有一类隐蔽情况：
        **给非空表加一列 NOT NULL 且没有默认值**。SQLite 会报
        ``Cannot add a NOT NULL column with default value NULL``，
        此时只能重建（重建时由新表定义决定该列非空，迁移者需自行保证
        数据能填满，否则重建也会失败——那正是应该失败的时候）。
        """
        targets: set[str] = set()
        renamed = {
            op.table for op in ops if isinstance(op, RenameTable)
        }
        for op in ops:
            table = getattr(op, "table", None)
            if table in renamed:
                continue
            if isinstance(op, _REBUILD_OPS):
                targets.add(table)
            elif (
                isinstance(op, AddColumn)
                and not op.nullable
                and op.server_default is None
                and self._table_maybe_nonempty
            ):
                targets.add(table)

        # 改名本身有原生语法，但当**同一张表**已经因为别的操作要重建时，
        # 改名必须并入那次重建：先 RENAME 再重建的话，重建语句里的
        # ``SELECT 旧列名`` 会找不到列（实测报 ``no such column``）。
        for op in ops:
            if isinstance(op, RenameColumn) and op.table in targets:
                targets.add(op.table)

        return targets

    def _created_tables(
        self,
        ops: list[MigrationOperation],
        *,
        before: Snapshot,
        after: Snapshot,
    ) -> set[str]:
        """本次迁移里**新建**的表（``before`` 里没有、``after`` 里才有）。

        判据用 ``before`` 而不是 ``after``：``CREATE TABLE`` 之后表当然在
        ``after`` 里，那样每张表都会被误判成"新建"。这里要的正是
        "这张表在执行这条迁移之前还不存在"。

        同时排除被 ``RenameTable`` 排除的那一类：改名的表在 ``before`` 里
        有旧名、``after`` 里是新名，用新名去 ``before`` 查会查不到，
        但它不是新建，重建逻辑另有分支处理。

        ``after`` 里也必须有这张表：没有就说明拿不到最终结构（离线渲染时
        快照可能为空），此时不能走"一次建全"，否则连 ``CREATE TABLE`` 都
        产不出来。让它退回逐条处理的老路，至少建表本身会照常生成。
        """
        renamed_new = {op.new_name for op in ops if isinstance(op, RenameTable)}
        created: set[str] = set()
        for op in ops:
            if not isinstance(op, CreateTableOp):
                continue
            if op.table in renamed_new:
                continue
            if before.table(op.table) is None and after.table(op.table) is not None:
                created.add(op.table)
        return created

    def _create_full(self, table: str, after: Snapshot) -> list[Statement]:
        """一次建出新表的**最终形态**：列 + 主键 + 约束，再补索引。

        与 ``generator.create_table_op`` 的区别：那里刻意只建列与主键，
        把约束 / 索引留给后续独立操作（保证被引用的表先建好）。SQLite 没有
        ``ADD CONSTRAINT``，这条"留给后续"的路走不通，只能在这里一次建全。

        索引仍然分开建：``CREATE INDEX`` 在 SQLite 上是独立语法，塞进
        ``CREATE TABLE`` 里渲染不出来。
        """
        snapshot = after.table(table)
        if snapshot is None:
            # 走不到这里：``_created_tables`` 已保证 ``after`` 里有这张表。
            # 留着返回空是为了让"调用方漏判"退化成少一条语句，而不是崩掉整个迁移。
            return []

        from sqlalchemy.schema import CreateTable

        built = generator.build_table(
            snapshot,
            include_constraints=True,
            include_indexes=False,
        )
        return [CreateTable(built), *self._recreate_indexes(snapshot)]

    #: 加 NOT NULL 无默认值的列时是否假定表里已有数据。
    #: 默认按"有数据"处理：空表上重建也没有代价，而有数据时直接
    #: ``ADD COLUMN`` 会失败并留下一条半途的迁移。
    _table_maybe_nonempty = True

    # ---- 重建 -------------------------------------------------------
    def _rebuild_table(
        self, table: str, *, before: Snapshot, after: Snapshot, reason: str
    ) -> list[Statement]:
        """单条操作触发重建时的入口（``statement_for`` 的钩子）。"""
        return self._rebuild(table, before=before, after=after)

    def _rebuild(
        self,
        table: str,
        *,
        before: Snapshot,
        after: Snapshot,
        renames: dict[str, str] | None = None,
    ) -> list[Statement]:
        """重建一张表，使其结构等于 ``after`` 中的定义。

        数据按列**映射**搬，不是只搬同名列：

        - 没改名的列：``SELECT 同名``
        - 本次改名的列：``SELECT 旧名``，但写进新列名

        ``renames`` 就是"本次迁移里这张表有哪些列改了名"（旧名→新名）。
        不传时退化成"只搬同名列"。

        为什么要这个参数：改名 + 改类型同时发生时，SQLite 必须走重建
        （``supports_alter_column = False``），而重建按同名列搬数据的话，
        改名后的列对不上，数据会被静默丢弃 —— 只剩新列的 default 值。
        实测过：``name``→``title`` 且 VARCHAR(50)→VARCHAR(200)，原值
        ``keep-me`` 变成了默认值 ``x``。
        """
        new_table = after.table(table)
        old_table = before.table(table)
        if new_table is None or old_table is None:
            # 表是本次新建或被删掉的，由建表 / 删表操作自己负责
            return []

        renames = renames or {}
        temp = f"{_TEMP_PREFIX}{table}"

        # 1. 建临时表：带约束、不带索引（索引要等改名之后再建）
        temp_table = generator.build_table(
            new_table,
            name=temp,
            include_constraints=True,
            include_indexes=False,
        )
        from sqlalchemy.schema import CreateTable

        statements: list[Statement] = [CreateTable(temp_table)]

        # 2. 搬数据：目标列 → 来源列。改名过的列要用旧名去取
        pairs = _column_mapping(new_table, old_table, renames)
        target = self.qualified(table)
        if pairs:
            into = ", ".join(self.quote(new) for new, _ in pairs)
            frm = ", ".join(self.quote(old) for _, old in pairs)
            statements.append(
                f"INSERT INTO {self.qualified(temp)} ({into}) SELECT {frm} FROM {target}"
            )
        else:
            statements.append(
                f"-- {table}：新旧结构没有可对应的列，重建后数据为空"
            )

        # 3. 删旧表  4. 改名
        statements.append(f"DROP TABLE {target}")
        statements.append(
            f"ALTER TABLE {self.qualified(temp)} RENAME TO {self.quote(table)}"
        )

        # 5. 重建索引（必须在改名之后：索引里的表名是写死的）
        statements.extend(self._recreate_indexes(new_table))

        return statements

    def _recreate_indexes(self, table: TableSnapshot) -> list[Statement]:
        """重建表之后补回索引。"""
        from sqlalchemy.schema import CreateIndex as SACreateIndex

        return [SACreateIndex(_index_element(table, idx)) for idx in table.indexes]


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _renames_by_table(ops: list[MigrationOperation]) -> dict[str, dict[str, str]]:
    """从操作列表里收集"每张表改了哪些列"，``{表: {旧名: 新名}}``。"""
    out: dict[str, dict[str, str]] = {}
    for op in ops:
        if isinstance(op, RenameColumn):
            out.setdefault(op.table, {})[op.column] = op.new_name
    return out


def _column_mapping(
    new_table: TableSnapshot,
    old_table: TableSnapshot,
    renames: dict[str, str],
) -> list[tuple[str, str]]:
    """重建表搬数据时的 ``(目标列, 来源列)`` 对照。

    目标列只取**新表**里的列，来源列在**旧表**里找：

    - 改过名的（``old -> new``）：来源用旧名
    - 没改名的：来源用同名
    - 新表有、旧表完全没有（真正新增的列）：跳过，让新列用自己的默认值

    顺序按新表的列顺序，保证 ``INSERT ... SELECT`` 两边对齐。
    """
    old_names = set(old_table.column_names)
    # 反向表：新名 → 旧名
    back = {new: old for old, new in renames.items()}

    pairs: list[tuple[str, str]] = []
    for name in new_table.column_names:
        source = back.get(name, name)
        if source in old_names:
            pairs.append((name, source))
    return pairs


def _index_element(table: TableSnapshot, index):
    """快照里的索引 → 绑定到新表的 SQLAlchemy ``Index``。"""
    from sqlalchemy import Column, Index, Integer, MetaData, Table, text

    from pyefcore.sql.generator import type_from_text

    columns = {c.name: c for c in table.columns}
    stub = Table(
        table.name,
        MetaData(),
        *[
            Column(
                name,
                type_from_text(columns[name].type) if name in columns else Integer(),
            )
            for name in index.columns
        ],
    )
    kwargs: dict = {}
    if index.where:
        # 两种方言的条件写法都要给，否则渲染到另一种方言时 WHERE 会丢
        kwargs["sqlite_where"] = text(index.where)
        kwargs["postgresql_where"] = text(index.where)
    return Index(
        index.name, *[stub.c[name] for name in index.columns], unique=index.unique, **kwargs
    )


__all__ = ["SQLiteDialect"]
