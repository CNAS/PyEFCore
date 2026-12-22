"""``pyefcore.toml`` 的统一读取入口。

为什么要有这个模块
------------------
0.1.x 的 ``init`` 会往配置文件里写 ``_history_table``，但**没有任何代码读它** ——
用户改了配置不生效，还不报错。这类"写了却不读"的死键比不提供更糟。

现在所有配置键都从这里进，读不到就返回默认值，不抛异常 ——
配置文件是可选增强，不该让工具起不来。

键清单
------
=====================  ====================================  ========================
键                     默认值                                说明
=====================  ====================================  ========================
url                    空                                    ``add`` 离线渲染要用的方言
url_env                空                                    同上，指向存 URL 的环境变量
metadata               ``app.models:Base.metadata``          用户模型入口，``add`` 用
migrations_dir         ``migrations``                        迁移脚本根目录
history_table          ``__PyEFMigrationsHistory``           本包专用，与 EF Core 的区分开
history_schema         ``None``                              PostgreSQL 下可指定 schema
migration_id_column    ``MigrationId``                       想改成 ``Id`` 就改这里
product_version_column ``ProductVersion``                     同上
revision_style         ``v``                                 ``v`` / ``hash`` / ``timestamp``
renames                空                                    改列名声明，``"表.旧列" = "新列"``
=====================  ====================================  ========================

为什么没有 ``drop_version_table`` / ``history_extended``
-------------------------------------------------------
0.1.x 有这两个键，0.2.0 删掉，因为对应行为已经不存在：

- ``drop_version_table``：0.1.x 建在 Alembic 上，需要它清掉 ``alembic_version``。
  0.2.0 根本不用 Alembic，没有那张表可清。
- ``history_extended``：0.2.0 的历史表是**状态集合**（一次迁移一行，回退即删行），
  没有流水账表，开这个开关也不会有任何效果。

留着它们就会重演"写了却不读"的老问题。删掉比留着诚实。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

#: 配置文件优先级高于它时用的名字（与 project.TOML_NAME 一致）。
TOML_NAME = "pyefcore.toml"

#: 允许的编号风格。
REVISION_STYLES = ("v", "hash", "timestamp")

#: 用户模型入口的默认写法。``模块路径:属性路径``，与 ``uvicorn`` / ``gunicorn`` 一致。
DEFAULT_METADATA = "app.models:Base.metadata"

#: 迁移脚本根目录的默认名。
DEFAULT_MIGRATIONS_DIR = "migrations"


@dataclass(frozen=True)
class Settings:
    """一次运行生效的全部配置。"""

    #: 历史表名。0.3.0 起用自带前缀 ``__PyEFMigrationsHistory``，
    #: 与 EF Core 的 ``__EFMigrationsHistory`` 区分开 —— 两者列结构相同，
    #: 但同库共存时不会互相覆盖。
    history_table: str = "__PyEFMigrationsHistory"
    #: 历史表所在 schema（PostgreSQL 用得上；SQLite 忽略）。
    history_schema: str | None = None
    #: 存迁移编号的列名。
    migration_id_column: str = "MigrationId"
    #: 存执行者版本的列名。
    product_version_column: str = "ProductVersion"
    #: 迁移编号风格：``v`` = V1/V2 顺序号；``hash`` = Alembic 默认；``timestamp`` = EF 风格。
    revision_style: str = "v"
    #: 用户模型入口，``模块路径:属性路径``。``add`` 靠它找到 ``MetaData``。
    metadata: str = DEFAULT_METADATA
    #: 迁移脚本根目录名（相对项目根）。
    migrations_dir: str = DEFAULT_MIGRATIONS_DIR
    #: 连接串（可选）。只用于 ``script`` 决定方言，以及 ``add`` 渲染类型字符串。
    url: str | None = None
    #: 显式声明"这是改名，不是删了再加"：``"表.旧列名" -> "新列名"``。
    #:
    #: 为什么必须显式声明：快照里列的身份就是列名，``name`` → ``title``
    #: 在结构上看与"少一列、多一列"完全等价，纯 diff 无从分辨。猜错方向的
    #: 代价是丢数据（把改名当成删列）或建表失败（把改名当成加 NOT NULL 列）。
    #: 所以这里不猜 —— 声明了就按 ``RenameColumn`` 走，没声明就是 add + drop。
    renames: dict[str, str] = field(default_factory=dict)

    @property
    def qualified_table(self) -> str:
        """带 schema 的完整表名，仅用于日志与 SQL 提示。"""
        if self.history_schema:
            return f"{self.history_schema}.{self.history_table}"
        return self.history_table

    @property
    def versions_dir_name(self) -> str:
        """脚本子目录名。``migrations`` → ``versions``。

        固定为 ``versions``：Alembic 的用户已经习惯这个位置，
        而"迁移根目录下放一个 versions 子目录"没有第二种合理选择。
        """
        return "versions"


def _text(value: object, default: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


def load(toml_path: Path | str | None) -> Settings:
    """读配置；文件缺失、无这一段、字段类型不对，都退回默认值。

    这里刻意不抛异常：一个写错的 toml 不该让 ``pyefcore status`` 直接崩掉，
    用户会以为工具坏了。字段级降级更符合预期。
    """
    path = Path(toml_path) if toml_path else None
    if path is None or not path.is_file():
        return Settings()

    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - 3.10 及更早
        return Settings()

    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError):
        return Settings()

    section = data.get("pyefcore")
    if not isinstance(section, dict):
        return Settings()

    defaults = Settings()
    style = _text(section.get("revision_style"), defaults.revision_style).lower()
    if style not in REVISION_STYLES:
        style = defaults.revision_style

    schema = section.get("history_schema")
    url = section.get("url")
    return Settings(
        history_table=_text(section.get("history_table"), defaults.history_table),
        history_schema=_text(schema, "") or None,
        migration_id_column=_text(
            section.get("migration_id_column"), defaults.migration_id_column
        ),
        product_version_column=_text(
            section.get("product_version_column"), defaults.product_version_column
        ),
        revision_style=style,
        metadata=_text(section.get("metadata"), defaults.metadata),
        migrations_dir=_text(section.get("migrations_dir"), defaults.migrations_dir),
        url=_text(url, "") or None,
        renames=_renames(section.get("renames")),
    )


def _renames(value: object) -> dict[str, str]:
    """``[pyefcore.renames]`` → ``{"表.旧列": "新列"}``。

    只接受字符串到字符串的映射，其余静默丢弃：配置文件写错不该让工具崩，
    但也不该把半截数据带进 diff。
    """
    if not isinstance(value, dict):
        return {}
    out: dict[str, str] = {}
    for left, right in value.items():
        if not isinstance(left, str) or not isinstance(right, str):
            continue
        left, right = left.strip(), right.strip()
        # ``表.旧列`` 必须带表名前缀，否则不知道改的是哪张表的列
        if not left or not right or "." not in left:
            continue
        out[left] = right
    return out


def load_for(project) -> Settings:
    """按项目根目录读配置。"""
    return load(Path(project.root) / TOML_NAME)


__all__ = [
    "DEFAULT_METADATA",
    "DEFAULT_MIGRATIONS_DIR",
    "REVISION_STYLES",
    "TOML_NAME",
    "Settings",
    "load",
    "load_for",
]
