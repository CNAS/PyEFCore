"""模型比对：两份快照 → 迁移操作列表。

对应 EF Core 的 ``IMigrationsModelDiffer``。

它为什么必须是纯函数
--------------------
输入只有两份快照，输出只有操作列表，**不碰数据库、不碰文件系统**。
这带来两个能力：

1. **可以离线生成迁移**：CI 里能跑，不用连生产库
2. **可以单元测试**：给定两份快照，断言产出的操作，不需要任何数据库

顺序的重要性
------------
操作列表是有序的，且顺序不能随便改：

- 建表必须先于建外键（外键要引用已存在的表）
- 删外键必须先于删表（否则悬空引用）
- 删索引必须先于删列（索引依赖列）

这些约束在 ``_order`` 里统一处理，不在各处零散地插队。
"""

from __future__ import annotations

from pyefcore.model.snapshot import ColumnSnapshot, Snapshot, TableSnapshot
from pyefcore.model.type_equiv import is_equivalent as _type_equivalent
from pyefcore.ops import (
    AddCheckConstraint,
    AddColumn,
    AddForeignKey,
    AddUniqueConstraint,
    AlterColumn,
    CheckConstraintOp,
    ColumnSpec,
    CreateIndex,
    CreateTable,
    DropCheckConstraint,
    DropColumn,
    DropForeignKey,
    DropIndex,
    DropTable,
    DropUniqueConstraint,
    ForeignKey,
    IndexOp,
    MigrationOperation,
    RenameColumn,
    UniqueConstraintOp,
)


