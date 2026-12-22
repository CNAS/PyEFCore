"""迁移脚本的读写。

- ``writer``：操作列表 + 模型快照 → 一个自包含的 Python 文件
- ``loader``：文件 → 操作列表 + 快照，并按 ``down_revision`` 串成链

脚本**不 import 用户模型**：模型会继续演进，而迁移必须永远能重放。
"""

from __future__ import annotations

from pyefcore.script.loader import (
    LoadedScript,
    ScriptError,
    latest_revision,
    load,
    load_all,
    next_revision,
    revision_order,
)
from pyefcore.script.writer import Script, write

__all__ = [
    "LoadedScript",
    "Script",
    "ScriptError",
    "latest_revision",
    "load",
    "load_all",
    "next_revision",
    "revision_order",
    "write",
]
