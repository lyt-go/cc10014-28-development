"""复检记录领域服务：受托人凭凭据对限定工序和缺陷项目发起复检并提交结论。

三条硬约束：
1. 只能凭有效凭据开始，作废/过期的凭据不能开始新的复检；
2. 委托限定了监理、工序和缺陷项目，任一项超出都按越权拒绝；
3. 结论提交时若与监管方撤销委托冲突，标记为冲突待核实，由验收记录决定是否受理。
"""
from __future__ import annotations

from typing import Any

from app.services import reinspection as rx
from app.services.base import BaseModuleService
from app.store import store


class RecheckAttemptService(BaseModuleService):
    MODULE = rx.ATTEMPT_MODULE
    ENTITY = "复检记录"
    OPERATION_TERM = "提交结论"
    LIST_FIELDS = [
        "凭据编号", "委托ID", "检查工序", "复检缺陷", "受托监理",
        "复检结论", "复检说明", "开始时间", "结论时间", "冲突原因", "核实结论", "备注说明",
    ]
    REQUIRED_FIELDS = ["凭据编号", "检查工序", "复检缺陷", "受托监理"]
    STATUS_ORDER = [
        rx.ATTEMPT_RUNNING, rx.ATTEMPT_SUBMITTED, rx.ATTEMPT_CONFLICT,
        rx.ATTEMPT_ACCEPTED, rx.ATTEMPT_REJECTED, rx.ATTEMPT_VOID,
    ]
    ACTION_RULES = {"提交结论": rx.ATTEMPT_SUBMITTED, "核实受理": rx.ATTEMPT_ACCEPTED,
                    "核实不受理": rx.ATTEMPT_REJECTED}
    NEGATIVE_ACTIONS = ["核实不受理"]

    # ── 开始复检：登记复检记录即开始，登记时校验凭据与委托范围 ──
    def view_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        view = dict(entry)
        process = str(entry.get("检查工序", ""))
        view["剩余检查"] = self.remaining_defects(process)
        view["剩余检查补做责任人"] = "检查人"
        credential = rx.find_credential(entry.get("复检凭据"))
        view["凭据状态"] = rx.credential_state(credential) if credential else "不存在"
        if entry.get("status") == rx.ATTEMPT_CONFLICT:
            view["处理建议"] = "回到验收记录核实该结论是否受理，并确认剩余检查由检查人补做"
        return view

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        credential = rx.find_credential(values.get("凭据编号"))
        if credential is None:
            return False, "未提供有效的复检凭据"
        blocker = rx.credential_blocker(credential)
        if blocker:
            return False, blocker
        passed, reason = self._verify_scope(credential, values)
        if not passed:
            return False, reason
        if self._open_attempt(credential) is not None:
            return False, "该凭据已有进行中的复检，请先提交结论"
        return True, ""

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        passed, reason = self.validate_create(values)
        if not passed:
            return None, [reason]
        credential = rx.find_credential(values.get("凭据编号"))
        assert credential is not None
        quality_id, created_quality = self._ensure_quality_check(credential, values)
        rows = store.rows(self.MODULE)
        entry = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            "凭据编号": credential.get("凭据编号", ""),
            "复检凭据": credential.get("凭据编号", ""),
            "凭据ID": int(credential.get("id", 0)),
            "委托ID": int(credential.get("委托ID", 0)),
            "检查工序": str(credential.get("检查工序", "")),
            "复检缺陷": str(values.get("复检缺陷") or ""),
            "受托监理": str(values.get("受托监理") or credential.get("受托人", "")),
            "复检结论": "",
            "复检说明": str(values.get("复检说明") or ""),
            "开始时间": rx.now_text(),
            "结论时间": "",
            "检查记录": quality_id,
            "冲突": False,
            "冲突原因": "",
            "核实结论": "",
            "核实时间": "",
            "结论可用": False,
            "status": rx.ATTEMPT_RUNNING,
            "pending": True,
            "abnormal": False,
            "备注说明": str(values.get("备注说明") or ""),
        }
        rows.append(entry)
        if created_quality is not None:
            entry["附带补建检查记录"] = created_quality.get("id")
        return entry, []

    def cross_module_verify(
        self, entry_id: int, action: str, entry: dict[str, Any],
        payload: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        payload = payload or {}
        if action == "提交结论":
            if entry.get("status") not in (rx.ATTEMPT_RUNNING, rx.ATTEMPT_CONFLICT):
                return False, f"复检记录当前状态为「{entry.get('status', '')}」，不能提交结论"
            if not str(payload.get("复检结论") or entry.get("复检结论") or "").strip():
                return False, "缺少复检结论"
            credential = rx.find_credential(entry.get("复检凭据"))
            if credential is None:
                return False, "复检记录缺少有效凭据，不能提交结论"
            if entry.get("status") == rx.ATTEMPT_CONFLICT and entry.get("复检结论"):
                return False, "该复检结论已提交，等待验收记录核实是否受理"
            passed, reason = self._verify_scope(credential, entry)
            if not passed:
                return False, reason
        if action in ("核实受理", "核实不受理"):
            if entry.get("status") != rx.ATTEMPT_CONFLICT:
                return False, f"复检记录当前状态为「{entry.get('status', '')}」，只有冲突待核实的记录需要核实"
            if not str(entry.get("复检结论") or "").strip():
                return False, "复检结论尚未提交，不能核实是否受理"
            note = str(payload.get("核实结论") or payload.get("remark") or "").strip()
            if not note:
                return False, "核实结论必须说明受理或不受理的理由"
        return True, ""

    def cross_module_effect(
        self, entry_id: int, action: str, entry: dict[str, Any],
        payload: dict[str, Any] | None = None,
    ) -> list[dict]:
        payload = payload or {}
        effects: list[dict] = []
        if action == "提交结论":
            conclusion = str(payload.get("复检结论") or entry.get("复检结论") or "").strip()
            status, reason, available = self._settle(entry, payload)
            entry["复检结论"] = conclusion
            entry["复检说明"] = str(payload.get("复检说明") or entry.get("复检说明") or "")
            entry["结论时间"] = rx.now_text()
            entry["status"] = status
            entry["冲突"] = status == rx.ATTEMPT_CONFLICT
            entry["冲突原因"] = reason
            entry["核实结论"] = ""
            entry["结论可用"] = available
            entry["pending"] = status == rx.ATTEMPT_CONFLICT
            if status == rx.ATTEMPT_CONFLICT:
                # 冲突结论不进入签署待办，先在验收记录里核实是否受理
                effects.extend(self._flag_conflict(entry, reason))
            else:
                effects.extend(self._sync_acceptance(entry))
        elif action == "核实受理":
            note = str(payload.get("核实结论") or payload.get("remark") or "").strip()
            entry["核实结论"] = note
            entry["核实时间"] = rx.now_text()
            entry["结论可用"] = True
            entry["冲突"] = False
            entry["pending"] = False
            effects.extend(self._clear_conflict(entry))
            effects.extend(self._sync_acceptance(entry))
        elif action == "核实不受理":
            note = str(payload.get("核实结论") or payload.get("remark") or "").strip()
            entry["核实结论"] = note
            entry["核实时间"] = rx.now_text()
            entry["结论可用"] = False
            entry["冲突"] = False
            entry["pending"] = False
            effects.extend(self._clear_conflict(entry))
            effects.extend(self._mark_unaccepted(entry))
        return effects

    # ── 范围与凭据 ──
    def _verify_scope(
        self, credential: dict[str, Any], request: dict[str, Any]
    ) -> tuple[bool, str]:
        delegation = rx.find_delegation(int(credential.get("委托ID", 0)))
        if delegation is None:
            return False, "复检凭据对应的委托不存在"
        # 这里只校验范围本身；委托是否仍然有效由凭据可用性和结论提交时的冲突判定处理，
        # 这样撤销后才提交的在途结论才能以「冲突待核实」留下痕迹。
        requested_process = str(request.get("检查工序") or "").strip()
        delegation_process = str(delegation.get("检查工序", "")).strip()
        if requested_process and requested_process != delegation_process:
            return False, (
                f"越权：委托限定工序为「{delegation_process}」，"
                f"不能对「{requested_process}」复检"
            )
        requested_monitor = str(request.get("受托监理") or "").strip()
        allowed_monitors = {str(delegation.get("受托人", "")).strip(),
                            str(delegation.get("委托监理", "")).strip()}
        allowed_monitors.discard("")
        if requested_monitor and allowed_monitors and requested_monitor not in allowed_monitors:
            return False, (
                f"越权：受托监理「{requested_monitor}」不在委托指定的"
                f"「{delegation.get('受托人', '')}」范围内"
            )
        return rx.defect_scope_allows(delegation.get("缺陷项目"), request.get("复检缺陷"))

    def _open_attempt(self, credential: dict[str, Any]) -> dict[str, Any] | None:
        for row in store.rows(self.MODULE):
            if int(row.get("凭据ID", 0)) == int(credential.get("id", 0)) and \
                    row.get("status") in (rx.ATTEMPT_RUNNING, rx.ATTEMPT_CONFLICT):
                return row
        return None

    # ── 结论受理判定 ──
    def _settle(
        self, entry: dict[str, Any], payload: dict[str, Any]
    ) -> tuple[str, str, bool]:
        """判定结论是否受撤销影响：撤销与在途结论冲突，凭据作废则结论不可用。"""
        if entry.get("status") == rx.ATTEMPT_CONFLICT or entry.get("撤销时在途"):
            return (rx.ATTEMPT_CONFLICT,
                    str(entry.get("冲突原因") or "监管方撤销委托时该复检仍在进行，结论需核实"),
                    False)
        note = str(payload.get("冲突说明") or "").strip()
        credential = rx.find_credential(entry.get("复检凭据"))
        if credential is None:
            return rx.ATTEMPT_VOID, "", False
        delegation = rx.find_delegation(int(credential.get("委托ID", 0)))
        if delegation is not None and delegation.get("status") == rx.DELEGATION_REVOKED:
            # 复检在撤销前开始、结论在撤销后提交，属于撤销与在途结论的冲突
            started = str(entry.get("开始时间", ""))
            revoked = str(delegation.get("撤销时间", ""))
            if not revoked or (started and started <= revoked):
                return (rx.ATTEMPT_CONFLICT,
                        note or "监管方撤销委托时该复检仍在进行，结论需核实",
                        False)
        if note:
            return rx.ATTEMPT_CONFLICT, note, False
        if rx.credential_state(credential) != rx.CREDENTIAL_VALID or rx.credential_blocker(credential):
            return rx.ATTEMPT_VOID, "", False
        return rx.ATTEMPT_SUBMITTED, "", True

    # ── 质量检查与验收联动 ──
    def _ensure_quality_check(
        self, credential: dict[str, Any], values: dict[str, Any]
    ) -> tuple[int, dict[str, Any] | None]:
        """复检挂到既有质量检查记录上；缺失时补建一条受委托复检的检查记录。"""
        process = str(credential.get("检查工序", ""))
        rows = store.query_by_field("quality_inspect", "检查工序", process)
        if rows:
            return int(rows[0].get("id", 0)), None
        qc_rows = store.rows("quality_inspect")
        created = {
            "id": max((int(r.get("id", 0)) for r in qc_rows), default=0) + 1,
            "检查工序": process,
            "检查项目": str(credential.get("缺陷项目", "")),
            "技术标准": str(values.get("技术标准") or ""),
            "检查结果": "",
            "不合格项": str(values.get("复检缺陷") or ""),
            "检查人": str(credential.get("委托监理", "")),
            "检查日期": rx.now_text()[:10],
            "备注说明": f"受托复检凭据{credential.get('凭据编号', '')}触发创建",
            "status": "待检查",
            "pending": True,
            "abnormal": False,
        }
        qc_rows.append(created)
        return int(created["id"]), created

    def _flag_conflict(self, entry: dict[str, Any], reason: str) -> list[dict]:
        process = str(entry.get("检查工序", ""))
        acceptance = self._ensure_acceptance_for(process)
        acceptance["复检冲突"] = True
        acceptance["复检冲突说明"] = (
            f"复检记录#{entry.get('id')}结论提交时委托已被监管方撤销，需核实是否受理：{reason}"
        )
        acceptance["待补检查"] = "、".join(self.remaining_defects(process))
        acceptance["补检责任人"] = "检查人"
        return [dict(acceptance)]

    def _clear_conflict(self, entry: dict[str, Any]) -> list[dict]:
        process = str(entry.get("检查工序", ""))
        effects: list[dict] = []
        for acceptance in store.rows("acceptance_record"):
            if str(acceptance.get("验收工序", "")) != process:
                continue
            acceptance["复检冲突"] = False
            acceptance["复检冲突说明"] = ""
            effects.append(dict(acceptance))
        return effects

    def _sync_acceptance(self, entry: dict[str, Any]) -> list[dict]:
        """把可用结论同步到验收员的签署待办。"""
        process = str(entry.get("检查工序", ""))
        acceptance = self._ensure_acceptance_for(process)
        acceptance["复检结论"] = entry.get("复检结论", "")
        acceptance["复检凭据"] = entry.get("复检凭据", "")
        acceptance["复检记录"] = entry.get("id")
        acceptance["复检受托监理"] = entry.get("受托监理", "")
        acceptance["复检缺陷"] = entry.get("复检缺陷", "")
        acceptance["复检冲突"] = False
        acceptance["复检冲突说明"] = ""
        acceptance["复检已受理"] = True
        acceptance["复检核实"] = entry.get("核实结论", "")
        acceptance["复检结论可用"] = True
        if not acceptance.get("验收结论"):
            # 待办里预填受托人的结论，验收员签署时可直接采用
            acceptance["验收结论"] = entry.get("复检结论", "")
        if acceptance.get("status") != "已签署":
            acceptance["pending"] = True
        return [dict(acceptance)]

    def _mark_unaccepted(self, entry: dict[str, Any]) -> list[dict]:
        process = str(entry.get("检查工序", ""))
        remaining = self.remaining_defects(process)
        effects: list[dict] = []
        for acceptance in store.rows("acceptance_record"):
            if str(acceptance.get("验收工序", "")) != process:
                continue
            acceptance["复检已受理"] = False
            acceptance["复检结论可用"] = False
            acceptance["复检核实"] = entry.get("核实结论", "")
            if int(acceptance.get("复检记录", 0) or 0) == int(entry.get("id", 0)):
                acceptance["复检结论"] = ""
                acceptance["复检凭据"] = ""
                acceptance["复检记录"] = ""
                if acceptance.get("status") != "已签署":
                    acceptance["验收结论"] = ""
            acceptance["待补检查"] = "、".join(remaining)
            acceptance["补检责任人"] = "检查人"
            acceptance["pending"] = True
            effects.append(dict(acceptance))
        return effects

    def _ensure_acceptance_for(self, process: str) -> dict[str, Any]:
        quality_rows = store.query_by_field("quality_inspect", "检查工序", process)
        quality = quality_rows[0] if quality_rows else {"技术标准": "", "不合格项": ""}
        return rx.ensure_acceptance(process, quality)

    def remaining_defects(self, process: str) -> list[str]:
        """该工序未被有效委托覆盖的缺陷项目，用于提示剩余检查交给谁补做。"""
        return rx.remaining_defects(process)
