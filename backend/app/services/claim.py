"""执行租约领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用；
管道路由：claim(分配执行租约) → 领取任务 → 到期释放。

撤回后的准入由 admission 层统一核对：没有受理资格的任务不能取得租约；
撤回前已受理的轮次保留开办资格；仍待开办的请求允许退回。
"""
from __future__ import annotations

import time
from typing import Any

from app.services import admission
from app.services.base import BaseModuleService
from app.store import store


class ClaimService(BaseModuleService):
    MODULE = "claim"
    ENTITY = "执行租约"
    OPERATION_TERM = "确认租约"
    ACTION_HOLD = None
    LIST_FIELDS = ["任务编号", "执行节点", "领取时刻", "到期时刻", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["任务编号", "执行节点", "领取时刻"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认租约": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """通用登记入口同样经过准入核对，撤回后不得直接落租约。"""
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        gate = admission.task_admission(values.get("任务编号"))
        if not gate.get("allowed"):
            return None, [gate.get("message") or "任务不具备受理资格"]
        return super()._create_entry(values)

    def acquire_lease(self, task_ref: str, node: str, ttl_seconds: int = 300) -> dict[str, Any]:
        """为任务分配执行租约；先核对任务是否具有受理资格。

        同一任务已有有效租约时返回原租约，重复请求不重复开办。
        """
        gate = admission.task_admission(task_ref)
        if not gate.get("allowed"):
            return {
                "ok": False,
                "reason": gate.get("reason"),
                "message": gate.get("message"),
                "admission": gate,
            }
        task = gate["task"]
        now = time.time()
        existing_id = None
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            existing = next(
                (
                    row for row in rows
                    if str(row.get("任务编号")) == str(task.get("id"))
                    and row.get("status") != admission.WITHDRAWN_STATUS
                    and int(row.get("到期时刻", 0) or 0) > now
                ),
                None,
            )
            if existing is not None:
                existing_id = existing["id"]
            else:
                entry = {
                    "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                    "任务编号": str(task.get("id")),
                    "执行节点": node,
                    "领取时刻": str(int(now)),
                    "到期时刻": str(int(now + ttl_seconds)),
                    "登记编号": f"CLAIM-{task.get('id')}",
                    "负责人": node,
                    "生效版本": "1.0",
                    "附注": "管道自动分配",
                    "status": "已确认",
                    "pending": False,
                    "abnormal": False,
                }
                rows.append(entry)
                existing_id = entry["id"]
        # 实际开办结果回写到上轮校验回执，供逐条核对。
        admission.mark_receipt_launched(task.get("id"), existing_id)
        lease = store.find(self.MODULE, existing_id)
        return {"ok": True, "lease": lease, "reused": bool(existing)}

    def release_lease(self, claim_id: int) -> dict[str, Any]:
        """释放执行租约。"""
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, claim_id)
            if entry is None:
                return {"ok": False, "message": f"租约 {claim_id} 不存在"}
            entry["status"] = "已撤回"
            entry["pending"] = False
            return {"ok": True, "message": "租约已释放"}

    def return_pending(self, task_ref: str, reason: str = "") -> dict[str, Any]:
        """把仍处于待开办的请求退回，不留下执行租约。"""
        gate = admission.task_admission(task_ref)
        if not gate.get("found"):
            return {"ok": False, "reason": gate.get("reason"), "message": gate.get("message")}
        task = gate["task"]
        if admission.claims_for_task(task):
            return {
                "ok": False,
                "reason": "already_launched",
                "message": f"任务 {task.get('id')} 已实际开办，不能作为待开办请求退回",
            }
        receipt = admission.mark_receipt_returned(task.get("id"), reason)
        return {
            "ok": True,
            "message": f"任务 {task.get('id')} 的待开办请求已退回",
            "receipt": receipt,
            "admission": gate,
        }
