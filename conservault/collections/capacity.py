"""容量预算接口的语义别名模块，实现见 :mod:`conservault.collections.space`。"""

from .space import (
    MAX_CANDIDATES,
    build_report,
    check_bytes,
    check_digests,
    manage,
    parse_policy_form,
    policy_row,
    policy_view,
    preflight,
    read_policy_file,
    scan_vault,
    set_capacity,
    set_policy,
    status,
)

__all__ = [
    "MAX_CANDIDATES", "build_report", "check_bytes", "check_digests", "manage",
    "parse_policy_form", "policy_row", "policy_view", "preflight",
    "read_policy_file", "scan_vault", "set_capacity", "set_policy", "status",
]
