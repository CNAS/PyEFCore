"""版本号单独放一个模块，供 ``pyefcore/__init__`` 与内部模块共同引用。

这样 ``cli.py`` 拿版本号时不必 import ``pyefcore`` 包本身，
避免 ``__init__`` → ``cli`` → ``__init__`` 的循环导入。
"""

from __future__ import annotations

__version__ = "0.3.1"
