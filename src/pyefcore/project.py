"""项目定位：找迁移目录、加载用户模型、解析数据库 URL。

与 0.1.x 的区别
--------------
0.1.x 把"项目"定义为**一个 Alembic 项目**（必须有 ``alembic.ini``），
本包的配置还要从 ``alembic.ini`` 里回读 URL。0.2.0 不用 Alembic，
所以定位规则只剩一条：**含 ``migrations/versions/`` 的目录就是项目根**。

为什么不再读 ``alembic.ini``
---------------------------
0.1.x 从 ``[alembic] sqlalchemy.url`` 回读 URL，是因为迁移执行交给 Alembic，
它从那里拿连接串。0.2.0 自己连库，连接串由 ``pyefcore.toml`` 或
``PYEFCORE_URL`` 提供。继续读 ``alembic.ini`` 会让"我改了 toml 却没生效"
这种困惑重新出现，而且两个来源的优先级要额外解释。

**只保留一条 URL 优先级链**，没有隐式回退。
"""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass
from pathlib import Path

from pyefcore import config as config_module
from pyefcore.config import Settings
from pyefcore.errors import ModelNotFoundError, NotInitializedError

#: 向上找项目根时最多走几层，避免在大文件系统里一路往上爬。
_MAX_WALK_UP = 6

#: 配置文件名（可选）。
TOML_NAME = config_module.TOML_NAME


@dataclass(frozen=True)
class Project:
    """一个已定位的迁移项目。"""

    root: Path
    versions_dir: Path
    settings: Settings

    @property
    def toml_path(self) -> Path:
        return self.root / TOML_NAME

    @property
    def migrations_dir(self) -> Path:
        return self.versions_dir.parent

    def resolve_url(self, explicit: str | None = None) -> str:
        """解析数据库 URL，**不连库**。

        优先级从高到低：

        1. 命令行 ``--url``
        2. 环境变量 ``PYEFCORE_URL``
        3. ``pyefcore.toml`` 的 ``[pyefcore] url``

        全都没有就抛错：历史表总得连到某个库才能写，
        猜一个默认值只会把记录写到错误的库里。
        """
        if explicit and explicit.strip():
            return explicit.strip()

        env_url = os.environ.get("PYEFCORE_URL", "").strip()
        if env_url:
            return env_url

        if self.settings.url:
            return self.settings.url

        raise NotInitializedError(
            "没能确定数据库 URL。任选一种方式提供：\n"
            "  1) 加参数 --url <连接串>\n"
            "  2) 设环境变量 PYEFCORE_URL\n"
            '  3) 在 pyefcore.toml 写 url = "..." （放在 [pyefcore] 段里）'
        )

    def load_metadata(self):
        """按 ``settings.metadata`` 加载用户的 ``MetaData``。

        写成 ``模块路径:属性路径``（如 ``app.models:Base.metadata``），
        与 ``uvicorn`` / ``gunicorn`` 的写法一致，不需要用户记新语法。

        为什么要能配而不是约定扫描：Python 项目的模型入口千差万别
        （``models`` / ``app.db.models`` / ``Base.metadata`` / ``metadata``），
        猜错时给出的报错必须能指向具体怎么改，否则用户只能翻源码。

        解析细节见 :func:`resolve_metadata` —— 少写 ``.metadata`` 会被自动补上，
        不再当成错误。
        """
        metadata, _ = resolve_metadata(self.settings.metadata, root=self.root)
        assert metadata is not None  # allow_missing 默认为 False，不会返回 None
        return metadata


