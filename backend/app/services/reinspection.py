"""复检委托公共域逻辑：委托范围校验、凭据有效期、缺陷项目拆分与追溯。

这里的函数不直接对外暴露为模块，只供复检委托、复检凭据、复检记录、
质量检查和验收记录五个服务共用，保证「谁能复检、能复检什么」只有一份判定。
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from app.store import store

DELEGATION_MODULE = "reinspection_delegation"
CREDENTIAL_MODULE = "recheck_credential"
ATTEMPT_MODULE = "recheck_attempt"

# 委托状态
DELEGATION_PENDING = "待提交"
DELEGATION_SUBMITTED = "已提交"
DELEGATION_REVOKED = "已撤销"
DELEGATION_EXPIRED = "已过期"

# 凭据状态
CREDENTIAL_VALID = "有效"
CREDENTIAL_VOID = "已作废"
CREDENTIAL_EXPIRED = "已过期"

# 复检记录状态
ATTEMPT_RUNNING = "进行中"
ATTEMPT_SUBMITTED = "已提交"
ATTEMPT_CONFLICT = "冲突待核实"
ATTEMPT_ACCEPTED = "已受理"
ATTEMPT_REJECTED = "已不受理"
ATTEMPT_VOID = "已作废"

DEFECT_ALL = "全部"


def now_text() -> str:
    """本地时间戳，精确到秒，便于比对撤销与提交的先后。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def is_expired(deadline: str | None) -> bool:
    """有效期按日期比较；空有效期表示长期有效。"""
    text = str(deadline or "").strip()
    if not text:
        return False
    try:
        return date.fromisoformat(text[:10]) < date.today()
    except ValueError:
        return False


def split_defects(raw: Any) -> list[str]:
    """把「榫卯松动、卯口开裂」拆成去重的缺陷项目列表。"""
    parts = re.split(r"[、,，;；/|\s]+", str(raw or ""))
    result: list[str] = []
    for part in parts:
        item = part.strip()
        if item and item not in result:
            result.append(item)
    return result


def defect_scope_allows(scope: Any, requested: Any) -> tuple[bool, str]:
    """判断委托限定的缺陷项目是否覆盖本次复检请求。

    委托写「全部」时覆盖该工序所有缺陷；否则请求必须是委托限定的子集，
    多出的缺陷按越权处理。
    """
    scope_items = split_defects(scope)
    if DEFECT_ALL in scope_items or not scope_items:
        return True, ""
    requested_items = split_defects(requested)
    if not requested_items:
        return False, "未指定本次复检的缺陷项目"
    overflow = [item for item in requested_items if item not in scope_items]
    if overflow:
        return False, f"越权：缺陷项目「{'、'.join(overflow)}」不在委托范围「{'、'.join(scope_items)}」内"
    return True, ""


def find_delegation(delegation_id: int) -> dict[str, Any] | None:
    return store.find(DELEGATION_MODULE, delegation_id)


def find_credential(ref: Any) -> dict[str, Any] | None:
    """按凭据编号或主键查找凭据，前端两种引用都允许。"""
    text = str(ref or "").strip()
    if not text:
        return None
    for row in store.rows(CREDENTIAL_MODULE):
        if str(row.get("凭据编号", "")) == text:
            return row
    try:
        return store.find(CREDENTIAL_MODULE, int(text))
    except (TypeError, ValueError):
        return None


def find_attempt(ref: Any) -> dict[str, Any] | None:
    text = str(ref or "").strip()
    if not text:
        return None
    try:
        return store.find(ATTEMPT_MODULE, int(text))
    except (TypeError, ValueError):
        return None


def credential_state(credential: dict[str, Any]) -> str:
    """凭据的实时状态：被撤销即作废，过期按有效期判定。"""
    status = str(credential.get("凭据状态", CREDENTIAL_VALID))
    if status == CREDENTIAL_VALID and is_expired(credential.get("有效期至")):
        return CREDENTIAL_EXPIRED
    return status


def credential_blocker(credential: dict[str, Any]) -> str:
    """返回凭据不能用于开始新复检的原因；空字符串表示可用。"""
    status = credential_state(credential)
    if status == CREDENTIAL_VOID:
        return "复检凭据对应的委托已被撤销，不能开始新的复检"
    if status == CREDENTIAL_EXPIRED:
        return "复检凭据已过期，不能开始新的复检"
    delegation = find_delegation(int(credential.get("委托ID", 0)))
    if delegation is None:
        return "复检凭据对应的委托不存在"
    if delegation.get("status") == DELEGATION_REVOKED:
        return "复检凭据对应的委托已被撤销，不能开始新的复检"
    if delegation.get("status") == DELEGATION_EXPIRED or is_expired(delegation.get("有效期至")):
        return "复检凭据对应的委托已过期，不能开始新的复检"
    if delegation.get("status") != DELEGATION_SUBMITTED:
        return f"复检委托当前状态为「{delegation.get('status', '')}」，不能开始复检"
    return ""


def attempts_for(quality_id: int) -> list[dict[str, Any]]:
    return [row for row in store.rows(ATTEMPT_MODULE) if int(row.get("检查记录", 0)) == quality_id]


def latest_attempt(quality_id: int) -> dict[str, Any] | None:
    rows = attempts_for(quality_id)
    return rows[-1] if rows else None


def open_attempt_for(quality_id: int, credential: dict[str, Any] | None = None) -> dict[str, Any] | None:
    for row in attempts_for(quality_id):
        if row.get("status") != ATTEMPT_RUNNING:
            continue
        if credential is not None and str(row.get("复检凭据", "")) != str(credential.get("凭据编号", "")):
            continue
        return row
    return None


