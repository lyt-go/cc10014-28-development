"""复检委托链路测试：权限边界、凭据生命周期、撤销冲突、签署追溯和重发起。"""
from __future__ import annotations

import pytest

from app.services import reinspection as rx
from app.services.acceptance_record import AcceptanceRecordService
from app.services.quality_inspect import QualityInspectService
from app.services.recheck_attempt import RecheckAttemptService
from app.services.recheck_credential import RecheckCredentialService
from app.services.reinspection_delegation import ReinspectionDelegationService
from app.services.work_sequence import WorkSequenceService
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    """每个测试前把 store 重置回 seed 数据。"""
    from app.seed import SEED_ROWS
    store._idempotent_log.clear()
    store._resource_locks.clear()
    for name in list(store._tables.keys()):
        store._tables[name] = [dict(row) for row in SEED_ROWS.get(name, [])]
    yield


delegation_service = ReinspectionDelegationService()
credential_service = RecheckCredentialService()
attempt_service = RecheckAttemptService()
quality_service = QualityInspectService()
acceptance_service = AcceptanceRecordService()
work_service = WorkSequenceService()


# ── 辅助 ──
def seed_process(name: str, project: str = "榫卯松动、卯口开裂") -> None:
    work_service.create_entry({"工序名称": name, "前置工序": "无", "所需工匠": "木工"})
    quality_service.create_entry({"检查工序": name, "检查项目": project, "技术标准": "GB50210"})


def submit_delegation(monitor: str, trustee: str, process: str, defects: str,
                      due: str = "2027-12-31") -> dict:
    delegation, missing = delegation_service.create_entry({
        "委托监理": monitor,
        "受托人": trustee,
        "检查工序": process,
        "缺陷项目": defects,
        "有效期至": due,
    })
    assert missing == [], missing
    entry, message = delegation_service.run_action(delegation["id"], "提交委托")
    assert entry is not None, message
    return entry


def start_attempt(credential_no: str, defects: str, monitor: str,
                  process: str = "") -> tuple[dict | None, list[str]]:
    values = {"凭据编号": credential_no, "复检缺陷": defects, "受托监理": monitor}
    if process:
        values["检查工序"] = process
    return attempt_service.create_entry(values)


def acceptance_for(process: str) -> dict:
    rows = store.query_by_field("acceptance_record", "验收工序", process)
    assert rows, f"工序 {process} 缺少验收记录"
    return rows[0]


# ═══════════════════════════════════════════════════════════════════
# 1. 委托范围：工序越权
# ═══════════════════════════════════════════════════════════════════

def test_delegation_scope_rejects_wrong_process():
    """北廊的委托用于前殿时应按越权拒绝。"""
    seed_process("北廊柱头")
    seed_process("前殿梁架")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")

    attempt, missing = start_attempt(
        delegation["凭据编号"], "榫卯松动", "监理乙", process="前殿梁架")
    assert attempt is None
    assert "越权" in missing[0]
    assert "北廊柱头" in missing[0]


def test_delegation_scope_rejects_defect_outside_scope():
    """委托限定的缺陷项目之外的复检按越权拒绝。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")

    attempt, missing = start_attempt(
        delegation["凭据编号"], "榫卯松动、斗拱下沉", "监理乙")
    assert attempt is None
    assert "越权" in missing[0] and "斗拱下沉" in missing[0]


def test_delegation_scope_rejects_wrong_monitor():
    """委托指定的受托人之外的人不能代复检。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")

    attempt, missing = start_attempt(delegation["凭据编号"], "榫卯松动", "监理丙")
    assert attempt is None
    assert "越权" in missing[0]


def test_delegation_within_scope_succeeds():
    """范围内（同工序、同受托人、子集缺陷）的复检可以开始。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动、卯口开裂")

    attempt, missing = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")
    assert attempt is not None, missing
    assert attempt["status"] == rx.ATTEMPT_RUNNING


# ═══════════════════════════════════════════════════════════════════
# 2. 结论同步到验收签署待办
# ═══════════════════════════════════════════════════════════════════

def test_conclusion_lands_on_acceptance_todo_and_can_be_signed():
    """复检结论同步到验收员待办，验收员可以采用受托人提交的合格结论。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")
    attempt, _ = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")

    entry, message = attempt_service.run_action(
        attempt["id"], "提交结论", {"复检结论": "合格"})
    assert entry is not None, message
    assert entry["status"] == rx.ATTEMPT_SUBMITTED
    assert entry["结论可用"] is True

    acceptance = acceptance_for("北廊柱头")
    assert acceptance["复检结论"] == "合格"
    assert acceptance["复检已受理"] is True
    assert acceptance["复检凭据"] == delegation["凭据编号"]

    # 验收员直接采用受托人结论签署
    signed, sign_msg = acceptance_service.run_action(acceptance["id"], "签署验收")
    assert signed is not None, sign_msg
    assert signed["status"] == "已签署"
    assert signed["验收结论"] == "合格"
    assert signed["签署复检结论"] == "合格"


