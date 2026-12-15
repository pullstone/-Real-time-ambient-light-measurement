import os
import sys
from pathlib import Path

# 프로젝트 루트를 import 경로에 넣는다 (pip install 없이 테스트 실행).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# GUI 테스트는 화면 없이 실행한다.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