def resolve_metadata(
    spec: str, *, root: Path, allow_missing: bool = False
) -> "tuple[object | None, str | None]":
    """把 ``模块路径:属性路径`` 解析成 ``MetaData``。

    返回 ``(metadata, note)``。``note`` 非空表示写法被纠正过，调用方应当告诉用户，
    否则 toml 里一直留着错写法，下次换台机器又是同一个问号。

    **少写 ``.metadata`` 是唯一高频错法，所以由本函数直接修掉**：解析结果如果不是
    ``MetaData`` 但带 ``.metadata``（``DeclarativeBase`` 子类、``declarative_base()``
    的返回值都算），自动往下走一层，而不是抛错让人自己发现。

    ``allow_missing=True`` 时模块 import 不到会返回 ``(None, None)``：
    ``pyefcore init`` 用它，因为建项目时模型文件往往还没写。
    """
    module_path, _, attr_path = spec.partition(":")
    if not module_path or not attr_path:
        raise ModelNotFoundError(
            f"pyefcore.toml 里的 metadata 写法不对：{spec!r}\n"
            "正确写法是「模块路径:属性路径」，例如：\n"
            '  metadata = "app.models:Base.metadata"'
        )

    # 先用文本规则补一刀（``Base`` → ``Base.metadata``）。真正是否正确，
    # import 之后还会按类型再判一次 —— 文本规则只是为了让"模型还没写的 init"
    # 和"甲写了错的 toml"都能落到正确形状上。
    fixed_spec, text_note = normalize_spec(spec)
    module_path, _, attr_path = fixed_spec.partition(":")

    # 项目根必须在 sys.path 上，否则从别的目录执行时 import 不到用户模块
    _ensure_on_path(root)
    try:
        module = importlib.import_module(module_path)
    except ModuleNotFoundError as exc:
        if allow_missing:
            # 模型还没写：文本纠错的结论照样要交代，否则 init 时静默改了配置
            return None, text_note
        raise ModelNotFoundError(
            f"import 不到模型模块 {module_path!r}: {exc}\n"
            f"（查找路径已包含项目根 {root}）\n"
            "检查 pyefcore.toml 的 metadata 是否写对，或该模块是否依赖了未安装的包。"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 用户模块自身的导入错误要原样透出
        raise ModelNotFoundError(
            f"import 模块 {module_path!r} 时它自己抛了异常：{type(exc).__name__}: {exc}"
        ) from exc

    target: object = module
    for part in attr_path.split("."):
        try:
            target = getattr(target, part)
        except AttributeError as exc:
            raise ModelNotFoundError(
                f"模块 {module_path!r} 里没有 {attr_path!r}（在 {part!r} 这一步断了）。\n"
                f'检查 pyefcore.toml 的 metadata，当前值是 "{spec}"。'
            ) from exc

    # 延迟导入：让不涉及模型的命令（list/status/script）不必拉起 SQLAlchemy ORM
    from sqlalchemy import MetaData

    if isinstance(target, MetaData):
        return target, text_note

    # 兜底纠正：文本规则没覆盖到、但对象本身带 .metadata（如装饰器包过的类）
    inner = getattr(target, "metadata", None)
    if isinstance(inner, MetaData):
        fixed = f"{module_path}:{attr_path}.metadata"
        return inner, _FIX_NOTE.format(spec=spec, kind=type(target).__name__, fixed=fixed)

    raise ModelNotFoundError(
        f"{spec!r} 解析到的是 {type(target).__name__}，不是 SQLAlchemy MetaData，"
        "也没有可用的 .metadata 属性。\n"
        "正确写法是落到 MetaData 对象上，例如：\n"
        '  metadata = "app.models:Base.metadata"'
    )


_FIX_NOTE = (
    "metadata 写成了 {spec!r}（{kind}），已自动按 {fixed!r} 处理。\n"
    '  建议把 pyefcore.toml 里改成 metadata = "{fixed}"'
)


def normalize_spec(spec: str) -> "tuple[str, str | None]":
    """不 import 任何东西，只按文本规则把入口补成能落到 ``MetaData`` 的形状。

    返回 ``(spec, note)``，``note`` 非空表示被改过。

    为什么需要文本规则：``pyefcore init`` 常常跑在模型文件还没写的时候，
    这时没法 import 去验证 ``Base`` 到底有没有 ``.metadata``，只能按约定判断 ——
    **首字母大写的属性名是类（``Base`` / ``Model``），小写的是变量
    （``metadata`` / ``Base.metadata``）**。这条约定在 SQLAlchemy 项目里几乎总成立，
    判错了也只是多写一层 ``.metadata``，``load_metadata`` 会给出明确报错。
    """
    module_path, _, attr_path = spec.partition(":")
    if not module_path or not attr_path:
        raise ModelNotFoundError(
            f"metadata 写法不对：{spec!r}\n"
            "正确写法是「模块路径:属性路径」，例如：\n"
            '  metadata = "app.models:Base.metadata"'
        )

    last = attr_path.rsplit(".", 1)[-1]
    if last.endswith("metadata") or not last[:1].isupper():
        return spec, None

    fixed = f"{module_path}:{attr_path}.metadata"
    return fixed, _FIX_NOTE.format(
        spec=spec, kind="首字母大写，按类处理", fixed=fixed
    )


def find_project(start: Path | None = None) -> Project:
    """从 ``start``（默认 cwd）向上找含 ``migrations/versions/`` 的目录。"""
    current = (start or Path.cwd()).resolve()

    for _ in range(_MAX_WALK_UP):
        settings = config_module.load(current / TOML_NAME)
        versions = current / settings.migrations_dir / settings.versions_dir_name
        if versions.is_dir():
            return Project(root=current, versions_dir=versions.resolve(), settings=settings)
        if current.parent == current:
            break
        current = current.parent

    raise NotInitializedError(
        f"在 {start or Path.cwd()} 及其上 {_MAX_WALK_UP} 层目录内没找到迁移项目"
        "（需要存在 migrations/versions/ 目录）。\n"
        "请先执行 pyefcore init，或切换到项目根目录再跑。"
    )


def init_project(root: Path, *, settings: Settings | None = None) -> Project:
    """建出 ``migrations/versions/`` 骨架。

    只建目录，不写脚本：第一条脚本由 ``pyefcore add`` 生成，
    此时才有模型可比。空目录不会造成任何副作用。
    """
    settings = settings or Settings()
    versions = root / settings.migrations_dir / settings.versions_dir_name
    versions.mkdir(parents=True, exist_ok=True)
    # 让目录能被 Git 保留，同时明确"这里放生成的脚本"
    keep = versions.parent / ".gitkeep"
    if not keep.exists():
        keep.write_text("", encoding="utf-8")
    return Project(root=root, versions_dir=versions.resolve(), settings=settings)


def _ensure_on_path(path: Path) -> None:
    """把项目根放进 ``sys.path`` 最前面（幂等）。"""
    import sys

    resolved = str(path.resolve())
    if resolved not in sys.path:
        sys.path.insert(0, resolved)


__all__ = ["TOML_NAME", "Project", "find_project", "init_project", "resolve_metadata"]
