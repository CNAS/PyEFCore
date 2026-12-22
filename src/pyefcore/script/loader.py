"""读迁移脚本：从磁盘还原成可执行的操作列表 + 快照。

为什么不用 ``import``
---------------------
把脚本当模块 import 看起来最省事，但有两个问题：

1. **模块名冲突**：``versions/`` 下是平铺的一堆文件，文件名可能撞上
   标准库或已安装包（``types.py``、``json.py``），``import`` 会拿到错的模块
2. **缓存污染**：同一进程里反复读同一个改动过的脚本，``sys.modules``
   会返回旧对象 —— 测试里这条会静默给出错误结果

所以用 ``exec`` 到一个独立命名空间。脚本只含字面量与 ``load()`` 调用，
没有副作用，``exec`` 是安全的（这也是 Alembic 自己读脚本的方式）。

只依赖脚本内容，不依赖目录结构
------------------------------
``load_all`` 按 ``down_revision`` 串成链，**不**依赖文件名排序 ——
``V10`` 与 ``V9`` 按字符串排会颠倒（``"V10" < "V9"``），
这类 bug 一旦进到迁移顺序里极难排查。链是从 ``down_revision`` 建立的，
编号只用于展示。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from pyefcore.errors import PyEFCoreError
from pyefcore.model.snapshot import Snapshot
from pyefcore.ops import MigrationOperation


class ScriptError(PyEFCoreError):
    """脚本内容非法（缺字段、链断裂、语法错）。"""


@dataclass(frozen=True)
class LoadedScript:
    """一个已读入的迁移脚本。"""

    revision: str
    down_revision: str | None
    path: Path
    upgrade_ops: list[MigrationOperation]
    downgrade_ops: list[MigrationOperation]
    before: Snapshot
    after: Snapshot

    @property
    def title(self) -> str:
        """``V2_add_email.py`` → ``add_email``，用于列表展示。"""
        stem = self.path.stem
        prefix = f"{self.revision}_"
        return stem[len(prefix):] if stem.startswith(prefix) else stem


#: 脚本必须有的名字。缺任何一个都说明文件不是本包生成的。
_REQUIRED = ("revision", "down_revision", "UPGRADE_OPS", "DOWNGRADE_OPS", "before", "after")


def load(path: Path) -> LoadedScript:
    """读一个脚本文件。"""
    path = Path(path)
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ScriptError(f"读不了迁移脚本 {path}: {exc}") from exc

    namespace: dict = {"__name__": f"pyefcore_script_{path.stem}", "__file__": str(path)}
    try:
        exec(compile(source, str(path), "exec"), namespace)
    except Exception as exc:
        raise ScriptError(f"迁移脚本 {path.name} 执行失败: {exc}") from exc

    missing = [key for key in _REQUIRED if key not in namespace]
    if missing:
        raise ScriptError(
            f"迁移脚本 {path.name} 缺少 {', '.join(missing)}；"
            "它可能不是 pyefcore 生成的，或是被手工改坏了。"
        )

    before = namespace["before"]
    after = namespace["after"]
    if not isinstance(before, Snapshot) or not isinstance(after, Snapshot):
        raise ScriptError(f"迁移脚本 {path.name} 的 before/after 不是 Snapshot 对象")

    return LoadedScript(
        revision=namespace["revision"],
        down_revision=namespace["down_revision"],
        path=path,
        upgrade_ops=list(namespace["UPGRADE_OPS"]),
        downgrade_ops=list(namespace["DOWNGRADE_OPS"]),
        before=before,
        after=after,
    )


def load_all(versions_dir: Path) -> list[LoadedScript]:
    """读全部脚本并**按迁移链从旧到新**排好序。

    排序依据是 ``down_revision``，不是文件名：``V10`` 与 ``V9`` 按字符串
    排会得到 ``V10 < V9``，顺序一乱，应用迁移的顺序就会错。
    """
    versions_dir = Path(versions_dir)
    if not versions_dir.is_dir():
        return []

    scripts: dict[str, LoadedScript] = {}
    for path in sorted(versions_dir.glob("*.py")):
        if path.name.startswith("_"):
            continue
        script = load(path)
        if script.revision in scripts:
            raise ScriptError(
                f"迁移编号重复: {script.revision} 同时出现在 "
                f"{scripts[script.revision].path.name} 与 {path.name}"
            )
        scripts[script.revision] = script

    return _order(scripts)


def _order(scripts: dict[str, LoadedScript]) -> list[LoadedScript]:
    """沿 ``down_revision`` 串成链，返回旧 → 新的顺序。"""
    if not scripts:
        return []

    children: dict[str | None, list[str]] = {}
    for revision, script in scripts.items():
        children.setdefault(script.down_revision, []).append(revision)

    roots = children.get(None, [])
    if not roots:
        raise ScriptError(
            "没有任何迁移的 down_revision 为空 —— 迁移链断裂了。"
            "通常是因为删掉了第一条迁移，或手改了 down_revision。"
        )
    if len(roots) > 1:
        raise ScriptError(
            f"有 {len(roots)} 条迁移的 down_revision 都是空（{', '.join(roots)}）。"
            "迁移链只能有一个起点。"
        )

    ordered: list[LoadedScript] = []
    seen: set[str] = set()
    frontier = list(roots)
    while frontier:
        revision = frontier.pop(0)
        if revision in seen:
            raise ScriptError(f"迁移链出现环: {revision} 被访问了两次")
        seen.add(revision)
        ordered.append(scripts[revision])
        frontier.extend(children.get(revision, []))

    if len(seen) != len(scripts):
        orphans = sorted(set(scripts) - seen)
        dangling = {
            rev: s.down_revision
            for rev, s in scripts.items()
            if rev in seen and s.down_revision not in scripts and s.down_revision is not None
        }
        detail = f"断链的迁移: {', '.join(orphans)}"
        if dangling:
            detail += f"；down_revision 指向不存在的编号: {dangling}"
        raise ScriptError(detail)

    return ordered


def latest_revision(scripts: list[LoadedScript]) -> str | None:
    """链尾的编号。"""
    return scripts[-1].revision if scripts else None


# --------------------------------------------------------------------------- #
# 编号
# --------------------------------------------------------------------------- #
def next_revision(scripts: list[LoadedScript], style: str = "v") -> str:
    """按风格生成下一个编号。

    - ``v``：``V1`` / ``V2`` / …… 序号 = 现有最大号 + 1
    - ``timestamp``：``20261222113000``，等同 EF Core，字符串排序即时间序
    - ``hash``：8 位十六进制，供老项目延续 Alembic 习惯

    ``v`` 风格下**从现有编号里解析数字取最大值**，不是数文件个数 ——
    删掉中间某条迁移后，个数会小于最大号，按个数生成会撞号。
    """
    if style == "timestamp":
        from datetime import datetime

        return datetime.now().strftime("%Y%m%d%H%M%S")

    if style == "hash":
        import secrets

        while True:
            candidate = secrets.token_hex(4)
            if all(s.revision != candidate for s in scripts):
                return candidate

    highest = 0
    for script in scripts:
        number = _v_number(script.revision)
        if number is not None and number > highest:
            highest = number
    return f"V{highest + 1}"


_V_PATTERN = re.compile(r"^[Vv](\d+)")


def _v_number(revision: str) -> int | None:
    match = _V_PATTERN.match(revision)
    return int(match.group(1)) if match else None


def revision_order(revision: str) -> tuple[int, str]:
    """排序键：``V`` 编号按数字排，其余按字符串。

    ``sorted(["V10", "V9"])`` 会得到 ``["V10", "V9"]`` —— 这正好是错的。
    凡是要按顺序展示迁移的地方都用这个函数。
    """
    number = _v_number(revision)
    return (0, f"{number:012d}") if number is not None else (1, revision)


__all__ = [
    "LoadedScript",
    "ScriptError",
    "latest_revision",
    "load",
    "load_all",
    "next_revision",
    "revision_order",
]
