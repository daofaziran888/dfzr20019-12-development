"""复核权限目录：检修复核员资格与设备/桥段授权范围。

职责分离规则：
- 计量员（登记人）只负责录入与提交更正草案，不能代行复核签认；
- 只有目录内「合格」的检修复核员才能签认或改办，且资格只覆盖分配给他的
  设备（传感器编号）或桥段（安装桥段）；
- 未授权角色对复核环节只读，任何写操作都会被拒绝。
"""
from __future__ import annotations

from typing import Any, Iterable

REVIEWER_ROLE = "检修复核员"
REGISTRAR_ROLE = "计量员"
READONLY_ROLES = frozenset({"访客", "资料员", "只读账号", "送审专员"})

# 复核员目录：资格与授权范围在业务配置中维护，不由登记数据自行声明。
REVIEWER_DIRECTORY: dict[str, dict[str, Any]] = {
    "RV-1001": {
        "姓名": "周检修",
        "角色": REVIEWER_ROLE,
        "合格": True,
        "授权范围": ["SENS-0001", "SENS-1001", "SEG-A01"],
    },
    "RV-1002": {
        "姓名": "吴桥段",
        "角色": REVIEWER_ROLE,
        "合格": True,
        "授权范围": ["SENS-1002", "SEG-A02"],
    },
    "RV-1003": {
        "姓名": "见习员",
        "角色": REVIEWER_ROLE,
        "合格": False,
        "授权范围": [],
    },
}


class ReviewError(Exception):
    """复核业务异常：携带 HTTP 状态码与结构化 detail，供路由层转换。"""

    def __init__(self, status: int, reason: str, **detail: Any):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.detail = {"reason": reason, **detail}


def reviewer_record(reviewer_id: str) -> dict[str, Any] | None:
    return REVIEWER_DIRECTORY.get(str(reviewer_id).strip())


def scope_of(reviewer_id: str) -> dict[str, Any]:
    """返回复核员资格视图；未知人员按无资格、无范围处理。"""
    record = reviewer_record(reviewer_id)
    if record is None:
        return {
            "复核员": reviewer_id,
            "姓名": None,
            "角色": None,
            "合格": False,
            "授权范围": [],
        }
    return {
        "复核员": reviewer_id,
        "姓名": record["姓名"],
        "角色": record["角色"],
        "合格": record["合格"],
        "授权范围": list(record["授权范围"]),
    }


def assert_registrar(operator_id: str, role: str, record_owner: str) -> None:
    """登记类写操作只允许记录的登记人（计量员）本人发起。"""
    role = str(role or "").strip()
    operator_id = str(operator_id or "").strip()
    if role in READONLY_ROLES:
        raise ReviewError(403, "该角色仅授予只读权限，不能登记或提交校准材料")
    if role != REGISTRAR_ROLE:
        raise ReviewError(403, f"只有{REGISTRAR_ROLE}可以登记校准材料，当前角色为「{role or '未知'}」")
    if record_owner and operator_id != str(record_owner).strip():
        raise ReviewError(403, "只能由本记录的登记人操作，不能代他人提交")


def assert_can_signoff(
    *,
    registrar_id: str,
    registrar_role: str,
    reviewer_id: str,
    scope_targets: Iterable[str],
) -> dict[str, Any]:
    """校验双人签认资格，返回命中的复核员目录记录。

    校验项：角色合法性、复核资格、登记/复核职责分离、设备或桥段授权范围。
    """
    registrar_id = str(registrar_id or "").strip()
    reviewer_id = str(reviewer_id or "").strip()
    registrar_role = str(registrar_role or "").strip()

    if registrar_role != REGISTRAR_ROLE:
        raise ReviewError(403, f"登记方必须是{REGISTRAR_ROLE}，当前角色为「{registrar_role or '未知'}」")
    if not registrar_id:
        raise ReviewError(403, "缺少登记人，无法组成双人签认")
    if not reviewer_id:
        raise ReviewError(403, "缺少复核员，双人签认不成立")
    if registrar_id == reviewer_id:
        raise ReviewError(403, "登记人不能代签，复核员必须是另一位合格人员")

    record = reviewer_record(reviewer_id)
    if record is None:
        raise ReviewError(403, "该人员不在检修复核员目录内，未授权角色只读")
    if record["角色"] in READONLY_ROLES:
        raise ReviewError(403, "该角色仅授予只读权限，不能执行复核签认")
    if record["角色"] != REVIEWER_ROLE:
        raise ReviewError(403, f"只有{REVIEWER_ROLE}可以复核签认，当前角色为「{record['角色']}」")
    if not record["合格"]:
        raise ReviewError(403, "该复核员尚未取得合格复核资格，不能签认或改办")

    targets = {str(target).strip() for target in scope_targets if str(target or "").strip()}
    granted = set(record["授权范围"])
    if not targets:
        raise ReviewError(403, "校准记录缺少设备或桥段标识，无法匹配复核授权范围")
    if not targets & granted:
        raise ReviewError(
            403,
            "复核资格只覆盖分配给该复核员的设备或桥段，本记录不在授权范围内",
            授权范围=sorted(granted),
            记录范围=sorted(targets),
        )
    return record


def can_review(reviewer_id: str, scope_targets: Iterable[str]) -> bool:
    """非异常版资格判断，供只读场景查询使用。"""
    try:
        assert_can_signoff(
            registrar_id="__probe__",
            registrar_role=REGISTRAR_ROLE,
            reviewer_id=reviewer_id,
            scope_targets=scope_targets,
        )
    except ReviewError:
        return False
    return True
