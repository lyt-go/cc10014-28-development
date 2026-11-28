"""复检委托领域服务：监理把质量复检按工序和缺陷项目限范围委托给受托人。

委托在本模块完成「提交」，提交时按范围校验并签发复检凭据；
监管方撤销后，委托和已签发的凭据同时失效，但已完成的复检结论和验收签署证据保留。
"""
from __future__ import annotations

from typing import Any

from app.services import reinspection as rx
from app.services.base import BaseModuleService
from app.store import store


class ReinspectionDelegationService(BaseModuleService):
    MODULE = rx.DELEGATION_MODULE
    ENTITY = "复检委托"
    OPERATION_TERM = "提交委托"
    LIST_FIELDS = [
        "委托编号", "委托监理", "受托人", "检查工序", "缺陷项目",
        "委托范围说明", "有效期至", "期限说明", "委托事由", "备注说明",
    ]
    REQUIRED_FIELDS = ["委托监理", "受托人", "检查工序", "缺陷项目"]
    STATUS_ORDER = [rx.DELEGATION_PENDING, rx.DELEGATION_SUBMITTED,
                    rx.DELEGATION_REVOKED, rx.DELEGATION_EXPIRED]
    ACTION_RULES = {"提交委托": rx.DELEGATION_SUBMITTED, "撤销委托": rx.DELEGATION_REVOKED}
    NEGATIVE_ACTIONS = ["撤销委托"]

    def view_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """委托详情带上签发凭据的实时状态和按缺陷项目拆分的范围。"""
        view = dict(entry)
        view["缺陷项目列表"] = rx.split_defects(entry.get("缺陷项目"))
        credentials = [
            {
                "凭据编号": row.get("凭据编号"),
                "凭据状态": rx.credential_state(row),
                "有效期至": row.get("有效期至", ""),
                "作废原因": row.get("作废原因", ""),
            }
            for row in store.rows(rx.CREDENTIAL_MODULE)
            if int(row.get("委托ID", 0)) == int(entry.get("id", 0))
        ]
        view["复检凭据"] = credentials
        view["期限说明"] = view.get("期限说明") or (
            "长期有效" if not entry.get("有效期至") else f"有效期至 {entry.get('有效期至')}"
        )
        return view

    def cross_module_verify(
        self, entry_id: int, action: str, entry: dict[str, Any],
        payload: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        if action == "提交委托":
            if entry.get("status") != rx.DELEGATION_PENDING:
                return False, f"复检委托当前状态为「{entry.get('status', '')}」，不能重复提交"
            process = str(entry.get("检查工序", ""))
            # 工序必须真实存在，避免委托指向一个不存在的复检对象
            if not store.query_by_field("work_sequence", "工序名称", process) and \
                    not store.query_by_field("quality_inspect", "检查工序", process):
                return False, f"委托工序「{process}」在工序编排和质量检查中都不存在"
            if not rx.split_defects(entry.get("缺陷项目")):
                return False, "委托未限定缺陷项目，无法确定复检范围"
        if action == "撤销委托":
            if entry.get("status") != rx.DELEGATION_SUBMITTED:
                return False, f"复检委托当前状态为「{entry.get('status', '')}」，只有已提交的委托可以撤销"
        return True, ""

    def cross_module_effect(
        self, entry_id: int, action: str, entry: dict[str, Any],
        payload: dict[str, Any] | None = None,
    ) -> list[dict]:
        effects: list[dict] = []
        if action == "提交委托":
            entry["状态"] = rx.DELEGATION_SUBMITTED
            entry["提交时间"] = rx.now_text()
            credential = self._ensure_credential(entry_id, entry)
            if credential is not None:
                entry["凭据编号"] = credential["凭据编号"]
                effects.append(dict(credential))
        elif action == "撤销委托":
            revoked_at = rx.now_text()
            entry["撤销时间"] = revoked_at
            entry["状态"] = rx.DELEGATION_REVOKED
            # 1. 已签发的凭据作废：不能再用来开始新复检
            for credential in store.rows(rx.CREDENTIAL_MODULE):
                if int(credential.get("委托ID", 0)) == entry_id:
                    credential["凭据状态"] = rx.CREDENTIAL_VOID
                    credential["作废时间"] = revoked_at
                    credential["作废原因"] = "委托被监管方撤销"
                    effects.append(dict(credential))
            # 2. 在途复检不回溯删除，标记为冲突待核实，保留凭据快照
            for attempt in store.rows(rx.ATTEMPT_MODULE):
                if int(attempt.get("委托ID", 0)) != entry_id:
                    continue
                if attempt.get("status") == rx.ATTEMPT_RUNNING:
                    attempt["status"] = rx.ATTEMPT_CONFLICT
                    attempt["冲突"] = True
                    attempt["冲突原因"] = "监管方撤销委托时该复检仍在进行"
                    attempt["核实结论"] = ""
                    attempt["结论可用"] = False
                    effects.append(dict(attempt))
        return effects

    def _ensure_credential(
        self, entry_id: int, entry: dict[str, Any]
    ) -> dict[str, Any] | None:
        """为委托签发复检凭据；同一委托只保留一张有效凭据。"""
        for row in store.rows(rx.CREDENTIAL_MODULE):
            if int(row.get("委托ID", 0)) == entry_id and row.get("凭据状态") == rx.CREDENTIAL_VALID:
                return row
        rows = store.rows(rx.CREDENTIAL_MODULE)
        credential_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        credential = {
            "id": credential_id,
            "凭据编号": f"RCHK-{entry_id:04d}-{credential_id:03d}",
            "委托ID": entry_id,
            "委托监理": entry.get("委托监理", ""),
            "受托人": entry.get("受托人", ""),
            "检查工序": entry.get("检查工序", ""),
            "缺陷项目": entry.get("缺陷项目", ""),
            "有效期至": entry.get("有效期至", ""),
            "凭据状态": rx.CREDENTIAL_VALID,
            "签发时间": rx.now_text(),
            "备注说明": f"复检委托#{entry_id}签发",
            "status": rx.CREDENTIAL_VALID,
            "pending": False,
            "abnormal": False,
        }
        rows.append(credential)
        return credential
