"""闭坑前置回执与整改派工流程测试。

覆盖同一批关坑核验的交错操作：
审核员先生成前置回执 → 整改方在交接窗口下达最后一项整改 → 现场发出回执 →
闭坑按原回执核验并回写阻断结论 → 值班员接手/重新提交。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "backend"))

from app import business_rules as br
from app.main import app
from app.services.closure_receipt import closure_receipts
from app.services.rectification_facts import rectification_facts
from app.store import store

client = TestClient(app)


def _reload_store():
    """重新加载种子数据（各测试间独立），并清空回执/派工流水表。"""
    import importlib
    import app.seed
    importlib.reload(app.seed)
    store._tables = {
        name: [dict(row) for row in rows]
        for name, rows in app.seed.SEED_ROWS.items()
    }
    store._tables["closure_receipt"] = []
    store._tables["rectification_dispatch"] = []
    return store


# ===========================================================================
# 重构兼容：两处旧统计字段与判定口径保持原样
# ===========================================================================

class TestRefactorCompatibility:
    def test_closure_prerequisites_fields_unchanged(self):
        _reload_store()
        status = br.check_closure_prerequisites()
        assert set(status) == {
            "can_close", "blockers", "open_hazards", "open_accidents", "env_failures"}
        # 种子数据：HAZA-0003/0004 待确认，ACCI-0003 草稿，
        # ENV id=3「不达标」、id=4「待监测」（不等于达标即计入，沿用原口径）
        assert status["can_close"] is False
        assert status["open_hazards"] == 2
        assert status["open_accidents"] == 1
        assert status["env_failures"] == 2
        assert status["blockers"] == [
            "有 2 条隐患未整改完成",
            "有 1 条事故未结案",
            "有 2 条环评不达标",
        ]

    def test_rectify_overview_fields_unchanged(self):
        _reload_store()
        overview = br.get_rectify_overview()
        assert set(overview) == {"total", "drafted", "in_progress", "completed", "overdue"}
        rows = store.rows("hazard_rectify")
        assert overview["total"] == len(rows)
        assert overview["drafted"] == sum(1 for r in rows if r["status"] == "草稿")
        assert overview["in_progress"] == sum(1 for r in rows if r["status"] == "待确认")
        assert overview["completed"] == sum(1 for r in rows if r["status"] == "已确认")
        assert overview["overdue"] >= 1

    def test_open_fact_shares_single_reader(self):
        """闭坑核验与隐患整改统计读取同一份未完项事实（草稿+待确认）。"""
        _reload_store()
        open_rows = rectification_facts.open_rectifications()
        assert {row["id"] for row in open_rows} == {3, 4}
        conditions = closure_receipts.evaluate_conditions()
        assert conditions["open_hazards"] == len(open_rows)
        assert {row["id"] for row in conditions["open_hazard_rows"]} == {3, 4}


# ===========================================================================
# 交错时序：回执生成 → 最后一项整改下达 → 现场发出回执
# ===========================================================================

class TestInterleavedReceiptAndDispatch:
    def test_receipt_freezes_one_round_of_facts(self):
        _reload_store()
        # 审核员先从待确认整改生成前置回执
        created = br.create_closure_receipt()
        assert created["ok"] is True
        receipt = created["receipt"]
        receipt_id = receipt["id"]
        assert receipt["status"] == "待发出"
        assert {f["hazard_id"] for f in receipt["hazard_facts"]} == {3, 4}
        assert receipt["open_hazards"] == 2

        # 整改方在交接窗口下达最后一项整改（HAZA-0004），并真实派出负责人
        dispatch = br.dispatch_rectification(4, "赵整改", receipt_id=receipt_id)
        assert dispatch["ok"] is True
        assert dispatch["dispatched"] is True
        from app.services.hazard_rectify import HazardRectifyService
        entry, _ = HazardRectifyService().run_action(4, "下达整改")
        assert entry["status"] == "已确认"

        # 回执仍只使用生成那一轮的事实，不被后续下达整改改写
        frozen = closure_receipts.get_receipt(receipt_id)
        assert frozen["open_hazards"] == 2
        assert len(frozen["hazard_facts"]) == 2

        # 现场在派工完成后才发出回执
        issue = br.issue_closure_receipt(receipt_id)
        assert issue["ok"] is True
        assert issue["receipt"]["status"] == "已发出"
        assert issue["receipt"]["issued_at"] is not None
        # 重复发出被拒绝
        again = br.issue_closure_receipt(receipt_id)
        assert again["ok"] is False

        # 实时台账已只剩 1 条未完项，新回执反映新一轮事实
        live = br.check_closure_prerequisites()
        assert live["open_hazards"] == 1
        second = br.create_closure_receipt()["receipt"]
        assert second["open_hazards"] == 1
        # 事故与环评的原判定不受整改下达影响
        assert second["open_accidents"] == 1
        assert second["env_failures"] == 2

    def test_dispatch_then_issue_ordering_via_api(self):
        _reload_store()
        resp = client.post("/api/cross/closure-receipts")
        assert resp.status_code == 200
        receipt_id = resp.json()["receipt"]["id"]

        resp = client.post(
            "/api/hazard_rectify/3/actions",
            json={"action": "派工整改", "assignee": "钱整改", "receipt_id": receipt_id},
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

        # 回执此时仍待发出（派工发生在发出之前）
        detail = client.get(f"/api/cross/closure-receipts/{receipt_id}").json()
        assert detail["status"] == "待发出"
        assert detail["blocking_items"][0]["assignee"] == "钱整改"

        resp = client.post(f"/api/cross/closure-receipts/{receipt_id}/issue")
        assert resp.status_code == 200
        assert resp.json()["receipt"]["status"] == "已发出"


# ===========================================================================
# 同一未完成项只派给一位整改人（含并发）
# ===========================================================================

class TestSingleAssignee:
    def test_duplicate_dispatch_blocked_and_queryable(self):
        _reload_store()
        first = br.dispatch_rectification(3, "孙整改")
        assert first["ok"] is True
        # 同一人幂等
        same = br.dispatch_rectification(3, "孙整改")
        assert same["ok"] is True and same["reused"] is True
        # 不同人被拒绝，且能回查实际派给谁
        conflict = br.dispatch_rectification(3, "李整改")
        assert conflict["ok"] is False
        assert conflict["dispatched"] is True
        assert "孙整改" in conflict["message"]

        listing = br.list_rectification_dispatches(3)
        assert listing["count"] == 1
        assert listing["dispatches"][0]["assignee"] == "孙整改"
        assert listing["dispatches"][0]["登记编号"] == "HAZA-0003"

    def test_concurrent_dispatch_single_winner(self):
        for _ in range(20):
            _reload_store()
            barrier = threading.Barrier(2)
            results: list[dict] = []

            def worker(assignee: str) -> None:
                barrier.wait()
                results.append(br.dispatch_rectification(4, assignee))

            t1 = threading.Thread(target=worker, args=("周整改",))
            t2 = threading.Thread(target=worker, args=("吴整改",))
            t1.start(); t2.start(); t1.join(); t2.join()

            winners = [r for r in results if r["ok"]]
            assert len(winners) == 1
            table = store.rows("rectification_dispatch")
            assert len(table) == 1
            assert table[0]["assignee"] in ("周整改", "吴整改")

    def test_not_actually_dispatched_can_recheck(self):
        """未实际派出的任务在下达后可重新核对，不会凭空生成派工。"""
        _reload_store()
        # 直接走原「下达整改」动作把隐患转为已确认，期间没有派工记录
        from app.services.hazard_rectify import HazardRectifyService
        entry, message = HazardRectifyService().run_action(4, "下达整改")
        assert entry["status"] == "已确认"
        result = br.dispatch_rectification(4, "郑整改")
        assert result["ok"] is False
        assert result["dispatched"] is False
        assert "可重新核对" in result["message"]
        assert br.list_rectification_dispatches()["count"] == 0


# ===========================================================================
# 值班员接手与重新提交核对
# ===========================================================================

class TestTakeoverAndResubmit:
    def test_takeover_keeps_original_assignee(self):
        _reload_store()
        br.dispatch_rectification(3, "冯整改")
        result = br.take_over_rectification(3, "王值班")
        assert result["ok"] is True
        assert result["dispatch"]["assignee"] == "冯整改"
        assert result["takeover"]["operator"] == "王值班"

        # 另一位值班员再接手，记录追加而负责人不变
        again = br.take_over_rectification(3, "陈值班")
        assert again["ok"] is True
        assert again["dispatch"]["assignee"] == "冯整改"
        assert len(again["dispatch"]["takeovers"]) == 2

    def test_takeover_requires_real_dispatch(self):
        _reload_store()
        resp = client.post(
            "/api/hazard_rectify/3/actions", json={"action": "值班接手", "operator": "王值班"})
        body = resp.json()
        assert body["ok"] is False
        assert "尚未实际派出" in body["message"]

    def test_takeover_closed_item_hints_resubmit(self):
        _reload_store()
        br.dispatch_rectification(3, "冯整改")
        from app.services.hazard_rectify import HazardRectifyService
        HazardRectifyService().run_action(3, "下达整改")
        result = br.take_over_rectification(3, "王值班")
        assert result["ok"] is False
        assert "重新提交关闭" in result["message"]

    def test_receipt_detail_shows_assignee_and_resubmit_timing(self):
        _reload_store()
        created = br.create_closure_receipt()
        receipt_id = created["receipt"]["id"]
        br.dispatch_rectification(3, "冯整改", receipt_id=receipt_id)

        detail = br.get_closure_receipt(receipt_id)
        assert detail["ok"] is True
        item_3 = next(i for i in detail["blocking_items"] if i["hazard_id"] == 3)
        assert item_3["assignee"] == "冯整改"
        assert item_3["still_open"] is True
        assert "未整改完成" in item_3["blocker_reason"]
        assert detail["resubmit_ready"] is False

        # 完成整改后重新核对：该项不再阻断
        from app.services.hazard_rectify import HazardRectifyService
        HazardRectifyService().run_action(3, "下达整改")
        detail = br.get_closure_receipt(receipt_id)
        item_3 = next(i for i in detail["blocking_items"] if i["hazard_id"] == 3)
        assert item_3["still_open"] is False
        assert item_3["assignee"] == "冯整改"  # 真实派出负责人仍可回查


# ===========================================================================
# 闭坑按原回执核验，阻断结论回写隐患待整改清单
# ===========================================================================

class TestClosureVerification:
    def test_verify_writes_blockers_back_to_hazards(self):
        _reload_store()
        receipt_id = br.create_closure_receipt()["receipt"]["id"]
        result = br.verify_closure_with_receipt(receipt_id)
        assert result["ok"] is True
        assert result["passed"] is False
        assert result["can_close"] is False
        assert "有 2 条隐患未整改完成" in result["blockers"]
        assert "有 1 条事故未结案" in result["blockers"]
        assert "有 2 条环评不达标" in result["blockers"]

        # 阻断结论回写到隐患待整改清单，原字段未被改动
        for hazard_id in (3, 4):
            hazard = store.find("hazard_rectify", hazard_id)
            assert hazard["closure_block"]["blocked"] is True
            assert hazard["closure_block"]["receipt_id"] == receipt_id
            assert "未整改完成" in hazard["closure_block"]["reason"]
            assert hazard["status"] == "待确认"

        # 既有阻断理由可回查
        listing = br.list_rectification_dispatches()
        assert listing["count"] == 0  # 尚未派工
        receipt = closure_receipts.get_receipt(receipt_id)
        assert receipt["verified_at"] is not None
        assert receipt["last_verification"]["passed"] is False

    def test_verify_passes_after_all_blockers_cleared(self):
        _reload_store()
        receipt_id = br.create_closure_receipt()["receipt"]["id"]
        br.verify_closure_with_receipt(receipt_id)

        from app.services.hazard_rectify import HazardRectifyService
        HazardRectifyService().run_action(3, "下达整改")
        HazardRectifyService().run_action(4, "下达整改")
        # 事故结案、环评达标沿用原字段流转（待监测同样需转为达标）
        store.find("accident_log", 3)["status"] = "已确认"
        store.find("env_impact", 3)["达标状况"] = "达标"
        store.find("env_impact", 4)["达标状况"] = "达标"

        result = br.verify_closure_with_receipt(receipt_id)
        assert result["passed"] is True
        assert result["blockers"] == []
        for hazard_id in (3, 4):
            block = store.find("hazard_rectify", hazard_id)["closure_block"]
            assert block["blocked"] is False

        detail = br.get_closure_receipt(receipt_id)
        assert detail["resubmit_ready"] is True
        assert "可重新提交闭坑关闭" in detail["resubmit_hint"]

    def test_verify_unknown_receipt(self):
        _reload_store()
        result = br.verify_closure_with_receipt(999)
        assert result["ok"] is False
        assert "不存在" in result["message"]

    def test_verify_endpoint_via_api(self):
        _reload_store()
        receipt_id = client.post("/api/cross/closure-receipts").json()["receipt"]["id"]
        resp = client.post(f"/api/cross/closure-receipts/{receipt_id}/verify")
        assert resp.status_code == 200
        data = resp.json()
        assert data["passed"] is False
        assert {item["hazard_id"] for item in data["blocking_hazards"]} == {3, 4}
        assert len(data["blocking_accidents"]) == 1
        assert len(data["blocking_env"]) == 2
