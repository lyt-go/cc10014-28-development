"""质量检查领域服务：检查通过后创建验收、联动日志；支持重新发起检查。

重新发起检查只重置检查流程，不沿用已撤销委托签发的凭据，
避免新的检查被算到已撤销的受托人名下。
"""
from __future__ import annotations

from typing import Any

from app.services import reinspection as rx
from app.services.base import BaseModuleService
from app.store import store


class QualityInspectService(BaseModuleService):
    MODULE = "quality_inspect"
    ENTITY = "检查记录"
    OPERATION_TERM = "开始检查"
    LIST_FIELDS = ["检查工序", "检查项目", "技术标准", "检查结果", "不合格项", "检查人", "检查日期", "备注说明"]
    REQUIRED_FIELDS = ["检查工序", "检查项目", "技术标准"]
    STATUS_ORDER = ["待检查", "检查中", "已通过", "需整改"]
    ACTION_RULES = {"开始检查": "检查中", "出具报告": "已通过", "退回整改": "需整改"}
    # 重新发起检查不改主状态，直接重置检查轮次，因此不受幂等窗口限制
    NON_STATUS_ACTIONS = {"重新发起检查": True}
    NEGATIVE_ACTIONS = []

    def cross_module_verify(
        self, entry_id: int, action: str, entry: dict[str, Any],
        payload: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        payload = payload or {}
        if action == "出具报告":
            # 出具报告前检查关联工序是否完成
            process = entry.get("检查工序", "")
            ws_rows = store.query_by_field("work_sequence", "工序名称", process)
            if ws_rows and any(r.get("status") != "已完成" for r in ws_rows):
                return False, f"关联工序「{process}」尚未完成"
        if action == "开始检查":
            process = entry.get("检查工序", "")
            # 必须有对应的已排期工序
            schedules = store.query_by_field("construction_schedule", "计划工序", process)
            if schedules and not any(s.get("status") in ("执行中", "已发布") for s in schedules):
                return False, f"关联排期「{process}」尚未进入可检查状态"
        if action == "重新发起检查":
            process = str(entry.get("检查工序", "") or payload.get("检查工序") or "")
            if not process:
                return False, "检查记录缺少检查工序，不能重新发起检查"
            credential_ref = payload.get("复检凭据") or payload.get("凭据编号")
            if credential_ref:
                credential = rx.find_credential(credential_ref)
                if credential is None:
                    return False, f"复检凭据「{credential_ref}」不存在"
                blocker = rx.credential_blocker(credential)
                if blocker:
                    # 关键约束：撤销后的委托不能被新的检查继续占用
                    return False, f"{blocker}；请使用新的复检委托签发的凭据"
                if str(credential.get("检查工序", "")) != process:
                    return False, (
                        f"越权：凭据限定工序「{credential.get('检查工序', '')}」，"
                        f"不能用于「{process}」"
                    )
        return True, ""

    def cross_module_effect(
        self, entry_id: int, action: str, entry: dict[str, Any],
        payload: dict[str, Any] | None = None,
    ) -> list[dict]:
        effects = []
        if action == "出具报告":
            effects.extend(self._open_acceptance(entry_id, entry))
            # 2. 更新修缮日志状态
            process = entry.get("检查工序", "")
            for log in store.rows("restoration_log"):
                if log.get("对应工序", "") == process and log.get("status") in ("已填写", "已审核"):
                    log["status"] = "已审核"
                    log["pending"] = False
                    effects.append(dict(log))
        elif action == "重新发起检查":
            effects.extend(self._restart(entry_id, entry, payload or {}))
        return effects

    def _open_acceptance(self, entry_id: int, entry: dict[str, Any]) -> list[dict]:
        """自动创建验收记录，并把本次检查作为签署证据快照写入。"""
        process = entry.get("检查工序", "")
        credential = rx.find_credential(entry.get("复检凭据"))
        attempt = None
        if entry.get("复检记录"):
            attempt = rx.find_attempt(entry.get("复检记录"))
        acc_rows = store.rows("acceptance_record")
        new_acc = {
            "id": max((int(r.get("id", 0)) for r in acc_rows), default=0) + 1,
            "验收工序": process,
            "验收标准": entry.get("技术标准", ""),
            "验收结论": "质量检查已通过",
            "遗留问题": entry.get("不合格项", "无"),
            "整改期限": "",
            "验收人": "系统自动",
            "验收日期": entry.get("检查日期", ""),
            "备注说明": f"由质量检查#{entry_id}触发创建",
            "检查记录": entry_id,
            "status": "待验收",
            "pending": True,
            "abnormal": False,
        }
        if attempt is not None and attempt.get("结论可用"):
            new_acc["复检结论"] = attempt.get("复检结论", "")
            new_acc["复检凭据"] = attempt.get("复检凭据", "")
            new_acc["复检记录"] = attempt.get("id")
            new_acc["复检受托监理"] = attempt.get("受托监理", "")
            new_acc["复检已受理"] = True
        if credential is not None:
            new_acc["检查凭据状态"] = rx.credential_state(credential)
        acc_rows.append(new_acc)
        return [new_acc]

    def _restart(
        self, entry_id: int, entry: dict[str, Any], payload: dict[str, Any]
    ) -> list[dict]:
        """重置检查轮次：清空本轮复检绑定，释放被撤销的委托占用。"""
        effects: list[dict] = []
        process = str(entry.get("检查工序", ""))
        entry["检查轮次"] = int(entry.get("检查轮次", 0) or 0) + 1
        entry["重新发起时间"] = rx.now_text()
        entry["status"] = "检查中"
        entry["pending"] = True
        entry["abnormal"] = False
        entry["检查结果"] = ""
        # 本轮复检绑定只对上一轮有效，重新发起时清空，避免继续占用旧委托
        for field in ("复检凭据", "复检记录", "复检结论", "复检受托监理", "复检缺陷"):
            entry.pop(field, None)
        credential_ref = payload.get("复检凭据") or payload.get("凭据编号")
        if credential_ref:
            credential = rx.find_credential(credential_ref)
            if credential is not None:
                entry["复检凭据"] = credential.get("凭据编号")
                entry["复检受托监理"] = credential.get("受托人")
        # 未签署的验收记录同步回到待验收，但不改动已签署的签署证据
        for acceptance in store.rows("acceptance_record"):
            if str(acceptance.get("验收工序", "")) != process:
                continue
            if acceptance.get("status") == "已签署":
                continue
            acceptance["status"] = "待验收"
            acceptance["pending"] = True
            acceptance["验收结论"] = ""
            for field in ("复检结论", "复检凭据", "复检记录", "复检受托监理",
                          "复检已受理", "复检冲突", "复检冲突说明"):
                acceptance.pop(field, None)
            effects.append(dict(acceptance))
        return effects
