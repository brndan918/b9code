import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 舊版設計的測試保留在 tests/legacy/，不納入收集（見該目錄的 README.md）
collect_ignore_glob = ["legacy/*"]
