"""迁移脚本：操作列表 + 模型快照 → 一个可重放的 Python 文件。

为什么脚本内嵌快照
------------------
1. **执行时不 import 用户模型**。0.1.x 的教训：脚本一旦 import 模型，
   模型演进后老迁移就跑不动了 —— 它引用的属性可能已经改名或删掉。
   脚本自包含，才能在任何时候重放。
2. **降级需要目标结构**。SQLite 回退时也要重建表，它必须知道
   "回退到的那一版长什么样"。``down`` 里内嵌的是**迁移前**的快照。
3. **DDL 与快照一起签入 Git**，review 时既能看到要执行的语句，
   也能看到结构差异。

文件形态
--------
::

    \"\"\"V2: 加 author.email\"\"\"

    from __future__ import annotations

    from pyefcore.ops import load

    revision = "V2"
    down_revision = "V1"

    UPGRADE_OPS = load([...])
    DOWNGRADE_OPS = load([...])

    after = Snapshot.from_dict({...})   # 迁移后的完整模型
    before = Snapshot.from_dict({...})  # 迁移前的完整模型

行文一律用字面量，不做任何计算 —— 脚本是历史记录，不是程序。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from pyefcore.model.snapshot import Snapshot
from pyefcore.ops import MigrationOperation, dump

#: 脚本文件模板。占位符用 ``$`` 前缀，避免与 Python 的 ``{}`` 混淆。
_TEMPLATE = '''"""{title}

Revision: {revision}
Revises: {down_revision}

本文件由 pyefcore 生成。不要手改快照部分 —— 它是 diff 的基准，
改错了下次 add 会算出错误的差异。要改结构请改模型后重新 add。

脚本刻意**不 import 用户模型**：模型会继续演进，而这条迁移必须永远能重放。
"""

from __future__ import annotations

from pyefcore.model import Snapshot
from pyefcore.ops import load

revision = {revision!r}
down_revision = {down_revision!r}

#: 正向操作（旧结构 → 新结构）
UPGRADE_OPS = load({upgrade_ops})

#: 反向操作（新结构 → 旧结构）。不可逆的操作在这里缺席。
DOWNGRADE_OPS = load({downgrade_ops})

#: 本迁移执行**之前**的完整模型。降级时按它重建。
before = Snapshot.from_dict({before})

#: 本迁移执行**之后**的完整模型。升级时按它重建。
after = Snapshot.from_dict({after})
'''

#: 文件名里不允许出现的字符（Windows 与 POSIX 的并集）。
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass(frozen=True)
class Script:
    """一个已生成的迁移脚本的内容（还没落盘）。"""

    revision: str
    down_revision: str | None
    title: str
    upgrade_ops: list[MigrationOperation]
    downgrade_ops: list[MigrationOperation]
    before: Snapshot
    after: Snapshot

    @property
    def filename(self) -> str:
        """脚本文件名。``V1`` + 标题 ``init`` → ``V1_init.py``。

        标题只做轻度清洗：它来自命令行，可能带空格或斜杠，
        直接当文件名会在 Windows 上抛 OSError。

        **标题里已经带了编号就不再加前缀**：``pyefcore add V1`` 是很自然的
        输入，加前缀会得到 ``V1_V1.py``。这类重复看得见但改起来烦人，
        所以在生成时就消掉。
        """
        safe = _UNSAFE.sub("_", self.title).strip().replace(" ", "_")
        safe = safe[:60]
        if not safe or safe.lower() == self.revision.lower():
            return f"{self.revision}.py"
        return f"{self.revision}_{safe}.py"

    def render(self) -> str:
        """生成脚本文本。"""
        return _TEMPLATE.format(
            title=f"{self.revision}: {self.title}",
            revision=self.revision,
            down_revision=self.down_revision,
            upgrade_ops=_literal(dump(self.upgrade_ops)),
            downgrade_ops=_literal(dump(self.downgrade_ops)),
            before=_literal(self.before.to_dict()),
            after=_literal(self.after.to_dict()),
        )


def write(script: Script, versions_dir: Path) -> Path:
    """把脚本写进 ``versions/`` 目录，返回文件路径。

    目录不存在时创建：第一次 ``add`` 时项目可能还没建 ``versions/``。
    """
    versions_dir.mkdir(parents=True, exist_ok=True)
    path = versions_dir / script.filename
    path.write_text(script.render(), encoding="utf-8")
    return path


def _literal(value) -> str:
    """把数据结构渲染成可读、且**保证合法**的 Python 字面量。

    不用 ``repr()``：它输出单行超长字符串，diff 时完全看不出改了什么。
    也不用"``json.dumps`` + 字符串替换 ``true``/``null``"：那样会把
    值里本来就含 ``": true"`` 的字符串一起改坏。``pprint`` 出来的就是
    Python 字面量语法，天然合法，且能按宽度折行。
    """
    import pprint

    return pprint.pformat(value, width=96, sort_dicts=False, compact=False)
