"""逐条应用迁移，DDL 与历史记录**同一个事务**。

这是自研最直接的一个收益
------------------------
0.1.x 建在 Alembic 上：Alembic 管自己的事务，历史表另开连接写，
于是存在一个窗口 —— 迁移生效了但历史没记上，下次会重跑一条已执行的迁移。
当时的处理只能是"事后告知"，改不了。

自研之后两者在同一个 ``engine.begin()`` 里：

    with engine.begin() as conn:
        dialect.apply(conn, ops, before=..., after=...)
        repository.insert(conn, revision, product_version)

任一步失败，整条回滚，历史里不会留下"其实没生效"的记录。

为什么用 ``engine.begin()`` 但仍要手动处理 SQLite 的 PRAGMA
-----------------------------------------------------------
SQLite 的 ``PRAGMA foreign_keys`` 在**事务内设置是静默无效的**（SQLite
官方行为，不报错也不生效）。而重建表必须先关外键，否则中途会有悬空引用。
所以 SQLite 上必须在 ``begin()`` 之前把外键关掉，结束后恢复。

为什么历史表在事务内建
----------------------
``repository.insert`` 之前要 ``ensure``（建表）。放在同一个事务里，
表不存在时能顺手建好；放到事务外则会出现"建了表但迁移失败"的空表，
虽然无害，但会让"历史表存在"这件事失去信息量。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.engine import Connection, Engine

from pyefcore import config as config_module
from pyefcore.config import Settings
from pyefcore.errors import PyEFCoreError
from pyefcore.model.snapshot import Snapshot
from pyefcore.ops import MigrationOperation
from pyefcore.script.loader import LoadedScript, latest_revision, load_all, revision_order
from pyefcore.sql import Dialect, dialect_for
from pyefcore.store.repository import HistoryRepository, repository_for


@dataclass(frozen=True)
class AppliedStep:
    """一步的结果：应用了哪条、往哪个方向、花了多久。"""

    revision: str
    title: str
    direction: str
    duration_ms: int

    def render(self) -> str:
        verb = "Applying" if self.direction == "up" else "Reverting"
        # 标题常常就是编号本身（``add V1`` 生成的 ``V1.py``），
        # 拼上编号会输出 "migration 'V1' V1"，看起来像个 bug。
        if not self.title or self.title.lower() == self.revision.lower():
            return f"{verb} migration '{self.revision}'"
        return f"{verb} migration '{self.revision}' {self.title}"


@dataclass
class RunResult:
    """一次 ``update`` 的整体结果。"""

    steps: list[AppliedStep] = field(default_factory=list)
    failed_revision: str | None = None
    error: BaseException | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def total_ms(self) -> int:
        return sum(step.duration_ms for step in self.steps)


class Migrator:
    """在一个已定位的迁移目录上执行迁移。

    与 ``engine.py``（0.1.x 的 Alembic 版）的区别：这里没有 Alembic，
    执行的就是脚本里那份操作列表，离线 ``script`` 导出的 SQL 与它一一对应。
    """

    def __init__(
        self,
        engine: Engine | None,
        versions_dir: Path,
        *,
        settings: Settings | None = None,
        product_version: str = "",
        dialect_name: str | None = None,
    ) -> None:
        """:param engine: 在线执行时的引擎。``script`` 可以传 ``None``。
        :param dialect_name: 离线渲染时的方言名。传了 ``engine`` 就自动取。
        """
        if engine is None and dialect_name is None:
            raise ValueError(
                "Migrator 需要 engine（在线执行）或 dialect_name（离线渲染）其中之一"
            )
        self.engine = engine
        self.versions_dir = Path(versions_dir)
        self.settings = settings or Settings()
        self.product_version = product_version
        self._repository: HistoryRepository = repository_for(self.settings)
        self._dialect: Dialect = dialect_for(engine, dialect_name)

    # ---- 查询 ---------------------------------------------------------
    def scripts(self) -> list[LoadedScript]:
        return load_all(self.versions_dir)

    def applied(self, connection: Connection | None = None) -> list[str]:
        """已应用的编号，按应用顺序。"""
        if connection is not None:
            return self._repository.applied(connection)
        with self._require_engine().connect() as conn:
            return self._repository.applied(conn)

    def pending(self) -> list[LoadedScript]:
        """还没应用的脚本，旧 → 新。"""
        applied = set(self.applied())
        return [s for s in self.scripts() if s.revision not in applied]

    # ---- 执行 ---------------------------------------------------------
    def upgrade(self, target: str | None = None) -> RunResult:
        """前进到 ``target``（``None`` = 最新）。逐条执行、逐条记录。"""
        result = RunResult()
        scripts = self.scripts()
        if not scripts:
            return result

        plan = self._plan_upgrade(scripts, target or latest_revision(scripts))
        if plan is None:
            result.error = PyEFCoreError(f"找不到迁移 {target!r}")
            return result

        applied = set(self.applied())
        for script in plan:
            if script.revision in applied:
                continue
            step = self._apply_one(
                script,
                direction="up",
                ops=script.upgrade_ops,
                before=script.before,
                after=script.after,
            )
            if isinstance(step, AppliedStep):
                result.steps.append(step)
            else:
                result.failed_revision = script.revision
                result.error = step
                return result
        return result

    def downgrade(self, target: str | None = None) -> RunResult:
        """回退到 ``target`` 之前（``None`` / ``base`` = 空库）。"""
        result = RunResult()
        scripts = self.scripts()
        if not scripts:
            return result

        applied = set(self.applied())
        to_revert = [s for s in reversed(scripts) if s.revision in applied]

        if target and target not in {"base", "0"}:
            # 回退到 target：target 及更早的保留，比它新的全部撤掉
            keep = {s.revision for s in scripts if revision_order(s.revision) <= revision_order(target)}
            if target not in {s.revision for s in scripts}:
                result.error = PyEFCoreError(f"找不到迁移 {target!r}")
                return result
            to_revert = [s for s in to_revert if s.revision not in keep]

        for script in to_revert:
            step = self._apply_one(
                script,
                direction="down",
                ops=script.downgrade_ops,
                before=script.after,
                after=script.before,
            )
            if isinstance(step, AppliedStep):
                result.steps.append(step)
            else:
                result.failed_revision = script.revision
                result.error = step
                return result
        return result

    # ---- 离线导出 -----------------------------------------------------
    def script(self, target: str | None = None, *, direction: str = "up") -> str:
        """渲染纯 SQL，**不连库**。

        走的是与 ``upgrade`` 完全相同的 ``Dialect.plan``，所以导出的 DDL
        与实际执行的一字不差。这一点必须成立，否则导出的脚本拿去 DBA
        审一遍、实际执行的又是另一套，等于没审。

        只在需要"每个迁移自己的 before/after"时才需要脚本内嵌的快照，
        所以这里不读数据库、不读历史表 —— 纯文件运算。
        """
        scripts = self.scripts()
        if not scripts:
            return ""

        if direction == "up":
            plan = self._plan_upgrade(scripts, target or latest_revision(scripts) or "")
            if plan is None:
                raise PyEFCoreError(f"找不到迁移 {target!r}")
            chunks = [
                (s, s.upgrade_ops, s.before, s.after) for s in plan
            ]
        else:
            # ``cutoff`` 之前（不含）的保留，之后的全部回退。
            # 不给 target 或给 base/0 都表示"从最新一路退到空库"，所以是 0 ——
            # 用 ``len(scripts)`` 会让切片为空，导出一份什么都不做的脚本。
            cutoff = 0
            if target and target.lower() not in {"base", "0", "empty", "none"}:
                revisions = [s.revision for s in scripts]
                if target not in revisions:
                    raise PyEFCoreError(f"找不到迁移 {target!r}")
                cutoff = revisions.index(target) + 1
            reverted = list(reversed(scripts[cutoff:]))
            chunks = [(s, s.downgrade_ops, s.after, s.before) for s in reverted]

        lines: list[str] = []
        for script, ops, before, after in chunks:
            lines.append(f"-- {script.revision}: {script.title}")
            statements = self._dialect.render(ops, before=before, after=after)
            if not statements:
                lines.append("-- （无操作）")
            for statement in statements:
                lines.append(_terminated(statement))
            lines.append("")

        return "\n".join(lines).rstrip() + "\n"

    # ---- 内部 ---------------------------------------------------------
    def _plan_upgrade(self, scripts: list[LoadedScript], target: str) -> list[LoadedScript] | None:
        revisions = [s.revision for s in scripts]
        if target not in revisions:
            return None
        cutoff = revisions.index(target)
        return scripts[: cutoff + 1]

    def _apply_one(
        self,
        script: LoadedScript,
        *,
        direction: str,
        ops: list[MigrationOperation],
        before: Snapshot,
        after: Snapshot,
    ) -> AppliedStep | BaseException:
        """执行一条迁移。返回 ``AppliedStep`` 表示成功，返回异常表示失败。

        整段在一个事务里：DDL 与历史行同生共死。
        """
        started = time.perf_counter()

        try:
            if direction == "down" and not ops and script.upgrade_ops:
                # 上行有实际改动、下行却空着，说明这条迁移不可逆。静默跑完会
                # 删掉历史行、结构却还在 —— 那是最坏的结果：库说"未应用"，
                # 实际表已经变了。
                raise PyEFCoreError(
                    f"迁移 {script.revision} 没有可执行的回退操作（不可逆）。\n"
                    "修法：在脚本的 DOWNGRADE_OPS 里补上撤销逻辑，"
                    "或明确接受这条迁移不能回退、不要执行 downgrade。"
                )

            self._run_atomically(script.revision, direction, ops, before=before, after=after)
        except BaseException as exc:  # noqa: BLE001 - 逐条失败要如实返回
            return exc

        elapsed = int((time.perf_counter() - started) * 1000)
        return AppliedStep(script.revision, script.title, direction, elapsed)

    def _run_atomically(
        self,
        revision: str,
        direction: str,
        ops: list[MigrationOperation],
        *,
        before: Snapshot,
        after: Snapshot,
    ) -> None:
        """DDL 与历史行在**同一个事务**里。

        这是本模块存在的理由：0.1.x 建在 Alembic 上做不到这一点，
        只能事后告知"迁移可能生效了但没记上"。
        """
        if getattr(self._dialect, "needs_foreign_keys_off", False):
            # SQLite：PRAGMA foreign_keys 在事务内设置是静默无效的，
            # 必须先在 autocommit 连接上关掉，再开事务做 DDL。
            self._pragma(False)
            try:
                with self._require_engine().begin() as conn:
                    self._dialect.apply(conn, ops, before=before, after=after)
                    self._check_foreign_keys(conn)
                    self._write_history(conn, revision, direction)
            finally:
                self._pragma(True)
            return

        with self._require_engine().begin() as conn:
            self._dialect.apply(conn, ops, before=before, after=after)
            self._write_history(conn, revision, direction)

    def _require_engine(self) -> Engine:
        """在线操作必须有 engine。

        离线构造（只给 ``dialect_name``）时调到这里说明用法错了：
        直接抛 ``AttributeError: 'NoneType' has no attribute ...`` 会让用户
        以为是库的 bug，明确提示才找得到方向。
        """
        if self.engine is None:
            raise PyEFCoreError(
                "这个 Migrator 是离线构造的（只有 dialect_name），不能连库执行。\n"
                "离线只能调用 script()；要执行迁移请用 create_engine(...) 建 engine 再传入。"
            )
        return self.engine

    def _write_history(self, connection: Connection, revision: str, direction: str) -> None:
        """写历史行，**必须**在调用方的事务里。

        ``up`` 插一行（已应用），``down`` 删那行（不再应用）——
        与 EF Core 的历史表语义一致（记的是状态，不是流水账）；
        表名默认 ``__PyEFMigrationsHistory``，列结构与 EF Core 相同。
        """
        self._repository.ensure(connection)
        if direction == "up":
            self._repository.insert(connection, revision, self.product_version)
        else:
            self._repository.remove(connection, revision)

    def _pragma(self, enabled: bool) -> None:
        """在事务外设置 SQLite 的 ``foreign_keys``。

        用 ``AUTOCOMMIT`` 隔离级别执行：默认隔离级别下 SQLAlchemy 会隐式
        开事务，PRAGMA 就落在事务里，静默失效。
        """
        from sqlalchemy import text

        with self._require_engine().connect() as conn:
            auto = conn.execution_options(isolation_level="AUTOCOMMIT")
            auto.execute(text(f"PRAGMA foreign_keys={'ON' if enabled else 'OFF'}"))
            auto.close()

    @staticmethod
    def _check_foreign_keys(connection: Connection) -> None:
        """重建表之后确认没有悬空引用。有就抛错，让整条迁移回滚。"""
        from sqlalchemy import text

        rows = connection.execute(text("PRAGMA foreign_key_check")).fetchall()
        if rows:
            raise PyEFCoreError(
                f"重建表后存在 {len(rows)} 条悬空外键引用，迁移已回滚：\n"
                + "\n".join(f"  表 {row[0]} 的外键指向 {row[2]}" for row in rows[:5])
            )


def settings_for(versions_dir: Path) -> Settings:
    """按项目根（``versions/`` 的上两级）读 ``pyefcore.toml``。"""
    root = Path(versions_dir).resolve().parent.parent
    return config_module.load(root / config_module.TOML_NAME)


def _terminated(statement: str) -> str:
    """补上分号。SQLAlchemy 渲染的语句带不带 ``;`` 取决于构造类型，
    直接拼进一个脚本文件会出现"半条语句"，粘贴执行时很难排查。"""
    text = statement.strip()
    if not text:
        return ""
    return text if text.endswith(";") else f"{text};"


__all__ = ["AppliedStep", "Migrator", "RunResult", "settings_for"]
