"""驱动与方言声明的测试。

这组测试锁的是**支持范围**：只声明 SQLite 与 PostgreSQL。
范围一旦被悄悄放宽（比如又加回 mssql），这里会挂。
"""

from __future__ import annotations

import pytest

from pyefcore import drivers


# --------------------------------------------------------------------------- #
# 方言解析
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("sqlite:///test.db", "sqlite"),
        ("sqlite+aiosqlite:///test.db", "sqlite"),
        ("sqlite+pysqlite:///:memory:", "sqlite"),
        ("postgresql://u:p@h:5432/db", "postgresql"),
        ("postgresql+psycopg2://u:p@h/db", "postgresql"),
        ("postgresql+asyncpg://u:p@h/db", "postgresql"),
        # SQLAlchemy 里 postgres 是 postgresql 的别名
        ("postgres://u:p@h/db", "postgresql"),
        ("mssql+pyodbc://u:p@h/db", "mssql"),
        ("mysql+pymysql://u:p@h/db", "mysql"),
    ],
)
def test_dialect_of(url: str, expected: str) -> None:
    assert drivers.dialect_of(url) == expected


def test_supported_scope_is_sqlite_and_postgres_only() -> None:
    """支持范围就是这两个，多一个都不行。"""
    assert set(drivers.SUPPORTED_DIALECTS) == {"sqlite", "postgresql"}


# --------------------------------------------------------------------------- #
# 支持范围判定
# --------------------------------------------------------------------------- #
def test_sqlite_and_pg_are_supported() -> None:
    assert drivers.is_supported("sqlite:///x.db")
    assert drivers.is_supported("postgresql+psycopg2://u:p@h/db")
    assert drivers.check_supported("sqlite:///x.db") is None
    assert drivers.check_supported("postgresql://u:p@h/db") is None


@pytest.mark.parametrize(
    "url",
    [
        "mssql+pyodbc://u:p@h/db",
        "mysql+pymysql://u:p@h/db",
        "oracle+oracledb://u:p@h/db",
    ],
)
def test_other_dialects_warn_but_do_not_raise(url: str) -> None:
    """不支持的方言只提示，不阻断 —— 别替用户做决定。"""
    assert not drivers.is_supported(url)
    hint = drivers.check_supported(url)
    assert hint is not None
    assert "不在验证范围" in hint
    # 提示里要说清只有那两个经过测试
    assert "sqlite" in hint and "postgresql" in hint


# --------------------------------------------------------------------------- #
# 驱动映射
# --------------------------------------------------------------------------- #
def test_sqlite_needs_no_driver() -> None:
    """SQLite 用标准库 sqlite3，永远"已安装"。"""
    driver = drivers.driver_for("sqlite:///x.db")
    assert driver is not None
    assert driver.module == "sqlite3"
    assert driver.extra is None
    assert driver.is_installed()
    # 标准库的东西不该提示 pip install
    assert drivers.missing_driver("sqlite:///x.db") is None


def test_pg_driver_mapping() -> None:
    driver = drivers.driver_for("postgresql+asyncpg://u:p@h/db")
    assert driver is not None
    assert driver.module == "psycopg2"
    assert driver.package == "psycopg2-binary"
    assert driver.extra == "postgres"
    assert driver.install_hint == "pip install pyefcore[postgres]"


