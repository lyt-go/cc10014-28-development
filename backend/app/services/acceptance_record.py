"""验收记录领域服务：签署验收时冻结签署证据，联动工序、日志、归档和质量评定。

签署证据（采用哪次复检、哪张凭据、谁签的、签于何时）在签署瞬间写死在验收记录上，
之后无论复检凭据作废、委托撤销还是检查记录重发起，刷新后都能追查到当时有效的依据。
"""
from __future__ import annotations

from typing import Any

from app.services import reinspection as rx
from app.services.base import BaseModuleService
from app.store import store


class AcceptanceRecordService(BaseModuleService):
    MODULE = "acceptance_record"
    ENTITY = "验收报告"
    OPERATION_TERM = "开始验收"
    LIST_FIELDS = ["验收工序", "验收标准", "验收结论", "遗留问题", "整改期限", "验收人", "验收日期", "备注说明"]
    REQUIRED_FIELDS = ["验收工序", "验收标准", "验收结论"]
    STATUS_ORDER = ["待验收", "验收中", "已签署", "待整改"]
    ACTION_RULES = {"开始验收": "验收中", "签署验收": "已签署", "退回整改": "待整改"}
    # 核实撤销冲突受理与否：不改变验收主状态，只把核实意见回写到验收和复检记录
    NON_STATUS_ACTIONS = {"核实受理": True, "核实不受理": True}
    NEGATIVE_ACTIONS = []

    def cross_module_verify(
        self, entry_id: int, action: str, entry: dict[str, Any],
        payload: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        payload = payload or {}
        process = entry.get("验收工序", "")
        if action == "签署验收":
            # 0. 存在未核实的撤销冲突时，必须先核实结论是否受理
            conflicts = [
                attempt for attempt in rx.attempts_for_process(process)
                if attempt.get("status") == rx.ATTEMPT_CONFLICT
            ]
            if conflicts:
                return False, (
                    "该工序存在与撤销委托冲突的在途复检结论，"
                    "请先在验收记录上核实是否受理（受理/不受理）后再签署"
                )
            # 1. 必须有对应的质量检查已通过，或已有可采用的复检结论
            quality_records = store.query_by_field("quality_inspect", "检查工序", process)
            if not quality_records:
                return False, f"工序「{process}」缺少质量检查记录"
            has_passed_check = any(r.get("status") == "已通过" for r in quality_records)
            usable_attempt = self._usable_attempt(entry, process)
            if not has_passed_check and usable_attempt is None:
                return False, "关联质量检查未通过，无法签署验收"
            # 2. 关联排期中工期是否合理
            schedules = store.query_by_field("construction_schedule", "计划工序", process)
            for s in schedules:
                if s.get("status") == "已延期":
                    return False, "关联排期已延期，需先获取变更签证再验收"
            # 3. 若声明采用某次复检，必须是本工序、可用、已受理的结论
            attempt_ref = payload.get("复检记录") or entry.get("复检记录")
            if attempt_ref:
                attempt = rx.find_attempt(attempt_ref)
                if attempt is None:
                    return False, f"复检记录「{attempt_ref}」不存在"
                if str(attempt.get("检查工序", "")) != str(process):
                    return False, "越权：所选复检记录不属于本验收工序"
                if not attempt.get("结论可用") or attempt.get("status") not in (
                        rx.ATTEMPT_SUBMITTED, rx.ATTEMPT_ACCEPTED):
                    return False, (
                        f"复检记录#{attempt.get('id')}的结论当前不可用"
                        f"（状态「{attempt.get('status', '')}」），不能作为签署依据"
                    )
            # 4. 若显式给出凭据，必须是本工序的有效凭据
            credential_ref = payload.get("复检凭据") or payload.get("凭据编号")
            if credential_ref:
                credential = rx.find_credential(credential_ref)
                if credential is None:
                    return False, f"复检凭据「{credential_ref}」不存在"
                if str(credential.get("检查工序", "")) != str(process):
                    return False, "越权：所选复检凭据不属于本验收工序"
                blocker = rx.credential_blocker(credential)
                if blocker:
                    return False, f"{blocker}，不能签署采用该凭据的复检结论"
        if action == "核实受理" or action == "核实不受理":
            if not rx.unresolved_conflicts(process) and not entry.get("复检冲突"):
                return False, "该验收工序没有待核实的复检冲突"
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
        if action == "核实受理":
            effects.extend(self._resolve(entry, accepted=True, payload=payload))
        elif action == "核实不受理":
            effects.extend(self._resolve(entry, accepted=False, payload=payload))
        elif action == "签署验收":
            effects.extend(self._snapshot_evidence(entry_id, entry, payload))
            effects.extend(self._sign_effects(entry_id, entry))
        elif action == "退回整改":
            process = entry.get("验收工序", "")
            for ws_row in store.rows("work_sequence"):
                if ws_row.get("工序名称", "") == process:
                    ws_row["abnormal"] = True
                    effects.append(dict(ws_row))
        return effects

    # ── 签署时冻结证据 ──
    def _usable_attempt(self, entry: dict[str, Any], process: str) -> dict[str, Any] | None:
        """取本工序最近一条可用（已提交或核实受理）的复检结论。"""
        usable = [
            row for row in rx.attempts_for_process(process)
            if row.get("结论可用") and row.get("status") in (
                rx.ATTEMPT_SUBMITTED, rx.ATTEMPT_ACCEPTED)
        ]
        return usable[-1] if usable else None

    def _snapshot_evidence(
        self, entry_id: int, entry: dict[str, Any], payload: dict[str, Any]
    ) -> list[dict]:
        process = str(entry.get("验收工序", ""))
        signed_at = rx.now_text()
        attempt = None
        attempt_ref = payload.get("复检记录") or entry.get("复检记录")
        if attempt_ref:
            attempt = rx.find_attempt(attempt_ref)
        elif not entry.get("复检记录"):
            # 验收员未显式选择时，采用待办上已同步的、最近一条可用复检结论
            attempt = self._usable_attempt(entry, process)
        credential = None
        if attempt is not None:
            credential = rx.find_credential(attempt.get("复检凭据"))
        elif entry.get("复检凭据"):
            credential = rx.find_credential(entry.get("复检凭据"))
        entry["签署时间"] = signed_at
        entry["签署验收人"] = str(payload.get("验收人") or entry.get("验收人") or "")
        # 证据快照：签署当刻的凭据与复检结论，之后凭据作废也不影响这份记录
        entry["签署复检凭据"] = credential.get("凭据编号", "") if credential else ""
        entry["签署复检记录"] = attempt.get("id") if attempt else ""
        entry["签署复检结论"] = attempt.get("复检结论", "") if attempt else ""
        entry["签署复检人"] = attempt.get("受托监理", "") if attempt else ""
        entry["签署复检时间"] = attempt.get("结论时间", "") if attempt else ""
        entry["签署凭据状态"] = rx.credential_state(credential) if credential else ""
        if attempt is not None:
            entry["复检结论"] = attempt.get("复检结论", entry.get("复检结论", ""))
            entry["复检凭据"] = attempt.get("复检凭据", entry.get("复检凭据", ""))
            entry["复检记录"] = attempt.get("id")
        return [dict(entry)]

    def _sign_effects(self, entry_id: int, entry: dict[str, Any]) -> list[dict]:
        effects: list[dict] = []
        process = entry.get("验收工序", "")
        # 1. 联动工序完成状态
        for ws_row in store.rows("work_sequence"):
            if ws_row.get("工序名称", "") == process:
                ws_row["status"] = "已完成"
                ws_row["pending"] = False
                effects.append(dict(ws_row))

        # 2. 联动修缮日志归档
        for log in store.rows("restoration_log"):
            if log.get("对应工序", "") == process:
                log["status"] = "已归档"
                log["pending"] = False
                effects.append(dict(log))

        # 3. 联动施工排期里程碑更新
        for sched in store.rows("construction_schedule"):
            if sched.get("计划工序", "") == process:
                sched["里程碑节点"] = f"{process}-验收已签署"
                effects.append(dict(sched))

        # 4. 触发档案归档（自动创建归档条目，附签署证据摘要）
        arch_rows = store.rows("archive_mgmt")
        evidence = ""
        if entry.get("签署复检凭据"):
            evidence = (f"；采用复检凭据{entry.get('签署复检凭据')}"
                        f"（复检记录#{entry.get('签署复检记录')}，"
                        f"结论：{entry.get('签署复检结论')}）")
        new_arch = {
            "id": max((int(r.get("id", 0)) for r in arch_rows), default=0) + 1,
            "档案名称": f"{process}-验收报告",
            "档案类别": "验收档案",
            "形成日期": entry.get("验收日期", ""),
            "保管期限": "永久",
            "密级等级": "内部",
            "归档人": entry.get("验收人", ""),
            "归档状态": "待整理",
            "备注说明": f"验收签署#{entry_id}自动触发{evidence}",
            "签署复检凭据": entry.get("签署复检凭据", ""),
            "签署复检记录": entry.get("签署复检记录", ""),
            "status": "待整理",
            "pending": True,
            "abnormal": False,
        }
        arch_rows.append(new_arch)
        effects.append(new_arch)

        # 5. 更新竣工总结质量评定
        for summary in store.rows("completion_summary"):
            if summary.get("status") in ("编制中", "已提交"):
                if summary.get("质量评定", "") == "":
                    summary["质量评定"] = f"工序{process}已验收"
                effects.append(dict(summary))
        return effects

    # ── 核实撤销冲突 ──
    def _resolve(
        self, entry: dict[str, Any], *, accepted: bool, payload: dict[str, Any]
    ) -> list[dict]:
        process = str(entry.get("验收工序", ""))
        note = str(payload.get("核实结论") or payload.get("remark") or "").strip()
        effects = rx.resolve_conflict(process, accepted, note)
        if effects:
            return effects
        # 没有落到复检记录上的冲突（例如仅验收记录自带的标记），仅更新验收记录本身
        entry["复检冲突"] = False
        entry["复检冲突说明"] = ""
        entry["复检核实"] = note
        entry["复检已受理"] = accepted
        entry["复检结论可用"] = accepted
        entry["待补检查"] = "、".join(rx.remaining_defects(process))
        entry["补检责任人"] = "检查人"
        if not accepted:
            entry["复检结论"] = ""
            entry["复检凭据"] = ""
            entry["复检记录"] = ""
            if entry.get("status") != "已签署":
                entry["验收结论"] = ""
        return [dict(entry)]

    # ── 展示层：签署证据与追溯 ──
    def view_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        view = dict(entry)
        process = str(entry.get("验收工序", ""))
        view["签署证据"] = {
            "采用复检记录": entry.get("签署复检记录", ""),
            "复检凭据": entry.get("签署复检凭据", ""),
            "凭据签署时状态": entry.get("签署凭据状态", ""),
            "复检结论": entry.get("签署复检结论", ""),
            "复检人": entry.get("签署复检人", ""),
            "复检时间": entry.get("签署复检时间", ""),
            "签署人": entry.get("签署验收人", ""),
            "签署时间": entry.get("签署时间", ""),
        }
        view["签署证据是否留存"] = bool(
            entry.get("签署复检记录") or entry.get("签署复检凭据") or
            entry.get("status") == "已签署"
        )
        view["待核实冲突"] = [
            {
                "复检记录": row.get("id"),
                "复检凭据": row.get("复检凭据"),
                "复检结论": row.get("复检结论"),
                "冲突原因": row.get("冲突原因", ""),
            }
            for row in rx.attempts_for_process(process)
            if row.get("status") == rx.ATTEMPT_CONFLICT
        ]
        view["剩余检查"] = rx.remaining_defects(process)
        view["剩余检查补做责任人"] = "检查人"
        return view
