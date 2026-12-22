"""异常类型。"""

from __future__ import annotations


class PyEFCoreError(Exception):
    """pyefcore 的基类异常。"""


class NotInitializedError(PyEFCoreError):
    """没找到 ``migrations/versions/`` 目录。

    提示用户先 ``pyefcore init`` 或在项目根目录执行。
    """


class ModelNotFoundError(PyEFCoreError):
    """``pyefcore.toml`` 里的 ``metadata`` 指不到可用的 ``MetaData``。"""


class HistoryTableError(PyEFCoreError):
    """历史表读写失败（权限不足、表结构被改坏）。"""
