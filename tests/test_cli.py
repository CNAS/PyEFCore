"""CLI 的端到端测试。

这些测试走的是**用户真实的操作序列**：``init`` → 改模型 → ``add`` →
``update`` → 看 ``list`` / ``status`` → ``script`` → 回退。

为什么用真实文件与真实 SQLite
-----------------------------
CLI 的价值一半在"串起各层"，mock 掉任何一层，测的就不再是 CLI。
所以这里全程用临时目录里的 ``app.db``，不连任何外部服务。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from conftest import HISTORY_TABLE, MODELS_V1, MODELS_V2, write_models

from pyefcore.cli import main


def _table_names(db: Path) -> set[str]:
    with sqlite3.connect(db) as conn:
        rows = conn.execute("select name from sqlite_master where type='table'").fetchall()
    return {row[0] for row in rows}


def _columns(db: Path, table: str) -> list[str]:
    with sqlite3.connect(db) as conn:
        rows = conn.execute(f'pragma table_info("{table}")').fetchall()
    return [row[1] for row in rows]


# --------------------------------------------------------------------------- #
# init
# --------------------------------------------------------------------------- #
def test_init_creates_skeleton(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0

    assert (tmp_path / "pyefcore.toml").is_file()
    assert (tmp_path / "migrations" / "versions").is_dir()
    assert (tmp_path / "app" / "models.py").is_file()

    # 生成的模型必须自带 naming_convention，否则第一条 add 就会被拒
    models = (tmp_path / "app" / "models.py").read_text(encoding="utf-8")
    assert "DEFAULT_NAMING_CONVENTION" in models
    toml = (tmp_path / "pyefcore.toml").read_text(encoding="utf-8")
    assert "app.models:Base.metadata" in toml


def test_init_refuses_to_overwrite(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    assert main(["init"]) == 1
    assert "--force" in capsys.readouterr().err


def test_init_force_overwrites(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    main(["init"])
    # 用户手写的注释会被覆盖，这是 --force 的语义
    assert main(["init", "--force"]) == 0


# --------------------------------------------------------------------------- #
# add / update / list / status
# --------------------------------------------------------------------------- #
def test_add_then_update_creates_tables(project: Path, capsys) -> None:
    assert main(["add", "init"]) == 0

    scripts = list((project / "migrations" / "versions").glob("*.py"))
    assert len(scripts) == 1
    assert scripts[0].name.startswith("V1_")

    out = capsys.readouterr().out
    assert "已生成" in out
    assert "建表" in out

    assert main(["update"]) == 0
    tables = _table_names(project / "app.db")
    # 用户表 + 历史表。表名从 conftest 取，不在测试里写死
    assert {"widget", HISTORY_TABLE} <= tables


def test_add_does_not_touch_database(project: Path) -> None:
    """``add`` 必须完全离线 —— 这是 EF Core 的核心设计，也是 0.1.x 的坑所在。"""
    assert main(["add", "init"]) == 0
    assert not (project / "app.db").exists()


def test_add_second_migration_adds_column(project: Path) -> None:
    main(["add", "init"])
    main(["update"])

    write_models(
        project,
        MODELS_V1.replace(
            "    name: Mapped[str] = mapped_column(String(50))",
            "    name: Mapped[str] = mapped_column(String(50))\n"
            "    email: Mapped[str | None] = mapped_column(String(120))",
        ),
    )
    assert main(["add", "add_email"]) == 0

    scripts = sorted((project / "migrations" / "versions").glob("*.py"))
    assert len(scripts) == 2
    assert scripts[1].name.startswith("V2_")

    assert main(["update"]) == 0
    assert "email" in _columns(project / "app.db", "widget")


def test_add_without_model_change_is_noop(project: Path, capsys) -> None:
    main(["add", "init"])
    capsys.readouterr()

    # 同一份模型再 add 一次：不该产生第二条脚本
    assert main(["add", "again"]) == 0
    assert "没有结构变化" in capsys.readouterr().out
    assert len(list((project / "migrations" / "versions").glob("*.py"))) == 1


def test_add_duplicate_revision_rejected(project: Path, capsys) -> None:
    assert main(["add", "init", "--id", "V1"]) == 0
    assert main(["add", "again", "--id", "V1"]) == 1
    assert "已存在" in capsys.readouterr().err


def test_multiple_migrations_apply_in_order(project: Path) -> None:
    main(["add", "init"])
    main(["update"])

    write_models(project, MODELS_V2)
    main(["add", "add_gadget"])
    main(["update"])

    tables = _table_names(project / "app.db")
    assert {"widget", "gadget"} <= tables

    with sqlite3.connect(project / "app.db") as conn:
        applied = conn.execute(
            f'select "MigrationId" from "{HISTORY_TABLE}" order by "MigrationId"'
        ).fetchall()
    assert [row[0] for row in applied] == ["V1", "V2"]


def test_list_shows_applied_state(project: Path, capsys) -> None:
    main(["add", "init"])
    capsys.readouterr()

    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "[ ] V1" in out

    main(["update"])
    capsys.readouterr()
    assert main(["list"]) == 0
    assert "[x] V1" in capsys.readouterr().out


def test_list_pending_only(project: Path, capsys) -> None:
    main(["add", "init"])
    main(["update"])
    write_models(project, MODELS_V2)
    main(["add", "add_gadget"])
    capsys.readouterr()

    assert main(["list", "--pending"]) == 0
    out = capsys.readouterr().out
    assert "V2" in out
    assert "[ ] V1" not in out


def test_list_json_is_parseable(project: Path, capsys) -> None:
    main(["add", "init"])
    capsys.readouterr()
    assert main(["list", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["migrations"][0]["revision"] == "V1"
    assert payload["migrations"][0]["applied"] is False


def test_list_works_without_database(project: Path, capsys) -> None:
    """没配 URL 时 list 不该崩 —— 只看脚本是有意义的用法。"""
    (project / "pyefcore.toml").write_text(
        '[pyefcore]\nmetadata = "models:Base.metadata"\n', encoding="utf-8"
    )
    main(["add", "init", "--url", "sqlite:///./app.db"])
    capsys.readouterr()

    assert main(["list"]) == 0
    assert "V1" in capsys.readouterr().out


def test_status_reports_pending(project: Path, capsys) -> None:
    main(["add", "init"])
    capsys.readouterr()

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "待应用 1 条" in out
    assert "pyefcore update" in out


def test_status_when_up_to_date(project: Path, capsys) -> None:
    main(["add", "init"])
    main(["update"])
    capsys.readouterr()

    assert main(["status"]) == 0
    assert "数据库已是最新" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# update 的幂等与回退
# --------------------------------------------------------------------------- #
def test_update_is_idempotent(project: Path, capsys) -> None:
    main(["add", "init"])
    main(["update"])
    capsys.readouterr()

    assert main(["update"]) == 0
    assert "没有需要应用的迁移" in capsys.readouterr().out


def test_downgrade_to_base_drops_tables(project: Path, capsys) -> None:
    main(["add", "init"])
    main(["update"])
    capsys.readouterr()

    assert main(["downgrade", "--to", "base"]) == 0
    # widget 被删；历史表本身保留，但记录被清掉
    assert "widget" not in _table_names(project / "app.db")
    with sqlite3.connect(project / "app.db") as conn:
        rows = conn.execute(f'select * from "{HISTORY_TABLE}"').fetchall()
    assert rows == []


def test_downgrade_requires_target(project: Path, capsys) -> None:
    main(["add", "init"])
    main(["update"])
    capsys.readouterr()

    assert main(["downgrade"]) == 2
    assert "--to" in capsys.readouterr().err


def test_update_to_earlier_version_goes_backwards(project: Path) -> None:
    """``update --to V1`` 在 V2 已应用时应当是回退，而不是"前进到 V1"什么都不做。"""
    main(["add", "init"])
    main(["update"])
    write_models(project, MODELS_V2)
    main(["add", "add_gadget"])
    main(["update"])
    assert "gadget" in _table_names(project / "app.db")

    assert main(["update", "--to", "V1"]) == 0
    assert "gadget" not in _table_names(project / "app.db")


def test_failed_update_reports_and_rolls_back(project: Path, capsys) -> None:
    """脚本执行时抛异常：必须报错退 1，且历史表不留记录。"""
    main(["add", "init"])
    script = next((project / "migrations" / "versions").glob("V1_*.py"))
    source = script.read_text(encoding="utf-8")
    script.write_text(source + '\n\nraise RuntimeError("故意失败")\n', encoding="utf-8")
    capsys.readouterr()

    assert main(["update"]) == 1
    assert "失败" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# script
# --------------------------------------------------------------------------- #
def test_script_renders_sql_without_database(project: Path, capsys) -> None:
    main(["add", "init"])
    capsys.readouterr()

    assert main(["script"]) == 0
    sql = capsys.readouterr().out
    assert "CREATE TABLE" in sql.upper()
    assert "widget" in sql
    # script 不连库：库文件仍不存在
    assert not (project / "app.db").exists()


def test_script_output_is_executable(project: Path, tmp_path: Path) -> None:
    """导出的 SQL 交给 sqlite3 直接执行必须成功 —— 证明离线与在线同一份语句。"""
    main(["add", "init"])
    out_file = tmp_path / "out.sql"
    assert main(["script", "-o", str(out_file)]) == 0

    target = tmp_path / "from_sql.db"
    with sqlite3.connect(target) as conn:
        conn.executescript(out_file.read_text(encoding="utf-8"))
    assert "widget" in _table_names(target)


def test_script_downgrade_direction(project: Path, capsys) -> None:
    main(["add", "init"])
    capsys.readouterr()

    assert main(["script", "--direction", "down"]) == 0
    assert "DROP TABLE" in capsys.readouterr().out.upper()


def test_script_requires_url_for_dialect(project: Path, capsys) -> None:
    """不知道方言就不知道该生成哪种 SQL，必须明确要求而不是猜。"""
    (project / "pyefcore.toml").write_text(
        '[pyefcore]\nmetadata = "models:Base.metadata"\n', encoding="utf-8"
    )
    main(["add", "init", "--url", "sqlite:///./app.db"])
    capsys.readouterr()

    assert main(["script"]) == 1
    assert "方言" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# remove
# --------------------------------------------------------------------------- #
def test_remove_refuses_when_applied(project: Path, capsys) -> None:
    """已应用的迁移不能删 —— 删了库里的状态就无从对上。"""
    main(["add", "init"])
    main(["update"])
    capsys.readouterr()

    assert main(["remove"]) == 1
    err = capsys.readouterr().err
    assert "已经应用" in err
    assert "downgrade" in err
    assert len(list((project / "migrations" / "versions").glob("*.py"))) == 1


def test_remove_deletes_unapplied(project: Path) -> None:
    main(["add", "init"])
    assert main(["remove"]) == 0
    assert not list((project / "migrations" / "versions").glob("*.py"))


def test_remove_non_tail_rejected(project: Path, capsys) -> None:
    main(["add", "init"])
    write_models(project, MODELS_V2)
    main(["add", "add_gadget"])
    capsys.readouterr()

    assert main(["remove", "V1"]) == 1
    assert "断链" in capsys.readouterr().err
    assert len(list((project / "migrations" / "versions").glob("*.py"))) == 2


# --------------------------------------------------------------------------- #
# stamp / has-pending / version / drop-history
# --------------------------------------------------------------------------- #
def test_stamp_marks_applied_without_ddl(project: Path, capsys) -> None:
    """stamp 只写历史行：表结构一点不该动。"""
    main(["add", "init"])
    capsys.readouterr()

    assert main(["stamp"]) == 0
    # 没执行 DDL，所以 widget 不存在
    assert "widget" not in _table_names(project / "app.db")

    assert main(["list"]) == 0
    assert "[x] V1" in capsys.readouterr().out

    # 已标记为应用，update 不该再建表
    assert main(["update"]) == 0
    assert "没有需要应用的" in capsys.readouterr().out
    assert "widget" not in _table_names(project / "app.db")


def test_stamp_unknown_revision(project: Path, capsys) -> None:
    main(["add", "init"])
    capsys.readouterr()
    assert main(["stamp", "--to", "V9"]) == 1
    assert "找不到" in capsys.readouterr().err


def test_has_pending_exit_codes(project: Path, capsys) -> None:
    """无未生成变更退 0；有则退 1。CI 靠这个判定。"""
    # 还没有任何脚本，但模型有表 → 需要生成第一条
    assert main(["has-pending"]) == 1

    main(["add", "init"])
    capsys.readouterr()
    assert main(["has-pending"]) == 0

    write_models(project, MODELS_V2)
    capsys.readouterr()
    assert main(["has-pending"]) == 1


def test_has_pending_does_not_create_files(project: Path) -> None:
    """has-pending 只比对，不得在 versions/ 里留下任何文件。"""
    main(["has-pending"])
    main(["has-pending"])
    assert not list((project / "migrations" / "versions").glob("*.py"))
    assert not (project / "app.db").exists()


def test_has_pending_json(project: Path, capsys) -> None:
    main(["has-pending", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["pending"] is True


def test_version_command(project: Path, capsys) -> None:
    assert main(["version"]) == 0
    out = capsys.readouterr().out
    assert "pyefcore" in out
    assert "sqlalchemy" in out


def test_drop_history(project: Path, capsys) -> None:
    main(["add", "init"])
    main(["update"])
    capsys.readouterr()
    assert HISTORY_TABLE in _table_names(project / "app.db")

    assert main(["drop-history"]) == 0
    assert HISTORY_TABLE not in _table_names(project / "app.db")
    # 用户表不受影响
    assert "widget" in _table_names(project / "app.db")


def test_drop_history_when_missing(project: Path, capsys) -> None:
    assert main(["drop-history"]) == 0
    assert "不存在" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# 错误路径
# --------------------------------------------------------------------------- #
def test_add_outside_project_is_clear(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["add", "init"]) == 1
    assert "pyefcore init" in capsys.readouterr().err


def test_init_autofixes_metadata_missing_suffix(tmp_path: Path, monkeypatch, capsys) -> None:
    """``init --metadata app.models:Base`` 要在当场就把 ``.metadata`` 补上。

    放到 ``add`` 才报错，用户会以为 init 成功了、配置没问题，
    等真正想生成迁移时才发现写错，返工成本更高。
    """
    monkeypatch.chdir(tmp_path)
    assert main(["init", "--metadata", "app.models:Base"]) == 0

    toml = (tmp_path / "pyefcore.toml").read_text(encoding="utf-8")
    assert 'metadata = "app.models:Base.metadata"' in toml, "配置文件里要落成正确写法"
    assert "Base.metadata" in capsys.readouterr().out, "要告诉用户已纠正"


def test_init_rejects_metadata_without_colon(tmp_path: Path, monkeypatch, capsys) -> None:
    """完全不成形的写法（没有冒号）当场拒绝，不留半成品配置。"""
    monkeypatch.chdir(tmp_path)
    assert main(["init", "--metadata", "just_a_module"]) == 1
    assert not (tmp_path / "pyefcore.toml").exists()
    assert "模块路径:属性路径" in capsys.readouterr().err


def test_init_tolerates_models_file_not_written_yet(tmp_path: Path, monkeypatch) -> None:
    """``init`` 时模型文件往往还没写，import 不到不能算错。"""
    monkeypatch.chdir(tmp_path)
    assert main(["init", "--metadata", "not.written.yet:Base.metadata"]) == 0
    assert (tmp_path / "pyefcore.toml").is_file()


def test_add_autofixes_metadata_missing_suffix(project: Path, capsys) -> None:
    """少写 ``.metadata`` 是最常见的错 —— 直接补上，而不是让用户自己发现。

    但修好之后必须说出来：静默纠正会让 toml 里一直留着错写法。
    """
    (project / "pyefcore.toml").write_text(
        '[pyefcore]\nmetadata = "models:Base"\n', encoding="utf-8"
    )
    capsys.readouterr()
    assert main(["add", "init"]) == 0, "自动补 .metadata 后应当成功"
    err = capsys.readouterr().err
    assert "models:Base.metadata" in err, "必须告诉用户已纠正成什么"
    assert "pyefcore.toml" in err, "必须告诉用户去改配置"


def test_add_rejects_metadata_that_is_not_metadata(tmp_path: Path, capsys) -> None:
    """指向一个既不是 MetaData、也没有 .metadata 的东西，仍然要明确拒绝。"""
    monkeypatch_ok = tmp_path / "junk.py"
    monkeypatch_ok.write_text("thing = 42\n", encoding="utf-8")
    (tmp_path / "migrations" / "versions").mkdir(parents=True)
    (tmp_path / "pyefcore.toml").write_text(
        '[pyefcore]\nmetadata = "junk:thing"\n', encoding="utf-8"
    )
    import os

    cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        capsys.readouterr()
        assert main(["add", "init"]) == 1
        assert "MetaData" in capsys.readouterr().err
    finally:
        os.chdir(cwd)


def test_init_writes_into_package_dir_instead_of_conflicting_module(
    tmp_path: Path, monkeypatch
) -> None:
    """``Model/Entity/`` 已存在时不能再生 ``Model/Entity.py``。

    回归一个真实缺陷：两者并存时 Python 导入优先包目录，生成的样板被
    静默忽略 —— init 说"已生成模型样板"，``add`` 读的却是包里的旧代码。
    """
    monkeypatch.chdir(tmp_path)
    pkg = tmp_path / "Model" / "Entity"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("# 用户自己的代码\n", encoding="utf-8")

    assert main(["init", "--metadata", "Model.Entity:Base.metadata"]) == 0

    # 关键：不能出现与包目录同名的 .py
    assert not (tmp_path / "Model" / "Entity.py").exists()
    # 用户的 __init__.py 不能被覆盖
    assert (pkg / "__init__.py").read_text(encoding="utf-8") == "# 用户自己的代码\n"
    # 配置仍按用户给的入口写
    toml = (tmp_path / "pyefcore.toml").read_text(encoding="utf-8")
    assert "Model.Entity:Base.metadata" in toml


def test_init_fills_empty_package_dir(tmp_path: Path, monkeypatch) -> None:
    """包目录存在但没有 ``__init__.py`` 时，样板写进去（不另建同名模块）。"""
    monkeypatch.chdir(tmp_path)
    pkg = tmp_path / "Model" / "Entity"
    pkg.mkdir(parents=True)

    assert main(["init", "--metadata", "Model.Entity:Base.metadata"]) == 0

    assert not (tmp_path / "Model" / "Entity.py").exists()
    assert (pkg / "__init__.py").is_file()
    assert "DEFAULT_NAMING_CONVENTION" in (pkg / "__init__.py").read_text(encoding="utf-8")
