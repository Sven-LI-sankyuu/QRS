"""从平台包定位源码和仓库，测试移动时无需依赖目录深度。"""

from pathlib import Path

import qrs

BACKEND_ROOT = Path(qrs.__file__).resolve().parents[2]
REPOSITORY_ROOT = BACKEND_ROOT.parent
