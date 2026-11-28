"""pytest 输出计数解析（agent 阶段与隐藏评分共用）。

兼容三种输出形态：
1. 标准汇总：``5 passed in 0.1s`` / ``2 passed, 3 failed``
2. ``-q`` 点号行：``......``
3. ``-qq``（pyproject addopts=-q 叠加命令行 -q）：只有点号 + 行尾 ``[100%]``，
   **无汇总行**——必须剥掉进度标记再数点，否则计 0/0 误导 reviewer
"""

from __future__ import annotations

import re

# pytest -q 进度字符：. 通过 / F 失败 / E 错误 / s 跳过 / x 预期失败
_PROGRESS_CHARS = frozenset(".FEsx")
_PROGRESS_SUFFIX = re.compile(r"\s*\[\s*\d+%\]\s*$")


def parse_pytest_counts(output: str) -> tuple[int, int]:
    """从 pytest 输出解析 (passed, failed)。解析不到时返回 (0, 0)。"""
    passed = failed = 0
    m = re.search(r"(\d+)\s+passed", output)
    if m:
        passed = int(m.group(1))
    m = re.search(r"(\d+)\s+failed", output)
    if m:
        failed = int(m.group(1))
    if passed == 0 and failed == 0:
        # 无汇总行：逐行剥掉 [NN%] 后按点号统计（-q / -qq）
        for line in output.splitlines():
            stripped = _PROGRESS_SUFFIX.sub("", line.strip())
            if stripped and set(stripped) <= _PROGRESS_CHARS:
                failed += stripped.count("F") + stripped.count("E")
                passed += stripped.count(".")
                break
    return passed, failed