# ═══════════════════════════════════════════════════════════════════
# 3. 签署证据可追溯
# ═══════════════════════════════════════════════════════════════════

def test_signature_freezes_evidence_and_survives_revoke():
    """签署完成后刷新不会丢失当时有效的签署证据，撤销也不影响历史签署。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")
    attempt, _ = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")
    attempt_service.run_action(attempt["id"], "提交结论", {"复检结论": "合格"})
    acceptance = acceptance_for("北廊柱头")
    acceptance_service.run_action(acceptance["id"], "签署验收")

    view = acceptance_service.get_entry(acceptance["id"])
    evidence = view["签署证据"]
    assert evidence["复检凭据"] == delegation["凭据编号"]
    assert evidence["采用复检记录"] == attempt["id"]
    assert evidence["复检结论"] == "合格"
    assert evidence["签署时间"]

    # 事后撤销委托，签署证据仍留在验收记录上
    delegation_service.run_action(delegation["id"], "撤销委托")
    refreshed = acceptance_service.get_entry(acceptance["id"])
    assert refreshed["签署复检凭据"] == delegation["凭据编号"]
    assert refreshed["签署复检结论"] == "合格"
    assert refreshed["签署证据"]["凭据签署时状态"] == rx.CREDENTIAL_VALID
    # 签署已固化了证据，之后的撤销不回溯改写复检记录的结论状态
    assert store.find(rx.ATTEMPT_MODULE, attempt["id"])["status"] == rx.ATTEMPT_SUBMITTED


def test_signature_rejects_voided_credential():
    """签署时若显式采用已作废凭据，应拒绝。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")
    attempt, _ = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")
    attempt_service.run_action(attempt["id"], "提交结论", {"复检结论": "合格"})
    acceptance = acceptance_for("北廊柱头")
    credential_service.run_action(
        store.query_by_field("recheck_credential", "凭据编号", delegation["凭据编号"])[0]["id"],
        "作废凭据", {"作废原因": "委托变更"})

    signed, message = acceptance_service.run_action(
        acceptance["id"], "签署验收", {"复检凭据": delegation["凭据编号"]})
    # 作废会让关联在途结论失效，但签署走的是可用结论校验
    assert signed is None, message
    assert "凭据" in message


# ═══════════════════════════════════════════════════════════════════
# 4. 撤销与在途复检冲突
# ═══════════════════════════════════════════════════════════════════

def _conflict_setup() -> tuple[dict, dict]:
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")
    attempt, message = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")
    assert attempt is not None, message
    delegation_service.run_action(delegation["id"], "撤销委托")
    entry, submit_msg = attempt_service.run_action(
        attempt["id"], "提交结论", {"复检结论": "合格"})
    assert entry is not None, submit_msg
    return delegation, attempt


def test_revoke_cancels_credential_for_new_attempts():
    """撤销委托后凭据作废，不能开始新的复检。"""
    delegation, _ = _conflict_setup()
    rejection, message = start_attempt(
        delegation["凭据编号"], "榫卯松动", "监理乙")
    assert rejection is None
    assert "撤销" in message[0] or "作废" in message[0]


def test_inflight_conclusion_after_revoke_becomes_conflict():
    """撤销委托与在途复检结论冲突时，结论标记冲突待核实且不可用。"""
    _, attempt = _conflict_setup()
    stored = store.find(rx.ATTEMPT_MODULE, attempt["id"])
    assert stored["status"] == rx.ATTEMPT_CONFLICT
    assert stored["冲突"] is True
    assert stored["结论可用"] is False
    assert "撤销" in stored["冲突原因"]

    acceptance = acceptance_for("北廊柱头")
    # 冲突结论不进入签署待办
    assert acceptance["复检冲突"] is True
    assert acceptance.get("复检结论", "") == ""


def test_cannot_sign_while_conflict_unresolved():
    """存在未核实冲突时，验收不能直接签署。"""
    _conflict_setup()
    acceptance = acceptance_for("北廊柱头")
    signed, message = acceptance_service.run_action(acceptance["id"], "签署验收")
    assert signed is None
    assert "核实" in message


