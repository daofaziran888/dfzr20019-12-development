"""校准记录领域服务：登记 + 独立复核的双人签认流程。

与通用模块不同，校准材料不能「登记即确认」：
计量员录入后必须由另一位合格检修复核员在其授权设备/桥段范围内签认，
归集批次才允许把它作为校准依据。签认以不可变回执 + 版本历史留存，
更正草案与签认并发时，原签认内容始终可核对、可按原版本复算。
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from app.services.base import BaseModuleService
from app.services.review_auth import (
    REGISTRAR_ROLE,
    ReviewError,
    assert_can_signoff,
    assert_registrar,
    reviewer_record,
)
from app.store import store


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_coefficient(value: Any, label: str = "校准系数") -> Decimal:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise ReviewError(422, f"{label}不是有效数值：{value!r}")
    if not number.is_finite() or number <= 0:
        raise ReviewError(422, f"{label}必须为正数：{value!r}")
    return number


class CalibrationService(BaseModuleService):
    MODULE = "calibration"
    ENTITY = "校准记录"
    OPERATION_TERM = "登记校准"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "传感器编号", "校准方法", "校准系数", "校准日期", "登记编号", "负责人",
        "生效版本", "备注说明", "登记人", "登记人角色", "当前系数", "待更正系数",
        "系数版本", "最新回执编号", "可用于归集", "拒用原因",
    ]
    REQUIRED_FIELDS = ["传感器编号", "校准方法", "校准系数"]
    STATUS_ORDER = ["草稿", "待确认", "待复核", "已确认", "已撤回"]
    # 登记校准不再直通「已确认」，确认只能走第二人复核签认。
    ACTION_RULES = {"提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------ 登记
    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is None:
            return entry, missing
        coefficient = parse_coefficient(entry.get("校准系数"))
        entry["登记人"] = str(values.get("登记人") or values.get("负责人") or "").strip()
        entry["登记人角色"] = str(values.get("登记人角色") or REGISTRAR_ROLE).strip()
        entry["校准编号"] = entry.get("登记编号") or f"CAL-{entry['id']:04d}"
        entry["登记编号"] = entry["校准编号"]
        entry["当前系数"] = format(coefficient, "f")
        entry["待更正系数"] = None
        entry["系数版本"] = 1
        entry["签认列表"] = []
        entry["更正记录"] = []
        entry["最新回执编号"] = None
        entry["可用于归集"] = False
        entry["拒用原因"] = "校准材料已登记，尚未取得第二人独立复核签认，补审合格后方可使用"
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 通用动作里禁止登记即确认；确认动作统一由复核签认入口承接。
        if action == "登记校准":
            return None, "校准材料必须经另一位合格检修复核员签认，不允许登记即确认"
        return super().run_action(entry_id, action)

    # ------------------------------------------------------- 设备/桥段授权范围
    def scope_targets(self, entry: dict[str, Any]) -> list[str]:
        targets = [str(entry.get("传感器编号") or "").strip()]
        for sensor in store.read_fresh("sensor"):
            if str(sensor.get("传感器编号") or "").strip() == targets[0]:
                segment = str(sensor.get("安装桥段") or "").strip()
                if segment:
                    targets.append(segment)
                break
        return [target for target in targets if target]

    # ------------------------------------------------------------- 双人签认
    def signoff(
        self,
        entry_id: int,
        *,
        registrar_id: str,
        registrar_role: str,
        reviewer_id: str,
        seen_coefficient: Any,
        expected_version: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """执行双人签认，返回 (回执, 是否为本次新建)。重发同一签认只给一份回执。"""
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                raise ReviewError(404, f"{self.ENTITY} {entry_id} 不存在或已归档")
            if entry["status"] == "已撤回":
                raise ReviewError(409, "校准记录已撤回，不能再签认")

            assert_can_signoff(
                registrar_id=registrar_id,
                registrar_role=registrar_role,
                reviewer_id=reviewer_id,
                scope_targets=self.scope_targets(entry),
            )
            if str(entry.get("登记人") or "").strip() != str(registrar_id).strip():
                raise ReviewError(403, "提交的登记人与本记录登记人不一致，不能代他人送签")

            seen = parse_coefficient(seen_coefficient)
            seen_text = format(seen, "f")
            current_version = int(entry["系数版本"])
            if expected_version is not None and int(expected_version) != current_version:
                raise ReviewError(
                    409,
                    "签认依据的版本已变化：登记人可能已并发提交更正草案",
                    当前版本=current_version,
                    提交版本=int(expected_version),
                    草案系数=entry.get("待更正系数") or entry.get("当前系数"),
                )

            draft_text = str(entry.get("待更正系数") or entry.get("当前系数") or "").strip()
            if seen_text != draft_text:
                raise ReviewError(
                    409,
                    "复核员实看系数与当前版本草案不一致，签认未受理；原签认内容仍可核对",
                    实看系数=seen_text,
                    当前草案系数=draft_text,
                    系数版本=current_version,
                )

            # 幂等：同一复核员对同一版本、同一实签系数的重发，只返回原回执。
            for receipt in entry["签认列表"]:
                if (
                    receipt["复核员"] == str(reviewer_id).strip()
                    and int(receipt["系数版本"]) == current_version
                ):
                    if receipt["实签系数"] == seen_text:
                        return receipt, False
                    raise ReviewError(
                        409,
                        "该版本已由该复核员按另一系数签认，原签认内容仍可核对，不能覆盖",
                        原签认系数=receipt["实签系数"],
                        原回执编号=receipt["回执编号"],
                    )

            directory = reviewer_record(reviewer_id)
            granted = set(directory["授权范围"])
            receipt = {
                "回执编号": f"RC-{entry_id}-{current_version}-{str(reviewer_id).strip()}",
                "校准编号": entry["校准编号"],
                "校准记录": entry_id,
                "登记人": str(registrar_id).strip(),
                "复核员": str(reviewer_id).strip(),
                "复核员姓名": directory["姓名"],
                "复核员角色": directory["角色"],
                "实签系数": seen_text,
                "签认时草案系数": draft_text,
                "系数版本": current_version,
                "签认时刻": _now(),
                "授权范围依据": sorted(granted & set(self.scope_targets(entry))),
                "幂等键": f"{entry_id}:{current_version}:{str(reviewer_id).strip()}:{seen_text}",
            }
            entry["签认列表"].append(receipt)

            # 实签系数落为当前生效系数；待复核的更正草案随之转正。
            entry["当前系数"] = seen_text
            entry["校准系数"] = seen_text
            entry["待更正系数"] = None
            for amendment in reversed(entry["更正记录"]):
                if int(amendment["新版本"]) == current_version and amendment["状态"] == "待复核":
                    amendment["状态"] = "已复核"
                    amendment["复核员"] = receipt["复核员"]
                    amendment["回执编号"] = receipt["回执编号"]
                    amendment["办结时刻"] = receipt["签认时刻"]
                    break

            entry["最新回执编号"] = receipt["回执编号"]
            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            entry["可用于归集"] = True
            entry["拒用原因"] = None
            return receipt, True

    # ------------------------------------------------------------- 系数更正
    def submit_amendment(
        self,
        entry_id: int,
        *,
        operator_id: str,
        operator_role: str,
        draft_coefficient: Any,
        reason: str | None = None,
    ) -> dict[str, Any]:
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                raise ReviewError(404, f"{self.ENTITY} {entry_id} 不存在或已归档")
            assert_registrar(operator_id, operator_role, entry.get("登记人"))
            if entry["status"] == "已撤回":
                raise ReviewError(409, "校准记录已撤回，不能提交更正")

            draft = parse_coefficient(draft_coefficient, "更正草案系数")
            draft_text = format(draft, "f")

            # 尚未取得任何签认：仍属登记人自己的草稿，可直接更正，不产生新版本。
            if not entry["签认列表"]:
                original = entry["当前系数"]
                entry["当前系数"] = draft_text
                entry["校准系数"] = draft_text
                entry["拒用原因"] = "校准材料已登记，尚未取得第二人独立复核签认，补审合格后方可使用"
                entry["更正记录"].append({
                    "申请编号": f"AM-{entry_id}-{len(entry['更正记录']) + 1}",
                    "原系数": original,
                    "草案系数": draft_text,
                    "新版本": entry["系数版本"],
                    "申请人": str(operator_id).strip(),
                    "申请时刻": _now(),
                    "状态": "草稿内更正",
                    "原因": reason,
                })
                return entry

            if entry.get("待更正系数"):
                raise ReviewError(
                    409,
                    "已有待复核的系数更正，不能并发提交新草案；请等待签认或先驳回",
                    待复核草案=entry["待更正系数"],
                )

            new_version = int(entry["系数版本"]) + 1
            amendment = {
                "申请编号": f"AM-{entry_id}-{new_version}",
                "原系数": entry["当前系数"],
                "草案系数": draft_text,
                "新版本": new_version,
                "申请人": str(operator_id).strip(),
                "申请时刻": _now(),
                "状态": "待复核",
                "原因": reason,
            }
            entry["更正记录"].append(amendment)
            entry["待更正系数"] = draft_text
            entry["系数版本"] = new_version
            entry["status"] = "待复核"
            entry["pending"] = True
            # 原签认仍可核对，但在新版本复核完成前不得用于新的归集批次。
            entry["可用于归集"] = False
            entry["拒用原因"] = (
                f"存在待复核的系数更正（v{new_version} 草案 {draft_text}），"
                "需合格复核员签认后方可使用；原版本可按原回执复算"
            )
            return entry

    def reject_amendment(
        self,
        entry_id: int,
        *,
        reviewer_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """只有合格复核员可改办：驳回更正草案，恢复到上一实签版本。"""
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                raise ReviewError(404, f"{self.ENTITY} {entry_id} 不存在或已归档")
            assert_can_signoff(
                registrar_id=entry.get("登记人") or "__probe__",
                registrar_role=REGISTRAR_ROLE,
                reviewer_id=reviewer_id,
                scope_targets=self.scope_targets(entry),
            )
            pending = next(
                (item for item in reversed(entry["更正记录"]) if item["状态"] == "待复核"),
                None,
            )
            if pending is None or not entry.get("待更正系数"):
                raise ReviewError(409, "当前没有待复核的更正草案")
            entry["待更正系数"] = None
            entry["系数版本"] = int(pending["新版本"]) - 1
            pending["状态"] = "驳回"
            pending["复核员"] = str(reviewer_id).strip()
            pending["办结时刻"] = _now()
            pending["驳回原因"] = reason
            last_receipt = entry["签认列表"][-1]
            entry["当前系数"] = last_receipt["实签系数"]
            entry["校准系数"] = last_receipt["实签系数"]
            entry["status"] = "已确认"
            entry["pending"] = False
            entry["可用于归集"] = True
            entry["拒用原因"] = None
            return entry

    # ------------------------------------------------------------- 回执与版本
    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        # 对外查询始终读最新已提交数据，不被调用方的活动事务快照影响。
        return store.find_fresh(self.MODULE, entry_id)

    def receipt(self, entry_id: int, receipt_no: str) -> dict[str, Any]:
        entry = store.find_fresh(self.MODULE, entry_id)
        if entry is None:
            raise ReviewError(404, f"{self.ENTITY} {entry_id} 不存在或已归档")
        receipt = next(
            (item for item in entry["签认列表"] if item["回执编号"] == receipt_no),
            None,
        )
        if receipt is None:
            raise ReviewError(404, f"回执 {receipt_no} 不存在")
        return receipt

    def receipt_at_version(self, entry: dict[str, Any], version: int) -> dict[str, Any] | None:
        return next(
            (item for item in entry["签认列表"] if int(item["系数版本"]) == int(version)),
            None,
        )

    def find_by_calibration_no(self, calibration_no: str) -> dict[str, Any] | None:
        calibration_no = str(calibration_no).strip()
        return next(
            (
                row for row in store.read_fresh(self.MODULE)
                if str(row.get("校准编号") or row.get("登记编号") or "").strip() == calibration_no
            ),
            None,
        )

    def assert_usable(self, entry: dict[str, Any]) -> dict[str, Any]:
        """归集批次使用前的强制门槛：返回可用签认回执，否则给出可补审的拒用原因。"""
        if entry["status"] == "已撤回":
            raise ReviewError(409, "校准记录已撤回，不能用于归集批次", 可补审=False)
        if not entry.get("签认列表"):
            raise ReviewError(
                409,
                "校准材料仅登记了系数，尚未取得第二人独立复核签认；"
                "请补审：由授权范围内的合格检修复核员签认后再送批",
                可补审=True,
                补审入口=f"/api/review/calibrations/{entry['id']}/signoff",
            )
        if entry.get("待更正系数"):
            raise ReviewError(
                409,
                "存在待复核的系数更正，当前版本不能用于送审批次；"
                "请等待复核员签认或驳回更正，原签认版本仍可按原回执复算",
                可补审=True,
                待复核草案=entry["待更正系数"],
            )
        receipt = entry["签认列表"][-1]
        if entry["status"] != "已确认":
            raise ReviewError(409, f"校准记录状态为「{entry['status']}」，未完成复核确认", 可补审=True)
        return receipt
