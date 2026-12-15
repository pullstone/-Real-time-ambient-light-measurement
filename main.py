"""실행 진입점. `python main.py --simulate` 또는 PyInstaller 빌드 대상."""

import sys

from luxmon.app import main

if __name__ == "__main__":
    sys.exit(main())
