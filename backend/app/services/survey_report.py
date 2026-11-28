"""勘察报告领域服务"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.stratum_receipt import StratumReceiptService
from app.store import store


class SurveyReportService(BaseModuleService):
    MODULE = "survey_report"
    ENTITY = "报告编制"
    LIST_FIELDS = ["报告编号", "所属项目", "报告章节", "编写人", "校核人", "审定人",
                   "报告状态", "关联签收单", "备注说明"]
    REQUIRED_FIELDS = ["报告编号", "所属项目", "报告章节"]
    STATUS_ORDER = ["编写中", "待校核", "待审定", "已发布"]
    ACTION_RULES = {"提交校核": "待校核", "审定通过": "待审定",
                    "批准发布": "已发布", "发起补送": "待校核"}
    NEGATIVE_ACTIONS: list[str] = []

    def __init__(self) -> None:
        self._receipt_service = StratumReceiptService()

    def _report_basis(self, report: dict) -> tuple[dict | None, str]:
        """取报告所属项目当前有效的地层签收单，并生成章节依据说明。"""
        receipt = self._receipt_service.find_active_for_project(
            str(report.get("所属项目") or "")
        )
        if receipt is None:
            return None, (
                f"{report.get('报告编号', '')} 没有可关联的有效地层签收单，"
                "地层章节无签收依据，不能提交校核；请先按钻孔批量签收已复核地层"
            )
        return receipt, self._receipt_service.coverage_message(receipt)

    def _link_receipt(self, report: dict, receipt: dict) -> None:
        report["关联签收单"] = receipt["签收单编号"]
        report["已采用孔"] = "、".join(
            item["钻孔编号"] for item in receipt["签收明细"]
            if item["签收状态"] == "已签收"
        )
        report["待补孔"] = "、".join(
            item["钻孔编号"] for item in receipt["签收明细"]
            if item["签收状态"] != "已签收"
        )
        linked = list(receipt.get("关联报告", []))
        if report.get("报告编号") not in linked:
            linked.append(report.get("报告编号"))
        receipt["关联报告"] = linked

    def run_action(self, entry_id: int, action: str) -> tuple[dict | None, str]:
        report = store.find(self.MODULE, entry_id)
        if report is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "提交校核":
            if report.get("status") != "编写中":
                return None, f"报告当前状态为「{report.get('status')}」，不能重复提交校核"
            receipt, message = self._report_basis(report)
            if receipt is None:
                return None, message
            self._link_receipt(report, receipt)
            report["status"] = "待校核"
            report["pending"] = True
            return report, f"报告已提交校核。{message}"

        if action == "发起补送":
            if report.get("status") != "待校核":
                return None, "只有「待校核」的报告才能沿待补材料发起补送"
            receipt = self._receipt_service.find_active_for_project(
                str(report.get("所属项目") or "")
            )
            if receipt is None or report.get("关联签收单") != receipt.get("签收单编号"):
                return None, "报告尚未关联本轮有效签收单，不能发起补送"
            updated, message = self._receipt_service.supplement_receipt(receipt)
            if updated is None:
                return None, f"补送未入章：{message}"
            self._link_receipt(report, updated)
            return report, f"补送完成并已更新地层章节依据。{message}"

        return super().run_action(entry_id, action)
