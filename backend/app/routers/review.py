"""独立复核路由：校准双人签认、系数更正、回执核对与归集批次挂接。

所有写操作都经过复核资格目录校验；未授权角色、登记人代签、越权设备/桥段
一律拒绝。签认回执不可变，重发同一双人签认只返回同一份回执。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.agg_batch import AggBatchService
from app.services.calibration import CalibrationService
from app.services.review_auth import ReviewError, scope_of
from app.store import store

router = APIRouter(prefix="/api/review", tags=["独立复核"])

calibration_service = CalibrationService()
agg_batch_service = AggBatchService()


def _raise(error: ReviewError) -> None:
    raise HTTPException(status_code=error.status, detail=error.detail)


class SignoffPayload(BaseModel):
    登记人: str = Field(min_length=1)
    登记人角色: str = "计量员"
    复核员: str = Field(min_length=1)
    实看系数: str | int | float = Field(alias="实看系数")
    系数版本: int | None = None

    model_config = {"populate_by_name": True}


class AmendmentPayload(BaseModel):
    操作人: str = Field(min_length=1)
    操作人角色: str = "计量员"
    草案系数: str | int | float
    原因: str | None = None


class RejectPayload(BaseModel):
    复核员: str = Field(min_length=1)
    原因: str | None = None


class BatchPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


@router.get("/scopes/{reviewer_id}")
def review_scope(reviewer_id: str) -> dict[str, Any]:
    """查询复核员资格与授权的设备/桥段范围（只读）。"""
    return scope_of(reviewer_id)


@router.post("/calibrations/{entry_id}/signoff")
def signoff(entry_id: int, payload: SignoffPayload) -> dict[str, Any]:
    try:
        receipt, created = calibration_service.signoff(
            entry_id,
            registrar_id=payload.登记人,
            registrar_role=payload.登记人角色,
            reviewer_id=payload.复核员,
            seen_coefficient=payload.实看系数,
            expected_version=payload.系数版本,
        )
    except ReviewError as error:
        _raise(error)
    entry = store.find_fresh("calibration", entry_id)
    return {
        "ok": True,
        "message": "双人签认已受理" if created else "同一双人签认已存在，返回原始回执（幂等重发）",
        "重发": not created,
        "回执": receipt,
        "entry": entry,
    }


@router.post("/calibrations/{entry_id}/amendments")
def submit_amendment(entry_id: int, payload: AmendmentPayload) -> dict[str, Any]:
    try:
        entry = calibration_service.submit_amendment(
            entry_id,
            operator_id=payload.操作人,
            operator_role=payload.操作人角色,
            draft_coefficient=payload.草案系数,
            reason=payload.原因,
        )
    except ReviewError as error:
        _raise(error)
    return {"ok": True, "message": "系数更正草案已提交，等待独立复核", "entry": entry}


@router.post("/calibrations/{entry_id}/amendments/reject")
def reject_amendment(entry_id: int, payload: RejectPayload) -> dict[str, Any]:
    try:
        entry = calibration_service.reject_amendment(
            entry_id, reviewer_id=payload.复核员, reason=payload.原因
        )
    except ReviewError as error:
        _raise(error)
    return {"ok": True, "message": "更正草案已驳回，恢复至上一实签版本", "entry": entry}


@router.get("/calibrations/{entry_id}/signoffs")
def signoff_history(entry_id: int) -> dict[str, Any]:
    entry = store.find_fresh("calibration", entry_id)
    if entry is None:
        raise HTTPException(404, detail=f"校准记录 {entry_id} 不存在或已归档")
    return {
        "ok": True,
        "校准编号": entry.get("校准编号"),
        "当前系数": entry.get("当前系数"),
        "系数版本": entry.get("系数版本"),
        "可用于归集": entry.get("可用于归集"),
        "拒用原因": entry.get("拒用原因"),
        "签认历史": entry.get("签认列表", []),
        "更正记录": entry.get("更正记录", []),
    }


@router.get("/calibrations/{entry_id}/receipts/{receipt_no}")
def get_receipt(entry_id: int, receipt_no: str) -> dict[str, Any]:
    try:
        return {"ok": True, "回执": calibration_service.receipt(entry_id, receipt_no)}
    except ReviewError as error:
        _raise(error)


@router.post("/agg-batches")
def create_batch(payload: BatchPayload) -> dict[str, Any]:
    try:
        batch, receipt = agg_batch_service.create_batch(payload.values)
    except ReviewError as error:
        _raise(error)
    return {
        "ok": True,
        "message": "归集批次已按计量签认凭据的实签系数生成",
        "batch": batch,
        "回执": receipt,
    }


@router.post("/agg-batches/{entry_id}/recalculate")
def recalculate(entry_id: int) -> dict[str, Any]:
    try:
        result = agg_batch_service.recalculate(entry_id)
    except ReviewError as error:
        _raise(error)
    return {"ok": True, "message": "已按批次留存的原版本签认回执复算", "复算": result}
