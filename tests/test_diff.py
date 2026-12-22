"""模型比对（diff）的测试。

锁三件事：
1. 各类结构变更产出正确的操作
2. **无变化时返回空列表**（这是"加了 relationship 不该生成迁移"的保证）
3. 操作顺序正确（建表先于外键，删外键先于删表）
"""

from __future__ import annotations

from pyefcore import ops
from pyefcore.model import ColumnSnapshot, Snapshot, TableSnapshot
from pyefcore.model.diff import ModelDiffer


def _col(name: str, type_: str = "INTEGER", **kw) -> ColumnSnapshot:
    return ColumnSnapshot(name=name, type=type_, **kw)


def _table(name: str, *columns: ColumnSnapshot, **kw) -> TableSnapshot:
    return TableSnapshot(name=name, columns=columns, **kw)


def _snap(*tables: TableSnapshot) -> Snapshot:
    return Snapshot(tables={t.name: t for t in tables})


EMPTY = Snapshot()

V1 = _snap(
    _table(
        "author",
        _col("id", primary_key=True, nullable=False),
        _col("name", "VARCHAR(50)", nullable=False),
    )
)


class TestCreateTable:
    def test_empty_to_v1_creates_tables(self) -> None:
        result = ModelDiffer().compare(EMPTY, V1)
        assert len(result) == 1
        create = result[0]
        assert isinstance(create, ops.CreateTable)
        assert create.table == "author"
        assert [c.name for c in create.columns] == ["id", "name"]
        assert create.columns[0].primary_key is True

    def test_new_table_constraints_created_after_all_tables(self) -> None:
        """外键必须在**所有**表建完之后才加，否则会引用不存在的表。"""
        snap = _snap(
            _table(
                "book",
                _col("id", primary_key=True),
                _col("author_id"),
                foreign_keys=(
                    ops.ForeignKey(
                        name="fk_book_author_id_author",
                        columns=["author_id"],
                        referred_table="author",
                        referred_columns=["id"],
                    ),
                ),
            ),
            _table("author", _col("id", primary_key=True)),
        )
        result = ModelDiffer().compare(EMPTY, snap)

        # 两张建表都在最前面
        create_names = [op.table for op in result if isinstance(op, ops.CreateTable)]
        assert sorted(create_names) == ["author", "book"]

        fk_index = next(i for i, op in enumerate(result) if isinstance(op, ops.AddForeignKey))
        last_create = max(i for i, op in enumerate(result) if isinstance(op, ops.CreateTable))
        assert fk_index > last_create, "外键不能在建表之前加"


class TestDropTable:
    def test_v1_to_empty_drops_tables(self) -> None:
        result = ModelDiffer().compare(V1, EMPTY)
        assert result == [ops.DropTable(table="author")]

    def test_drop_table_comes_last(self) -> None:
        """删表要排在最后，避免先删掉还被别处引用的表。"""
        old = _snap(_table("a", _col("id", primary_key=True)), _table("b", _col("id")))
        new = _snap(_table("a", _col("id", primary_key=True)))
        result = ModelDiffer().compare(old, new)
        assert isinstance(result[-1], ops.DropTable)


class TestColumns:
    def test_add_column(self) -> None:
        new = _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(50)", nullable=False),
                _col("email", "VARCHAR(100)"),
            )
        )
        result = ModelDiffer().compare(V1, new)
        assert len(result) == 1
        assert isinstance(result[0], ops.AddColumn)
        assert result[0].column == "email"
        assert result[0].type == "VARCHAR(100)"

    def test_drop_column(self) -> None:
        new = _snap(_table("author", _col("id", primary_key=True, nullable=False)))
        result = ModelDiffer().compare(V1, new)
        assert len(result) == 1
        assert isinstance(result[0], ops.DropColumn)
        assert result[0].column == "name"

    def test_change_type(self) -> None:
        new = _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(80)", nullable=False),
            )
        )
        result = ModelDiffer().compare(V1, new)
        assert len(result) == 1
        alter = result[0]
        assert isinstance(alter, ops.AlterColumn)
        assert alter.type == "VARCHAR(80)"
        # 旧值必须填上，否则降级不知道该改回什么
        assert alter.old_type == "VARCHAR(50)"

    def test_change_nullable(self) -> None:
        new = _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(50)", nullable=True),
            )
        )
        result = ModelDiffer().compare(V1, new)
        assert len(result) == 1
        assert isinstance(result[0], ops.AlterColumn)
        assert result[0].nullable is True
        assert result[0].old_nullable is False

    def test_alter_is_reversible(self) -> None:
        new = _snap(
            _table(
                "author",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(80)", nullable=False),
            )
        )
        alter = ModelDiffer().compare(V1, new)[0]
        assert alter.inverse() is not None


