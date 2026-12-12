"""准入核对：规则集撤回后的受理资格、上轮校验回执与实际开办结果互相核对。

这一层只读取 store，不依赖具体领域服务，避免服务之间循环引用。
回执（receipt）记录一次校验从“受理”到“开办”的历史；租约（claim）记录实际
开办结果。两者可以逐条核对，撤回只影响尚未受理的新工作，不回写既有历史。
"""
from __future__ import annotations

import time
from typing import Any

from app.store import store

WITHDRAWN_STATUS = "已撤回"
ADMITTED_STATUS = "已确认"


def stamp(value: Any) -> int | None:
    """把时间戳字段读成整数；无法解析时返回 None。"""
    try:
        return int(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def now() -> tuple[int, str]:
    seconds = int(time.time())
    return seconds, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seconds))


def as_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return None


def find_task(task_ref: Any) -> dict[str, Any] | None:
    """按 id 或登记编号查任务。"""
    if task_ref is None:
        return None
    ref = str(task_ref).strip()
    direct = as_int(ref)
    if direct is not None:
        found = store.find("task", direct)
        if found is not None:
            return found
    return next(
        (
            row
            for row in store.rows("task")
            if str(row.get("登记编号", "")).strip() == ref
        ),
        None,
    )


def task_ruleset(task: dict[str, Any] | None) -> dict[str, Any] | None:
    if not task:
        return None
    ruleset_id = as_int(task.get("规则集编号"))
    return store.find("ruleset", ruleset_id) if ruleset_id is not None else None


def is_withdrawn(ruleset: dict[str, Any] | None) -> bool:
    return bool(ruleset) and ruleset.get("status") == WITHDRAWN_STATUS


def withdrawal_receipt(ruleset: dict[str, Any] | None) -> dict[str, Any] | None:
    """撤回回执：记录规则集撤回这一事实，可作为复核凭据。"""
    if not is_withdrawn(ruleset):
        return None
    ruleset_id = ruleset.get("id")
    return {
        "回执编号": ruleset.get("撤回回执编号") or f"WDR-{ruleset_id}",
        "规则集编号": ruleset_id,
        "规则集名称": ruleset.get("规则集名称"),
        "撤回时刻": ruleset.get("撤回时刻"),
        "撤回时间戳": stamp(ruleset.get("撤回时间戳")),
        "状态": ruleset.get("status"),
    }


