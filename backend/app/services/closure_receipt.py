"""闭坑前置回执：收拢闭坑核验条件、阻断原因生成与回执生命周期。

核验条件沿用历史判定，不改变事故与环评的口径：
- 隐患：状态为「草稿/待确认」即未整改完成（口径由整改事实服务统一提供）；
- 事故：状态不在「已确认/已撤回」即未结案；
- 环评：达标状况不等于「达标」即不达标。

回执在生成时冻结同一轮事实（含阻断项快照与原因），后续下达整改、
值班员接手等动作都不会改写回执；闭坑核验按原回执办理。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.rectification_facts import rectification_facts
from app.store import store

RECEIPT_MODULE = "closure_receipt"

# 事故与环评判定保持历史口径
ACCIDENT_CLOSED_STATUSES: tuple[str, ...] = ("已确认", "已撤回")
ENV_PASS_STATUS = "达标"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class ClosureReceiptService:
    """闭坑前置条件核验、回执冻结/发出/核验回写。"""

    # ------------------------------------------------------------------
    # 核验条件与原因（闭坑审查的唯一判定入口）
    # ------------------------------------------------------------------
    def evaluate_conditions(
        self, hazard_rows: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """按原草稿/待确认判定方式评估三类闭坑前置条件。

        返回的统计字段与旧 ``check_closure_prerequisites`` 完全一致，
        另附明细行供回执冻结与回写使用。
        """
        open_hazards = rectification_facts.open_rectifications(hazard_rows)
        open_accidents = [
            dict(row)
            for row in store.rows("accident_log")
            if row.get("status") not in ACCIDENT_CLOSED_STATUSES
        ]
        env_failures = [
            dict(row)
            for row in store.rows("env_impact")
            if str(row.get("达标状况", "")) != ENV_PASS_STATUS
        ]

        blockers: list[str] = []
        if open_hazards:
            blockers.append(f"有 {len(open_hazards)} 条隐患未整改完成")
        if open_accidents:
            blockers.append(f"有 {len(open_accidents)} 条事故未结案")
        if env_failures:
            blockers.append(f"有 {len(env_failures)} 条环评不达标")

        return {
            "can_close": not blockers,
            "blockers": blockers,
            "open_hazards": len(open_hazards),
            "open_accidents": len(open_accidents),
            "env_failures": len(env_failures),
            "open_hazard_rows": open_hazards,
            "open_accident_rows": open_accidents,
            "env_failure_rows": env_failures,
        }

    # ------------------------------------------------------------------
    # 回执生命周期
    # ------------------------------------------------------------------
    def list_receipts(self) -> list[dict[str, Any]]:
        return [dict(row) for row in store.rows(RECEIPT_MODULE)]

    def get_receipt(self, receipt_id: int) -> dict[str, Any] | None:
        for row in store.rows(RECEIPT_MODULE):
            if int(row.get("id", 0)) == receipt_id:
                return dict(row)
        return None

    def create_receipt(self) -> dict[str, Any]:
        """审核员从待确认整改生成闭坑前置回执，冻结当轮事实。"""
        table = store.rows(RECEIPT_MODULE)
        receipt_id = max((int(row.get("id", 0)) for row in table), default=0) + 1
        conditions = self.evaluate_conditions()
        hazard_facts = [
            {
                "hazard_id": int(row.get("id", 0)),
                "登记编号": row.get("登记编号", ""),
                "隐患描述": row.get("隐患描述", ""),
                "status": row.get("status", ""),
                "负责人": row.get("负责人", ""),
                "blocker_reason": "隐患未整改完成（状态为%s）" % row.get("status", ""),
            }
            for row in conditions["open_hazard_rows"]
        ]
        receipt = {
            "id": receipt_id,
            "round": receipt_id,
            "status": "待发出",
            "created_at": _now(),
            "issued_at": None,
            "verified_at": None,
            # 旧判定方式对应的原始统计字段
            "can_close": conditions["can_close"],
            "blockers": list(conditions["blockers"]),
            "open_hazards": conditions["open_hazards"],
            "open_accidents": conditions["open_accidents"],
            "env_failures": conditions["env_failures"],
            # 冻结的同一轮事实
            "hazard_facts": hazard_facts,
            "accident_facts": [
                {
                    "accident_id": int(row.get("id", 0)),
                    "登记编号": row.get("登记编号", ""),
                    "事故类型": row.get("事故类型", ""),
                    "status": row.get("status", ""),
                    "blocker_reason": "事故未结案（状态为%s）" % row.get("status", ""),
                }
                for row in conditions["open_accident_rows"]
            ],
            "env_facts": [
                {
                    "env_id": int(row.get("id", 0)),
                    "登记编号": row.get("登记编号", ""),
                    "影响因子": row.get("影响因子", ""),
                    "达标状况": row.get("达标状况", ""),
                    "blocker_reason": "环评不达标（%s）" % row.get("达标状况", ""),
                }
                for row in conditions["env_failure_rows"]
            ],
        }
        table.append(receipt)
        return {
            "ok": True,
            "message": (
                "闭坑前置回执已生成并冻结当轮事实，可发给现场撤离班"
                if not receipt["can_close"]
                else "前置条件已满足，回执已生成"
            ),
            "receipt": dict(receipt),
        }

    def issue_receipt(self, receipt_id: int) -> dict[str, Any]:
        """现场发出回执：只允许待发出的回执发出一次。"""
        receipt = self.get_receipt(receipt_id)
        if receipt is None:
            return {"ok": False, "message": f"闭坑前置回执 {receipt_id} 不存在"}
        if receipt.get("status") != "待发出":
            return {
                "ok": False,
                "message": f"回执当前状态为{receipt.get('status')}，不能重复发出",
                "receipt": receipt,
            }
        for row in store.rows(RECEIPT_MODULE):
            if int(row.get("id", 0)) == receipt_id:
                row["status"] = "已发出"
                row["issued_at"] = _now()
                receipt = dict(row)
                break
        return {"ok": True, "message": f"回执 {receipt_id} 已发给现场撤离班", "receipt": receipt}

    def verify_closure(self, receipt_id: int) -> dict[str, Any]:
        """闭坑审核按原闭坑前置回执办理核验，并把阻断结论回写隐患待整改清单。"""
        receipt = self.get_receipt(receipt_id)
        if receipt is None:
            return {"ok": False, "message": f"闭坑前置回执 {receipt_id} 不存在"}

        # 以回执冻结的隐患 id 为准，按当前台账核对未完项是否已整改
        frozen_ids = {int(item["hazard_id"]) for item in receipt.get("hazard_facts", [])}
        remaining = rectification_facts.open_rectifications(
            [row for row in rectification_facts.snapshot() if int(row.get("id", 0)) in frozen_ids]
        )
        remaining_map = {int(row.get("id", 0)): row for row in remaining}

        still_blocking: list[dict[str, Any]] = []
        for item in receipt.get("hazard_facts", []):
            hazard_id = int(item["hazard_id"])
            current = store.find("hazard_rectify", hazard_id)
            if hazard_id in remaining_map:
                reason = item.get("blocker_reason", "隐患未整改完成")
                still_blocking.append({**item, "current_status": current.get("status") if current else None})
                if current is not None:
                    # 回写阻断结论到隐患待整改清单（既有字段不动）
                    current["closure_block"] = {
                        "receipt_id": receipt_id,
                        "blocked": True,
                        "reason": reason,
                        "at": _now(),
                    }
            elif current is not None:
                current["closure_block"] = {
                    "receipt_id": receipt_id,
                    "blocked": False,
                    "reason": "已整改完成，闭坑阻断解除",
                    "at": _now(),
                }

        # 事故、环评沿用原判定规则对当前台账复查（判定口径不受整改下达改变）
        current = self.evaluate_conditions()
        accident_blocking = current["open_accident_rows"]
        env_blocking = current["env_failure_rows"]

        blockers: list[str] = []
        if still_blocking:
            blockers.append(f"有 {len(still_blocking)} 条隐患未整改完成")
        if accident_blocking:
            blockers.append(f"有 {len(accident_blocking)} 条事故未结案")
        if env_blocking:
            blockers.append(f"有 {len(env_blocking)} 条环评不达标")

        passed = not blockers
        for row in store.rows(RECEIPT_MODULE):
            if int(row.get("id", 0)) == receipt_id:
                row["verified_at"] = _now()
                row["last_verification"] = {
                    "passed": passed,
                    "blockers": blockers,
                    "remaining_hazard_ids": [item["hazard_id"] for item in still_blocking],
                    "at": _now(),
                }
                receipt = dict(row)
                break

        return {
            "ok": True,
            "passed": passed,
            "can_close": passed,
            "message": "闭坑核验通过" if passed else "闭坑核验未通过，阻断结论已回写隐患待整改清单",
            "blockers": blockers,
            "blocking_hazards": still_blocking,
            "blocking_accidents": accident_blocking,
            "blocking_env": env_blocking,
            "receipt": receipt,
        }

    # ------------------------------------------------------------------
    # 值班员核对
    # ------------------------------------------------------------------
    def receipt_detail(self, receipt_id: int) -> dict[str, Any]:
        """供值班员核对：每项阻断隐患实际派给谁、何时可重新提交关闭。"""
        receipt = self.get_receipt(receipt_id)
        if receipt is None:
            return {"ok": False, "message": f"闭坑前置回执 {receipt_id} 不存在"}

        items: list[dict[str, Any]] = []
        for fact in receipt.get("hazard_facts", []):
            hazard_id = int(fact["hazard_id"])
            current = store.find("hazard_rectify", hazard_id)
            dispatch = rectification_facts.find_dispatch(hazard_id)
            still_open = (
                current is not None
                and current.get("status") in ("草稿", "待确认")
            )
            items.append({
                **fact,
                "still_open": still_open,
                "current_status": current.get("status") if current else None,
                "dispatch_id": dispatch.get("id") if dispatch else None,
                "assignee": dispatch.get("assignee") if dispatch else None,
                "takeovers": list(dispatch.get("takeovers", [])) if dispatch else [],
                "closure_block": (current or {}).get("closure_block"),
            })

        remaining = [item for item in items if item["still_open"]]
        # 事故/环评能否解除按原判定规则复查当前台账（回执冻结事实仅留档）
        current = self.evaluate_conditions()
        other_blockers = current["open_accidents"] + current["env_failures"]
        resubmit_ready = not remaining and other_blockers == 0
        return {
            "ok": True,
            "receipt_id": receipt_id,
            "status": receipt.get("status"),
            "round": receipt.get("round"),
            "blockers": list(receipt.get("blockers", [])),
            "blocking_items": items,
            "remaining_open_hazards": len(remaining),
            "other_blockers": other_blockers,
            "resubmit_ready": resubmit_ready,
            "resubmit_hint": (
                "全部阻断项已解除，可重新提交闭坑关闭"
                if resubmit_ready
                else "仍有阻断项未解除，需完成整改并重新提交关闭核验"
            ),
            "receipt": receipt,
        }


closure_receipts = ClosureReceiptService()