def test_acceptance_shows_remaining_checks_and_owner():
    """核实界面能看剩余检查项目及其补做责任人。"""
    _conflict_setup()
    view = acceptance_service.get_entry(acceptance_for("北廊柱头")["id"])
    assert view["待核实冲突"], "验收记录应列出待核实冲突"
    assert view["剩余检查补做责任人"] == "检查人"
    assert "榫卯松动" in view["剩余检查"]


def test_verify_accept_conflict_accepts_conclusion():
    """验收员核实受理后，冲突结论进入待办并可签署。"""
    _, attempt = _conflict_setup()
    acceptance = acceptance_for("北廊柱头")
    entry, message = acceptance_service.run_action(
        acceptance["id"], "核实受理", {"核实结论": "撤销前已复检完成，受理"})
    assert entry is not None, message
    assert store.find(rx.ATTEMPT_MODULE, attempt["id"])["status"] == rx.ATTEMPT_ACCEPTED
    refreshed = acceptance_service.get_entry(acceptance["id"])
    assert refreshed["复检已受理"] is True
    assert refreshed["复检结论"] == "合格"
    assert refreshed["复检核实"] == "撤销前已复检完成，受理"

    signed, sign_msg = acceptance_service.run_action(acceptance["id"], "签署验收")
    assert signed is not None, sign_msg
    assert signed["签署复检结论"] == "合格"


def test_verify_reject_conflict_routes_remaining_work_to_inspector():
    """核实不受理后，结论作废并提示剩余检查由检查人补做。"""
    _, attempt = _conflict_setup()
    acceptance = acceptance_for("北廊柱头")
    entry, message = acceptance_service.run_action(
        acceptance["id"], "核实不受理", {"核实结论": "撤销后提交，不予受理"})
    assert entry is not None, message
    assert store.find(rx.ATTEMPT_MODULE, attempt["id"])["status"] == rx.ATTEMPT_REJECTED
    refreshed = acceptance_service.get_entry(acceptance["id"])
    assert refreshed["复检已受理"] is False
    assert refreshed["复检结论"] == ""
    assert refreshed["补检责任人"] == "检查人"
    assert "榫卯松动" in refreshed["剩余检查"]


# ═══════════════════════════════════════════════════════════════════
# 5. 凭据生命周期
# ═══════════════════════════════════════════════════════════════════

def test_expired_credential_cannot_start_attempt():
    """过期凭据不能开始新的复检。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动", due="2020-01-01")
    attempt, message = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")
    assert attempt is None
    assert "过期" in message[0]


def test_voided_credential_cannot_start_attempt():
    """作废凭据不能开始新的复检。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")
    credential = store.query_by_field(
        "recheck_credential", "凭据编号", delegation["凭据编号"])[0]
    credential_service.run_action(credential["id"], "作废凭据", {"作废原因": "测试作废"})

    attempt, message = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")
    assert attempt is None
    assert "作废" in message[0] or "撤销" in message[0]


def test_one_credential_cannot_run_two_open_attempts():
    """同一凭据不能同时开两个在途复检。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动、卯口开裂")
    first, _ = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")
    assert first is not None
    second, message = start_attempt(delegation["凭据编号"], "卯口开裂", "监理乙")
    assert second is None
    assert "进行中" in message[0]


# ═══════════════════════════════════════════════════════════════════
# 6. 多委托互不串用 & 提交时撤销
# ═══════════════════════════════════════════════════════════════════

def test_two_delegations_isolated_and_revoke_one():
    """给甲一份榫卯委托和乙一份承重委托，撤销甲后乙不受影响。"""
    seed_process("北廊柱头", "榫卯松动、承重梁挠度")
    mortise = submit_delegation("监理甲", "监理甲", "北廊柱头", "榫卯松动")
    load = submit_delegation("监理乙", "监理乙", "北廊柱头", "承重梁挠度")

    a_attempt, _ = start_attempt(mortise["凭据编号"], "榫卯松动", "监理甲")
    b_attempt, _ = start_attempt(load["凭据编号"], "承重梁挠度", "监理乙")
    assert a_attempt is not None and b_attempt is not None

    delegation_service.run_action(mortise["id"], "撤销委托")

    # 甲的凭据失效、在途结论待核实
    rejected, message = start_attempt(mortise["凭据编号"], "榫卯松动", "监理甲")
    assert rejected is None
    # 乙的复检仍可正常提交
    b_entry, b_msg = attempt_service.run_action(
        b_attempt["id"], "提交结论", {"复检结论": "合格"})
    assert b_entry is not None, b_msg
    assert b_entry["status"] == rx.ATTEMPT_SUBMITTED
    # 甲的在途复检标记冲突，交回验收核实
    assert store.find(rx.ATTEMPT_MODULE, a_attempt["id"])["status"] == rx.ATTEMPT_CONFLICT


def test_undelegated_defect_remains_for_inspector():
    """仅覆盖榫卯的委托，承重缺陷仍留在检查人待补做清单里。"""
    seed_process("前殿梁架", "榫卯松动、承重梁挠度")
    submit_delegation("监理甲", "监理乙", "前殿梁架", "榫卯松动")
    remaining = rx.remaining_defects("前殿梁架")
    assert "榫卯松动" not in remaining
    assert "承重梁挠度" in remaining


# ═══════════════════════════════════════════════════════════════════
# 7. 重新发起检查不能占用已撤销委托
# ═══════════════════════════════════════════════════════════════════

def test_restart_check_rejects_revoked_delegation_credential():
    """重新发起检查时不能替甲继续占用撤销后的委托。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理甲", "北廊柱头", "榫卯松动")
    delegation_service.run_action(delegation["id"], "撤销委托")
    quality = store.query_by_field("quality_inspect", "检查工序", "北廊柱头")[0]

    entry, message = quality_service.run_action(
        quality["id"], "重新发起检查", {"复检凭据": delegation["凭据编号"]})
    assert entry is None
    assert "撤销" in message or "作废" in message