def receipts_for_task(task: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not task:
        return []
    task_id = str(task.get("id"))
    return [
        row
        for row in store.rows("receipt")
        if str(row.get("任务编号")) == task_id
    ]


def latest_receipt(task: dict[str, Any] | None) -> dict[str, Any] | None:
    rows = receipts_for_task(task)
    return rows[-1] if rows else None


def receipts_for_ruleset(ruleset_id: int) -> list[dict[str, Any]]:
    return [
        row
        for row in store.rows("receipt")
        if as_int(row.get("规则集编号")) == ruleset_id
    ]


def claims_for_task(task: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not task:
        return []
    task_id = str(task.get("id"))
    return [
        row
        for row in store.rows("claim")
        if str(row.get("任务编号")) == task_id and row.get("status") != WITHDRAWN_STATUS
    ]


def reports_for_task(task: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not task:
        return []
    task_id = str(task.get("id"))
    return [
        row
        for row in store.rows("report")
        if str(row.get("任务编号")) == task_id and row.get("status") != WITHDRAWN_STATUS
    ]


def accepted_task(
    task: dict[str, Any] | None, ruleset: dict[str, Any] | None = None
) -> bool:
    """任务是否已经拿到受理答复：已有回执、已有实际开办痕迹，或撤回前已确认。"""
    if not task:
        return False
    if latest_receipt(task) is not None:
        return True
    if task.get("status") == ADMITTED_STATUS:
        # 撤回之后才做的确认不构成受理答复，不能据此取得开办资格。
        if ruleset is None:
            return True
        return not is_withdrawn(ruleset)
    return bool(claims_for_task(task) or reports_for_task(task))


def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def ensure_receipt(
    task: dict[str, Any],
    ruleset: dict[str, Any] | None,
    *,
    node: str = "pipeline",
    accepted_at: int | None = None,
    source: str = "pipeline",
) -> dict[str, Any]:
    """为一次校验出具受理回执；同一任务只有一份回执，重复调用返回原回执。"""
    existing = latest_receipt(task)
    if existing is not None:
        return existing
    accepted_seconds = accepted_at if accepted_at is not None else int(time.time())
    accepted_text = time.strftime(
        "%Y-%m-%d %H:%M:%S", time.localtime(accepted_seconds)
    )
    with store.edit("receipt"):
        rows = store.rows("receipt")
        entry = {
            "id": _next_id(rows),
            "任务编号": str(task.get("id")),
            "任务登记编号": task.get("登记编号", ""),
            "规则集编号": str(as_int(task.get("规则集编号")) or ""),
            "受理状态": "已受理",
            "受理时刻": str(accepted_seconds),
            "受理时间": accepted_text,
            "受理来源": source,
            "开办状态": "待开办",
            "开办时刻": "",
            "开办时间": "",
            "租约编号": "",
            "回执编号": f"RCPT-{task.get('id')}",
            "登记编号": f"RCPT-{task.get('id')}",
            "负责人": node,
            "生效版本": "1.0",
            "附注": "受理答复已出具",
            "status": "已受理",
            "pending": False,
            "abnormal": False,
        }
        rows.append(entry)
        return entry


def mark_receipt_launched(task_ref: Any, claim_id: Any) -> dict[str, Any] | None:
    task = find_task(task_ref)
    if task is None:
        return None
    receipt = latest_receipt(task)
    if receipt is None:
        return None
    seconds, text = now()
    with store.edit("receipt"):
        for row in store.rows("receipt"):
            if row.get("id") == receipt.get("id"):
                row["开办状态"] = "已开办"
                row["开办时刻"] = str(seconds)
                row["开办时间"] = text
                row["租约编号"] = str(claim_id)
                row["status"] = "已开办"
                row["附注"] = "执行方已凭受理答复取得执行租约"
                return row
    return None


def mark_receipt_returned(task_ref: Any, reason: str = "") -> dict[str, Any] | None:
    task = find_task(task_ref)
    if task is None:
        return None
    receipt = latest_receipt(task)
    if receipt is None:
        return None
    with store.edit("receipt"):
        for row in store.rows("receipt"):
            if row.get("id") == receipt.get("id"):
                row["开办状态"] = "已退回"
                row["status"] = "已退回"
                row["附注"] = reason or "待开办请求已退回"
                return row
    return None


def parse_time(value: Any) -> int | None:
    """把 'YYYY-mm-dd HH:MM:SS' 文本解析为时间戳。"""
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return int(time.mktime(time.strptime(text, fmt)))
        except (ValueError, OverflowError):
            continue
    return None


def task_created_after_withdrawal(
    task: dict[str, Any], ruleset: dict[str, Any], receipt: dict[str, Any] | None
) -> bool:
    """任务/受理是否明确发生在撤回之后。"""
    withdrawn_at = stamp(ruleset.get("撤回时间戳"))
    if withdrawn_at is None:
        return False
    accepted_at = receipt_accepted_at(receipt)
    if accepted_at is None and task.get("提交时间戳") is not None:
        accepted_at = stamp(task.get("提交时间戳"))
    if accepted_at is None:
        accepted_at = parse_time(task.get("提交时间"))
    # 无法确定时间的记录按历史保留，宁可漏撤也不误撤已交付历史。
    return accepted_at is not None and accepted_at > withdrawn_at


def withdraw_residual_runs(ruleset: dict[str, Any]) -> list[dict[str, Any]]:
    """撤回后才发现的无受理资格执行：撤销其租约与报告，不再显示为有效完成。

    只处理撤回之后才受理（或根本没有受理回执）的轮次；撤回前已受理的历史
    不动，仍按原编号复核。返回被撤销的记录摘要。
    """
    ruleset_id = as_int(ruleset.get("id"))
    if ruleset_id is None:
        return []
    revoked = []
    for task in store.rows("task"):
        if as_int(task.get("规则集编号")) != ruleset_id:
            continue
        receipt = latest_receipt(task)
        if not task_created_after_withdrawal(task, ruleset, receipt):
            continue
        if not (claims_for_task(task) or reports_for_task(task)):
            continue
        with store.edit("claim"):
            for row in store.rows("claim"):
                if (
                    str(row.get("任务编号")) == str(task.get("id"))
                    and row.get("status") != WITHDRAWN_STATUS
                ):
                    row["status"] = WITHDRAWN_STATUS
                    row["abnormal"] = True
                    row["附注"] = "规则集撤回后无受理资格，租约撤销"
        with store.edit("report"):
            for row in store.rows("report"):
                if (
                    str(row.get("任务编号")) == str(task.get("id"))
                    and row.get("status") != WITHDRAWN_STATUS
                ):
                    row["status"] = WITHDRAWN_STATUS
                    row["abnormal"] = True
                    row["附注"] = "规则集撤回后无受理资格，报告撤销"
        revoked.append({"任务编号": task.get("id"), "原因": "withdrawn_residual"})
    return revoked


def backfill_receipts(ruleset: dict[str, Any], withdrawn_at: int | None = None) -> list[dict[str, Any]]:
    """撤回时把此前确已受理的轮次固化成回执，保住已开办的历史。

    只为已经拿到受理答复的任务补回执；尚未受理的轮次不补，避免它凭撤回
    取得任何开办资格。
    """
    ruleset_id = as_int(ruleset.get("id"))
    if ruleset_id is None:
        return []
    created = []
    for task in store.rows("task"):
        if as_int(task.get("规则集编号")) != ruleset_id:
            continue
        if not accepted_task(task, ruleset):
            continue
        receipt = ensure_receipt(
            task,
            ruleset,
            node=str(task.get("负责人") or "system"),
            accepted_at=withdrawn_at,
            source="withdrawal_backfill",
        )
        if claims_for_task(task) and receipt.get("开办状态") != "已开办":
            mark_receipt_launched(task, (claims_for_task(task)[-1]).get("id"))
        created.append(receipt)
    return created


def receipt_accepted_at(receipt: dict[str, Any] | None) -> int | None:
    if not receipt:
        return None
    for field in ("受理时刻", "受理时间戳"):
        value = stamp(receipt.get(field))
        if value is not None:
            return value
    return None


def receipt_accepted_before_withdrawal(
    receipt: dict[str, Any] | None, ruleset: dict[str, Any] | None
) -> bool:
    if not receipt or receipt.get("受理状态") != "已受理":
        return False
    withdrawn_at = stamp(ruleset.get("撤回时间戳")) if ruleset else None
    accepted_at = receipt_accepted_at(receipt)
    if withdrawn_at is None:
        return True
    return accepted_at is not None and accepted_at <= withdrawn_at


def run_summary(task: dict[str, Any], ruleset: dict[str, Any] | None) -> dict[str, Any]:
    """把一次校验的受理回执、租约、报告整理成可互相核对的一条历史。"""
    receipt = latest_receipt(task)
    claims = claims_for_task(task)
    reports = reports_for_task(task)
    withdrawn = is_withdrawn(ruleset)

    if receipt:
        acceptance = receipt.get("受理状态")
        accepted = acceptance == "已受理"
    else:
        acceptance = "已受理" if accepted_task(task, ruleset) else "未受理"
        accepted = acceptance == "已受理"

    launched = bool(claims)
    if launched:
        launch_state = "已开办"
    elif receipt and receipt.get("开办状态") == "已退回":
        launch_state = "已退回"
    elif accepted:
        launch_state = "待开办"
    else:
        launch_state = "未开办"

    qualified = accepted and (not withdrawn or receipt_accepted_before_withdrawal(receipt, ruleset))
    # 回执与租约对不上才是真正的不一致：声称已开办却没有租约，或相反。
    receipt_launched = bool(receipt) and receipt.get("开办状态") == "已开办"
    inconsistent = receipt is not None and receipt_launched != launched
    return {
        "任务编号": task.get("id"),
        "任务登记编号": task.get("登记编号"),
        "数据集编号": task.get("数据集编号"),
        "规则集编号": as_int(task.get("规则集编号")),
        "回执编号": receipt.get("回执编号") if receipt else None,
        "受理状态": acceptance,
        "开办状态": launch_state,
        "已获开办资格": qualified,
        "租约编号": [row.get("id") for row in claims],
        "报告编号": [row.get("id") for row in reports],
        "报告已交付": bool(reports),
        "核对一致": not inconsistent,
        "receipt": receipt,
        "claims": claims,
        "reports": reports,
    }


def prior_runs(ruleset_id: int) -> list[dict[str, Any]]:
    """同一规则集下此前所有轮次的校验历史。"""
    ruleset = store.find("ruleset", ruleset_id)
    runs = []
    for task in store.rows("task"):
        if as_int(task.get("规则集编号")) != ruleset_id:
            continue
        runs.append(run_summary(task, ruleset))
    return runs


def ruleset_admission(ruleset_id: int) -> dict[str, Any]:
    """判断规则集当前是否还能受理新校验。"""
    ruleset = store.find("ruleset", ruleset_id)
    if ruleset is None:
        return {
            "found": False,
            "ruleset_id": ruleset_id,
            "admitted": False,
            "reason": "ruleset_not_found",
            "message": f"规则集 {ruleset_id} 不存在",
        }
    status = ruleset.get("status")
    # 只有撤回会关闭准入；草稿/待确认仍沿用原有受理流程。
    admitted = not is_withdrawn(ruleset)
    if admitted:
        reason = None
        message = "规则集当前可以受理新校验"
    else:
        reason = "ruleset_withdrawn"
        message = f"规则集 {ruleset_id} 已撤回，撤回后的新校验不予受理"
    return {
        "found": True,
        "ruleset_id": ruleset_id,
        "ruleset": ruleset,
        "status": status,
        "admitted": admitted,
        "withdrawn": is_withdrawn(ruleset),
        "reason": reason,
        "message": message,
        "withdrawal_receipt": withdrawal_receipt(ruleset),
        "prior_runs": prior_runs(ruleset_id),
    }


def task_admission(task_ref: Any) -> dict[str, Any]:
    """判断一次具体任务是否具备取得执行租约的资格。"""
    task = find_task(task_ref)
    if task is None:
        return {
            "found": False,
            "allowed": False,
            "reason": "task_not_found",
            "message": f"任务 {task_ref} 不存在，不能分配执行租约",
            "task": None,
        }
    ruleset = task_ruleset(task)
    receipt = latest_receipt(task)
    withdrawn = is_withdrawn(ruleset)
    # 已经退回的待开办请求不再取得租约；已有租约的开办历史仍可复用。
    returned = bool(receipt) and receipt.get("开办状态") == "已退回"

    if withdrawn and not receipt_accepted_before_withdrawal(receipt, ruleset):
        # 撤回后的准入以回执为准：没有撤回前受理答复的一律不得开办。
        allowed = False
        reason = "withdrawn_without_receipt"
        message = (
            f"规则集 {ruleset.get('id')} 已撤回，任务 {task.get('id')} "
            "没有撤回前已受理的回执，不能取得执行租约"
        )
    elif not accepted_task(task, ruleset):
        allowed = False
        reason = "task_not_accepted"
        message = f"任务 {task.get('id')} 尚未受理，不能取得执行租约"
    elif returned and not claims_for_task(task):
        allowed = False
        reason = "pending_returned"
        message = f"任务 {task.get('id')} 的待开办请求已退回，不能再取得执行租约"
    elif withdrawn:
        allowed = True
        reason = "kept_launch_qualification"
        message = f"任务 {task.get('id')} 在撤回前已受理，保留开办资格"
    else:
        allowed = True
        reason = "admitted"
        message = f"任务 {task.get('id')} 已受理，可以取得执行租约"

    return {
        "found": True,
        "allowed": allowed,
        "reason": reason,
        "message": message,
        "task": task,
        "ruleset": ruleset,
        "withdrawn": withdrawn,
        "receipt": receipt,
        "ruleset_receipt": withdrawal_receipt(ruleset),
    }


def task_cross_check(task_ref: Any) -> dict[str, Any]:
    """上轮校验回执与实际开办结果的互相核对视图。"""
    task = find_task(task_ref)
    if task is None:
        return {"found": False, "task_ref": task_ref}
    ruleset = task_ruleset(task)
    summary = run_summary(task, ruleset)
    receipt = summary.get("receipt")
    claims = summary.get("claims") or []
    receipt_launched = bool(receipt) and receipt.get("开办状态") == "已开办"
    actual_launched = bool(claims)
    return {
        "found": True,
        "task_id": task.get("id"),
        "summary": summary,
        "receipt_says_launched": receipt_launched,
        "actual_launched": actual_launched,
        "consistent": receipt_launched == actual_launched,
        "withdrawal_receipt": withdrawal_receipt(ruleset),
    }