class TestNoChange:
    def test_identical_snapshots_produce_nothing(self) -> None:
        """这是"只加了 relationship 不该生成迁移"的底层保证。"""
        assert ModelDiffer().compare(V1, V1) == []

    def test_empty_to_empty(self) -> None:
        assert ModelDiffer().compare(EMPTY, EMPTY) == []


class TestConstraints:
    def _with_fk(self, *, ondelete: str | None = None, name: str = "fk_book_author_id_author"):
        return _snap(
            _table("author", _col("id", primary_key=True)),
            _table(
                "book",
                _col("id", primary_key=True),
                _col("author_id"),
                foreign_keys=(
                    ops.ForeignKey(
                        name=name,
                        columns=["author_id"],
                        referred_table="author",
                        referred_columns=["id"],
                        ondelete=ondelete,
                    ),
                ),
            ),
        )

    def test_add_foreign_key(self) -> None:
        base = self._with_fk()
        result = ModelDiffer().compare(V1, base)
        kinds = [type(op) for op in result]
        assert ops.CreateTable in kinds or ops.AddForeignKey in kinds

    def test_changed_ondelete_rebuilds_constraint(self) -> None:
        """改了 ondelete 必须删了重建，不能当成没变。"""
        old = self._with_fk()
        new = self._with_fk(ondelete="CASCADE")
        result = ModelDiffer().compare(old, new)
        assert any(isinstance(op, ops.DropForeignKey) for op in result)
        assert any(isinstance(op, ops.AddForeignKey) for op in result)

    def test_add_unique(self) -> None:
        old = _snap(_table("author", _col("id", primary_key=True), _col("email")))
        new = _snap(
            _table(
                "author",
                _col("id", primary_key=True),
                _col("email"),
                unique_constraints=(
                    ops.UniqueConstraintOp(name="uq_author_email", columns=["email"]),
                ),
            )
        )
        result = ModelDiffer().compare(old, new)
        assert len(result) == 1
        assert isinstance(result[0], ops.AddUniqueConstraint)

    def test_add_check(self) -> None:
        old = _snap(_table("author", _col("id", primary_key=True)))
        new = _snap(
            _table(
                "author",
                _col("id", primary_key=True),
                check_constraints=(
                    ops.CheckConstraintOp(name="ck_author_id", sqltext="id > 0"),
                ),
            )
        )
        result = ModelDiffer().compare(old, new)
        assert len(result) == 1
        assert isinstance(result[0], ops.AddCheckConstraint)

    def test_add_index(self) -> None:
        old = _snap(_table("author", _col("id", primary_key=True), _col("email")))
        new = _snap(
            _table(
                "author",
                _col("id", primary_key=True),
                _col("email"),
                indexes=(ops.IndexOp(name="ix_author_email", columns=["email"]),),
            )
        )
        result = ModelDiffer().compare(old, new)
        assert len(result) == 1
        assert isinstance(result[0], ops.CreateIndex)


class TestOrdering:
    def test_drop_index_before_drop_column(self) -> None:
        """索引依赖列，必须先删索引再删列。"""
        old = _snap(
            _table(
                "author",
                _col("id", primary_key=True),
                _col("email"),
                indexes=(ops.IndexOp(name="ix_author_email", columns=["email"]),),
            )
        )
        new = _snap(_table("author", _col("id", primary_key=True)))
        result = ModelDiffer().compare(old, new)

        drop_index_at = next(i for i, op in enumerate(result) if isinstance(op, ops.DropIndex))
        drop_column_at = next(i for i, op in enumerate(result) if isinstance(op, ops.DropColumn))
        assert drop_index_at < drop_column_at

    def test_drop_foreign_key_before_drop_table(self) -> None:
        """被引用的表要删时，引用它的外键得先没了。"""
        old = _snap(
            _table("author", _col("id", primary_key=True)),
            _table(
                "book",
                _col("id", primary_key=True),
                _col("author_id"),
                foreign_keys=(
                    ops.ForeignKey(
                        name="fk_book_author_id_author",
                        columns=["author_id"],
                        referred_table="author",
                        referred_columns=["id"],
                    ),
                ),
            ),
        )
        new = _snap(_table("book", _col("id", primary_key=True)))
        result = ModelDiffer().compare(old, new)
        assert isinstance(result[-1], ops.DropTable)
        assert any(isinstance(op, ops.DropForeignKey) for op in result)

    def test_add_column_before_index_on_that_column(self) -> None:
        """加一列 + 给这列建索引是极常见的组合。

        实测撞过：索引排在加列前面，SQLite 直接报
        ``no such column: email``，整条迁移失败。
        """
        old = _snap(_table("author", _col("id", primary_key=True)))
        new = _snap(
            _table(
                "author",
                _col("id", primary_key=True),
                _col("email", "VARCHAR(100)"),
                indexes=(ops.IndexOp(name="ix_author_email", columns=["email"]),),
            )
        )
        result = ModelDiffer().compare(old, new)

        add_at = next(i for i, op in enumerate(result) if isinstance(op, ops.AddColumn))
        index_at = next(i for i, op in enumerate(result) if isinstance(op, ops.CreateIndex))
        assert add_at < index_at, "索引排在了加列之前，引用了一列还不存在的列"

    def test_drop_index_before_drop_column_in_same_change(self) -> None:
        """删列与删索引同时发生时，索引必须先删（它依赖那一列）。"""
        old = _snap(
            _table(
                "author",
                _col("id", primary_key=True),
                _col("email", "TEXT"),
                indexes=(ops.IndexOp(name="ix_author_email", columns=["email"]),),
            )
        )
        new = _snap(_table("author", _col("id", primary_key=True)))
        result = ModelDiffer().compare(old, new)

        drop_index_at = next(i for i, op in enumerate(result) if isinstance(op, ops.DropIndex))
        drop_column_at = next(i for i, op in enumerate(result) if isinstance(op, ops.DropColumn))
        assert drop_index_at < drop_column_at


