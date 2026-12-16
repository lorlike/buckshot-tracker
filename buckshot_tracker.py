"""PyInstaller 打包入口：等价于 `python -m app`（打包后双击运行的起点）。"""

from __future__ import annotations

import sys

from app.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
