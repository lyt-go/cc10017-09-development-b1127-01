"""地层签收单领域服务。

报告编写人缺少成组接收已复核地层的手段，本服务允许按钻孔组批量签收：
  - 同一钻孔只有层序自①起连续、层底深度递增且全部「已复核」时才算签收；
  - 存在中间层序缺口（含未复核/争议层）的钻孔只能标记为待补，岩土名称保留待核；
  - 同名钻孔若属于其他项目，禁止混入同一张签收单；
  - 两位校核员并发接单时，靠模块级锁保证同一组同一轮只留下一份有效签收单；
  - 缺层复核到达后通过「补送签收」补齐，整单作废后才能开启下一轮签收。
"""
from __future__ import annotations

import re
import threading
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 圈码层序①-⑳到序号的映射，层序编号形如「ZK-A1-③」。
_CIRCLED_DIGITS = {chr(0x2460 + index): index + 1 for index in range(20)}
_GROUP_SPLIT = re.compile(r"[,，、;；\s]+")


def sequence_index(sequence_code: Any) -> int | None:
    """把层序编号末段解析为从 1 开始的整数序号，无法识别时返回 None。"""
    token = str(sequence_code or "").strip().split("-")[-1]
    if token in _CIRCLED_DIGITS:
        return _CIRCLED_DIGITS[token]
    try:
        return int(token)
    except ValueError:
        return None


def sequence_label(index: int) -> str:
    """把序号还原为圈码层序标签。"""
    if 1 <= index <= 20:
        return chr(0x245F + index)
    return str(index)


