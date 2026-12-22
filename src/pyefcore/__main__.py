"""让 ``python -m pyefcore`` 等价于 ``pyefcore`` 命令。"""

from __future__ import annotations

import sys

from pyefcore.cli import main

if __name__ == "__main__":
    sys.exit(main())
