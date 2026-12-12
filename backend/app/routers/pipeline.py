"""校验管道端点：跨模块调度 task→claim→rule→report→anomaly，
失败经 retry→quarantine，进度实时跟踪，质量汇总统计。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Query

from app.schemas import ActionResult
from app.services import admission, service_for

router = APIRouter(prefix="/api/pipeline", tags=["校验管道"])


def merged(body: dict[str, Any] | None, **params: Any) -> dict[str, Any]:
    """合并查询参数与可选 JSON 请求体，正文优先。"""
    values = {key: value for key, value in params.items() if value not in (None, "")}
    if body:
        values.update({key: value for key, value in body.items() if value is not None})
    return values


@router.post("/run-task")
def run_task(
    dataset_ref: str = Query(..., description="数据集编号"),
    ruleset_id: int = Query(..., ge=1, description="规则集ID"),
    node: str = Query(default="pipeline-worker", description="执行节点"),
) -> ActionResult:
    """
    提交校验任务并执行完整管道：
    task(提交) → receipt(受理回执) → claim(租约) → rule(逐条执行) → report(报告) → anomaly(异常记录)
    失败任务记录后可在 /retry-task 重试。

    准入先于一切写入：规则集已撤回时直接拒绝，不创建任务、不分配租约、
    不生成报告；已交付的历史报告仍按原编号复核。
    """
    task_svc = service_for("task")
    claim_svc = service_for("claim")
    rule_svc = service_for("rule")
    ruleset_svc = service_for("ruleset")
    report_svc = service_for("report")
    anomaly_svc = service_for("anomaly")
    progress_svc = service_for("progress")
    retry_svc = service_for("retry")

    import time

    # 0. 准入：规则集已撤回时不创建任何记录。
    gate = admission.ruleset_admission(ruleset_id)
    if not gate.get("found"):
        return ActionResult(ok=False, message=gate.get("message") or f"规则集 {ruleset_id} 不存在")
    if not gate.get("admitted"):
        return ActionResult(
            ok=False,
            message=gate.get("message") or "规则集当前不予受理",
            entry={
                "admission": {
                    "admitted": False,
                    "reason": gate.get("reason"),
                    "ruleset_id": ruleset_id,
                    "ruleset_status": gate.get("status"),
                    "withdrawal_receipt": gate.get("withdrawal_receipt"),
                },
                "prior_runs": gate.get("prior_runs", []),
            },
        )

    ts = time.strftime("%Y-%m-%d %H:%M:%S")

    # 1. task：提交校验任务
    task_entry, missing = task_svc.create_entry({
        "数据集编号": dataset_ref,
        "规则集编号": str(ruleset_id),
        "提交时间": ts,
        "优先级": "normal",
        "登记编号": f"TASK-{dataset_ref}-{int(time.time())}",
        "负责人": node,
        "生效版本": "1.0",
    })
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")

    task_id = task_entry.get("id")
    task_ref = str(task_id)
    # 确认任务
    task_svc.run_action(task_id, "提交任务")

    # 受理回执：留下这一轮确已受理、后续可按回执核对的历史。
    acceptance = admission.ensure_receipt(
        admission.find_task(task_id), gate.get("ruleset"), node=node
    )

    # 阶段 1
    progress_svc.update_pipeline_progress(task_ref, "task_submitted", 1, 5)

    # 2. claim：分配执行租约
    lease = claim_svc.acquire_lease(task_ref, node)
    if not lease.get("ok"):
        return ActionResult(
            ok=False,
            message=f"租约分配失败: {lease.get('message')}",
            entry={"admission": lease.get("admission"), "receipt": acceptance},
        )

    # 阶段 2
    progress_svc.update_pipeline_progress(task_ref, "claim_acquired", 2, 5)

    # 3. ruleset：获取规则集编排
    rs_info = ruleset_svc.get_ruleset_pipeline(ruleset_id)
    if not rs_info.get("found"):
        return ActionResult(ok=False, message=f"规则集 {ruleset_id} 不存在")
    rule_ids = [int(r.get("id", 0)) for r in rs_info.get("rules", []) if r.get("id")]
    if not rule_ids:
        return ActionResult(ok=False, message="规则集中无有效规则")

    # 3. rule：逐条执行规则
    rule_results = rule_svc.execute_rule_batch(rule_ids, dataset_ref)

    # 阶段 3
    progress_svc.update_pipeline_progress(task_ref, "rules_executing", 3, 5)

    # 4. report：生成校验报告
    report_result = report_svc.generate_pipeline_report(task_ref, rule_results)
    report_ref = str(report_result.get("report", {}).get("id", ""))

    # 阶段 4
    progress_svc.update_pipeline_progress(task_ref, "report_generating", 4, 5)

    # 5. anomaly：记录异常明细
    anomaly_result = anomaly_svc.record_pipeline_anomalies(report_ref, rule_results)

    # 如果有失败，检查是否需要重试
    retry_hint = None
    if report_result.get("failed", 0) > 0:
        retry_info = retry_svc.assess_retry_viability(task_ref)
        retry_hint = {
            "should_retry": not retry_info.get("exceeded"),
            "retry_count": retry_info.get("retry_count"),
            "max_retry": retry_info.get("max_retry"),
        }

    # 阶段 5
    progress_svc.update_pipeline_progress(
        task_ref,
        "completed" if report_result.get("failed", 0) == 0 else "failed",
        5, 5,
    )

    task_svc.mark_executed(task_id)

    return ActionResult(
        ok=True,
        message=f"管道执行完成: {report_result.get('passed')}/{report_result.get('passed', 0) + report_result.get('failed', 0)} 通过",
        entry={
            "task_id": task_id,
            "report": report_result,
            "anomalies": anomaly_result.get("count", 0),
            "retry_hint": retry_hint,
            "lease": lease,
            "receipt": admission.latest_receipt(admission.find_task(task_id)),
        },
    )


@router.get("/admission")
def ruleset_admission(
    ruleset_id: int = Query(..., ge=1, description="规则集ID"),
) -> ActionResult:
    """规则集准入状态：是否仍受理新校验、撤回回执、上轮校验历史。"""
    result = admission.ruleset_admission(ruleset_id)
    return ActionResult(
        ok=bool(result.get("found")),
        message=result.get("message") or "查询完成",
        entry=result,
    )


@router.get("/receipt")
def receipt(
    task_id: str | None = Query(default=None, description="任务ID或登记编号"),
    reference: str | None = Query(default=None, description="任务ID或登记编号"),
) -> ActionResult:
    """查询上轮校验回执，并与实际开办结果互相核对。"""
    task_ref = task_id or reference
    if not task_ref:
        return ActionResult(ok=False, message="需要提供 task_id 或 reference")
    svc = service_for("receipt")
    result = svc.cross_check(task_ref)
    if not result.get("found"):
        return ActionResult(ok=False, message=f"任务 {task_ref} 不存在", entry=result)
    receipt_entry = result.get("summary", {}).get("receipt")
    return ActionResult(
        ok=True,
        message="回执查询成功" if receipt_entry else "该任务没有受理回执",
        entry=result,
    )


@router.get("/receipts")
def receipts(
    ruleset_id: int = Query(..., ge=1, description="规则集ID"),
) -> ActionResult:
    """按规则集查询全部上轮校验回执，供值班员凭撤回回执核对历史。"""
    result = admission.ruleset_admission(ruleset_id)
    if not result.get("found"):
        return ActionResult(ok=False, message=f"规则集 {ruleset_id} 不存在")
    return ActionResult(
        ok=True,
        message="上轮校验回执",
        entry={
            "ruleset_id": ruleset_id,
            "withdrawal_receipt": result.get("withdrawal_receipt"),
            "receipts": admission.receipts_for_ruleset(ruleset_id),
            "prior_runs": result.get("prior_runs", []),
        },
    )


@router.post("/return-pending")
def return_pending(
    task_id: str | None = Query(default=None, description="任务ID或登记编号"),
    reason: str = Query(default="", description="退回原因"),
    body: dict[str, Any] | None = Body(default=None),
) -> ActionResult:
    """把尚处于待开办的请求退回；已实际开办的运行不在退回范围。"""
    values = merged(body, task_id=task_id, reason=reason)
    task_ref = values.get("task_id") or values.get("reference")
    if not task_ref:
        return ActionResult(ok=False, message="需要提供 task_id")
    result = service_for("claim").return_pending(task_ref, values.get("reason", ""))
    return ActionResult(
        ok=bool(result.get("ok")),
        message=result.get("message", ""),
        entry=result,
    )


@router.post("/corrections")
def submit_correction(
    task_id: str | None = Query(default=None, description="原执行任务ID或登记编号"),
    withdrawal_receipt: str | None = Query(default=None, description="撤回回执编号"),
    material: str = Query(default="", description="迟到校验依据/勘误材料"),
    basis: str = Query(default="", description="勘误依据说明"),
    field_name: str = Query(default="", description="涉及字段"),
    row_number: str = Query(default="", description="涉及行号"),
    reviewer: str = Query(default="reviewer", description="复核员"),
    remark: str = Query(default="", description="备注"),
    body: dict[str, Any] | None = Body(default=None),
) -> ActionResult:
    """凭撤回回执提交材料勘误：作为独立更正受理，不覆盖原报告；重复补件返回原更正号。"""
    values = merged(
        body,
        task_id=task_id,
        withdrawal_receipt=withdrawal_receipt,
        material=material,
        basis=basis,
        field_name=field_name,
        row_number=row_number,
        reviewer=reviewer,
        remark=remark,
    )
    task_ref = values.get("task_id") or values.get("reference")
    if not task_ref:
        return ActionResult(ok=False, message="需要提供 task_id 或 reference")
    result = service_for("correction").submit(
        task_ref,
        withdrawal_receipt=values.get("withdrawal_receipt"),
        material=values.get("material", ""),
        basis=values.get("basis", ""),
        field_name=values.get("field_name", ""),
        row_number=values.get("row_number", ""),
        reviewer=values.get("reviewer", "reviewer"),
        remark=values.get("remark", ""),
    )
    return ActionResult(
        ok=bool(result.get("ok")),
        message=result.get("message", ""),
        entry=result,
    )


@router.get("/corrections")
def list_corrections(
    report_id: int | None = Query(default=None, description="按报告ID筛选"),
    task_id: str | None = Query(default=None, description="按任务ID筛选"),
) -> ActionResult:
    """当前可复核的更正明细；原报告内容保持不变。"""
    svc = service_for("correction")
    rows = list(svc.list_entries(size=1_000_000)[0])
    if report_id is not None:
        rows = [row for row in rows if str(row.get("报告编号")) == str(report_id)]
    if task_id is not None:
        rows = [row for row in rows if str(row.get("任务编号")) == str(task_id)]
    return ActionResult(ok=True, message="更正明细", entry={"items": rows, "total": len(rows)})


@router.get("/task-status")
def task_status(task_id: int = Query(..., ge=1, description="任务ID")) -> ActionResult:
    """查询任务完整管道状态：进度、报告、异常、重试、隔离情况。"""
    task_svc = service_for("task")
    snapshot = task_svc.pipeline_snapshot(task_id)
    if not snapshot.get("found"):
        return ActionResult(ok=False, message=f"任务 {task_id} 不存在")
    return ActionResult(ok=True, message="查询成功", entry=snapshot)


@router.post("/retry-task")
def retry_task(
    task_id: int = Query(..., ge=1, description="任务ID"),
    node: str = Query(default="pipeline-worker"),
) -> ActionResult:
    """对失败任务执行重试；超限则自动移入隔离队列。"""
    task_svc = service_for("task")
    retry_svc = service_for("retry")
    quarantine_svc = service_for("quarantine")
    claim_svc = service_for("claim")
    progress_svc = service_for("progress")

    task_ref = str(task_id)
    task_entry = task_svc.get_entry(task_id)
    if task_entry is None:
        return ActionResult(ok=False, message=f"任务 {task_id} 不存在")

    retry_info = retry_svc.assess_retry_viability(task_ref)
    if retry_info.get("exceeded"):
        # 移入隔离队列
        iso = quarantine_svc.isolate_task(
            task_ref,
            f"重试 {retry_info.get('retry_count')}/{retry_info.get('max_retry')} 超限",
        )
        progress_svc.update_pipeline_progress(task_ref, "quarantined", 5, 5)
        return ActionResult(
            ok=True,
            message=f"重试超限，已隔离",
            entry={"quarantine": iso, "retry_info": retry_info},
        )

    # 重新分配租约（准入与首次开办一致：撤回后无受理资格的任务不得续租）
    lease = claim_svc.acquire_lease(task_ref, node)
    if not lease.get("ok"):
        return ActionResult(
            ok=False,
            message=f"租约分配失败: {lease.get('message')}",
            entry={"admission": lease.get("admission"), "retry_info": retry_info},
        )
    progress_svc.update_pipeline_progress(
        task_ref, "retrying", retry_info.get("retry_count", 0) + 1, 5,
    )
    return ActionResult(
        ok=True,
        message=f"重试已启动，当前第 {retry_info.get('retry_count', 0) + 1} 次",
        entry={"lease": lease, "retry_info": retry_info},
    )


@router.get("/quality-stats")
def quality_stats(
    task_id: int | None = Query(default=None, description="可选，指定任务ID获取单任务质量"),
) -> ActionResult:
    """质量统计：通过率、异常率、隔离率汇总；支持指定任务ID查看单任务统计。"""
    quality_svc = service_for("quality")
    if task_id is not None:
        reports = [
            r for r in service_for("report").list_entries()[0]
            if str(r.get("任务编号")) == str(task_id)
        ]
        if not reports:
            return ActionResult(ok=False, message=f"任务 {task_id} 无关联报告")
        result = quality_svc.compute_report_quality(reports[0].get("id", 0))
        return ActionResult(ok=True, message="单任务质量统计", entry=result)

    stats = quality_svc.aggregate_pipeline_stats()
    return ActionResult(ok=True, message="全局质量统计", entry=stats)


@router.get("/pipeline-overview")
def pipeline_overview() -> ActionResult:
    """管道全貌：所有模块的概览状态，包括任务、报告、异常、隔离的汇总。"""
    tasks = service_for("task").list_entries(size=200)[0]
    reports = service_for("report").list_entries(size=200)[0]
    anomalies = service_for("anomaly").list_entries(size=200)[0]
    quarantines = service_for("quarantine").list_quarantined()
    retries = service_for("retry").list_entries(size=200)[0]
    rulesets = service_for("ruleset").list_entries(size=200)[0]

    overview = {
        "pipeline_stages": [
            {"stage": "task", "entity": "校验任务", "count": len(tasks)},
            {"stage": "claim", "entity": "执行租约", "count": len(service_for("claim").list_entries(size=200)[0])},
            {"stage": "rule", "entity": "校验规则", "count": len(service_for("rule").list_entries(size=200)[0])},
            {"stage": "report", "entity": "校验报告", "count": len(reports)},
            {"stage": "anomaly", "entity": "异常明细", "count": len(anomalies)},
            {"stage": "retry", "entity": "重试策略", "count": len(retries)},
            {"stage": "quarantine", "entity": "隔离队列", "count": len(quarantines)},
            {"stage": "progress", "entity": "执行进度", "count": len(service_for("progress").list_entries(size=200)[0])},
            {"stage": "quality", "entity": "质量统计", "count": len(service_for("quality").list_entries(size=200)[0])},
        ],
        "task_count": len(tasks),
        "report_count": len(reports),
        "anomaly_count": len(anomalies),
        "quarantine_count": len(quarantines),
        "ruleset_count": len(rulesets),
    }
    return ActionResult(ok=True, message="管道全貌", entry=overview)


@router.post("/quarantine-review")
def quarantine_review(
    task_id: int = Query(..., ge=1, description="隔离任务ID"),
    action: str = Query(..., description="release 或 reject"),
) -> ActionResult:
    """复查隔离任务：释放回管道，或永久拒绝。"""
    quarantine_svc = service_for("quarantine")
    entries = [
        q for q in quarantine_svc.list_quarantined()
        if str(q.get("任务编号")) == str(task_id)
    ]
    if not entries:
        return ActionResult(ok=False, message=f"任务 {task_id} 不在隔离队列中")

    entry = entries[0]
    if action == "release":
        quarantine_svc.run_action(entry.get("id"), "撤回记录")
        return ActionResult(ok=True, message=f"任务 {task_id} 已从隔离中释放")
    elif action == "reject":
        quarantine_svc.run_action(entry.get("id"), "确认隔离")
        return ActionResult(ok=True, message=f"任务 {task_id} 已永久隔离")
    return ActionResult(ok=False, message=f"未知动作: {action}，可选 release/reject")