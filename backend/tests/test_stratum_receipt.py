"""地层签收单业务场景测试。

覆盖按钻孔批量签收的完整链路：
  1. 完整 ZK-A1 与缺层 ZK-A2 一同签收，签收单只覆盖 A1、A2 保留待补；
  2. 报告提交校核必须关联签收单，响应说明已采用孔与仍缺层序孔；
  3. 同名不同工程的钻孔不能混入同一张签收单；
  4. 两位校核员并发接单只保留同一份有效本轮签收结果；
  5. 缺层复核到达（并修正层底）后沿报告待补材料发起补送，两孔均可作为章节依据。
"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.stratum_receipt import StratumReceiptService
from app.store import store

client = TestClient(app)

PROJ_A = "PROJ-0001"
PROJ_B = "PROJ-0002"
GROUP_A = "ZK-A1、ZK-A2"


@pytest.fixture
def receipt_ids():
    """每个测试只清理自己创建的签收单，保留种子数据。"""
    created: list[int] = []
    yield created
    rows = store.rows("stratum_receipt")
    for row in list(rows):
        if row.get("id") in created:
            rows.remove(row)


@pytest.fixture
def report_entry(receipt_ids):
    """为测试报告章节单独建一条编写中的报告，结束后回收。"""
    response = client.post("/api/survey_report", json={
        "values": {
            "报告编号": "BG-TEST-001", "所属项目": PROJ_A,
            "报告章节": "第3章 场地工程地质条件（测试）", "编写人": "测试编写人",
        }
    })
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    entry_id = body["entry"]["id"]
    yield entry_id
    rows = store.rows("survey_report")
    for row in list(rows):
        if row.get("id") == entry_id:
            rows.remove(row)


@pytest.fixture
def a2_review_arrives():
    """迟到的 ZK-A2 ③复核：调用时争议层转已复核并把层底30.0修正为29.5。"""
    target = next(
        row for row in store.rows("stratum_layer")
        if row.get("所属钻孔") == "ZK-A2" and row.get("层序编号") == "ZK-A2-③"
    )
    snapshot = dict(target)

    def apply_late_review():
        target["status"] = "已复核"
        target["pending"] = False
        target["abnormal"] = False
        target["层底深度(m)"] = "29.5"
        target["备注说明"] = "复核到位，层底修正为29.5m"
        return target

    yield apply_late_review
    target.clear()
    target.update(snapshot)


def create_receipt(receipt_ids: list[int], group: str = GROUP_A,
                   project: str = PROJ_A, signer: str = "校核员甲"):
    response = client.post("/api/stratum_receipt", json={
        "values": {
            "所属项目": project, "钻孔组": group,
            "签收人": signer, "校核员": "总工办",
        }
    })
    if response.json().get("entry"):
        receipt_ids.append(response.json()["entry"]["id"])
    return response


class TestBatchReceipt:
    """按钻孔批量签收规则。"""

    def test_partial_group_receipt_only_covers_complete_hole(self, receipt_ids):
        """完整 ZK-A1 与缺一层的 ZK-A2 一同签收：只覆盖 A1，A2 保留待核。"""
        response = create_receipt(receipt_ids)
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        entry = body["entry"]
        assert entry["status"] == "待补签收"
        assert "ZK-A1" in entry["已签收钻孔"]
        assert "ZK-A2" in entry["待补钻孔"]

        detail_by_hole = {item["钻孔编号"]: item for item in entry["签收明细"]}
        a1 = detail_by_hole["ZK-A1"]
        assert a1["签收状态"] == "已签收"
        assert a1["缺失层序"] == []
        a2 = detail_by_hole["ZK-A2"]
        assert a2["签收状态"] == "待补层序"
        # 中间层序缺口：③未复核，后续岩土名称仍要保留待核
        assert a2["缺失层序"] == ["③"]
        pending_layer = next(
            item for item in a2["层序明细"] if item["层序编号"] == "ZK-A2-③"
        )
        assert pending_layer["待核"] is True
        assert "粉质粘土夹砂" in a2["待核岩土名称"]
        assert "ZK-A1" in body["message"] and "ZK-A2" in body["message"]

    def test_gap_hole_is_not_treated_as_signed(self, receipt_ids):
        """有中间层序缺口的单孔不能被当作这一孔已签收。"""
        response = create_receipt(receipt_ids, group="ZK-A2")
        assert response.status_code == 200
        body = response.json()
        # 组内没有任何可签收钻孔，整单拒绝
        assert body["ok"] is False
        assert "连续可核" in body["message"]
        assert body["entry"] is None

    def test_same_name_hole_from_other_project_rejected(self, receipt_ids):
        """同名不同工程的钻孔不能混入同一张签收单（先用不存在项目，再用跨项目钻孔）。"""
        # 钻孔属于 PROJ_A，却挂到 PROJ_B 名下
        response = create_receipt(receipt_ids, group="ZK-A1", project=PROJ_B,
                                  signer="校核员乙")
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert "属于项目" in body["message"]
        assert body["entry"] is None

        # 不存在的钻孔同样拒绝
        response = create_receipt(receipt_ids, group="ZK-A1、ZK-GHOST")
        assert response.json()["ok"] is False
        assert "ZK-GHOST" in response.json()["message"]

    def test_missing_required_fields(self, receipt_ids):
        response = client.post("/api/stratum_receipt", json={
            "values": {"所属项目": PROJ_A, "钻孔组": ""}
        })
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert "缺少必填字段" in body["message"]

    def test_layer_bottom_must_be_strictly_increasing(self, receipt_ids):
        """层底深度不递增的层序不满足连续可核，钻孔退回待补。"""
        target = next(
            row for row in store.rows("stratum_layer")
            if row.get("层序编号") == "ZK-A1-②"
        )
        snapshot = dict(target)
        try:
            target["层底深度(m)"] = "2.0"  # 与①的3.0层底倒挂
            response = create_receipt(receipt_ids, group="ZK-A1")
            body = response.json()
            assert body["ok"] is False
            assert "连续可核" in body["message"]
        finally:
            target.clear()
            target.update(snapshot)


class TestConcurrentReceipt:
    """并发接单的同轮唯一性。"""

    def test_concurrent_reviewers_leave_one_active_receipt(self, receipt_ids):
        service = StratumReceiptService()
        outcomes: list[dict | None] = []
        barrier = threading.Barrier(2)

        def worker(signer: str) -> None:
            barrier.wait()
            entry, missing, _ = service.create_entry({
                "所属项目": PROJ_A, "钻孔组": GROUP_A,
                "签收人": signer, "校核员": "总工办",
            })
            outcomes.append(entry)

        threads = [
            threading.Thread(target=worker, args=("校核员甲",)),
            threading.Thread(target=worker, args=("校核员乙",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        successes = [entry for entry in outcomes if entry is not None]
        assert len(successes) == 1
        active = [
            row for row in store.rows("stratum_receipt")
            if row.get("所属项目") == PROJ_A and row.get("status") != "已作废"
        ]
        assert len(active) == 1
        receipt_ids.append(successes[0]["id"])

    def test_duplicate_api_receipt_rejected_while_active(self, receipt_ids):
        """已有有效签收单时，重复签收请求必须被拒绝。"""
        first = create_receipt(receipt_ids)
        assert first.json()["ok"] is True
        second = create_receipt(receipt_ids, signer="校核员乙")
        assert second.status_code == 200
        body = second.json()
        assert body["ok"] is False
        assert "同一份签收结果" in body["message"]

    def test_void_allows_next_round_receipt(self, receipt_ids):
        """整单作废后同一组可开启下一轮，轮次递增、新单编号带 R02。"""
        first = create_receipt(receipt_ids)
        first_id = first.json()["entry"]["id"]
        void = client.post(f"/api/stratum_receipt/{first_id}/actions",
                           json={"action": "整单作废"})
        assert void.json()["ok"] is True
        assert void.json()["entry"]["status"] == "已作废"

        second = create_receipt(receipt_ids, signer="校核员乙")
        body = second.json()
        assert body["ok"] is True
        assert body["entry"]["签收轮次"] == 2
        assert body["entry"]["签收单编号"].endswith("R02")


class TestReportSubmission:
    """报告地层章节与签收单的关联。"""

    def test_submit_without_receipt_is_blocked(self, report_entry):
        """没有签收依据时报告不能提交校核。"""
        response = client.post(f"/api/survey_report/{report_entry}/actions",
                               json={"action": "提交校核"})
        body = response.json()
        assert body["ok"] is False
        assert "签收单" in body["message"]

    def test_submit_with_partial_receipt_states_coverage(self, receipt_ids, report_entry):
        """送审响应同时说明已采用哪些孔、哪口孔层序仍缺。"""
        receipt = create_receipt(receipt_ids).json()["entry"]

        response = client.post(f"/api/survey_report/{report_entry}/actions",
                               json={"action": "提交校核"})
        body = response.json()
        assert body["ok"] is True
        report = body["entry"]
        assert report["status"] == "待校核"
        assert report["关联签收单"] == receipt["签收单编号"]
        assert report["已采用孔"] == "ZK-A1"
        assert report["待补孔"] == "ZK-A2"
        assert "已采用孔 ZK-A1" in body["message"]
        assert "ZK-A2" in body["message"]
        # 签收单回链报告，便于沿报告待补材料补送
        stored_receipt = store.find("stratum_receipt", receipt["id"])
        assert "BG-TEST-001" in stored_receipt["关联报告"]

    def test_resubmit_while_pending_review_rejected(self, receipt_ids, report_entry):
        create_receipt(receipt_ids)
        first = client.post(f"/api/survey_report/{report_entry}/actions",
                            json={"action": "提交校核"})
        assert first.json()["ok"] is True
        second = client.post(f"/api/survey_report/{report_entry}/actions",
                             json={"action": "提交校核"})
        assert second.json()["ok"] is False


class TestSupplementAfterLateReview:
    """缺层复核迟到后的补送链路（端到端场景）。"""

    def test_full_flow_receipt_submit_supplement(
        self, receipt_ids, report_entry, a2_review_arrives
    ):
        # 1) 完整 A1 + 缺层 A2 一同签收，先拿到只覆盖 A1 的待补签收单
        receipt_resp = create_receipt(receipt_ids).json()
        assert receipt_resp["ok"] is True
        receipt_id = receipt_resp["entry"]["id"]
        assert receipt_resp["entry"]["status"] == "待补签收"

        # 2) 报告请求校核，响应明确采用 A1、A2 层序仍缺
        submit = client.post(f"/api/survey_report/{report_entry}/actions",
                             json={"action": "提交校核"}).json()
        assert submit["ok"] is True
        assert submit["entry"]["已采用孔"] == "ZK-A1"
        assert submit["entry"]["待补孔"] == "ZK-A2"

        # 复核迟到前直接补送，缺口仍在，必须拒绝
        early = client.post(f"/api/stratum_receipt/{receipt_id}/actions",
                            json={"action": "补送签收"}).json()
        assert early["ok"] is False
        assert "仍未补齐" in early["message"]

        # 3) 迟到的 ZK-A2 ③复核到达（层底已修正为29.5），沿报告发起剩余补送
        a2_review_arrives()
        supplement = client.post(f"/api/survey_report/{report_entry}/actions",
                                 json={"action": "发起补送"}).json()
        assert supplement["ok"] is True
        report = supplement["entry"]
        assert report["待补孔"] == ""
        assert set(report["已采用孔"].split("、")) == {"ZK-A1", "ZK-A2"}

        receipt = store.find("stratum_receipt", receipt_id)
        assert receipt["status"] == "签收完成"
        assert receipt["待补钻孔"] == "无"
        a2 = next(item for item in receipt["签收明细"]
                  if item["钻孔编号"] == "ZK-A2")
        assert a2["签收状态"] == "已签收"
        assert a2["缺失层序"] == []
        third_layer = next(
            item for item in a2["层序明细"] if item["层序编号"] == "ZK-A2-③"
        )
        # 入章层序保留修正后的层底，便于追溯迟到复核的改动
        assert third_layer["层底深度(m)"] == "29.5"
        assert "均可作为地层章节依据" in supplement["message"]

    def test_supplement_via_receipt_action_completes_order(self, receipt_ids, a2_review_arrives):
        receipt = create_receipt(receipt_ids).json()["entry"]
        a2_review_arrives()
        response = client.post(
            f"/api/stratum_receipt/{receipt['id']}/actions",
            json={"action": "补送签收"},
        )
        body = response.json()
        assert body["ok"] is True
        assert body["entry"]["status"] == "签收完成"
        assert "ZK-A1" in body["message"] and "ZK-A2" in body["message"]

    def test_supplement_action_only_for_pending_receipt(self, receipt_ids, a2_review_arrives):
        receipt = create_receipt(receipt_ids).json()["entry"]
        receipt_id = receipt["id"]
        a2_review_arrives()
        client.post(f"/api/stratum_receipt/{receipt_id}/actions",
                    json={"action": "补送签收"})
        again = client.post(f"/api/stratum_receipt/{receipt_id}/actions",
                            json={"action": "补送签收"})
        assert again.json()["ok"] is False
        assert "待补签收" in again.json()["message"]


class TestReceiptListAndExport:
    def test_list_filter_and_export(self, receipt_ids):
        create_receipt(receipt_ids)
        listing = client.get("/api/stratum_receipt", params={"所属项目": PROJ_A})
        assert listing.status_code == 200
        data = listing.json()
        assert data["total"] >= 1
        assert all(item["所属项目"] == PROJ_A for item in data["items"])

        export = client.get("/api/stratum_receipt/export")
        assert export.status_code == 200
        assert "text/csv" in export.headers["content-type"]
        assert "签收单编号" in export.text