class ModelDiffer:
    """比较两份快照，产出从 ``old`` 到 ``new`` 需要执行的操作。

    为什么需要 ``renames``
    ----------------------
    快照里列的身份就是列名。``name`` → ``title`` 在结构上表现为
    "少一列 name、多一列 title"，与真的删一列、加一列**完全等价**，
    纯 diff 无从分辨。

    猜错两个方向都很难看：当成删列会丢数据，当成加列则在有数据的表上
    因 ``NOT NULL`` 直接失败。所以不猜 —— 由调用方显式声明
    ``"表.旧列名" -> "新列名"``（来自 ``pyefcore.toml`` 的
    ``[pyefcore.renames]``）。声明了就产出 ``RenameColumn``，
    没声明就还是 add + drop。
    """

    def __init__(self, renames: dict[str, str] | None = None) -> None:
        #: ``"表.旧列名" -> "新列名"``。空字典表示不做任何改名推断。
        self._renames = dict(renames or {})

    def compare(self, old: Snapshot, new: Snapshot) -> list[MigrationOperation]:
        """返回操作列表；无差异时返回空列表。"""
        ops: list[MigrationOperation] = []

        old_tables = old.tables
        new_tables = new.tables

        created = sorted(set(new_tables) - set(old_tables))
        dropped = sorted(set(old_tables) - set(new_tables))
        kept = sorted(set(old_tables) & set(new_tables))

        # 1. 建新表。先只建表与列，外键 / 索引 / 唯一约束等**等全部表建完**再补，
        #    否则被引用的表还没创建，外键会指向不存在的表。
        for name in created:
            ops.append(self._create_table(new_tables[name]))

        # 2. 改已有表的结构
        for name in kept:
            ops.extend(self._diff_table(old_tables[name], new_tables[name]))

        # 3. 新表的约束与索引（此时所有表都已存在）
        for name in created:
            table = new_tables[name]
            for fk in table.foreign_keys:
                ops.append(AddForeignKey(table=name, foreign_key=fk))
            for uq in table.unique_constraints:
                ops.append(AddUniqueConstraint(table=name, unique=uq))
            for ck in table.check_constraints:
                ops.append(AddCheckConstraint(table=name, check=ck))
            for idx in table.indexes:
                ops.append(CreateIndex(table=name, index=idx))

        # 4. 删旧表（放在最后，避免先删掉还被引用的表）
        for name in dropped:
            ops.append(DropTable(table=name))

        return ops

    # ---- 表 ---------------------------------------------------------------
    @staticmethod
    def _create_table(table: TableSnapshot) -> CreateTable:
        """整表新建：列、主键都带上；外键与索引单独作为操作追加。

        外键不塞进 ``CreateTable`` 是为了让顺序可控：被引用的表可能
        比引用它的表更晚创建，混在一起就没法保证顺序。
        """
        return CreateTable(
            table=table.name,
            columns=[
                ColumnSpec(
                    name=col.name,
                    type=col.type,
                    nullable=col.nullable,
                    primary_key=col.primary_key,
                    autoincrement=col.autoincrement,
                    server_default=col.server_default,
                )
                for col in table.columns
            ],
            primary_key=list(table.primary_key),
            comment=table.comment,
        )

    def _diff_table(
        self, old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        """同一张表的差异。

        顺序有硬约束，下面是实测撞出来的：

        1. 删外键 / 删唯一 / 删 CHECK / 删索引 —— 它们可能依赖即将被删的列
        2. 列变更（含加列）—— 索引与约束可能引用新加的列
        3. 加外键 / 加唯一 / 加 CHECK / 加索引 —— 此时列一定都在

        第 2 步必须早于第 3 步：``add V2`` 里"加一列 + 给这列建索引"
        是极常见的组合，索引排在列前面会直接报 ``no such column``。
        """
        ops: list[MigrationOperation] = []

        ops.extend(self._drop_foreign_keys(old, new))
        ops.extend(self._drop_uniques(old, new))
        ops.extend(self._drop_checks(old, new))
        ops.extend(self._drop_indexes(old, new))

        ops.extend(self._diff_columns(old, new))

        ops.extend(self._add_foreign_keys(old, new))
        ops.extend(self._add_uniques(old, new))
        ops.extend(self._add_checks(old, new))
        ops.extend(self._add_indexes(old, new))

        return ops

    # ---- 列 ---------------------------------------------------------------
    def _diff_columns(
        self, old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        old_cols = {c.name: c for c in old.columns}
        new_cols = {c.name: c for c in new.columns}

        removed = set(old_cols) - set(new_cols)
        added = set(new_cols) - set(old_cols)

        # 先认领改名：声明里指向的新列必须确实新增、旧列必须确实消失，
        # 否则声明已过期（比如上次已经改过了），当成没有改名处理。
        renamed: list[tuple[str, str]] = []
        for old_name, new_name in self._renames_for(new.name).items():
            if old_name in removed and new_name in added:
                renamed.append((old_name, new_name))
        for old_name, new_name in renamed:
            removed.discard(old_name)
            added.discard(new_name)

        ops: list[MigrationOperation] = []

        # 改名排在最前：后续对同名列的调整、以及引用这列的索引与约束，
        # 都该打在改完之后的表上。
        for old_name, new_name in sorted(renamed):
            ops.append(
                RenameColumn(table=new.name, column=old_name, new_name=new_name)
            )
            # 改名之后这一列在新表里叫 new_name 了，还要比一次类型/可空/默认值：
            # 只改名不改类型是最常见的情况，但"改名 + 同时改类型"完全合法，
            # 漏掉这一步会让后者被静默丢弃。``_alter`` 的 column 取自新列名，
            # 正好打在改名后的列上。
            change = self._alter(old_cols[old_name], new_cols[new_name], new.name)
            if change is not None:
                ops.append(change)

        for name in sorted(added):
            col = new_cols[name]
            ops.append(
                AddColumn(
                    table=new.name,
                    column=col.name,
                    type=col.type,
                    nullable=col.nullable,
                    server_default=col.server_default,
                )
            )

        for name in sorted(set(old_cols) & set(new_cols)):
            change = self._alter(old_cols[name], new_cols[name], new.name)
            if change is not None:
                ops.append(change)

        for name in sorted(removed):
            ops.append(DropColumn(table=old.name, column=name))

        return ops

    def _renames_for(self, table: str) -> dict[str, str]:
        """这张表的改名声明：``{旧列名: 新列名}``。

        配置里的键是 ``"表.列"``，这里按表名切开；表名里的点（schema 前缀）
        不做特殊处理 —— 方言层本来也只用裸表名。
        """
        prefix = f"{table}."
        out: dict[str, str] = {}
        for key, value in self._renames.items():
            if key.startswith(prefix):
                out[key[len(prefix):]] = value
        return out

    @staticmethod
    def _alter(
        old: ColumnSnapshot, new: ColumnSnapshot, table: str
    ) -> AlterColumn | None:
        """同一列的差异；无变化返回 ``None``。

        ``old_*`` 字段必须填：降级时要用它们改回去，缺失就等于不可逆。

        类型比较走 :func:`pyefcore.model.type_equiv.is_equivalent` 而不是裸 ``!=``：
        快照里的类型字符串是按生成时的方言渲染的，``TIMESTAMP WITH TIME ZONE`` 与
        ``DATETIME`` 在 SQLite / PostgreSQL 之间指的是同一种「时间」类型。裸字符串比较
        会把方言差异报成结构变化，进而生成改坏类型的迁移。详见该模块的说明。
        """
        type_changed = not _type_equivalent(old.type, new.type)
        nullable_changed = old.nullable != new.nullable
        default_changed = old.server_default != new.server_default

        if not (type_changed or nullable_changed or default_changed):
            return None

        return AlterColumn(
            table=table,
            column=new.name,
            type=new.type if type_changed else None,
            nullable=new.nullable if nullable_changed else None,
            server_default=new.server_default if default_changed else None,
            old_type=old.type if type_changed else None,
            old_nullable=old.nullable if nullable_changed else None,
            old_server_default=old.server_default if default_changed else None,
        )

    # ---- 外键 -------------------------------------------------------------
    @staticmethod
    def _drop_foreign_keys(
        old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        """要删的外键，以及"同名但定义变了"的外键（先删，稍后重建）。"""
        old_fks = {fk.name: fk for fk in old.foreign_keys}
        new_fks = {fk.name: fk for fk in new.foreign_keys}

        ops: list[MigrationOperation] = []
        for name in sorted(old_fks):
            if name not in new_fks or old_fks[name] != new_fks[name]:
                ops.append(DropForeignKey(table=old.name, foreign_key=old_fks[name]))
        return ops

    @staticmethod
    def _add_foreign_keys(
        old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        old_fks = {fk.name: fk for fk in old.foreign_keys}
        new_fks = {fk.name: fk for fk in new.foreign_keys}

        ops: list[MigrationOperation] = []
        for name in sorted(new_fks):
            if name not in old_fks or old_fks[name] != new_fks[name]:
                ops.append(AddForeignKey(table=new.name, foreign_key=new_fks[name]))
        return ops

    # ---- 唯一约束 ---------------------------------------------------------
    @staticmethod
    def _drop_uniques(
        old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        old_uq = {u.name: u for u in old.unique_constraints}
        new_uq = {u.name: u for u in new.unique_constraints}

        ops: list[MigrationOperation] = []
        for name in sorted(old_uq):
            if name not in new_uq or old_uq[name] != new_uq[name]:
                ops.append(DropUniqueConstraint(table=old.name, unique=old_uq[name]))
        return ops

    @staticmethod
    def _add_uniques(
        old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        old_uq = {u.name: u for u in old.unique_constraints}
        new_uq = {u.name: u for u in new.unique_constraints}

        ops: list[MigrationOperation] = []
        for name in sorted(new_uq):
            if name not in old_uq or old_uq[name] != new_uq[name]:
                ops.append(AddUniqueConstraint(table=new.name, unique=new_uq[name]))
        return ops

    # ---- CHECK ------------------------------------------------------------
    @staticmethod
    def _drop_checks(
        old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        old_ck = {c.name: c for c in old.check_constraints}
        new_ck = {c.name: c for c in new.check_constraints}

        ops: list[MigrationOperation] = []
        for name in sorted(old_ck):
            if name not in new_ck or old_ck[name] != new_ck[name]:
                ops.append(DropCheckConstraint(table=old.name, check=old_ck[name]))
        return ops

    @staticmethod
    def _add_checks(
        old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        old_ck = {c.name: c for c in old.check_constraints}
        new_ck = {c.name: c for c in new.check_constraints}

        ops: list[MigrationOperation] = []
        for name in sorted(new_ck):
            if name not in old_ck or old_ck[name] != new_ck[name]:
                ops.append(AddCheckConstraint(table=new.name, check=new_ck[name]))
        return ops

    # ---- 索引 -------------------------------------------------------------
    @staticmethod
    def _drop_indexes(
        old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        old_ix = {i.name: i for i in old.indexes}
        new_ix = {i.name: i for i in new.indexes}

        ops: list[MigrationOperation] = []
        for name in sorted(old_ix):
            if name not in new_ix or old_ix[name] != new_ix[name]:
                ops.append(DropIndex(table=old.name, index=old_ix[name]))
        return ops

    @staticmethod
    def _add_indexes(
        old: TableSnapshot, new: TableSnapshot
    ) -> list[MigrationOperation]:
        old_ix = {i.name: i for i in old.indexes}
        new_ix = {i.name: i for i in new.indexes}

        ops: list[MigrationOperation] = []
        for name in sorted(new_ix):
            if name not in old_ix or old_ix[name] != new_ix[name]:
                ops.append(CreateIndex(table=new.name, index=new_ix[name]))
        return ops
