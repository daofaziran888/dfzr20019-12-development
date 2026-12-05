"""双人签认与复核权限的契约测试：隔离的 workbench 库，不依赖运行中的服务。"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.services import agg_batch as agg_batch_module
from app.services import base as base_module
from app.services import calibration as calibration_module
from app.routers import review as review_router
from app.services.agg_batch import AggBatchService
from app.services.calibration import CalibrationService
from app.services.review_auth import ReviewError, scope_of
from app.store import Store

# 计量员与复核员（见 review_auth.REVIEWER_DIRECTORY）：
# RV-1001 周检修：合格，授权 SENS-0001 / SENS-1001 / SEG-A01
# RV-1002 吴桥段：合格，授权 SENS-1002 / SEG-A02
# RV-1003 见习员：不合格
MET = "MET-0007"
OTHER_MET = "MET-0008"


class ReviewWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        db_path = Path(self.temp) / "workbench.sqlite3"
        self.enterContext(patch.dict(os.environ, {"WORKBENCH_DB": str(db_path)}))
        fresh = Store()
        for module in (
            base_module, calibration_module, agg_batch_module, review_router,
        ):
            self.enterContext(patch.object(module, "store", fresh))
        review_router.calibration_service = CalibrationService()
        review_router.agg_batch_service = AggBatchService()
        self.cal = review_router.calibration_service
        self.agg = review_router.agg_batch_service

    def register(self, coefficient="1.04", sensor="SENS-1001", registrar=MET, number=None):
        entry, missing = self.cal.create_entry({
            "传感器编号": sensor,
            "校准方法": "标准砝码法",
            "校准系数": coefficient,
            "登记编号": number,
            "登记人": registrar,
            "登记人角色": "计量员",
        })
        self.assertEqual(missing, [])
        return entry

    # ------------------------------------------------------------ 1. 未复核拒用
    def test_unreviewed_record_is_rejected_with_remediable_reason(self):
        entry = self.register(coefficient="1.06")
        self.assertFalse(entry["可用于归集"])
        self.assertIn("尚未取得第二人独立复核签认", entry["拒用原因"])
        with self.assertRaises(ReviewError) as error:
            self.agg.create_batch({
                "覆盖桥段": "SEG-A01", "时间窗口": "2026-12", "采读数": "100",
                "校准编号": entry["校准编号"],
            })
        self.assertEqual(error.exception.status, 409)
        self.assertTrue(error.exception.detail["可补审"])
        self.assertIn("补审", error.exception.detail["reason"])

    # ------------------------------------------------------------ 2. 角色与职责分离
    def test_registrar_cannot_cosign_themselves(self):
        entry = self.register()
        with self.assertRaises(ReviewError) as error:
            self.cal.signoff(
                entry["id"], registrar_id=MET, registrar_role="计量员",
                reviewer_id=MET, seen_coefficient="1.04",
            )
        self.assertEqual(error.exception.status, 403)
        self.assertIn("登记人不能代签", error.exception.detail["reason"])

    def test_readonly_role_is_rejected(self):
        entry = self.register()
        with self.assertRaises(ReviewError) as error:
            self.cal.signoff(
                entry["id"], registrar_id=MET, registrar_role="计量员",
                reviewer_id="访客", seen_coefficient="1.04",
            )
        self.assertEqual(error.exception.status, 403)
        self.assertIn("只读", error.exception.detail["reason"])

    def test_unqualified_reviewer_cannot_sign(self):
        entry = self.register()
        with self.assertRaises(ReviewError) as error:
            self.cal.signoff(
                entry["id"], registrar_id=MET, registrar_role="计量员",
                reviewer_id="RV-1003", seen_coefficient="1.04",
            )
        self.assertEqual(error.exception.status, 403)
        self.assertIn("合格复核资格", error.exception.detail["reason"])

    def test_scope_is_limited_to_assigned_devices_and_segments(self):
        entry = self.register(sensor="SENS-1001")
        # RV-1002 只覆盖 SENS-1002 / SEG-A02，不能复核 SENS-1001。
        with self.assertRaises(ReviewError) as error:
            self.cal.signoff(
                entry["id"], registrar_id=MET, registrar_role="计量员",
                reviewer_id="RV-1002", seen_coefficient="1.04",
            )
        self.assertEqual(error.exception.status, 403)
        self.assertIn("授权范围", error.exception.detail["reason"])
        # 桥段维度同样可命中授权（传感器安装桥段在 sensor 模块登记后生效）。
        self.assertIn("SEG-A01", scope_of("RV-1001")["授权范围"])

    # ------------------------------------------------------------ 3. 签认回执写实数
    def test_receipt_records_the_coefficient_reviewer_actually_saw(self):
        entry = self.register(coefficient="1.04")
        receipt, created = self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.04",
        )
        self.assertTrue(created)
        self.assertEqual(receipt["实签系数"], "1.04")
        self.assertEqual(receipt["登记人"], MET)
        self.assertEqual(receipt["复核员"], "RV-1001")
        self.assertEqual(receipt["授权范围依据"], ["SENS-1001"])
        self.assertEqual(receipt["系数版本"], 1)

    def test_seen_coefficient_mismatch_blocks_signoff(self):
        entry = self.register(coefficient="1.06")
        with self.assertRaises(ReviewError) as error:
            self.cal.signoff(
                entry["id"], registrar_id=MET, registrar_role="计量员",
                reviewer_id="RV-1001", seen_coefficient="1.04",
            )
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(error.exception.detail["实看系数"], "1.04")
        self.assertEqual(error.exception.detail["当前草案系数"], "1.06")

    # ------------------------------------------------------------ 4. 幂等重发
    def test_duplicate_dual_signoff_returns_single_receipt(self):
        entry = self.register()
        first, created_first = self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.04",
        )
        second, created_second = self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.04",
        )
        self.assertTrue(created_first)
        self.assertFalse(created_second)
        self.assertEqual(first["回执编号"], second["回执编号"])
        self.assertEqual(first["幂等键"], second["幂等键"])
        stored = self.cal.get_entry(entry["id"])
        self.assertEqual(len(stored["签认列表"]), 1)

    def test_same_version_different_coefficient_cannot_overwrite_receipt(self):
        entry = self.register()
        self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.04",
        )
        with self.assertRaises(ReviewError) as error:
            self.cal.signoff(
                entry["id"], registrar_id=MET, registrar_role="计量员",
                reviewer_id="RV-1001", seen_coefficient="1.06",
            )
        self.assertEqual(error.exception.status, 409)
        self.assertIn("原签认内容仍可核对", error.exception.detail["reason"])

    # ------------------------------------------------------------ 5. 更正并发
    def test_concurrent_amendment_keeps_original_receipt_verifiable(self):
        entry = self.register(coefficient="1.04")
        receipt_v1, _ = self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.04",
        )
        # 登记人把草案更正为 1.06，与复核动作并发到达。
        amended = self.cal.submit_amendment(
            entry["id"], operator_id=MET, operator_role="计量员",
            draft_coefficient="1.06", reason="复测调整",
        )
        self.assertEqual(amended["系数版本"], 2)
        self.assertEqual(amended["待更正系数"], "1.06")
        self.assertFalse(amended["可用于归集"])

        # 复核员仍按旧版本 v1 的 1.04 提交：版本冲突被拒，原签认内容未被破坏。
        with self.assertRaises(ReviewError) as error:
            self.cal.signoff(
                entry["id"], registrar_id=MET, registrar_role="计量员",
                reviewer_id="RV-1001", seen_coefficient="1.04", expected_version=1,
            )
        self.assertEqual(error.exception.detail["当前版本"], 2)
        self.assertEqual(error.exception.detail["草案系数"], "1.06")
        original = self.cal.receipt(entry["id"], receipt_v1["回执编号"])
        self.assertEqual(original["实签系数"], "1.04")
        self.assertEqual(original["系数版本"], 1)

        # 复核员实际看过 1.06 后完成新版本签认。
        receipt_v2, created = self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.06",
        )
        self.assertTrue(created)
        self.assertEqual(receipt_v2["实签系数"], "1.06")
        self.assertEqual(receipt_v2["系数版本"], 2)

    def test_only_registrar_may_amend_and_only_qualified_reviewer_may_reject(self):
        entry = self.register()
        self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.04",
        )
        # 非登记人不能提交更正。
        with self.assertRaises(ReviewError):
            self.cal.submit_amendment(
                entry["id"], operator_id=OTHER_MET, operator_role="计量员",
                draft_coefficient="1.06",
            )
        # 只读角色不能提交更正。
        with self.assertRaises(ReviewError) as error:
            self.cal.submit_amendment(
                entry["id"], operator_id=MET, operator_role="访客",
                draft_coefficient="1.06",
            )
        self.assertEqual(error.exception.status, 403)

        self.cal.submit_amendment(
            entry["id"], operator_id=MET, operator_role="计量员",
            draft_coefficient="1.06",
        )
        # 不合格复核员不能改办。
        with self.assertRaises(ReviewError):
            self.cal.reject_amendment(entry["id"], reviewer_id="RV-1003", reason="依据不足")
        # 授权范围内的合格复核员驳回后恢复上一实签版本。
        restored = self.cal.reject_amendment(entry["id"], reviewer_id="RV-1001", reason="依据不足")
        self.assertEqual(restored["当前系数"], "1.04")
        self.assertEqual(restored["系数版本"], 1)
        self.assertTrue(restored["可用于归集"])

    # ------------------------------------------------------------ 6. 批次算值与复算
    def test_batch_uses_signed_coefficient_and_keeps_calibration_number(self):
        entry = self.register(coefficient="1.04", number="CAL-B1")
        self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.04",
        )
        batch, receipt = self.agg.create_batch({
            "覆盖桥段": "SEG-A01", "时间窗口": "2026-12", "采读数": "100",
            "校准编号": "CAL-B1",
        })
        self.assertEqual(batch["校准编号"], "CAL-B1")
        self.assertEqual(batch["签认回执编号"], receipt["回执编号"])
        self.assertEqual(batch["实签系数"], "1.04")
        self.assertEqual(batch["校准后数值"], "104.00")
        self.assertEqual(batch["系数版本"], 1)

    def test_pending_amendment_blocks_new_approval_batch(self):
        entry = self.register(number="CAL-B2")
        self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.04",
        )
        batch_before, _ = self.agg.create_batch({
            "覆盖桥段": "SEG-A01", "时间窗口": "2026-12", "采读数": "100",
            "校准编号": "CAL-B2",
        })
        self.cal.submit_amendment(
            entry["id"], operator_id=MET, operator_role="计量员", draft_coefficient="1.06"
        )
        with self.assertRaises(ReviewError) as error:
            self.agg.create_batch({
                "覆盖桥段": "SEG-A01", "时间窗口": "2026-12", "采读数": "100",
                "校准编号": "CAL-B2",
            })
        self.assertTrue(error.exception.detail["可补审"])
        # 已归集的旧批次仍能按原版本复算。
        result = self.agg.recalculate(batch_before["id"])
        self.assertEqual(result["复算结果"], "104.00")
        self.assertTrue(result["与原值一致"])
        self.assertEqual(result["复算系数版本"], 1)
        self.assertEqual(result["当前最新版本"], 2)

    def test_recalculate_after_new_version_still_uses_original_receipt(self):
        entry = self.register(number="CAL-B3")
        self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.04",
        )
        old_batch, _ = self.agg.create_batch({
            "覆盖桥段": "SEG-A01", "时间窗口": "2026-12", "采读数": "50",
            "校准编号": "CAL-B3",
        })
        self.cal.submit_amendment(
            entry["id"], operator_id=MET, operator_role="计量员", draft_coefficient="1.06"
        )
        self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1001", seen_coefficient="1.06",
        )
        new_batch, _ = self.agg.create_batch({
            "覆盖桥段": "SEG-A01", "时间窗口": "2026-12", "采读数": "50",
            "校准编号": "CAL-B3",
        })
        self.assertEqual(new_batch["校准后数值"], "53.00")
        old_recalc = self.agg.recalculate(old_batch["id"])
        self.assertEqual(old_recalc["复算结果"], "52.00")
        self.assertTrue(old_recalc["与原值一致"])

    # ------------------------------------------------------------ 7. HTTP 层契约
    def test_http_signoff_and_idempotent_replay(self):
        entry = self.register()
        first = review_router.signoff(entry["id"], review_router.SignoffPayload(
            **{"登记人": MET, "登记人角色": "计量员", "复核员": "RV-1001", "实看系数": "1.04"}
        ))
        second = review_router.signoff(entry["id"], review_router.SignoffPayload(
            **{"登记人": MET, "登记人角色": "计量员", "复核员": "RV-1001", "实看系数": "1.04"}
        ))
        self.assertFalse(first["重发"])
        self.assertTrue(second["重发"])
        self.assertEqual(
            first["回执"]["回执编号"], second["回执"]["回执编号"]
        )

    def test_http_batch_rejection_carries_remediable_detail(self):
        entry = self.register(coefficient="1.06")
        with self.assertRaises(HTTPException) as error:
            review_router.create_batch(review_router.BatchPayload(values={
                "覆盖桥段": "SEG-A01", "时间窗口": "2026-12", "采读数": "100",
                "校准编号": entry["校准编号"],
            }))
        self.assertEqual(error.exception.status_code, 409)
        self.assertTrue(error.exception.detail["可补审"])
        self.assertIn("补审入口", error.exception.detail)

    def test_generic_confirm_action_is_blocked_for_calibration(self):
        entry = self.register()
        result, message = self.cal.run_action(entry["id"], "登记校准")
        self.assertIsNone(result)
        self.assertIn("必须经另一位合格检修复核员签认", message)
        result, message = self.agg.run_action(999, "生成批次")
        self.assertIsNone(result)
        self.assertIn("POST /api/review/agg-batches", message)

    def test_sensor_lookup_resolves_segment_scope(self):
        # 在 sensor 模块登记 SENS-2000 安装于 SEG-A02，复核员 RV-1002 凭桥段授权可签。
        from app.services.sensor import SensorService
        sensor_service = SensorService()
        sensor_service.create_entry({
            "传感器编号": "SENS-2000", "安装桥段": "SEG-A02", "测量类型": "位移",
        })
        entry = self.register(sensor="SENS-2000")
        receipt, created = self.cal.signoff(
            entry["id"], registrar_id=MET, registrar_role="计量员",
            reviewer_id="RV-1002", seen_coefficient="1.04",
        )
        self.assertTrue(created)
        self.assertEqual(receipt["授权范围依据"], ["SEG-A02"])


if __name__ == "__main__":
    unittest.main()
