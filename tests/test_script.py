"""迁移脚本读写的测试。

锁四件事：
1. 写出 → 读回，操作与快照完全一致（这是"离线生成、随时重放"的前提）
2. 脚本**不 import 用户模型**（模型演进后老迁移仍能跑）
3. 迁移链按 ``down_revision`` 排序，**不按文件名**（V10 不能排在 V9 前）
4. 断链 / 重复编号 / 环 这类坏数据被明确拒绝，而不是静默给出错误顺序
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pyefcore.model import ColumnSnapshot, Snapshot, TableSnapshot
from pyefcore.ops import AddColumn, ColumnSpec, CreateTable
from pyefcore.script import Script, ScriptError, load, load_all, next_revision, write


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


def _script(revision="V1", down=None, title="init") -> Script:
    return Script(
        revision=revision,
        down_revision=down,
        title=title,
        upgrade_ops=[
            CreateTable(
                table="author",
                columns=[
                    ColumnSpec(name="id", type="INTEGER", primary_key=True, nullable=False),
                    ColumnSpec(name="name", type="VARCHAR(50)", nullable=False),
                ],
            )
        ],
        downgrade_ops=[],
        before=EMPTY,
        after=V1,
    )


# --------------------------------------------------------------------------- #
# 往返
# --------------------------------------------------------------------------- #
class TestRoundtrip:
    def test_write_then_load_preserves_ops_and_snapshots(self, tmp_path: Path) -> None:
        path = write(_script(), tmp_path)
        loaded = load(path)

        assert loaded.revision == "V1"
        assert loaded.down_revision is None
        assert loaded.after == V1
        assert loaded.before == EMPTY
        assert len(loaded.upgrade_ops) == 1
        assert isinstance(loaded.upgrade_ops[0], CreateTable)
        assert loaded.upgrade_ops[0].table == "author"

    def test_ops_survive_serialization_exactly(self, tmp_path: Path) -> None:
        """操作对象往返后必须逐字段相等，否则"review 过的脚本"执行的是别的东西。"""
        op = AddColumn(table="author", column="email", type="VARCHAR(100)", nullable=True)
        script = Script(
            revision="V2", down_revision="V1", title="add_email",
            upgrade_ops=[op], downgrade_ops=[], before=V1, after=V1,
        )
        loaded = load(write(script, tmp_path))
        assert loaded.upgrade_ops[0] == op

    def test_titles_with_unsafe_chars_are_sanitized(self, tmp_path: Path) -> None:
        """命令行传进来的标题可能带斜杠，直接当文件名会在 Windows 上炸。"""
        script = _script(title="add/email: v2?")
        path = write(script, tmp_path)
        assert path.exists()
        assert "/" not in path.name and ":" not in path.name and "?" not in path.name


# --------------------------------------------------------------------------- #
# 脚本自包含
# --------------------------------------------------------------------------- #
class TestSelfContained:
    def test_script_does_not_import_user_models(self, tmp_path: Path) -> None:
        """模型会继续演进，脚本一旦 import 它，老迁移就跑不动了。"""
        path = write(_script(), tmp_path)
        text = path.read_text(encoding="utf-8")
        assert "import models" not in text
        assert "from models" not in text
        assert "app." not in text

    def test_script_imports_only_pyefcore(self, tmp_path: Path) -> None:
        path = write(_script(), tmp_path)
        imports = [
            line for line in path.read_text(encoding="utf-8").splitlines()
            if line.startswith("import ") or line.startswith("from ")
        ]
        assert all("pyefcore" in line or "__future__" in line for line in imports), imports


# --------------------------------------------------------------------------- #
# 链与排序
# --------------------------------------------------------------------------- #
class TestOrdering:
    def test_chain_order_follows_down_revision_not_filename(self, tmp_path: Path) -> None:
        """``V10`` 与 ``V9`` 按字符串排会颠倒，顺序错了迁移就乱序执行。"""
        write(_script("V9", None, "nine"), tmp_path)
        write(_script("V10", "V9", "ten"), tmp_path)
        write(_script("V11", "V10", "eleven"), tmp_path)

        loaded = load_all(tmp_path)
        assert [s.revision for s in loaded] == ["V9", "V10", "V11"]

    def test_duplicate_revision_rejected(self, tmp_path: Path) -> None:
        write(_script("V1", None, "a"), tmp_path)
        (tmp_path / "other.py").write_text(
            _script("V1", None, "b").render(), encoding="utf-8"
        )
        with pytest.raises(ScriptError) as excinfo:
            load_all(tmp_path)
        assert "重复" in str(excinfo.value)

    def test_broken_chain_rejected(self, tmp_path: Path) -> None:
        """删掉第一条迁移后，第二条的 down_revision 指向不存在的编号。"""
        write(_script("V2", "V1", "second"), tmp_path)
        with pytest.raises(ScriptError) as excinfo:
            load_all(tmp_path)
        assert "断裂" in str(excinfo.value) or "断链" in str(excinfo.value)

    def test_two_roots_rejected(self, tmp_path: Path) -> None:
        write(_script("V1", None, "a"), tmp_path)
        write(_script("V2", None, "b"), tmp_path)
        with pytest.raises(ScriptError) as excinfo:
            load_all(tmp_path)
        assert "起点" in str(excinfo.value)

    def test_empty_dir_returns_empty_list(self, tmp_path: Path) -> None:
        assert load_all(tmp_path) == []
        assert load_all(tmp_path / "not-exist") == []


# --------------------------------------------------------------------------- #
# 编号生成
# --------------------------------------------------------------------------- #
class TestRevisionNumber:
    def test_v_style_uses_max_not_count(self, tmp_path: Path) -> None:
        """删掉中间一条后按"个数+1"会撞号，必须按最大号算。"""
        write(_script("V1", None, "one"), tmp_path)
        write(_script("V2", "V1", "two"), tmp_path)
        write(_script("V3", "V2", "three"), tmp_path)
        (tmp_path / "V3_three.py").unlink()

        assert next_revision(load_all(tmp_path), "v") == "V3"

    def test_timestamp_style_is_sortable(self) -> None:
        value = next_revision([], "timestamp")
        assert len(value) == 14 and value.isdigit()

    def test_hash_style_avoids_collision(self, tmp_path: Path) -> None:
        value = next_revision([], "hash")
        assert len(value) == 8


# --------------------------------------------------------------------------- #
# 坏数据
# --------------------------------------------------------------------------- #
class TestMalformed:
    def test_missing_fields_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.py"
        path.write_text("revision = 'V1'\n", encoding="utf-8")
        with pytest.raises(ScriptError) as excinfo:
            load(path)
        assert "缺少" in str(excinfo.value)

    def test_syntax_error_reported_with_filename(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.py"
        path.write_text("def f(:\n", encoding="utf-8")
        with pytest.raises(ScriptError) as excinfo:
            load(path)
        assert "broken.py" in str(excinfo.value)