class StratumReceiptService(BaseModuleService):
    MODULE = "stratum_receipt"
    ENTITY = "地层签收单"
    LIST_FIELDS = [
        "签收单编号", "所属项目", "钻孔组", "签收轮次", "签收人", "校核员",
        "已签收钻孔", "待补钻孔", "签收日期", "备注说明",
    ]
    REQUIRED_FIELDS = ["所属项目", "钻孔组", "签收人"]
    STATUS_ORDER = ["待补签收", "签收完成", "已作废"]
    ACTION_RULES = {"补送签收": "待补签收", "整单作废": "已作废"}
    NEGATIVE_ACTIONS: list[str] = []

    # 并发接单互斥：保证同组同轮只有一份有效签收结果落库。
    _lock = threading.RLock()

    # ------------------------------------------------------------------ 校验
    @staticmethod
    def _borehole_project(borehole_id: str) -> str | None:
        for row in store.rows("borehole_record"):
            if row.get("钻孔编号") == borehole_id:
                return str(row.get("所属项目") or "")
        return None

    @staticmethod
    def _split_group(raw_group: Any) -> list[str]:
        parts = [part.strip() for part in _GROUP_SPLIT.split(str(raw_group or "")) if part.strip()]
        seen: set[str] = set()
        group: list[str] = []
        for part in parts:
            if part not in seen:
                seen.add(part)
                group.append(part)
        return group

    @staticmethod
    def evaluate_borehole(borehole_id: str) -> dict[str, Any]:
        """核对单孔层序：连续可核的已复核层序才能签收，缺口层保留岩土名称待核。"""
        rows = [
            row for row in store.rows("stratum_layer")
            if row.get("所属钻孔") == borehole_id
        ]
        reviewed = [
            row for row in rows
            if row.get("status") == "已复核"
            and sequence_index(row.get("层序编号")) is not None
        ]
        reviewed_seq = sorted(
            (sequence_index(row["层序编号"]), row) for row in reviewed
        )
        reviewed_indices = [index for index, _ in reviewed_seq]
        all_indices = sorted(
            index for row in rows
            if (index := sequence_index(row.get("层序编号"))) is not None
        )
        upper = max(all_indices, default=0)
        missing_indices = [index for index in range(1, upper + 1)
                           if index not in set(reviewed_indices)]

        bottoms: list[float] = []
        bottoms_ok = True
        for _, row in reviewed_seq:
            try:
                bottoms.append(float(str(row.get("层底深度(m)") or "").strip()))
            except ValueError:
                bottoms_ok = False
        if bottoms_ok and any(
            later <= earlier for earlier, later in zip(bottoms, bottoms[1:])
        ):
            bottoms_ok = False

        continuous = bool(reviewed_seq) and reviewed_indices == list(
            range(1, len(reviewed_indices) + 1)
        )
        signed = continuous and bottoms_ok and not missing_indices

        detail: list[dict[str, Any]] = []
        for index, row in reviewed_seq:
            detail.append({
                "层序编号": row.get("层序编号", ""),
                "层底深度(m)": row.get("层底深度(m)", ""),
                "岩土名称": row.get("岩土名称", ""),
                "状态": row.get("status", ""),
                "待核": False,
            })
        pending_names: list[str] = []
        for index in missing_indices:
            gap_row = next(
                (row for row in rows if sequence_index(row.get("层序编号")) == index),
                None,
            )
            name = str(gap_row.get("岩土名称") or "").strip() if gap_row else ""
            if name:
                pending_names.append(name)
            detail.append({
                "层序编号": gap_row.get("层序编号", "") if gap_row
                else f"{borehole_id}-{sequence_label(index)}",
                "层底深度(m)": gap_row.get("层底深度(m)", "") if gap_row else "",
                "岩土名称": name,
                "状态": gap_row.get("status", "缺层") if gap_row else "缺层",
                "待核": True,
            })
        detail.sort(key=lambda item: sequence_index(item["层序编号"]) or 0)

        return {
            "钻孔编号": borehole_id,
            "签收状态": "已签收" if signed else "待补层序",
            "已复核层数": len(reviewed_seq),
            "缺失层序": [sequence_label(index) for index in missing_indices],
            "待核岩土名称": pending_names,
            "层序明细": detail,
        }

    # ------------------------------------------------------------------ 登记
    def create_entry(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str], str]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing, ""

        project = str(values["所属项目"]).strip()
        group = self._split_group(values.get("钻孔组"))
        if not group:
            return None, ["钻孔组"], ""

        if not any(row.get("项目编号") == project
                   for row in store.rows("project_register")):
            return None, [], f"项目 {project} 未登记，不能建立地层签收单"

        for borehole_id in group:
            owner = self._borehole_project(borehole_id)
            if owner is None:
                return None, [], f"钻孔 {borehole_id} 不在钻孔档案中，不能签收"
            if owner != project:
                return None, [], (
                    f"钻孔 {borehole_id} 属于项目 {owner}，"
                    f"不能混入项目 {project} 的同一张签收单"
                )

        with self._lock:
            # 一个项目同一轮只保留一份有效签收单，报告地层章节据此唯一关联。
            active = self._active_receipt(project)
            if active is not None:
                return None, [], (
                    f"项目 {project} 本轮签收单 {active['签收单编号']} 仍有效，"
                    "两位校核员只能保留同一份签收结果，不能重复签收；"
                    "如需重签请先整单作废"
                )

            details = [self.evaluate_borehole(borehole_id) for borehole_id in group]
            accepted = [item for item in details if item["签收状态"] == "已签收"]
            if not accepted:
                return None, [], (
                    "组内没有钻孔具备连续可核的已复核层序，签收不能入章；"
                    "缺层钻孔的岩土名称继续保留待核"
                )

            round_no = self._next_round(project, group)
            entry = self._build_entry(
                project=project,
                group=group,
                round_no=round_no,
                signer=str(values["签收人"]).strip(),
                reviewer=str(values.get("校核员") or "").strip(),
                details=details,
                remark=str(values.get("备注说明") or "").strip(),
            )
            store.rows(self.MODULE).append(entry)
        return entry, [], self.coverage_message(entry)

    def _next_round(self, project: str, group: list[str]) -> int:
        group_set = set(group)
        matched = [
            row for row in store.rows(self.MODULE)
            if row.get("所属项目") == project
            and set(self._split_group(row.get("钻孔组"))) == group_set
        ]
        return max((int(row.get("签收轮次", 0)) for row in matched), default=0) + 1

    def _build_entry(
        self,
        *,
        project: str,
        group: list[str],
        round_no: int,
        signer: str,
        reviewer: str,
        details: list[dict[str, Any]],
        remark: str,
    ) -> dict[str, Any]:
        accepted = [item for item in details if item["签收状态"] == "已签收"]
        pending = [item for item in details if item["签收状态"] != "已签收"]
        entry: dict[str, Any] = {
            "id": max((int(row.get("id", 0))
                       for row in store.rows(self.MODULE)), default=0) + 1,
            "签收单编号": f"QS-{project}-R{round_no:02d}",
            "所属项目": project,
            "钻孔组": "、".join(group),
            "签收轮次": round_no,
            "签收人": signer,
            "校核员": reviewer,
            "签收日期": "2026-11-28",
            "已签收钻孔": "、".join(
                f"{item['钻孔编号']}（{item['已复核层数']}层）" for item in accepted
            ) or "无",
            "待补钻孔": self._pending_text(pending) or "无",
            "备注说明": remark,
            "status": "签收完成" if not pending else "待补签收",
            "pending": bool(pending),
            "abnormal": False,
            "签收明细": details,
            "关联报告": [],
        }
        return entry

    @staticmethod
    def _pending_text(pending: list[dict[str, Any]]) -> str:
        parts: list[str] = []
        for item in pending:
            gap = "、".join(item["缺失层序"]) or "层序不连续"
            names = "、".join(item["待核岩土名称"]) or "岩土名称"
            parts.append(f"{item['钻孔编号']}：缺第{gap}层，{names}待核")
        return "；".join(parts)

    def _active_receipt(
        self, project: str, group: list[str] | None = None
    ) -> dict[str, Any] | None:
        group_set = set(group) if group is not None else None
        for row in store.rows(self.MODULE):
            if row.get("所属项目") != project or row.get("status") == "已作废":
                continue
            if group_set is None or set(self._split_group(row.get("钻孔组"))) == group_set:
                return row
        return None

    def find_active_for_project(self, project: str) -> dict[str, Any] | None:
        """供报告章节查询当前项目唯一有效的地层签收单。"""
        with self._lock:
            return self._active_receipt(project)

    # ------------------------------------------------------------------ 动作
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "整单作废":
            if entry.get("status") == "已作废":
                return None, f"签收单 {entry.get('签收单编号')} 已经作废，无需重复操作"
            entry["status"] = "已作废"
            entry["pending"] = False
            return entry, (
                f"签收单 {entry['签收单编号']} 已作废，"
                "本组钻孔可重新发起下一轮签收"
            )

        if action == "补送签收":
            if entry.get("status") != "待补签收":
                return None, "只有「待补签收」状态的签收单才能发起补送"
            with self._lock:
                return self.supplement_receipt(entry)

        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    def supplement_receipt(
        self, entry: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """缺层复核到达后重新核对待补钻孔，齐备则整单转入签收完成。"""
        group = self._split_group(entry.get("钻孔组"))
        refreshed = [self.evaluate_borehole(borehole_id) for borehole_id in group]
        before_pending = {
            item["钻孔编号"] for item in entry["签收明细"]
            if item["签收状态"] != "已签收"
        }
        after_pending = {
            item["钻孔编号"] for item in refreshed
            if item["签收状态"] != "已签收"
        }
        newly_signed = before_pending - after_pending
        if not newly_signed:
            return None, (
                "待补钻孔的连续层序仍未补齐，补送不能入章；"
                f"缺口：{self._pending_text([item for item in refreshed if item['签收状态'] != '已签收'])}"
            )

        entry["签收明细"] = refreshed
        accepted = [item for item in refreshed if item["签收状态"] == "已签收"]
        pending = [item for item in refreshed if item["签收状态"] != "已签收"]
        entry["已签收钻孔"] = "、".join(
            f"{item['钻孔编号']}（{item['已复核层数']}层）" for item in accepted
        ) or "无"
        entry["待补钻孔"] = self._pending_text(pending) or "无"
        if not pending:
            entry["status"] = "签收完成"
            entry["pending"] = False
        return entry, self.coverage_message(entry)

    def coverage_message(self, entry: dict[str, Any]) -> str:
        """生成送审/补送响应：说明采用了哪些孔、哪口孔层序仍缺。"""
        details = entry.get("签收明细", [])
        accepted = [item["钻孔编号"] for item in details if item["签收状态"] == "已签收"]
        pending = [item for item in details if item["签收状态"] != "已签收"]
        message = f"签收单 {entry['签收单编号']}：已采用孔 {('、'.join(accepted) or '无')}"
        if pending:
            message += f"；仍缺层序孔 {('、'.join(item['钻孔编号'] for item in pending))}（{self._pending_text(pending)}）"
        else:
            message += "；组内各孔层序连续可核，均可作为地层章节依据"
        return message
