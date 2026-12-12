"""校验任务领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用；
管道路由：task→claim→rule→report→anomaly，失败经 retry→quarantine。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class TaskService(BaseModuleService):
    MODULE = "task"
    ENTITY = "校验任务"
    OPERATION_TERM = "提交任务"
    ACTION_HOLD = None
    LIST_FIELDS = ["数据集编号", "规则集编号", "提交时间", "优先级", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["数据集编号", "规则集编号", "提交时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交任务": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is None or action != "提交任务":
            return entry, message
        from app.services import admission

        ruleset = admission.task_ruleset(entry)
        # 只有仍可受理的规则集才出具受理回执；撤回后的确认不产生开办资格。
        if ruleset is not None and not admission.is_withdrawn(ruleset):
            admission.ensure_receipt(
                entry, ruleset, node=str(entry.get("负责人") or "system")
            )
        return entry, message

    def pipeline_snapshot(self, task_id: int) -> dict[str, Any]:
        """返回一个任务的全管道快照：进度、报告、异常等。"""
        entry = store.find(self.MODULE, task_id)
        if entry is None:
            return {"task_id": task_id, "found": False}
        claims = [r for r in store.rows("claim") if str(r.get("任务编号")) == str(task_id)]
        reports = [r for r in store.rows("report") if str(r.get("任务编号")) == str(task_id)]
        anomalies = []
        for rpt in reports:
            rpt_id = rpt.get("id")
            anomalies.extend(
                a for a in store.rows("anomaly")
                if str(a.get("报告编号")) == str(rpt_id)
            )
        progress = next(
            (p for p in store.rows("progress") if str(p.get("任务编号")) == str(task_id)), None
        )
        quarantines = [
            q for q in store.rows("quarantine") if str(q.get("任务编号")) == str(task_id)
        ]
        from app.services import admission

        ruleset = admission.task_ruleset(entry)
        receipt = admission.latest_receipt(entry)
        corrections = [
            row
            for row in store.rows("correction")
            if str(row.get("任务编号")) == str(task_id) and row.get("status") != "已撤回"
        ]
        return {
            "task": entry,
            "claims": claims,
            "reports": reports,
            "anomaly_count": len(anomalies),
            "anomalies": anomalies,
            "progress": progress,
            "quarantines": quarantines,
            # 上轮校验回执与实际开办结果；凭撤回回执可核对是原执行继续还是未开办。
            "receipt": receipt,
            "last_receipt": receipt,
            "withdrawal_receipt": admission.withdrawal_receipt(ruleset),
            "corrections": corrections,
            "run": admission.run_summary(entry, ruleset),
            "found": True,
        }

    def mark_executed(self, task_id: int) -> dict[str, Any]:
        """标记任务已在管道中执行。"""
        entry = store.find(self.MODULE, task_id)
        if entry is None:
            return {"ok": False, "message": f"任务 {task_id} 不存在"}
        with store.edit(self.MODULE):
            entry["pending"] = False
            # 在附注中记录执行信息
            rows = store.rows(self.MODULE)
            for row in rows:
                if row.get("id") == task_id:
                    row["附注"] = f"管道已执行"
                    return {"ok": True, "task": row}
        return {"ok": False, "message": "标记失败"}