def attempts_for_process(process: str) -> list[dict[str, Any]]:
    return [row for row in store.rows(ATTEMPT_MODULE) if str(row.get("检查工序", "")) == process]


def unresolved_conflicts(process: str) -> list[dict[str, Any]]:
    return [row for row in attempts_for_process(process) if row.get("status") == ATTEMPT_CONFLICT]


def trace_for_acceptance(entry: dict[str, Any]) -> dict[str, Any]:
    """验收签署追溯：签署时冻结的凭据 + 该工序全部复检记录。"""
    process = str(entry.get("验收工序", ""))
    attempts = [
        {
            "复检记录": row.get("id"),
            "复检凭据": row.get("复检凭据"),
            "受托监理": row.get("受托监理"),
            "缺陷项目": row.get("复检缺陷"),
            "复检结论": row.get("复检结论"),
            "复检状态": row.get("status"),
            "开始时间": row.get("开始时间"),
            "结论时间": row.get("结论时间"),
            "冲突": bool(row.get("冲突")),
            "冲突原因": row.get("冲突原因", ""),
            "核实结论": row.get("核实结论", ""),
        }
        for row in attempts_for_process(process)
    ]
    return {
        "验收工序": process,
        "签署复检凭据": entry.get("签署复检凭据", ""),
        "签署复检结论": entry.get("签署复检结论", ""),
        "签署复检人": entry.get("签署复检人", ""),
        "签署复检时间": entry.get("签署复检时间", ""),
        "签署复检记录": entry.get("签署复检记录", ""),
        "复检记录": attempts,
    }


def ensure_acceptance(process: str, entry: dict[str, Any]) -> dict[str, Any]:
    """找到（或补建）该工序的验收记录，让复检结论进入验收员的签署待办。"""
    for row in store.rows("acceptance_record"):
        if str(row.get("验收工序", "")) == process:
            return row
    rows = store.rows("acceptance_record")
    row = {
        "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
        "验收工序": process,
        "验收标准": entry.get("技术标准", ""),
        "验收结论": "",
        "遗留问题": entry.get("不合格项", "") or "无",
        "整改期限": "",
        "验收人": "",
        "验收日期": "",
        "备注说明": f"由复检记录触发创建（工序 {process}）",
        "status": "待验收",
        "pending": True,
        "abnormal": False,
    }
    rows.append(row)
    return row


def remaining_defects(process: str) -> list[str]:
    """该工序未被有效委托覆盖的缺陷项目，用于提示剩余检查交给谁补做。

    只统计仍处于「已提交」的委托；撤销或过期的委托不再覆盖任何缺陷。
    """
    delegations = [
        row for row in store.rows(DELEGATION_MODULE)
        if str(row.get("检查工序", "")) == process
        and row.get("status") == DELEGATION_SUBMITTED
    ]
    covered: list[str] = []
    for delegation in delegations:
        items = split_defects(delegation.get("缺陷项目"))
        if DEFECT_ALL in items:
            return []
        covered.extend(item for item in items if item not in covered)
    declared: list[str] = []
    for quality in store.query_by_field("quality_inspect", "检查工序", process):
        for field in ("检查项目", "不合格项"):
            for item in split_defects(quality.get(field)):
                if item not in declared and item not in ("无",):
                    declared.append(item)
    return [item for item in declared if item not in covered]


def resolve_conflict(process: str, accepted: bool, note: str) -> list[dict]:
    """核实冲突结论是否受理，并回写验收记录与待补检查分工。

    返回（可能）被修改的验收记录与复检记录副本。
    """
    effects: list[dict] = []
    remaining = remaining_defects(process)
    for attempt in store.rows(ATTEMPT_MODULE):
        if str(attempt.get("检查工序", "")) != process or attempt.get("status") != ATTEMPT_CONFLICT:
            continue
        attempt["status"] = ATTEMPT_ACCEPTED if accepted else ATTEMPT_REJECTED
        attempt["核实结论"] = note
        attempt["核实时间"] = now_text()
        attempt["结论可用"] = accepted
        attempt["冲突"] = False
        attempt["pending"] = False
        effects.append(dict(attempt))
        for acceptance in store.rows("acceptance_record"):
            if str(acceptance.get("验收工序", "")) != process:
                continue
            acceptance["复检冲突"] = False
            acceptance["复检冲突说明"] = ""
            acceptance["复检核实"] = note
            acceptance["复检已受理"] = accepted
            acceptance["复检结论可用"] = accepted
            if accepted:
                acceptance["复检结论"] = attempt.get("复检结论", "")
                acceptance["复检凭据"] = attempt.get("复检凭据", "")
                acceptance["复检记录"] = attempt.get("id")
                acceptance["复检受托监理"] = attempt.get("受托监理", "")
                if acceptance.get("status") != "已签署" and not acceptance.get("验收结论"):
                    acceptance["验收结论"] = attempt.get("复检结论", "")
                acceptance["待补检查"] = "、".join(remaining)
                acceptance["补检责任人"] = "检查人"
            else:
                acceptance["复检结论"] = ""
                acceptance["复检凭据"] = ""
                acceptance["复检记录"] = ""
                if acceptance.get("status") != "已签署":
                    acceptance["验收结论"] = ""
                acceptance["待补检查"] = "、".join(remaining)
                acceptance["补检责任人"] = "检查人"
            acceptance["pending"] = acceptance.get("status") != "已签署"
            effects.append(dict(acceptance))
    return effects

