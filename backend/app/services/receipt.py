"""校验回执领域服务：受理答复与实际开办结果的凭据。

回执由准入层出具，记录一轮校验是否已受理、是否已实际开办（取得执行租约）。
撤回后用回执核对上一轮报告：原执行继续，或仍处于待开办/已退回。
"""
from __future__ import annotations

from typing import Any

from app.services import admission
from app.services.base import BaseModuleService
from app.store import store


class ReceiptService(BaseModuleService):
    MODULE = "receipt"
    ENTITY = "校验回执"
    OPERATION_TERM = "确认回执"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "任务编号", "规则集编号", "受理状态", "受理时刻", "开办状态",
        "开办时刻", "租约编号", "登记编号", "负责人", "生效版本", "附注",
    ]
    REQUIRED_FIELDS = ["任务编号", "受理状态"]
    STATUS_ORDER = ["已受理", "已开办", "已退回"]
    ACTION_RULES = {"确认回执": "已受理", "提交确认": "已受理", "退回待开办": "已退回"}
    NEGATIVE_ACTIONS = ["退回待开办"]

    def for_task(self, task_ref: Any) -> dict[str, Any] | None:
        return admission.latest_receipt(admission.find_task(task_ref))

    def for_ruleset(self, ruleset_id: int) -> list[dict[str, Any]]:
        return admission.receipts_for_ruleset(ruleset_id)

    def cross_check(self, task_ref: Any) -> dict[str, Any]:
        return admission.task_cross_check(task_ref)

    def reconcile(self, task_ref: Any) -> dict[str, Any]:
        """按实际租约校正回执的开办状态；不新建也不删除历史。"""
        task = admission.find_task(task_ref)
        if task is None:
            return {"found": False, "message": f"任务 {task_ref} 不存在"}
        receipt = admission.latest_receipt(task)
        claims = admission.claims_for_task(task)
        if receipt is None:
            return {"found": True, "message": "任务没有受理回执", "task_id": task.get("id")}
        if claims and receipt.get("开办状态") != "已开办":
            receipt = admission.mark_receipt_launched(task.get("id"), claims[-1].get("id"))
        return {
            "found": True,
            "task_id": task.get("id"),
            "receipt": receipt,
            "claims": claims,
            "cross_check": admission.task_cross_check(task.get("id")),
        }
