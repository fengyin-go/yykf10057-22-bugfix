"""规则集撤回后的准入、上轮校验回执与材料勘误契约。"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.services import admission, service_for
from app.store import store


def seed_ruleset(ruleset_id: int = 901, status: str = "已确认") -> None:
    with store.edit("rule"):
        store.rows("rule").append({
            "id": ruleset_id,
            "status": "已确认",
            "pending": False,
            "abnormal": False,
            "规则名称": f"规则-{ruleset_id}",
            "校验类型": "range",
            "阈值参数": "1",
            "适用字段": "值",
            "登记编号": f"RULE-{ruleset_id}",
            "负责人": "rule-owner",
            "生效版本": "1.0",
            "附注": "",
        })
    with store.edit("ruleset"):
        store.rows("ruleset").append({
            "id": ruleset_id,
            "status": status,
            "pending": status != "已确认",
            "abnormal": status == "已撤回",
            "规则集名称": f"集合-{ruleset_id}",
            "包含规则": f"规则-{ruleset_id}",
            "执行顺序": "sequential",
            "阻断策略": "fail-fast",
            "登记编号": f"RS-{ruleset_id}",
            "负责人": "ruleset-owner",
            "生效版本": "1.0",
            "附注": "",
        })
    with store.edit("dataset"):
        store.rows("dataset").append({
            "id": ruleset_id,
            "status": "已确认",
            "pending": False,
            "abnormal": False,
            "数据集名称": "数据集",
            "来源系统": "source",
            "行数估计": "1",
            "格式类型": "csv",
            "登记编号": f"DATA-{ruleset_id}",
            "负责人": "data-owner",
            "生效版本": "1.0",
            "附注": "",
            "数据集编号": f"DATA-{ruleset_id}",
            "值": "2",
        })


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"WORKBENCH_DB": str(Path(temp) / "workbench.db")})
        )
        # Store 在导入时已绑定路径，重新指向临时库。
        store.path = Path(temp) / "workbench.db"
        store.__init__()

    def create_task(self, ruleset_id: int, dataset: str = "DATA-901") -> dict:
        task, missing = service_for("task").create_entry({
            "数据集编号": dataset,
            "规则集编号": str(ruleset_id),
            "提交时间": "2026-12-12 10:00:00",
            "优先级": "normal",
            "登记编号": f"TASK-{ruleset_id}",
            "负责人": "node-1",
            "生效版本": "1.0",
        })
        self.assertEqual(missing, [])
        return task

    def test_withdrawn_ruleset_refuses_new_task_and_lease(self):
        seed_ruleset()
        service_for("ruleset").run_action(901, "撤回记录")
        task = self.create_task(901)
        service_for("task").run_action(task["id"], "提交任务")

        gate = admission.task_admission(task["id"])
        self.assertFalse(gate["allowed"])
        self.assertEqual(gate["reason"], "withdrawn_without_receipt")

        lease = service_for("claim").acquire_lease(str(task["id"]), "node-1")
        self.assertFalse(lease["ok"])
        self.assertEqual(
            [row for row in store.rows("claim") if str(row.get("任务编号")) == str(task["id"])],
            [],
        )
        self.assertIsNone(admission.latest_receipt(admission.find_task(task["id"])))

    def test_pre_withdrawal_acceptance_keeps_launch_qualification(self):
        seed_ruleset()
        task = self.create_task(901)
        service_for("task").run_action(task["id"], "提交任务")
        # 已拿到受理答复，但尚未实际开办。
        service_for("ruleset").run_action(901, "撤回记录")
        receipt = admission.latest_receipt(admission.find_task(task["id"]))
        self.assertEqual(receipt["受理状态"], "已受理")
        self.assertEqual(receipt["开办状态"], "待开办")

        lease = service_for("claim").acquire_lease(str(task["id"]), "node-1")
        self.assertTrue(lease["ok"])
        receipt = admission.latest_receipt(admission.find_task(task["id"]))
        self.assertEqual(receipt["开办状态"], "已开办")
        check = admission.task_cross_check(task["id"])
        self.assertTrue(check["consistent"])

    def test_pending_request_can_be_returned(self):
        seed_ruleset()
        task = self.create_task(901)
        service_for("task").run_action(task["id"], "提交任务")
        service_for("ruleset").run_action(901, "撤回记录")
        result = service_for("claim").return_pending(task["id"], "撤回后未开办")
        self.assertTrue(result["ok"])
        self.assertEqual(result["receipt"]["开办状态"], "已退回")
        # 已退回的待开办请求不再取得租约。
        self.assertFalse(service_for("claim").acquire_lease(str(task["id"]), "n")["ok"])

    def test_historical_report_still_reviewable_by_original_number(self):
        seed_ruleset()
        task = self.create_task(901)
        service_for("task").run_action(task["id"], "提交任务")
        report = service_for("report").generate_pipeline_report(
            str(task["id"]), [{"passed": True, "row_index": 1, "issues": []}]
        )["report"]
        service_for("ruleset").run_action(901, "撤回记录")

        self.assertIsNotNone(service_for("report").get_entry(report["id"]))
        snapshot = service_for("task").pipeline_snapshot(task["id"])
        self.assertEqual([r["id"] for r in snapshot["reports"]], [report["id"]])
        self.assertEqual(snapshot["receipt"]["开办状态"], "待开办")

    def test_correction_is_independent_and_idempotent(self):
        seed_ruleset()
        task = self.create_task(901)
        service_for("task").run_action(task["id"], "提交任务")
        report = service_for("report").generate_pipeline_report(
            str(task["id"]), [{"passed": True, "row_index": 1, "issues": []}]
        )["report"]
        service_for("claim").acquire_lease(str(task["id"]), "node-1")
        service_for("ruleset").run_action(901, "撤回记录")

        first = service_for("correction").submit(
            task["id"],
            withdrawal_receipt="WDR-901",
            material="迟到依据：值应为 3",
            field_name="值",
            row_number="1",
        )
        self.assertTrue(first["ok"])
        self.assertFalse(first["duplicate"])

        second = service_for("correction").submit(
            task["id"],
            withdrawal_receipt="WDR-901",
            material="迟到依据：值应为 3",
            field_name="值",
            row_number="1",
        )
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["correction_no"], first["correction_no"])

        # 原报告内容不被覆盖。
        current = service_for("report").get_entry(report["id"])
        self.assertEqual(current["校验行数"], "1")
        self.assertEqual(current["通过行数"], "1")
        # 当前可复核明细反映新事实。
        linked = service_for("correction").corrections_for_report(report["id"])
        self.assertEqual([row["更正编号"] for row in linked], [first["correction_no"]])

    def test_correction_requires_withdrawal_receipt(self):
        seed_ruleset(status="已确认")
        task = self.create_task(901)
        service_for("task").run_action(task["id"], "提交任务")
        service_for("report").generate_pipeline_report(
            str(task["id"]), [{"passed": True, "row_index": 1, "issues": []}]
        )
        result = service_for("correction").submit(task["id"], material="无关材料")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "withdrawal_receipt_required")

    def test_residual_post_withdrawal_run_is_revoked_history_kept(self):
        seed_ruleset()
        # 撤回前已受理并交付的历史。
        historical = self.create_task(901)
        service_for("task").run_action(historical["id"], "提交任务")
        old_report = service_for("report").generate_pipeline_report(
            str(historical["id"]), [{"passed": True, "row_index": 1, "issues": []}]
        )["report"]
        service_for("claim").acquire_lease(str(historical["id"]), "node-1")
        service_for("ruleset").run_action(901, "撤回记录")

        # 模拟旧入口在撤回后错误生成的执行：无受理回执，时间晚于撤回。
        stray = self.create_task(901, dataset="DATA-901")
        with store.edit("task"):
            for row in store.rows("task"):
                if row["id"] == stray["id"]:
                    row["status"] = "已确认"
                    row["提交时间戳"] = str(
                        int(store.find("ruleset", 901)["撤回时间戳"]) + 10
                    )
        service_for("report").generate_pipeline_report(
            str(stray["id"]), [{"passed": True, "row_index": 1, "issues": []}]
        )

        revoked = admission.withdraw_residual_runs(store.find("ruleset", 901))
        self.assertEqual([item["任务编号"] for item in revoked], [stray["id"]])
        # 历史报告仍按原编号有效可复核。
        self.assertEqual(service_for("report").get_entry(old_report["id"])["status"], "已确认")
        # 撤回后残留的记录不再显示为有效完成。
        stray_reports = admission.reports_for_task(stray)
        self.assertEqual(stray_reports, [])


if __name__ == "__main__":
    unittest.main()