# --------------------------------------------------------------------------- #
# 改列名
# --------------------------------------------------------------------------- #
class TestRenameColumn:
    """改名必须由配置显式声明，diff 不会自己猜。

    快照里列的身份就是列名，``name`` → ``title`` 在结构上与
    "删一列 + 加一列"完全等价。猜错方向会丢数据，所以默认不猜。
    """

    def _pair(self):
        before = _snap(
            _table(
                "widget",
                _col("id", primary_key=True, nullable=False),
                _col("name", "VARCHAR(50)", nullable=False),
            )
        )
        after = _snap(
            _table(
                "widget",
                _col("id", primary_key=True, nullable=False),
                _col("title", "VARCHAR(50)", nullable=False),
            )
        )
        return before, after

    def test_no_declaration_falls_back_to_add_and_drop(self) -> None:
        """不声明时保持旧行为：加列 + 删列（会丢数据，但这是明确的选择）。"""
        before, after = self._pair()
        result = ModelDiffer().compare(before, after)
        kinds = {type(op).__name__ for op in result}
        assert kinds == {"AddColumn", "DropColumn"}
        assert not any(isinstance(op, ops.RenameColumn) for op in result)

    def test_declared_rename_produces_rename_column(self) -> None:
        before, after = self._pair()
        result = ModelDiffer({"widget.name": "title"}).compare(before, after)
        assert len(result) == 1
        assert isinstance(result[0], ops.RenameColumn)
        assert result[0].column == "name"
        assert result[0].new_name == "title"

    def test_rename_covers_only_its_own_table(self) -> None:
        """声明只作用于带前缀的那张表。"""
        before = _snap(
            _table("a", _col("id", primary_key=True), _col("name", "TEXT")),
            _table("b", _col("id", primary_key=True), _col("name", "TEXT")),
        )
        after = _snap(
            _table("a", _col("id", primary_key=True), _col("title", "TEXT")),
            _table("b", _col("id", primary_key=True), _col("title", "TEXT")),
        )
        result = ModelDiffer({"a.name": "title"}).compare(before, after)
        renamed = [op for op in result if isinstance(op, ops.RenameColumn)]
        assert len(renamed) == 1
        assert renamed[0].table == "a"

    def test_stale_declaration_is_ignored(self) -> None:
        """声明过期（旧列还在、新列没出现）时不该硬套改名。"""
        before, _ = self._pair()
        # 快照完全没变，但配置里还留着一条老声明
        result = ModelDiffer({"widget.name": "title"}).compare(before, before)
        assert result == []

    def test_rename_is_reversible(self) -> None:
        before, after = self._pair()
        result = ModelDiffer({"widget.name": "title"}).compare(before, after)
        inverse = result[0].inverse()
        assert isinstance(inverse, ops.RenameColumn)
        assert inverse.column == "title"
        assert inverse.new_name == "name"

    def test_rename_and_alter_can_coexist(self) -> None:
        """改名与改类型是两条独立操作，可以出现在同一条迁移里。"""
        before, _ = self._pair()
        after = _snap(
            _table(
                "widget",
                _col("id", primary_key=True, nullable=False),
                _col("title", "VARCHAR(200)", nullable=False),  # 类型也变了
            )
        )
        result = ModelDiffer({"widget.name": "title"}).compare(before, after)
        kinds = [type(op).__name__ for op in result]
        # 改名先于对同名列的调整
        assert kinds[0] == "RenameColumn"
        assert "AlterColumn" in kinds
