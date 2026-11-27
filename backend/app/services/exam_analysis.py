"""试卷分析领域服务：分析记录登记、审核、存档，含参考人数未齐时的续做流程。

续做场景（参考人数晚到）：
- 参考人数未确定时，分析只能进入「等待补录人数」挂起态，挂起必须说明原因；
- 统计员通过「补录人数」报送人数，补录中断可重试，同一份人数材料只产生一次有效补审；
- 负责人可「撤回分析」，撤回后补录与旧分析冲突，需先重开分析才能再提交；
- 人数确认为零的场次直接结案，不再派改进方案；
- 难度超阈值且实际有人参考时，审核通过才派改进方案，方案待办与审批状态保持一致。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 挂起态：参考人数未齐，等待统计员补录
STATUS_WAITING = "等待补录人数"
# 撤回态：负责人在等待补录期间撤回了旧分析，需重开后才能再提交
STATUS_WITHDRAWN = "已撤回"
# 结案态：参考人数确认为零，没有可分析的答卷，不再续做
STATUS_CLOSED = "已结案（无人参考）"


class ExamAnalysisService(BaseModuleService):
    MODULE = "exam_analysis"
    ENTITY = "分析记录"
    OPERATION_TERM = "审核分析"
    LIST_FIELDS = ["考试名称", "任课教师", "参考人数", "平均得分", "难度系数", "区分度", "分析日期", "备注说明"]
    REQUIRED_FIELDS = ["考试名称", "任课教师", "参考人数"]
    STATUS_ORDER = ["草稿", "待审核", STATUS_WAITING, STATUS_WITHDRAWN, "审核通过", STATUS_CLOSED, "已存档"]
    ACTION_RULES = {
        "审核分析": "审核通过",
        "退回重填": "草稿",
        "存档分析": "已存档",
        "等待补录人数": STATUS_WAITING,
        "补录人数": "待审核",
        "撤回分析": STATUS_WITHDRAWN,
        "重开分析": "待审核",
    }
    NEGATIVE_ACTIONS = ["撤回分析"]
    DIFFICULTY_THRESHOLD = 0.5

    # ------------------------------------------------------------------
    # 登记：参考人数留空即视为暂缺，允许先登记后补录
    # ------------------------------------------------------------------
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if field != "参考人数" and not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        rows = store.rows(self.MODULE)
        entry: dict[str, Any] = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        if not str(entry.get("参考人数") or "").strip():
            entry["参考人数"] = ""
            entry["人数状态"] = "暂缺"
        else:
            entry["人数状态"] = "已确认"
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        entry["补录批次"] = []
        entry["等待原因"] = ""
        rows.append(entry)
        return entry, []

    # ------------------------------------------------------------------
    # 动作分派
    # ------------------------------------------------------------------
    def run_action(self, entry_id: int, action: str, values: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        values = values or {}

        if action == "审核分析":
            return self._approve(entry)
        if action == "等待补录人数":
            return self._hold_for_supplement(entry, values)
        if action == "补录人数":
            return self._supplement_headcount(entry, values)
        if action == "撤回分析":
            return self._withdraw(entry)
        if action == "重开分析":
            return self._reopen(entry)
        if action == "存档分析":
            return self._archive(entry)
        if action == "退回重填":
            if entry.get("status") in (STATUS_WAITING, STATUS_WITHDRAWN, STATUS_CLOSED):
                return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，不可退回重填"
        return super().run_action(entry_id, action, values)

    # ------------------------------------------------------------------
    # 审核：人数未齐先挂起；人数为零直接结案；有人且通过才可能派方案
    # ------------------------------------------------------------------
    def _approve(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        entry_id = int(entry["id"])
        status = entry.get("status")
        if status not in ("待审核", "草稿"):
            return None, f"{self.ENTITY} {entry_id} 当前状态为'{status}'，不可审核"

        headcount = self._parse_headcount(entry.get("参考人数"))
        if headcount is None:
            return None, (
                f"{self.ENTITY} {entry_id} 参考人数尚未确定，请先执行「等待补录人数」"
                "说明原因并挂起，待人数补录后再审核"
            )

        if headcount == 0:
            entry["status"] = STATUS_CLOSED
            entry["pending"] = False
            entry["abnormal"] = False
            entry["人数状态"] = "确认为零"
            return entry, f"{self.ENTITY} {entry_id} 参考人数为零，无人参考，直接结案且不派改进方案"

        entry["status"] = "审核通过"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["人数状态"] = "已确认"

        difficulty = self._parse_difficulty(entry.get("难度系数"))
        if difficulty is not None and difficulty > self.DIFFICULTY_THRESHOLD:
            created = self._maybe_create_improve_plan(entry, difficulty)
            if created:
                return entry, (
                    f"{self.ENTITY}已审核分析，难度系数{difficulty}超过阈值"
                    f"{self.DIFFICULTY_THRESHOLD}，已生成改进方案待办"
                )
        return entry, f"{self.ENTITY}已审核分析"

    def _hold_for_supplement(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        entry_id = int(entry["id"])
        status = entry.get("status")
        if status not in ("待审核", "草稿"):
            return None, f"{self.ENTITY} {entry_id} 当前状态为'{status}'，不可挂起等待补录"
        if self._parse_headcount(entry.get("参考人数")) is not None:
            return None, f"{self.ENTITY} {entry_id} 参考人数已确定，无需等待补录"

        reason = str(values.get("原因") or values.get("备注说明") or "").strip()
        if not reason:
            return None, f"{self.ENTITY} {entry_id} 暂无参考人数，挂起等待补录必须说明原因"

        entry["status"] = STATUS_WAITING
        entry["pending"] = True
        entry["abnormal"] = False
        entry["人数状态"] = "暂缺"
        entry["等待原因"] = reason
        entry.setdefault("补录批次", [])
        return entry, f"{self.ENTITY} {entry_id} 已挂起等待补录人数：{reason}"

    # ------------------------------------------------------------------
    # 补录：中断可重试；同一份人数材料只产生一次有效补审；与撤回冲突
    # ------------------------------------------------------------------
    def _supplement_headcount(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        entry_id = int(entry["id"])
        status = entry.get("status")
        if status == STATUS_WITHDRAWN:
            return None, (
                f"{self.ENTITY} {entry_id} 已被负责人撤回，本次补录与旧分析冲突，"
                "请先执行「重开分析」后再补录人数"
            )
        if status != STATUS_WAITING:
            return None, f"{self.ENTITY} {entry_id} 当前状态为'{status}'，不可补录人数"

        raw_count = values.get("参考人数")
        headcount = self._parse_int(raw_count)
        if headcount is None:
            return None, f"{self.ENTITY} {entry_id} 补录人数无效或缺失，补录未生效，可重试原审核"

        material = str(values.get("补录材料") or values.get("材料编号") or "").strip()
        batches = entry.setdefault("补录批次", [])
        # 同一份人数材料的重试：不新增补审批次，但恢复到原有效补审对应的可续办状态
        if material:
            existing = next(
                (b for b in batches if b.get("材料编号") == material and b.get("状态") == "有效"),
                None,
            )
            if existing is not None:
                recorded = int(existing["参考人数"])
                entry["参考人数"] = str(recorded)
                entry["人数状态"] = "确认为零" if recorded == 0 else "已确认"
                if recorded == 0:
                    entry["status"] = STATUS_CLOSED
                    entry["pending"] = False
                else:
                    entry["status"] = "待审核"
                    entry["pending"] = True
                    entry["abnormal"] = False
                return entry, (
                    f"{self.ENTITY} {entry_id} 人数材料'{material}'已完成有效补审"
                    f"（参考人数{recorded}），重复报送不再生成新的补审，可继续办理原补审"
                )

        entry["参考人数"] = str(headcount)
        entry["人数状态"] = "确认为零" if headcount == 0 else "已确认"
        batches.append({
            "材料编号": material,
            "参考人数": headcount,
            "状态": "有效",
        })

        if headcount == 0:
            entry["status"] = STATUS_CLOSED
            entry["pending"] = False
            entry["abnormal"] = False
            return entry, f"{self.ENTITY} {entry_id} 补录人数为零，无人参考，直接结案且不派改进方案"

        entry["status"] = "待审核"
        entry["pending"] = True
        entry["abnormal"] = False
        return entry, f"{self.ENTITY} {entry_id} 已补录参考人数{headcount}，生成补审，请重新提交审核分析"

    def _withdraw(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        entry_id = int(entry["id"])
        status = entry.get("status")
        if status not in (STATUS_WAITING, "待审核", "草稿"):
            return None, f"{self.ENTITY} {entry_id} 当前状态为'{status}'，不可撤回"
        entry["status"] = STATUS_WITHDRAWN
        entry["pending"] = True
        entry["abnormal"] = True
        return entry, f"{self.ENTITY} {entry_id} 已撤回，需重开分析后才能再次提交审核"

    def _reopen(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        entry_id = int(entry["id"])
        status = entry.get("status")
        if status != STATUS_WITHDRAWN:
            return None, f"{self.ENTITY} {entry_id} 当前状态为'{status}'，无需重开"
        # 重开后按人数是否已补齐决定续办入口：
        # 人数仍暂缺 -> 回到等待补录，可继续补录；人数已确认 -> 待审核，可直接提交
        if self._parse_headcount(entry.get("参考人数")) is None:
            entry["status"] = STATUS_WAITING
            entry["pending"] = True
            entry["abnormal"] = False
            return entry, f"{self.ENTITY} {entry_id} 已重开，尚无有效补审，请继续补录人数后再提交审核"
        entry["status"] = "待审核"
        entry["pending"] = True
        entry["abnormal"] = False
        return entry, f"{self.ENTITY} {entry_id} 已重开，已有有效补审，可直接提交审核分析"

    def _archive(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        entry_id = int(entry["id"])
        if entry.get("status") not in ("审核通过", STATUS_CLOSED):
            return None, f"{self.ENTITY} {entry_id} 需审核通过或结案后才能存档"
        return super().run_action(entry_id, "存档分析")

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_int(value: Any) -> int | None:
        """已确定的非负整数返回 int；空值或非法值返回 None（视为人数暂缺）。"""
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            number = int(float(text))
        except (ValueError, TypeError):
            return None
        return number if number >= 0 else None

    def _parse_headcount(self, value: Any) -> int | None:
        return self._parse_int(value)

    @staticmethod
    def _parse_difficulty(value: Any) -> float | None:
        if value is None or not str(value).strip():
            return None
        try:
            return float(str(value))
        except (ValueError, TypeError):
            return None

    def _maybe_create_improve_plan(
        self, exam_entry: dict[str, Any], difficulty: float
    ) -> bool:
        """试卷难度过高且实际有人参考时，自动触发改进方案创建；返回是否新建。"""
        analysis_id = int(exam_entry["id"])
        plan_rows = store.rows("improve_plan")
        # 幂等检查：同一分析重复审核不重复派单
        for row in plan_rows:
            if f"exam:{analysis_id}" in str(row.get("关联反馈", "")):
                return False

        new_id = max((int(r.get("id", 0)) for r in plan_rows), default=0) + 1
        teacher = exam_entry.get("任课教师", "")
        exam_name = exam_entry.get("考试名称", "")
        plan_rows.append({
            "id": new_id,
            "关联反馈": f"exam:{analysis_id}",
            "改进目标": f"降低{exam_name}难度系数至合理范围",
            "改进措施": f"当前难度系数{difficulty}偏大，需调整教学策略和考核方式",
            "预期产出": "",
            "负责教师": teacher,
            "启动日期": "",
            "完成期限": "",
            "备注说明": "由试卷分析审核通过后自动生成",
            "status": "待审核",
            "pending": True,
            "abnormal": False,
        })
        return True
