"""命令行入口：``pyefcore <command>``。

命令与 ``dotnet ef`` 对齐，同时保留 Python 社区习惯
（``upgrade`` / ``downgrade`` 是 ``update`` 的别名）。

与 0.1.x 的根本差别
------------------
0.1.x 的这些命令只是 Alembic 的包装：``add`` 调 ``alembic revision``，
``update`` 调 ``alembic upgrade``。0.2.0 一条都不调 Alembic ——
``add`` 走"模型 → 快照 → diff → 脚本"，``update`` 走
``Migrator``（DDL 与历史行同一事务）。

为什么 ``add`` 不连库
--------------------
EF Core 的 ``Add-Migration`` 只比"当前模型 vs 上一份快照"，不碰数据库。
照搬这一点之后，0.1.x 那个坑（"``add`` 之前必须 ``update``，否则报
Target database is not up to date"）根本不存在。

基准快照从哪来
--------------
**最新那个脚本内嵌的 ``after``**。不额外维护 ``snapshot.json``：
两份真相一定会漂移，而脚本里的 ``after`` 本来就是"这一版模型长什么样"，
它天然是下一条迁移的 ``before``。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pyefcore import drivers
from pyefcore.__about__ import __version__
from pyefcore.config import TOML_NAME, Settings
from pyefcore.errors import NotInitializedError, PyEFCoreError
from pyefcore.model.snapshot import Snapshot
from pyefcore.script import Script, load_all, next_revision, revision_order, write
from pyefcore.script.loader import LoadedScript

#: 表示"退到空库"的写法，与 EF Core 的 ``update 0`` 对齐。
_BASE_ALIASES = {"0", "base", "empty", "none"}


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def _say(message: str = "") -> None:
    print(message, flush=True)


def _err(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _warn(message: str) -> None:
    """提示但不中断：对象是"能用但没验证过"的配置，拦下来反而挡路。"""
    print(f"提示：{message}", file=sys.stderr, flush=True)


def _note_metadata_fix(project) -> None:
    """metadata 写了 ``Base`` 而不是 ``Base.metadata`` 时，把纠正结果说出来。

    静默修好会让 toml 里一直留着错写法 —— 下次换机器、换人接手又是同一个问号。
    """
    from pyefcore.project import resolve_metadata

    try:
        _, note = resolve_metadata(
            project.settings.metadata, root=project.root, allow_missing=True
        )
    except PyEFCoreError:
        return  # 真正的错误留给 load_metadata 抛，这里只管提示
    if note:
        _err(note)


def _progress(revision: str, title: str, direction: str, duration_ms: int) -> None:
    """与 EF Core 的 Applying / Done 输出对齐。"""
    verb = "Applying" if direction == "up" else "Reverting"
    # ``add V1`` 生成的脚本标题就是编号，拼上去会输出 "migration 'V1' V1"
    if title and title.lower() != revision.lower():
        _say(f"{verb} migration '{revision}' {title}")
    else:
        _say(f"{verb} migration '{revision}'")
    _say(f"  Done. ({duration_ms}ms)")


def _safe_url(url: str) -> str:
    """把连接串里的密码打码，免得日志里泄漏。"""
    if "://" not in url or "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    credentials, _, host = rest.rpartition("@")
    user, sep, _password = credentials.partition(":")
    return f"{scheme}://{user}{sep and ':****'}@{host}"


# --------------------------------------------------------------------------- #
# 公共步骤
# --------------------------------------------------------------------------- #
def _prepare_url(url: str) -> str:
    """连接前先确认方言在范围内、驱动也装了。

    这两件事分开检查：方言超出范围只是提示（用户可能就是要在 MySQL 上试），
    缺驱动则是硬错误（连接必然失败，早报比让 SQLAlchemy 抛
    ``NoSuchModuleError: Can't load plugin`` 更有指向性）。
    """
    # 范围外的方言给一行提示，不拦截。以前这个检查在 CLI 里从没被调用过，
    # 于是 MySQL / SQL Server 一路跑到方言层才炸出 traceback，
    # 用户看到的是 ``KeyError`` 或 ``NotImplementedError``，不知道是"没支持"。
    unsupported = drivers.check_supported(url)
    if unsupported:
        _warn(unsupported)

    missing = drivers.missing_driver(url)
    if missing:
        raise PyEFCoreError(missing)
    return drivers.sync_url(url)


def _open_migrator(project, url: str, *, offline: bool = False):
    """按需建 ``Migrator``。

    ``offline=True`` 时不建 engine —— ``script`` 不该要求库连得上。
    方言从 URL 推断，类型渲染与在线执行完全一致。
    """
    from pyefcore.migrator import Migrator

    if offline:
        return Migrator(
            None,
            project.versions_dir,
            settings=project.settings,
            product_version=__version__,
            dialect_name=drivers.dialect_of(url),
        )

    from sqlalchemy import create_engine

    engine = create_engine(_prepare_url(url))
    return Migrator(
        engine,
        project.versions_dir,
        settings=project.settings,
        product_version=__version__,
    )


def _base_snapshot(scripts: list[LoadedScript]) -> Snapshot:
    """基准快照 = 最新脚本的 ``after``；没有脚本时是空模型。

    这比单独维护一份 ``snapshot.json`` 少一个会漂移的状态：
    脚本删了、改了，基准立刻跟着变，不会出现"快照说有三列、
    脚本说只有两列"这种矛盾。
    """
    return scripts[-1].after if scripts else Snapshot()


# --------------------------------------------------------------------------- #
# init
# --------------------------------------------------------------------------- #
_TOML_TEMPLATE = '''# pyefcore 配置
[pyefcore]
# 数据库连接串。下面三种方式任选，优先级从高到低：
#   1) 命令行 --url
#   2) 环境变量 PYEFCORE_URL
#   3) 这里直接写
# 迁移执行需要连接串；只有 add / script 时可以不给（这两条命令不连库）。
# url = "postgresql+psycopg2://user:pass@localhost:5432/mydb"
# url = "sqlite:///./app.db"

# 模型入口：「模块路径:属性路径」。add 靠它找到 SQLAlchemy MetaData。
# 少写 .metadata 是最常见的错，必须落到 MetaData 对象上。
metadata = "{metadata}"

# 迁移脚本根目录（相对项目根）。脚本放在它下面的 versions/ 里。
migrations_dir = "{migrations_dir}"

# 历史表。列结构与 EF Core 一致，但表名带本包前缀，同库共存时不会互相覆盖。
history_table = "__PyEFMigrationsHistory"
# PostgreSQL 下可指定 schema，SQLite 忽略。
# history_schema = "public"
# 想换列名就改这两个，改完要自己迁移历史表。
migration_id_column = "MigrationId"
product_version_column = "ProductVersion"

# 迁移编号风格：
#   v         V1 / V2 / ...（默认，可读性最好）
#   timestamp 20261222113000（EF Core 风格，字符串排序即时间序）
#   hash      8 位十六进制（沿用 Alembic 习惯）
revision_style = "v"

# 改列名的声明。不写这一节时，改名会被当成「删掉旧列 + 加新列」—— 数据会丢。
# 原因是快照里列的身份就是列名，「name -> title」在结构上与一删一加完全等价，
# 工具无从分辨。声明一次就够了，改完可以留着（旧列不存在时会被自动忽略）。
#
# [pyefcore.renames]
# "widget.name" = "title"
# "users.nick_name" = "nickname"
'''

_MODELS_TEMPLATE = '''"""用户模型。``pyefcore add`` 会从这里读 ``Base.metadata``。