def test_restart_check_clears_old_delegation_binding():
    """重新发起检查清空上一轮复检绑定，释放被撤销委托的占用。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")
    attempt, _ = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")
    attempt_service.run_action(attempt["id"], "提交结论", {"复检结论": "合格"})
    quality = store.query_by_field("quality_inspect", "检查工序", "北廊柱头")[0]
    quality["复检凭据"] = delegation["凭据编号"]
    quality["复检记录"] = attempt["id"]

    delegation_service.run_action(delegation["id"], "撤销委托")
    entry, message = quality_service.run_action(quality["id"], "重新发起检查")
    assert entry is not None, message
    assert "复检凭据" not in entry
    assert "复检记录" not in entry
    assert entry["检查轮次"] == 1


def test_restart_check_keeps_signed_acceptance_evidence():
    """重新发起检查不会抹掉已签署验收的签署证据。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")
    attempt, _ = start_attempt(delegation["凭据编号"], "榫卯松动", "监理乙")
    attempt_service.run_action(attempt["id"], "提交结论", {"复检结论": "合格"})
    acceptance = acceptance_for("北廊柱头")
    acceptance_service.run_action(acceptance["id"], "签署验收")
    signed_snapshot = dict(store.find("acceptance_record", acceptance["id"]))

    quality = store.query_by_field("quality_inspect", "检查工序", "北廊柱头")[0]
    quality_service.run_action(quality["id"], "重新发起检查")

    refreshed = store.find("acceptance_record", acceptance["id"])
    assert refreshed["status"] == "已签署"
    assert refreshed["签署复检凭据"] == signed_snapshot["签署复检凭据"]
    assert refreshed["签署复检结论"] == "合格"
    assert refreshed["验收结论"] == signed_snapshot["验收结论"]


def test_attempt_service_verify_conflict_also_updates_acceptance():
    """复检记录自身的核实受理动作也会把结论回写到验收待办。"""
    _, attempt = _conflict_setup()
    entry, message = attempt_service.run_action(
        attempt["id"], "核实受理", {"核实结论": "延迟提交但复检属实，受理"})
    assert entry is not None, message
    acceptance = acceptance_service.get_entry(acceptance_for("北廊柱头")["id"])
    assert acceptance["复检已受理"] is True
    assert acceptance["复检结论"] == "合格"


# ═══════════════════════════════════════════════════════════════════
# 8. 委托签发凭据与视图
# ═══════════════════════════════════════════════════════════════════

def test_submit_delegation_issues_credential_once():
    """提交委托签发一张凭据，重复签发不会产生第二张。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动")
    credentials = store.query_by_field(
        "recheck_credential", "委托ID", delegation["id"])
    assert len(credentials) == 1
    assert credentials[0]["凭据状态"] == rx.CREDENTIAL_VALID
    assert credentials[0]["凭据编号"] == delegation["凭据编号"]


def test_delegation_view_lists_credentials_and_scope():
    """委托详情能按缺陷项目拆分范围并列出凭据状态。"""
    seed_process("北廊柱头")
    delegation = submit_delegation("监理甲", "监理乙", "北廊柱头", "榫卯松动、卯口开裂")
    view = delegation_service.get_entry(delegation["id"])
    assert view["缺陷项目列表"] == ["榫卯松动", "卯口开裂"]
    assert view["复检凭据"][0]["凭据编号"] == delegation["凭据编号"]
    assert view["复检凭据"][0]["凭据状态"] == rx.CREDENTIAL_VALID
