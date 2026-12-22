"""测试公共夹具。

0.2.0 不再需要 Alembic 项目骨架：迁移的比对、脚本生成、执行都不经过 Alembic。
现在夹具只需要一个"项目根 + migrations/versions + 模型模块"，这与用户实际
使用时的结构一致。

数据库一律用临时目录里的 SQLite 文件库，不依赖任何外部服务；
PostgreSQL 集成测试由 ``PYEFCORE_TEST_PG_URL`` 控制，未设置则跳过。
"""

from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path

import pytest

# 让测试无需安装即可 import 到 src/ 下的包
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pyefcore.config import Settings as _Settings

#: 历史表的默认名。**不要在测试里写死字符串** —— 它属于 ``Settings`` 的默认值，
#: 直接从那里取，改名时只改一处。0.3.0 起是 ``__PyEFMigrationsHistory``。
HISTORY_TABLE = _Settings().history_table

#: 一个带命名约定的最小模型。``naming_convention`` 不能省 —— 没有它约束名
#: 全是 None，快照阶段就会明确报错（这是有意的拒绝，见 test_snapshot）。
MODELS_V1 = '''
from __future__ import annotations

from sqlalchemy import MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from pyefcore.model import DEFAULT_NAMING_CONVENTION


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=DEFAULT_NAMING_CONVENTION)


class Widget(Base):
    __tablename__ = "widget"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50))
'''

MODELS_V2 = MODELS_V1 + '''

class Gadget(Base):
    __tablename__ = "gadget"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(30))
'''


def write_models(project: Path, content: str) -> None:
    """改写项目里的模型文件，并清掉模块缓存。"""
    (project / "models.py").write_text(textwrap.dedent(content), encoding="utf-8")
    sys.modules.pop("models", None)


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """一个已 init 的项目：``migrations/versions/`` + ``pyefcore.toml`` + ``models.py``。

    不建任何脚本 —— 第一条迁移由测试自己调 ``pyefcore add`` 生成，
    与用户第一次使用的路径完全一致。
    """
    (tmp_path / "models.py").write_text(textwrap.dedent(MODELS_V1), encoding="utf-8")
    (tmp_path / "pyefcore.toml").write_text(
        '[pyefcore]\n'
        'metadata = "models:Base.metadata"\n'
        'migrations_dir = "migrations"\n'
        'url = "sqlite:///./app.db"\n',
        encoding="utf-8",
    )
    (tmp_path / "migrations" / "versions").mkdir(parents=True)

    monkeypatch.chdir(tmp_path)
    sys.modules.pop("models", None)
    return tmp_path


# --------------------------------------------------------------------------- #
# PostgreSQL 集成夹具（没有真库就跳过，不拖累默认测试）
# --------------------------------------------------------------------------- #
#: 连接串从环境变量读，格式 ``postgresql+psycopg2://user:pass@host:port/dbname``。
#: 单独用 ``PYEFCORE_TEST_PG_URL``，免得和运行时用的 ``PYEFCORE_URL`` 撞车。
PG_URL_ENV = "PYEFCORE_TEST_PG_URL"


def _pg_available() -> bool:
    """真连一下，确认驱动在、库也在。任何异常都当作不可用。"""
    url = os.environ.get(PG_URL_ENV, "").strip()
    if not url:
        return False
    try:
        from sqlalchemy import create_engine, text

        eng = create_engine(url)
        try:
            with eng.connect() as conn:
                conn.execute(text("select 1"))
        finally:
            eng.dispose()
        return True
    except Exception:
        return False


requires_pg = pytest.mark.skipif(
    not _pg_available(),
    reason=f"未配置可用的 PostgreSQL（设环境变量 {PG_URL_ENV}）",
)


@pytest.fixture()
def pg_url() -> str:
    """可用的 PostgreSQL 连接串；不可用时跳过整个测试。"""
    url = os.environ.get(PG_URL_ENV, "").strip()
    if not url:
        pytest.skip(f"未配置 {PG_URL_ENV}")
    return url


@pytest.fixture()
def clean_pg(pg_url: str):
    """把库清空成"刚建好"的状态，测试结束后再清一次。

    用 ``drop schema public cascade`` 是最彻底的清理方式 —— 表、序列、类型
    全没了。**这个 fixture 只能指向专用测试库**，指向业务库会删掉数据。
    """
    from sqlalchemy import create_engine, text

    def _reset() -> None:
        eng = create_engine(pg_url)
        try:
            with eng.begin() as conn:
                conn.execute(text("drop schema public cascade"))
                conn.execute(text("create schema public"))
        finally:
            eng.dispose()

    _reset()
    yield pg_url
    _reset()
