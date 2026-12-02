"""保管仓存储预算接口的语义别名模块，实现见 :mod:`conservault.collections.space`。"""

from .space import (
    MAX_CANDIDATES,
    build_report,
    check_bytes,
    check_digests,
    manage,
    scan_vault,
    set_policy,
    status,
)

__all__ = [
    "MAX_CANDIDATES", "build_report", "check_bytes", "check_digests", "manage",
    "scan_vault", "set_policy", "status",
]
