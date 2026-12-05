"""归集批次领域服务：批次生成必须挂接已签认的校准依据。

生成批次时按计量签认凭据中的「实签系数」计算校准后数值，并把校准编号、
回执编号与系数版本留在批次上；只登记未复核、或存在待复核更正的校准记录
会被拒绝进入送审批次，同时给出可补审的拒用原因。历史批次可按其留存的
原版本回执复算。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from typing import Any

from app.services.base import BaseModuleService
from app.services.calibration import CalibrationService, parse_coefficient
from app.services.review_auth import ReviewError
from app.store import store


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AggBatchService(BaseModuleService):
    MODULE = "agg_batch"
    ENTITY = "归集批次"
    OPERATION_TERM = "生成批次"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "覆盖桥段", "时间窗口", "采读数", "批次状态", "登记编号", "负责人",
        "生效版本", "备注说明", "校准编号", "实签系数", "系数版本",
        "签认回执编号", "校准后数值", "传感器编号",
    ]
    REQUIRED_FIELDS = ["覆盖桥段", "时间窗口", "采读数"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def __init__(self) -> None:
        self.calibration = CalibrationService()

    def _reading_value(self, entry: dict[str, Any]) -> Decimal:
        raw = str(entry.get("采读数") or "").strip()
        try:
            number = Decimal(raw)
        except InvalidOperation:
            raise ReviewError(422, f"采读数不是有效数值，无法应用实签系数：{raw!r}")
        if not number.is_finite():
            raise ReviewError(422, f"采读数必须为有限数值：{raw!r}")
        return number

    def _resolve_calibration(
        self,
        values: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        calibration_no = str(values.get("校准编号") or "").strip()
        sensor_no = str(values.get("传感器编号") or "").strip()
        if calibration_no:
            entry = self.calibration.find_by_calibration_no(calibration_no)
            if entry is None:
                raise ReviewError(404, f"校准编号 {calibration_no} 不存在", 可补审=False)
        elif sensor_no:
            entry = next(
                (
                    row for row in store.read_fresh("calibration")
                    if str(row.get("传感器编号") or "").strip() == sensor_no
                ),
                None,
            )
            if entry is None:
                raise ReviewError(
                    409,
                    f"传感器 {sensor_no} 只有登记数据、没有可用校准依据，不能用于送审批次",
                    可补审=True,
                )
        else:
            raise ReviewError(
                422,
                "生成批次必须提供校准编号或传感器编号，以便挂接已签认的校准依据",
                可补审=False,
            )
        # 门槛校验：未复核 / 待复核更正均在此被拒，并携带可补审原因。
        receipt = self.calibration.assert_usable(entry)
        return entry, receipt

    def create_batch(
        self,
        values: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """生成批次：用签认凭据中的实签系数算值，返回 (批次, 回执)。

        校准依据解析与签认门槛校验是只读操作，放在批次写事务之外完成，
        避免在写事务进行中跨模块读取时受 SQLite 快照隔离影响；写事务内
        只持久化批次自身记录，保证批次创建的原子性。
        """
        entry, receipt = self._resolve_calibration(values)
        coefficient = parse_coefficient(receipt["实签系数"])
        reading = self._reading_value(values)
        calibrated = reading * coefficient
        sensor_no = str(values.get("传感器编号") or entry.get("传感器编号") or "").strip()

        with store.edit(self.MODULE):
            batch, missing = self._create_entry(values)
            if batch is None:
                raise ReviewError(422, f"缺少必填字段：{'、'.join(missing)}", 可补审=False)
            batch["传感器编号"] = sensor_no
            batch["校准编号"] = receipt["校准编号"]
            batch["签认回执编号"] = receipt["回执编号"]
            batch["实签系数"] = receipt["实签系数"]
            batch["系数版本"] = receipt["系数版本"]
            batch["校准后数值"] = format(calibrated, "f")
            batch["算值说明"] = (
                f"采读数 {format(reading, 'f')} × 实签系数 {receipt['实签系数']}"
                f" = {format(calibrated, 'f')}"
            )
            return batch, receipt

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "生成批次":
            return None, "生成批次请调用 POST /api/review/agg-batches，系统须先核验校准签认凭据"
        return super().run_action(entry_id, action)

    def recalculate(self, entry_id: int) -> dict[str, Any]:
        """按批次留存的原版本回执复算；签认凭据不可变，结果应与原值一致。

        复算是只读操作，且需要跨模块读取校准签认凭据，因此不在批次写事务内
        执行（写事务快照只能看到已落库的其他模块数据）。
        """
        batch = store.find_fresh(self.MODULE, entry_id)
        if batch is None:
            raise ReviewError(404, f"{self.ENTITY} {entry_id} 不存在或已归档")
        receipt_no = batch.get("签认回执编号")
        calibration_no = batch.get("校准编号")
        if not receipt_no or not calibration_no:
            raise ReviewError(409, "该批次未挂接校准签认凭据，无法复算", 可补审=False)
        calibration_entry = self.calibration.find_by_calibration_no(calibration_no)
        if calibration_entry is None:
            raise ReviewError(404, f"批次引用的校准编号 {calibration_no} 已不存在", 可补审=False)

        receipt = self.calibration.receipt(calibration_entry["id"], receipt_no)
        coefficient = parse_coefficient(receipt["实签系数"])
        reading = self._reading_value(batch)
        recalculated = reading * coefficient

        # 当前最新版本反映校准记录的实时状态（含待复核更正），与批次冻结的
        # 历史回执版本对照，证明复算用的是当时实签的系数而非当前草案。
        current_version = calibration_entry["系数版本"]
        pending = calibration_entry.get("待更正系数")
        latest_receipt = (
            calibration_entry["签认列表"][-1]
            if calibration_entry.get("签认列表")
            else None
        )
        return {
            "批次编号": batch.get("登记编号"),
            "校准编号": calibration_no,
            "回执编号": receipt_no,
            "复算系数版本": receipt["系数版本"],
            "回执实签系数": receipt["实签系数"],
            "采读数": format(reading, "f"),
            "复算结果": format(recalculated, "f"),
            "批次原始数值": batch.get("校准后数值"),
            "与原值一致": format(recalculated, "f") == str(batch.get("校准后数值")),
            "当前最新版本": current_version,
            "当前最新实签系数": (
                latest_receipt["实签系数"] if latest_receipt else None
            ),
            "待复核草案系数": pending,
            "复算时刻": _utc_now(),
        }
