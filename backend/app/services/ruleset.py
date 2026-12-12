"""规则集编排领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用；
管道路由：编排 rule 执行顺序，支持顺序执行与阻断策略。

撤回规则集时同时出具撤回回执，并把此前确已受理的轮次固化为上轮校验回执，
使已开办的历史在撤回后仍可复核；尚未受理的轮次不会被补发受理资格。
"""
from __future__ import annotations

import time
from typing import Any

from app.services import admission
from app.services.base import BaseModuleService
from app.store import store


class RulesetService(BaseModuleService):
    MODULE = "ruleset"
    ENTITY = "规则集"
    OPERATION_TERM = "确认规则集"
    ACTION_HOLD = None
    LIST_FIELDS = ["规则集名称", "包含规则", "执行顺序", "阻断策略", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["规则集名称", "包含规则", "执行顺序"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认规则集": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is None or action != "撤回记录":
            return entry, message
        # 撤回回执与历史回执在规则集事务提交后再写，避免嵌套事务。
        self._record_withdrawal(entry)
        return entry, message

    def _record_withdrawal(self, entry: dict[str, Any]) -> None:
        seconds = admission.stamp(entry.get("撤回时间戳")) or int(time.time())
        receipt_no = entry.get("撤回回执编号") or f"WDR-{entry.get('id')}"
        with store.edit("audit"):
            rows = store.rows("audit")
            rows.append({
                "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                "操作时间": entry.get("撤回时刻", ""),
                "操作类型": "规则集撤回",
                "操作人员": entry.get("负责人", ""),
                "影响任务": entry.get("登记编号", ""),
                "登记编号": receipt_no,
                "负责人": entry.get("负责人", ""),
                "生效版本": entry.get("生效版本", "1.0"),
                "附注": f"规则集 {entry.get('id')} 撤回，出具撤回回执",
                "status": "已确认",
                "pending": False,
                "abnormal": True,
            })
        # 固化此前已经受理的轮次，保住确已开办的历史。
        admission.backfill_receipts(entry, seconds)
        # 撤回后仍残留的无受理资格执行（历史上被错误受理的）就地撤销。
        admission.withdraw_residual_runs(entry)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super()._run_action(entry_id, action)
        if entry is None:
            return None, message
        if action != "撤回记录":
            return entry, message

        seconds = int(time.time())
        entry["撤回时刻"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seconds))
        entry["撤回时间戳"] = str(seconds)
        entry["撤回回执编号"] = f"WDR-{entry_id}"
        return entry, message

    def get_ruleset_pipeline(self, ruleset_id: int) -> dict[str, Any]:
        """返回规则集的已编排规则列表和执行顺序。"""
        entry = store.find(self.MODULE, ruleset_id)
        if entry is None:
            return {"ruleset_id": ruleset_id, "found": False}
        rule_names = str(entry.get("包含规则", "")).split(",")
        rules = []
        for name in rule_names:
            name = name.strip()
            if not name:
                continue
            match = next(
                (r for r in store.rows("rule") if str(r.get("规则名称", "")) == name), None
            )
            if match:
                rules.append(match)
        return {
            "ruleset": entry,
            "rules": rules,
            "execution_order": entry.get("执行顺序", "sequential"),
            "blocking_strategy": entry.get("阻断策略", "fail-fast"),
            "found": True,
        }

    def admission(self, ruleset_id: int) -> dict[str, Any]:
        """规则集的准入状态与上轮校验历史。"""
        return admission.ruleset_admission(ruleset_id)