def test_missing_driver_message_is_actionable(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺驱动时给的必须是"装哪个包"，不是 SQLAlchemy 的插件报错。"""
    driver = drivers.DRIVERS["postgresql"]
    monkeypatch.setattr(driver.__class__, "is_installed", lambda self: False)

    message = drivers.missing_driver("postgresql://u:p@h/db")
    assert message is not None
    assert "psycopg2-binary" in message
    assert "pip install pyefcore[postgres]" in message


def test_unsupported_dialect_has_no_driver_requirement() -> None:
    """不支持的方言不声明驱动，避免替人承诺。"""
    assert drivers.driver_for("mssql+pyodbc://u:p@h/db") is None
    assert drivers.missing_driver("mssql+pyodbc://u:p@h/db") is None


def test_all_drivers_covers_supported_scope() -> None:
    listed = {d.dialect for d in drivers.all_drivers()}
    assert listed == set(drivers.SUPPORTED_DIALECTS)


# --------------------------------------------------------------------------- #
# 异步 URL → 同步 URL
# --------------------------------------------------------------------------- #
def test_async_urls_map_to_sync() -> None:
    assert drivers.sync_url("postgresql+asyncpg://u:p@h/db") == "postgresql+psycopg2://u:p@h/db"
    # SQLite 的异步驱动没有对应同步驱动，回落标准库
    assert drivers.sync_url("sqlite+aiosqlite:///x.db") == "sqlite:///x.db"


def test_plain_url_untouched() -> None:
    assert drivers.sync_url("sqlite:///x.db") == "sqlite:///x.db"
    # 裸 PostgreSQL URL 补上实际装着的那个同步驱动，
    # SQLAlchemy 2.x 默认选 psycopg3，显式写死才和 [postgres] extra 一致
    assert drivers.sync_url("postgresql://u:p@h/db") == "postgresql+psycopg2://u:p@h/db"


def test_postgres_alias_normalized() -> None:
    """``postgres://`` 是惯用简写，但 SQLAlchemy 不认，必须归一。"""
    assert drivers.sync_url("postgres://u:p@h/db") == "postgresql+psycopg2://u:p@h/db"


def test_explicit_sync_driver_respected() -> None:
    """用户自己写明的同步驱动一个字符都不改。"""
    assert drivers.sync_url("postgresql+psycopg://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert drivers.sync_url("sqlite+pysqlite:///x.db") == "sqlite+pysqlite:///x.db"


def test_bare_url_prefers_psycopg3_when_psycopg2_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只装了 psycopg3 的环境不能被补成 psycopg2，否则本来能跑的会变不能跑。"""
    from pyefcore import drivers

    def fake(name: str) -> bool:
        return name in {"psycopg", "sqlite3"}

    monkeypatch.setattr(drivers, "_module_available", fake)
    assert drivers.sync_url("postgresql://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    # 两个都没装时回落到声明默认，交给 missing_driver 给出安装提示
    monkeypatch.setattr(drivers, "_module_available", lambda name: False)
    assert drivers.sync_url("postgresql://u:p@h/db") == "postgresql+psycopg2://u:p@h/db"


def test_psycopg3_counts_as_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """装了 psycopg3 就不该被判成"缺驱动"。"""
    from pyefcore import drivers

    monkeypatch.setattr(
        drivers, "_module_available", lambda name: name == "psycopg"
    )
    assert drivers.missing_driver("postgresql://u:p@h/db") is None


def test_unsupported_dialect_url_untouched() -> None:
    """范围外的方言不做映射，免得改坏用户本来自洽的配置。"""
    assert drivers.sync_url("mssql+aioodbc://u:p@h/db") == "mssql+aioodbc://u:p@h/db"


def test_missing_driver_blocks_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺驱动时要在建引擎之前给出可操作提示，而不是抛 NoSuchModuleError。

    CLI 的 ``_prepare_url`` 就是这道闸门 —— 它先查 ``missing_driver``，
    有提示就直接抛 ``PyEFCoreError``，不走到 ``create_engine``。
    """
    from pyefcore.cli import _prepare_url
    from pyefcore.errors import PyEFCoreError

    driver = drivers.DRIVERS["postgresql"]
    monkeypatch.setattr(driver.__class__, "is_installed", lambda self: False)

    with pytest.raises(PyEFCoreError) as excinfo:
        _prepare_url("postgresql+asyncpg://u:p@h/db")
    assert "psycopg2-binary" in str(excinfo.value)


class TestCliSurfacesUnsupportedDialect:
    """``check_supported`` 必须在 CLI 里真的被调用。

    这是一个真实缺陷的回归测试：``check_supported`` 写好了但 CLI 从不调用，
    于是 MySQL / SQL Server 一路跑到方言层才炸，用户看到的是
    ``ModuleNotFoundError`` 或 ``KeyError``，不知道根因是"这个方言没支持"。
    """

    def test_prepare_url_prints_hint_for_unsupported_dialect(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from pyefcore.cli import _prepare_url

        _prepare_url("mysql://u:p@h/db")
        captured = capsys.readouterr()
        # 提示走 stderr（不污染管道输出），且要说明支持范围
        assert "不在验证范围内" in captured.err
        assert "sqlite" in captured.err and "postgresql" in captured.err

    def test_prepare_url_silent_for_supported_dialect(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from pyefcore.cli import _prepare_url

        _prepare_url("sqlite:///x.db")
        captured = capsys.readouterr()
        assert "不在验证范围" not in captured.err

    def test_prepare_url_does_not_block_unsupported_dialect(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """只提示不拦截：用户可能就是要在没验证过的方言上试。"""
        from pyefcore.cli import _prepare_url

        result = _prepare_url("mysql://u:p@h/db")
        capsys.readouterr()
        assert result.startswith("mysql")
