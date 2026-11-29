"""整改事实读取与派工登记：隐患整改、闭坑审查共用同一份事实口径。

历史口径保持不变：状态为「草稿」「待确认」的隐患单属于整改待办（未完项），
「已确认」「已撤回」不再计入。跨模块流程一律通过本服务读取整改事实，
避免闭坑审查与隐患整改各自筛选导致口径漂移。

派工（下达整改）登记在独立的内存表中，并用锁保护「核对—登记」过程，
保证同一未完成项只会真实派出给一位整改负责人。
"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any

from app.store import store

RECTIFICATION_MODULE = "hazard_rectify"
DISPATCH_MODULE = "rectification_dispatch"

# 未完整改状态：保持历史判定（草稿 + 待确认）
OPEN_RECTIFICATION_STATUSES: tuple[str, ...] = ("草稿", "待确认")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class RectificationFactService:
    """整改事实的唯一读取入口，并负责派工/接手的登记与并发保护。"""

    MODULE = RECTIFICATION_MODULE

    def __init__(self) -> None:
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # 事实读取（两处统计共用）
    # ------------------------------------------------------------------
    def snapshot(self) -> list[dict[str, Any]]:
        """复制当前整改台账；一轮业务只使用同一轮事实，不随后续操作变化。"""
        return [dict(row) for row in store.rows(self.MODULE)]

    def open_rectifications(
        self, rows: list[dict[str, Any]] | None = None
    ) -> list[dict[str, Any]]:
        """返回当前整改待办（草稿、待确认），逐条复制避免调用方改写台账。"""
        rows = self.snapshot() if rows is None else rows
        return [
            dict(row)
            for row in rows
            if row.get("status") in OPEN_RECTIFICATION_STATUSES
        ]

    def is_open(self, hazard_id: int) -> bool:
        row = store.find(self.MODULE, hazard_id)
        return row is not None and row.get("status") in OPEN_RECTIFICATION_STATUSES

    def overview_stats(self) -> dict[str, int]:
        """隐患整改入口的待办统计，字段口径与旧概览完全一致。"""
        rows = self.snapshot()
        return {
            "total": len(rows),
            "drafted": sum(1 for row in rows if row.get("status") == "草稿"),
            "in_progress": sum(1 for row in rows if row.get("status") == "待确认"),
            "completed": sum(1 for row in rows if row.get("status") == "已确认"),
        }

    # ------------------------------------------------------------------
    # 派工登记（同一未完成项只派给一位整改人）
    # ------------------------------------------------------------------
    def list_dispatches(self, hazard_id: int | None = None) -> list[dict[str, Any]]:
        """回查已真实派出的整改派工记录，可按隐患单过滤。"""
        rows = store.rows(DISPATCH_MODULE)
        if hazard_id is None:
            return [dict(row) for row in rows]
        return [dict(row) for row in rows if int(row.get("hazard_id", 0)) == hazard_id]

    def find_dispatch(self, hazard_id: int) -> dict[str, Any] | None:
        for row in store.rows(DISPATCH_MODULE):
            if int(row.get("hazard_id", 0)) == hazard_id and row.get("dispatched"):
                return dict(row)
        return None

    def dispatch(
        self, hazard_id: int, assignee: str, *, receipt_id: int | None = None
    ) -> dict[str, Any]:
        """下达整改派工。

        并发安全：整段「核对待办—查重复派工—登记」在同一把锁内完成。
        - 隐患单已不在待整改清单时不产生派工记录（未实际派出，可重新核对）；
        - 已有真实派工时，同一人幂等返回，不同人拒绝并回告实际负责人。
        """
        assignee = str(assignee or "").strip()
        if not assignee:
            return {"ok": False, "dispatched": False, "message": "整改负责人不能为空"}

        with self._lock:
            hazard = store.find(self.MODULE, hazard_id)
            if hazard is None:
                return {
                    "ok": False,
                    "dispatched": False,
                    "message": f"隐患单 {hazard_id} 不存在或已归档",
                }

            existing = self.find_dispatch(hazard_id)
            if existing is not None:
                if existing.get("assignee") == assignee:
                    return {
                        "ok": True,
                        "dispatched": True,
                        "reused": True,
                        "message": f"隐患单已派给{assignee}，无需重复派工",
                        "dispatch": existing,
                    }
                return {
                    "ok": False,
                    "dispatched": True,
                    "message": (
                        f"未完成项 {existing.get('登记编号')} 已真实派给"
                        f"「{existing.get('assignee')}」，同一未完成项只能派给一位整改人"
                    ),
                    "dispatch": existing,
                }

            if hazard.get("status") not in OPEN_RECTIFICATION_STATUSES:
                # 下达整改动作可能已把它转成已确认：本次没有真实派出，允许重新核对
                return {
                    "ok": False,
                    "dispatched": False,
                    "message": (
                        f"隐患单 {hazard.get('登记编号')} 当前状态为{hazard.get('status')}，"
                        "已不在隐患待整改清单，本次未实际派出，可重新核对后再提交"
                    ),
                    "hazard": dict(hazard),
                }

            table = store.rows(DISPATCH_MODULE)
            new_id = max((int(row.get("id", 0)) for row in table), default=0) + 1
            record = {
                "id": new_id,
                "hazard_id": hazard_id,
                "登记编号": hazard.get("登记编号", ""),
                "assignee": assignee,
                "receipt_id": receipt_id,
                "status": "已派出",
                "dispatched": True,
                "created_at": _now(),
                "takeovers": [],
            }
            table.append(record)
            return {
                "ok": True,
                "dispatched": True,
                "reused": False,
                "message": f"隐患单 {record['登记编号']} 已派给{assignee}",
                "dispatch": dict(record),
            }

    def takeover(self, hazard_id: int, operator: str) -> dict[str, Any]:
        """值班员从实际阻断项办理接手；派工负责人不变，只追加接手记录。"""
        operator = str(operator or "").strip()
        if not operator:
            return {"ok": False, "message": "接手值班员不能为空"}

        with self._lock:
            hazard = store.find(self.MODULE, hazard_id)
            if hazard is None:
                return {"ok": False, "message": f"隐患单 {hazard_id} 不存在或已归档"}
            if hazard.get("status") not in OPEN_RECTIFICATION_STATUSES:
                return {
                    "ok": False,
                    "message": (
                        f"隐患单 {hazard.get('登记编号')} 已不在待整改清单"
                        f"（当前{hazard.get('status')}），可重新核对后重新提交关闭"
                    ),
                    "hazard": dict(hazard),
                }

            record = None
            for row in store.rows(DISPATCH_MODULE):
                if int(row.get("hazard_id", 0)) == hazard_id and row.get("dispatched"):
                    record = row
                    break
            if record is None:
                return {
                    "ok": False,
                    "message": "该未完成项尚未实际派出整改负责人，请先下达整改派工",
                }

            entry = {"operator": operator, "took_over_from": record["assignee"], "at": _now()}
            record.setdefault("takeovers", []).append(entry)
            return {
                "ok": True,
                "message": (
                    f"值班员{operator}已接手 {record.get('登记编号')}，"
                    f"原派工负责人仍为{record['assignee']}"
                ),
                "dispatch": dict(record),
                "takeover": entry,
            }


# 单例：业务规则与路由共用同一个事实读取入口和同一把派工锁
rectification_facts = RectificationFactService()
