"""材料勘误 / 独立更正领域服务。

撤回后仍可能收到撤回前已经受理的迟到校验依据。复核员凭撤回回执提交材料
勘误：新事实作为独立更正记录受理，关联到原执行；原报告内容保持不变，
当前可复核的明细通过更正记录反映新事实。重复补件只返回原更正号。
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from app.services import admission
from app.services.base import BaseModuleService
from app.store import store


class CorrectionService(BaseModuleService):
    MODULE = "correction"
    ENTITY = "材料勘误"
    OPERATION_TERM = "受理更正"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "更正编号", "任务编号", "报告编号", "规则集编号", "撤回回执编号",
        "勘误依据", "更正类型", "事实摘要", "受理状态", "受理时刻",
        "登记编号", "负责人", "生效版本", "附注",
    ]
    REQUIRED_FIELDS = ["任务编号", "勘误依据"]
    # 更正一旦受理即为独立记录，状态不回退。
    STATUS_ORDER = ["已受理", "已撤回"]
    ACTION_RULES = {"确认更正": "已受理", "撤回更正": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回更正"]

    def _fingerprint(self, task_id: Any, basis: str, material: str) -> str:
        payload = json.dumps(
            {"task": str(task_id), "basis": basis.strip(), "material": material.strip()},
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def find_duplicate(self, fingerprint: str) -> dict[str, Any] | None:
        return next(
            (
                row
                for row in store.rows(self.MODULE)
                if row.get("补件指纹") == fingerprint and row.get("status") != "已撤回"
            ),
            None,
        )

    def submit(
        self,
        task_ref: Any,
        *,
        withdrawal_receipt: str | None = None,
        material: str = "",
        basis: str = "",
        field_name: str = "",
        row_number: str = "",
        reviewer: str = "",
        remark: str = "",
    ) -> dict[str, Any]:
        """凭撤回回执提交材料勘误，作为独立更正受理。"""
        task = admission.find_task(task_ref)
        if task is None:
            return {"ok": False, "reason": "task_not_found", "message": f"任务 {task_ref} 不存在"}
        ruleset = admission.task_ruleset(task)
        withdrawal = admission.withdrawal_receipt(ruleset)
        if withdrawal is None:
            return {
                "ok": False,
                "reason": "withdrawal_receipt_required",
                "message": "材料勘误必须凭撤回回执提交，当前规则集没有撤回回执",
            }
        if not admission.reports_for_task(task):
            return {
                "ok": False,
                "reason": "no_delivered_report",
                "message": f"任务 {task.get('id')} 尚无已交付报告，不能登记材料勘误",
            }
        claimed_receipt = (withdrawal_receipt or "").strip()
        if claimed_receipt and claimed_receipt != withdrawal["回执编号"]:
            return {
                "ok": False,
                "reason": "withdrawal_receipt_mismatch",
                "message": f"撤回回执 {claimed_receipt} 与规则集 {ruleset.get('id')} 的撤回回执不一致",
            }
        if not admission.receipt_accepted_before_withdrawal(
            admission.latest_receipt(task), ruleset
        ):
            return {
                "ok": False,
                "reason": "late_basis_not_accepted",
                "message": "该轮校验不是撤回前已受理的原执行，不能登记迟到校验依据",
            }

        basis_text = (basis or "撤回前已受理的迟到校验依据").strip()
        material_text = material.strip()
        fingerprint = self._fingerprint(task.get("id"), basis_text, material_text)
        duplicate = self.find_duplicate(fingerprint)
        if duplicate is not None:
            # 重复补件只取回原更正号。
            return {
                "ok": True,
                "duplicate": True,
                "message": f"重复补件，返回原更正号 {duplicate.get('更正编号')}",
                "correction": duplicate,
                "correction_no": duplicate.get("更正编号"),
            }

        seconds = int(time.time())
        receipt = admission.latest_receipt(task)
        report = admission.reports_for_task(task)[-1]
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            entry = {
                "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                "任务编号": str(task.get("id")),
                "报告编号": str(report.get("id")),
                "规则集编号": str(ruleset.get("id")),
                "撤回回执编号": withdrawal["回执编号"],
                "回执编号": receipt.get("回执编号") if receipt else "",
                "勘误依据": basis_text,
                "更正类型": "材料勘误",
                "事实摘要": material_text,
                "补件指纹": fingerprint,
                "受理状态": "已受理",
                "受理时刻": str(seconds),
                "受理时间": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seconds)),
                "更正编号": f"CORR-{task.get('id')}-{len(rows) + 1}",
                "登记编号": f"CORR-{task.get('id')}-{len(rows) + 1}",
                "负责人": reviewer or "reviewer",
                "生效版本": "1.0",
                "附注": remark or "独立更正，不覆盖原报告",
                "status": "已受理",
                "pending": False,
                "abnormal": True,
            }
            rows.append(entry)
        # 可复核明细：在原报告之外新增更正关联，原报告字段保持不变。
        self._link_anomaly(task, report, entry, row_number, field_name, material_text)
        return {
            "ok": True,
            "duplicate": False,
            "message": f"材料勘误已作为独立更正受理：{entry['更正编号']}",
            "correction": entry,
            "correction_no": entry["更正编号"],
        }

    def _link_anomaly(
        self,
        task: dict[str, Any],
        report: dict[str, Any],
        correction: dict[str, Any],
        row_number: str,
        field_name: str,
        material: str,
    ) -> None:
        with store.edit("anomaly"):
            rows = store.rows("anomaly")
            rows.append({
                "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                "报告编号": str(report.get("id")),
                "行号": str(row_number or ""),
                "字段名": field_name or "",
                "异常原因": f"材料勘误[{correction['更正编号']}]: {material}",
                "更正编号": correction["更正编号"],
                "任务编号": str(task.get("id")),
                "登记编号": f"ANOM-CORR-{correction['更正编号']}",
                "负责人": correction.get("负责人", ""),
                "生效版本": "1.0",
                "附注": "独立更正关联，不覆盖原报告",
                "status": "已确认",
                "pending": False,
                "abnormal": True,
            })

    def corrections_for_report(self, report_id: Any) -> list[dict[str, Any]]:
        return [
            row
            for row in store.rows(self.MODULE)
            if str(row.get("报告编号")) == str(report_id) and row.get("status") != "已撤回"
        ]
