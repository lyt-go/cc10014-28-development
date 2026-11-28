"""复检凭据领域服务：委托提交时签发的复检通行凭证。

凭据是「本次复检获谁授权」的唯一载体。作废或过期后只能查阅追溯，
不能凭它开始新的复检；撤销和过期的判定统一走 reinspection 公共域逻辑。
"""
from __future__ import annotations

from typing import Any

from app.services import reinspection as rx
from app.services.base import BaseModuleService
from app.store import store


class RecheckCredentialService(BaseModuleService):
    MODULE = rx.CREDENTIAL_MODULE
    ENTITY = "复检凭据"
    OPERATION_TERM = "作废凭据"
    LIST_FIELDS = [
        "凭据编号", "委托ID", "委托监理", "受托人", "检查工序",
        "缺陷项目", "有效期至", "签发时间", "作废时间", "作废原因", "备注说明",
    ]
    REQUIRED_FIELDS = ["凭据编号", "委托ID", "检查工序"]
    STATUS_ORDER = [rx.CREDENTIAL_VALID, rx.CREDENTIAL_VOID, rx.CREDENTIAL_EXPIRED]
    ACTION_RULES = {"作废凭据": rx.CREDENTIAL_VOID}
    NEGATIVE_ACTIONS = ["作废凭据"]

    def cross_module_verify(
        self, entry_id: int, action: str, entry: dict[str, Any],
        payload: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        if action == "作废凭据":
            if entry.get("凭据状态") == rx.CREDENTIAL_VOID:
                return False, "复检凭据已作废，不能重复作废"
            if entry.get("凭据状态") == rx.CREDENTIAL_EXPIRED or rx.is_expired(entry.get("有效期至")):
                return False, "复检凭据已过期，无需再作废"
        return True, ""

    def cross_module_effect(
        self, entry_id: int, action: str, entry: dict[str, Any],
        payload: dict[str, Any] | None = None,
    ) -> list[dict]:
        effects: list[dict] = []
        if action == "作废凭据":
            voided_at = rx.now_text()
            entry["凭据状态"] = rx.CREDENTIAL_VOID
            entry["作废时间"] = voided_at
            entry["作废原因"] = str(
                (payload or {}).get("作废原因") or (payload or {}).get("remark") or "人工作废"
            )
            # 凭据作废后，正在途中的复检不能继续产出可用结论
            for attempt in store.rows(rx.ATTEMPT_MODULE):
                if int(attempt.get("凭据ID", 0)) != entry_id:
                    continue
                if attempt.get("status") == rx.ATTEMPT_RUNNING:
                    attempt["status"] = rx.ATTEMPT_VOID
                    attempt["结论可用"] = False
                    attempt["冲突"] = False
                    attempt["冲突原因"] = ""
                    effects.append(dict(attempt))
        return effects