**``naming_convention`` 不能省。** 没有它，外键 / 唯一 / 主键的名字全是
``None``，无名约束在两次快照之间无法识别为同一个 —— diff 只能每次判成
"删掉再建"，迁移看起来成功但结构是错的。
"""

from __future__ import annotations

from sqlalchemy import MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from pyefcore.model import DEFAULT_NAMING_CONVENTION


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=DEFAULT_NAMING_CONVENTION)


class Example(Base):
    __tablename__ = "example"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50))
'''


def _cmd_init(args: argparse.Namespace) -> int:
    """``pyefcore init``：建出迁移目录骨架、配置文件、模型样板。"""
    from pyefcore.project import init_project, normalize_spec

    root = Path(args.path or Path.cwd()).resolve()
    toml_path = root / TOML_NAME
    if toml_path.exists() and not args.force:
        _err(f"{toml_path} 已存在，加 --force 覆盖")
        return 1

    # 当场校验 metadata 写法。放到 add 才报错会让用户以为 init 成功了、
    # 配置没问题，等到真正想生成迁移时才发现写错，返工成本更高。
    # 这里只用文本规则、不 import：init 时模型文件通常还没写，import 必然失败，
    # 而"少写 .metadata"是纯写法问题，不需要真把模块拉起来才能判断。
    try:
        spec, note = normalize_spec(args.metadata)
    except PyEFCoreError as exc:
        _err(str(exc))
        return 1
    if note:
        _say(note.split("\n")[0])

    settings = Settings(
        metadata=spec,
        migrations_dir=args.migrations_dir,
    )
    project = init_project(root, settings=settings)

    toml_path.write_text(
        _TOML_TEMPLATE.format(
            metadata=settings.metadata,
            migrations_dir=settings.migrations_dir,
        ),
        encoding="utf-8",
    )
    _say(f"已生成 {toml_path}")

    # 模型样板只在不存在时写，避免覆盖用户已有代码
    module_path, _, attr_path = settings.metadata.partition(":")
    if attr_path.endswith(".metadata"):
        models_file, note = _models_sample_path(root, module_path)
        if note:
            _say(note)
        if models_file is None:
            pass  # 已经存在，且已经在 note 里说明
        elif not models_file.exists():
            models_file.parent.mkdir(parents=True, exist_ok=True)
            models_file.write_text(_MODELS_TEMPLATE, encoding="utf-8")
            _say(f"已生成模型样板 {models_file}")
            if models_file.name == "__init__.py":
                _say("（写进了包内的 __init__.py，因为同名包目录已存在）")
        else:
            _say(f"模型文件已存在，未改动: {models_file}")

    _say(f"项目根  : {project.root}")
    _say(f"脚本目录: {project.versions_dir}")
    _say("")
    _say("下一步：")
    _say("  1) 改模型，确认 Base.metadata 里是你要的表")
    _say("  2) pyefcore add V1        # 生成第一条迁移（不连库）")
    _say("  3) pyefcore update        # 执行并把记录写进历史表")
    return 0


# --------------------------------------------------------------------------- #
# add
# --------------------------------------------------------------------------- #
def _models_sample_path(root: Path, module_path: str) -> tuple[Path | None, str]:
    """模型样板该写到哪个文件；返回 ``(路径, 说明)``。

    为什么不能无脑写 ``模块路径.replace('.', '/') + '.py'``
    ------------------------------------------------------
    以前就是一个 ``.py`` 文件，遇到 ``--metadata Model.Entity:Base.metadata``
    而磁盘上已经有 ``Model/Entity/`` 这个**包目录**时，会生成
    ``Model/Entity.py`` 与 ``Model/Entity/`` 并存。Python 导入时包优先，
    生成的样板被静默忽略 —— 用户看到 init 说"已生成模型样板"，
    实际 ``pyefcore add`` 读的还是包里的旧代码。

    三种情况分别处理：

    - **同名包目录已存在**：写进包内的 ``__init__.py``（不新建第二个同名模块）
    - **同名 .py 已存在**：不覆盖，交给调用方打印"已存在"
    - **都没有**：按常规写 ``.py`` 文件
    """
    parts = module_path.split(".")
    base = root.joinpath(*parts)

    package_dir = base  # ``Model/Entity/``
    if package_dir.is_dir():
        target = package_dir / "__init__.py"
        if target.exists():
            return target, (
                f"{package_dir} 是已存在的包，样板不覆盖其中的 __init__.py —— "
                f"请把 Base 定义写进 {target} 或该包下的其它模块"
            )
        return target, f"{package_dir} 已是包目录，样板会写进该包的 __init__.py"

    return base.with_suffix(".py"), ""


def _cmd_add(args: argparse.Namespace) -> int:
    """``pyefcore add <标题>``：模型 → 快照 → diff → 脚本。不连库。"""
    from pyefcore.model.diff import ModelDiffer
    from pyefcore.project import find_project

    project = find_project()
    title = args.name.strip()
    if not title:
        _err("迁移标题不能为空")
        return 2

    scripts = load_all(project.versions_dir)
    revision = args.revision or next_revision(scripts, project.settings.revision_style)
    if any(s.revision == revision for s in scripts):
        _err(
            f"迁移编号 {revision} 已存在。\n"
            "多分支并行开发时编号会撞，用 --id 显式指定一个，"
            "例如 --id V3_merge_main"
        )
        return 1

    before = _base_snapshot(scripts)

    # 方言决定类型字符串怎么渲染（同一个 BigInteger 在两边名字不同）。
    # 拿不到 URL 时不猜：用通用渲染，并在输出里说清楚。
    url: str | None = None
    try:
        url = project.resolve_url(args.url)
    except NotInitializedError:
        pass

    dialect = None
    if url:
        from pyefcore.sql.dialect import _detached_dialect

        dialect = _detached_dialect(drivers.dialect_of(url))

    _note_metadata_fix(project)
    metadata = project.load_metadata()
    after = Snapshot.from_metadata(metadata, dialect=dialect)

    ops = ModelDiffer(project.settings.renames).compare(before, after)
    if not ops:
        _say("模型与上一版快照一致，没有结构变化，未生成迁移。")
        _say("（改了 relationship / 属性注解不需要迁移，它们不产生 DDL。）")
        return 0

    # 降级要真的能跑：每个操作自己知道怎么撤销，不知道的就不写进去
    inverse = [op.inverse() for op in reversed(ops)]
    irreversible = [
        type(op).__name__ for op, inv in zip(reversed(ops), inverse) if inv is None
    ]
    downgrade_ops = [inv for inv in inverse if inv is not None]

    script = Script(
        revision=revision,
        down_revision=scripts[-1].revision if scripts else None,
        title=title,
        upgrade_ops=ops,
        downgrade_ops=downgrade_ops,
        before=before,
        after=after,
    )
    path = write(script, project.versions_dir)

    _say(f"已生成 {path}")
    _say(f"编号: {revision}   上一版: {script.down_revision or '(无，这是第一条)'}")
    _say(f"操作（{len(ops)} 条）:")
    for op in ops:
        _say(f"  - {op.render()}")
    if irreversible:
        _say("")
        _say(f"注意：{', '.join(irreversible)} 不可逆，已从 DOWNGRADE_OPS 中略去。")
        _say("这条迁移将无法 downgrade 回去——如果确实需要回退能力，请手工补 DOWNGRADE_OPS。")
    _say("")
    _say("review 无误后执行 pyefcore update")
    return 0


# --------------------------------------------------------------------------- #
# update / upgrade / downgrade
# --------------------------------------------------------------------------- #
def _cmd_update(args: argparse.Namespace) -> int:
    """``pyefcore update [--to X]``：逐条执行，DDL 与历史行同一事务。"""
    from pyefcore.project import find_project

    project = find_project()
    url = project.resolve_url(args.url)
    migrator = _open_migrator(project, url)

    target = args.to
    reverting = args.command == "downgrade" or (
        target is not None and target.lower() in _BASE_ALIASES
    )

    if args.command == "downgrade" and target is None:
        _err("downgrade 需要 --to 指定目标版本（用 base 表示退到空库）")
        return 2

    # 前进但目标比当前还小：用户其实是想回退，不静默按前进处理
    if not reverting and target is not None:
        scripts = migrator.scripts()
        applied = migrator.applied()
        if applied:
            order = {s.revision: revision_order(s.revision) for s in scripts}
            if target in order and applied[-1] in order:
                reverting = order[target] < order[applied[-1]]

    try:
        with migrator.engine.connect() as conn:
            _say(f"数据库    : {_safe_url(url)}")
            _say(f"当前版本  : {migrator.applied(conn)[-1] if migrator.applied(conn) else '(空)'}")
    except Exception as exc:  # noqa: BLE001 - 连不上要给出人能看懂的提示
        _err(f"连不上数据库：{exc}")
        _err("检查连接串、库是否启动、账号权限。只想看 SQL 的话用 pyefcore script。")
        return 1

    result = migrator.downgrade(target) if reverting else migrator.upgrade(target)
    for step in result.steps:
        _progress(step.revision, step.title, step.direction, step.duration_ms)

    if not result.ok:
        _err("")
        _err(f"迁移 {result.failed_revision} 失败，已整条回滚（历史表里没有留下记录）：")
        _err(f"  {type(result.error).__name__}: {result.error}")
        return 1

    if not result.steps:
        _say("没有需要应用的迁移，数据库已是最新。")
    else:
        _say(f"完成：{len(result.steps)} 条，共 {result.total_ms}ms")
    return 0


# --------------------------------------------------------------------------- #
# list / status
# --------------------------------------------------------------------------- #
def _cmd_list(args: argparse.Namespace) -> int:
    """列出全部迁移及是否已应用。"""
    from pyefcore.project import find_project

    project = find_project()
    scripts = load_all(project.versions_dir)

    applied: list[str] = []
    db_error: str | None = None
    try:
        url = project.resolve_url(args.url)
        migrator = _open_migrator(project, url)
        applied = migrator.applied()
    except (PyEFCoreError, NotInitializedError) as exc:
        db_error = str(exc)
    except Exception as exc:  # noqa: BLE001 - 连不上不该让 list 整个失败
        db_error = f"{type(exc).__name__}: {exc}"

    applied_set = set(applied)
    rows = [
        {
            "revision": s.revision,
            "title": s.title,
            "applied": s.revision in applied_set,
            "operations": len(s.upgrade_ops),
        }
        for s in scripts
    ]

    if args.pending:
        rows = [r for r in rows if not r["applied"]]

    if args.json:
        _say(
            json.dumps(
                {"migrations": rows, "applied": applied, "error": db_error},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if db_error:
        _say(f"（读不到历史表：{db_error.splitlines()[0]}）")
        _say("")
    _say(f"共 {len(scripts)} 条迁移，已应用 {len(applied_set & {s.revision for s in scripts})} 条")
    _say("-" * 76)
    if not rows:
        _say("没有可展示的迁移。用 pyefcore add <标题> 生成第一条。")
        return 0
    for row in rows:
        mark = "[x]" if row["applied"] else "[ ]"
        _say(f"{mark} {row['revision']:<12} {row['title']}  ({row['operations']} 个操作)")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    """一眼看完：当前版本、待应用几条、建议动作。"""
    from pyefcore.project import find_project

    project = find_project()
    scripts = load_all(project.versions_dir)

    _say(f"项目根  : {project.root}")
    _say(f"脚本目录: {project.versions_dir}")
    _say(f"模型入口: {project.settings.metadata}")
    _say(f"历史表  : {project.settings.qualified_table}")

    if not scripts:
        _say("")
        _say("还没有任何迁移。下一步：pyefcore add V1")
        return 0

    latest = scripts[-1]
    if latest.title.lower() == latest.revision.lower():
        _say(f"最新版本: {latest.revision}")
    else:
        _say(f"最新版本: {latest.revision}（{latest.title}）")

    url: str | None = None
    try:
        url = project.resolve_url(args.url)
        _say(f"数据库  : {_safe_url(url)}")
    except NotInitializedError as exc:
        _say(f"数据库  : （未配置，只能做离线操作）")
        return _say_pending_offline(scripts)

    try:
        migrator = _open_migrator(project, url)
        applied = migrator.applied()
    except Exception as exc:  # noqa: BLE001
        _say(f"数据库  : 连不上（{type(exc).__name__}）")
        _say(f"          {str(exc).splitlines()[0]}")
        return _say_pending_offline(scripts)

    pending = [s for s in scripts if s.revision not in set(applied)]
    _say(f"已应用  : {len(applied)} 条")
    _say("")
    if not pending:
        _say("数据库已是最新，无需操作。")
        # 已应用但有脚本缺失说明库里跑过别人删掉的迁移
        known = {s.revision for s in scripts}
        unknown = [r for r in applied if r not in known]
        if unknown:
            _say("")
            _say(f"注意：历史表里有 {len(unknown)} 条记录对应的脚本已不存在："
                 f"{', '.join(unknown)}")
            _say("这些迁移的结构改动仍在库里，但无法回退。")
        return 0

    _say(f"待应用 {len(pending)} 条：")
    for s in pending:
        label = "" if s.title.lower() == s.revision.lower() else f" {s.title}"
        _say(f"  - {s.revision}{label}（{len(s.upgrade_ops)} 个操作）")
    _say("")
    _say("下一步：pyefcore update")
    return 0


def _say_pending_offline(scripts: list[LoadedScript]) -> int:
    _say("")
    _say(f"全部 {len(scripts)} 条迁移都在脚本目录里（无法判断哪些已应用）。")
    _say("配置好连接串（pyefcore.toml / PYEFCORE_URL / --url）后再看状态。")
    return 0


# --------------------------------------------------------------------------- #
# script
# --------------------------------------------------------------------------- #
def _cmd_script(args: argparse.Namespace) -> int:
    """渲染纯 SQL，**不连库**。"""
    from pyefcore.project import find_project

    project = find_project()

    if args.url:
        url = args.url
    else:
        try:
            url = project.resolve_url(None)
        except NotInitializedError:
            # 没有 URL 就不知道目标方言。猜一个等于给用户一份可能跑不通的脚本。
            _err(
                "导出 SQL 需要知道目标方言，但没找到连接串。任选一种方式提供：\n"
                "  1) 加参数 --url postgresql+psycopg2://...（只用来判断方言，不会连接）\n"
                "  2) 设环境变量 PYEFCORE_URL\n"
                "  3) 在 pyefcore.toml 写 url = \"...\""
            )
            return 1

    migrator = _open_migrator(project, url, offline=True)
    sql = migrator.script(args.to, direction=args.direction)
    if not sql:
        _say("-- （没有迁移脚本，生成的 SQL 为空）")
        return 0

    if args.output:
        Path(args.output).write_text(sql, encoding="utf-8")
        _say(f"已写入 {args.output}")
    else:
        _say(sql.rstrip())
    return 0


# --------------------------------------------------------------------------- #
# remove
# --------------------------------------------------------------------------- #
def _cmd_remove(args: argparse.Namespace) -> int:
    """删掉最新一条迁移（已应用则拒绝，与 EF Core 的 Remove-Migration 一致）。"""
    from pyefcore.project import find_project

    project = find_project()
    scripts = load_all(project.versions_dir)
    if not scripts:
        _err("没有迁移可删。")
        return 1

    if args.revision:
        target = next((s for s in scripts if s.revision == args.revision), None)
        if target is None:
            _err(f"找不到迁移 {args.revision}")
            return 1
    else:
        target = scripts[-1]

    # 只允许删链尾：删中间的会让后面的 down_revision 断链
    if target.revision != scripts[-1].revision:
        _err(
            f"{target.revision} 不是最新一条，删掉会让后面的迁移断链。\n"
            f"最新一条是 {scripts[-1].revision}。要删中间那条，请手工改后续脚本的 down_revision。"
        )
        return 1

    try:
        url = project.resolve_url(args.url)
        migrator = _open_migrator(project, url)
        if target.revision in set(migrator.applied()):
            _err(
                f"{target.revision} 已经应用到数据库，不能删脚本。\n"
                f"先回退：pyefcore downgrade --to {target.down_revision or 'base'}"
            )
            return 1
    except NotInitializedError:
        pass  # 没有 URL 时无法检查，按未应用处理（下面会提示）
    except Exception as exc:  # noqa: BLE001
        _err(f"读不到历史表，为安全起见不删：{type(exc).__name__}: {exc}")
        return 1

    target.path.unlink()
    _say(f"已删除 {target.path.name}")
    return 0


# --------------------------------------------------------------------------- #
# stamp
# --------------------------------------------------------------------------- #
def _cmd_stamp(args: argparse.Namespace) -> int:
    """只写历史行，**不执行 DDL**。

    这是从 0.1.x / Alembic / 手写建库迁移过来的唯一过渡工具：
    库里的表已经存在，但历史表是空的，第一次 ``update`` 会试图重新建表。
    这种情况用 ``stamp`` 把已有版本标记为"已应用"，跳过那几条的 DDL。
    """
    from pyefcore.project import find_project

    project = find_project()
    scripts = load_all(project.versions_dir)
    if not scripts:
        _err("没有迁移脚本可标记。")
        return 1

    target = args.to or scripts[-1].revision
    if target.lower() in _BASE_ALIASES:
        _err("stamp 的目标必须是一个具体版本；标记为空库请直接什么都不做。")
        return 2

    known = {s.revision for s in scripts}
    if target not in known:
        _err(f"找不到迁移 {target}。可选：{', '.join(s.revision for s in scripts)}")
        return 1

    url = project.resolve_url(args.url)
    migrator = _open_migrator(project, url)

    # 标记到 target：target 及更早的全部记为已应用
    upto = [s for s in scripts if revision_order(s.revision) <= revision_order(target)]
    repository = migrator._repository  # noqa: SLF001 - 同一包内的内部协作

    with migrator.engine.begin() as conn:
        repository.ensure(conn)
        existing = set(repository.applied(conn))
        written = 0
        for script in upto:
            if script.revision in existing:
                continue
            repository.insert(conn, script.revision, __version__)
            written += 1

    _say(f"已标记 {written} 条为已应用（未执行任何 DDL），当前版本 {target}")
    if written == 0:
        _say("这些版本原本就已在历史表里，没有变化。")
    return 0


# --------------------------------------------------------------------------- #
# drop-history / version / has-pending
# --------------------------------------------------------------------------- #
def _cmd_drop_history(args: argparse.Namespace) -> int:
    """删除历史表（卸载 / 测试清理用）。"""
    from pyefcore.project import find_project
    from pyefcore.store.repository import repository_for

    project = find_project()
    url = project.resolve_url(args.url)

    from sqlalchemy import create_engine

    engine = create_engine(_prepare_url(url))
    try:
        repository = repository_for(project.settings)
        with engine.connect() as conn:
            if not repository.exists(conn):
                _say(f"历史表 {project.settings.qualified_table} 不存在，无需删除。")
                return 0
        repository.drop(engine)
        _say(f"已删除历史表 {project.settings.qualified_table}")
        return 0
    finally:
        engine.dispose()


def _cmd_has_pending(args: argparse.Namespace) -> int:
    """模型有变更却没生成脚本时退 1（CI 用）。不连库。"""
    from pyefcore.model.diff import ModelDiffer
    from pyefcore.project import find_project

    project = find_project()
    scripts = load_all(project.versions_dir)
    before = _base_snapshot(scripts)

    url: str | None = None
    try:
        url = project.resolve_url(args.url)
    except NotInitializedError:
        pass

    dialect = None
    if url:
        from pyefcore.sql.dialect import _detached_dialect

        dialect = _detached_dialect(drivers.dialect_of(url))

    _note_metadata_fix(project)
    after = Snapshot.from_metadata(project.load_metadata(), dialect=dialect)
    ops = ModelDiffer(project.settings.renames).compare(before, after)

    if args.json:
        _say(json.dumps({"pending": bool(ops), "operations": len(ops)}, ensure_ascii=False))
    elif ops:
        _say(f"模型有 {len(ops)} 处未生成迁移的变化：")
        for op in ops:
            _say(f"  - {op.render()}")
    else:
        _say("模型与最新快照一致。")
    return 1 if ops else 0


def _cmd_version(args: argparse.Namespace) -> int:
    _say(f"pyefcore {__version__}")
    try:
        import sqlalchemy

        _say(f"sqlalchemy {sqlalchemy.__version__}")
    except Exception:  # noqa: BLE001
        _say("sqlalchemy (未安装)")
    try:
        import pydantic

        _say(f"pydantic {pydantic.VERSION}")
    except Exception:  # noqa: BLE001
        _say("pydantic (未安装)")
    for driver in drivers.all_drivers():
        state = "已安装" if driver.is_installed() else f"未安装（{driver.install_hint}）"
        _say(f"{driver.dialect} 驱动 {driver.module}: {state}")
    return 0


# --------------------------------------------------------------------------- #
# 参数解析
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pyefcore",
        description="EF Core 风格的数据库迁移：一次迁移一行历史，DDL 与记录同一事务。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="建出迁移目录骨架与 pyefcore.toml")
    p_init.add_argument("path", nargs="?", help="项目根目录（默认当前目录）")
    p_init.add_argument("--metadata", default="app.models:Base.metadata",
                        help="模型入口「模块:属性」（默认 app.models:Base.metadata）")
    p_init.add_argument("--migrations-dir", default="migrations", help="迁移目录名")
    p_init.add_argument("--force", action="store_true", help="覆盖已存在的 pyefcore.toml")
    p_init.set_defaults(func=_cmd_init)

    p_add = sub.add_parser("add", help="对比模型生成一条迁移（不连库）")
    p_add.add_argument("name", help="迁移标题，如 add_user_table")
    p_add.add_argument("--id", dest="revision", help="显式指定编号（默认按 revision_style 递增）")
    p_add.add_argument("--url", help="只用来决定类型渲染的方言，不会连接")
    p_add.set_defaults(func=_cmd_add)

    p_update = sub.add_parser("update", help="前进或回退到指定版本，逐条记录历史")
    p_update.add_argument("--to", help="目标版本；base/0 表示退到空库")
    p_update.add_argument("--url")
    p_update.set_defaults(func=_cmd_update, command="update")

    p_up = sub.add_parser("upgrade", help="update 的别名")
    p_up.add_argument("--to")
    p_up.add_argument("--url")
    p_up.set_defaults(func=_cmd_update, command="upgrade")

    p_down = sub.add_parser("downgrade", help="回退，等价 update --to <目标>")
    p_down.add_argument("--to", help="退到哪个版本；base/0 表示退到空库")
    p_down.add_argument("--url")
    p_down.set_defaults(func=_cmd_update, command="downgrade")

    p_list = sub.add_parser("list", help="列出全部迁移及是否已应用")
    p_list.add_argument("--pending", action="store_true", help="只看未应用的")
    p_list.add_argument("--json", action="store_true", help="输出 JSON")
    p_list.add_argument("--url")
    p_list.set_defaults(func=_cmd_list)

    p_status = sub.add_parser("status", help="当前版本 / 待应用条数 / 建议动作")
    p_status.add_argument("--url")
    p_status.set_defaults(func=_cmd_status)

    p_script = sub.add_parser("script", help="渲染纯 SQL，不连库")
    p_script.add_argument("--to", help="渲染到哪个版本（默认最新）")
    p_script.add_argument("--direction", choices=("up", "down"), default="up")
    p_script.add_argument("--url", help="只用来决定方言，不会连接")
    p_script.add_argument("-o", "--output", help="写入文件而不是打印")
    p_script.set_defaults(func=_cmd_script)

    p_remove = sub.add_parser("remove", help="删除最新一条迁移脚本（已应用则拒绝）")
    p_remove.add_argument("revision", nargs="?", help="要删的编号（默认最新一条）")
    p_remove.add_argument("--url")
    p_remove.set_defaults(func=_cmd_remove)

    p_stamp = sub.add_parser("stamp", help="只写历史行、不执行 DDL（迁移过渡用）")
    p_stamp.add_argument("--to", help="标记到哪个版本（含它之前的全部）")
    p_stamp.add_argument("--url")
    p_stamp.set_defaults(func=_cmd_stamp)

    p_pending = sub.add_parser("has-pending", help="模型有变更却没生成脚本时退 1（CI 用）")
    p_pending.add_argument("--json", action="store_true")
    p_pending.add_argument("--url")
    p_pending.set_defaults(func=_cmd_has_pending)

    p_drop = sub.add_parser("drop-history", help="删除历史表（卸载 / 测试清理）")
    p_drop.add_argument("--url")
    p_drop.set_defaults(func=_cmd_drop_history)

    p_ver = sub.add_parser("version", help="打印版本与依赖版本")
    p_ver.set_defaults(func=_cmd_version)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (PyEFCoreError, NotInitializedError) as exc:
        _err(str(exc))
        return 1
    except KeyboardInterrupt:
        _err("已中断")
        return 130


__all__ = ["main"]
