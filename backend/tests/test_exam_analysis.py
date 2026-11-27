"""试卷分析续做流程测试：参考人数未齐时的挂起、补录、撤回冲突、零人结案与方案派单。"""
from app.services.exam_analysis import (
    STATUS_CLOSED,
    STATUS_WAITING,
    STATUS_WITHDRAWN,
    ExamAnalysisService,
)
from app.store import store


def _plan_refs() -> list[str]:
    return [str(row.get("关联反馈", "")) for row in store.rows("improve_plan")]


class TestExamAnalysisHeadcountPending:
    """参考人数未齐时的挂起与审核拦截。"""

    def setup_method(self):
        store.rows("exam_analysis").clear()
        store.rows("improve_plan").clear()
        self.svc = ExamAnalysisService()

    def test_create_allows_missing_headcount(self):
        entry, missing = self.svc.create_entry({
            "考试名称": "E-37 期中考试",
            "任课教师": "周老师",
        })
        assert missing == []
        assert entry["参考人数"] == ""
        assert entry["人数状态"] == "暂缺"

    def test_approve_without_headcount_is_blocked(self):
        entry, _ = self.svc.create_entry({"考试名称": "E-37", "任课教师": "周老师"})
        result, msg = self.svc.run_action(entry["id"], "审核分析")
        assert result is None
        assert "参考人数尚未确定" in msg
        # 没有派任何方案
        assert store.rows("improve_plan") == []

    def test_hold_requires_reason(self):
        entry, _ = self.svc.create_entry({"考试名称": "E-37", "任课教师": "周老师"})
        result, msg = self.svc.run_action(entry["id"], "等待补录人数", {})
        assert result is None
        assert "必须说明原因" in msg

    def test_hold_with_reason_enters_waiting(self):
        entry, _ = self.svc.create_entry({"考试名称": "E-37", "任课教师": "周老师"})
        result, msg = self.svc.run_action(
            entry["id"], "等待补录人数", {"原因": "补考名单未到，参考人数未齐"}
        )
        assert result is not None
        assert result["status"] == STATUS_WAITING
        assert "补考名单未到" in msg
        assert store.find("exam_analysis", entry["id"])["等待原因"] == "补考名单未到，参考人数未齐"
        # 挂起期间不派方案
        assert store.rows("improve_plan") == []

    def test_waiting_cannot_be_approved_directly(self):
        entry, _ = self.svc.create_entry({"考试名称": "E-37", "任课教师": "周老师"})
        self.svc.run_action(entry["id"], "等待补录人数", {"原因": "补考名单未到"})
        result, msg = self.svc.run_action(entry["id"], "审核分析")
        assert result is None
        assert "不可审核" in msg


class TestExamAnalysisSupplement:
    """补录人数：中断重试、材料幂等、补审生成。"""

    def setup_method(self):
        store.rows("exam_analysis").clear()
        store.rows("improve_plan").clear()
        self.svc = ExamAnalysisService()
        self.entry, _ = self.svc.create_entry({"考试名称": "E-37", "任课教师": "周老师"})
        self.svc.run_action(self.entry["id"], "等待补录人数", {"原因": "补考名单未到"})

    def test_interrupted_supplement_can_retry(self):
        # 第一次补录缺少有效人数，视为补录中断：状态不变、可重试
        result, msg = self.svc.run_action(self.entry["id"], "补录人数", {"参考人数": ""})
        assert result is None
        assert "可重试" in msg
        assert store.find("exam_analysis", self.entry["id"])["status"] == STATUS_WAITING

        # 重试原审核（同一份人数材料）成功
        result, msg = self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "24", "补录材料": "E37-名册-01"},
        )
        assert result is not None
        assert result["status"] == "待审核"
        assert result["参考人数"] == "24"
        assert "补审" in msg

    def test_same_material_only_one_valid_supplement(self):
        self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "24", "补录材料": "E37-名册-01"},
        )
        # 模拟二次报送入口（如经办人误操作后重新进入补录）
        row = store.find("exam_analysis", self.entry["id"])
        row["status"] = STATUS_WAITING

        # 同一份人数材料再次报送（即使数字不同）：幂等拦截，保留首次有效补审
        result, msg = self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "25", "补录材料": "E37-名册-01"},
        )
        assert result is not None
        assert result["参考人数"] == "24"
        assert "不再生成新的补审" in msg
        # 恢复到原有效补审对应的待审核状态，审核人可直接续办
        assert result["status"] == "待审核"
        valid_batches = [b for b in result["补录批次"] if b["状态"] == "有效"]
        assert len(valid_batches) == 1
        assert valid_batches[0]["参考人数"] == 24

    def test_different_materials_produce_separate_batches(self):
        self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "24", "补录材料": "E37-名册-01"},
        )
        row = store.find("exam_analysis", self.entry["id"])
        row["status"] = STATUS_WAITING
        result, _ = self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "25", "补录材料": "E37-名册-02"},
        )
        assert result["参考人数"] == "25"
        assert len(result["补录批次"]) == 2

    def test_supplement_then_approve_with_difficulty_creates_plan_once(self):
        self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "24", "补录材料": "E37-名册-01"},
        )
        row = store.find("exam_analysis", self.entry["id"])
        row["难度系数"] = "0.72"
        result, msg = self.svc.run_action(self.entry["id"], "审核分析")
        assert result["status"] == "审核通过"
        assert "已生成改进方案待办" in msg
        plans = [r for r in _plan_refs() if f"exam:{self.entry['id']}" in r]
        assert len(plans) == 1

        # 已审核的记录不能重复审核，方案也不会重复派
        again, again_msg = self.svc.run_action(self.entry["id"], "审核分析")
        assert again is None
        assert "不可审核" in again_msg
        assert len([r for r in _plan_refs() if f"exam:{self.entry['id']}" in r]) == 1


class TestExamAnalysisWithdrawConflict:
    """E-37 冲突：统计员补录与负责人撤回同时发生。"""

    def setup_method(self):
        store.rows("exam_analysis").clear()
        store.rows("improve_plan").clear()
        self.svc = ExamAnalysisService()
        self.entry, _ = self.svc.create_entry({"考试名称": "E-37", "任课教师": "周老师"})
        self.svc.run_action(self.entry["id"], "等待补录人数", {"原因": "补考名单未到"})

    def test_supplement_after_withdraw_conflicts_and_requires_reopen(self):
        # 负责人先撤回旧分析
        withdrawn, wmsg = self.svc.run_action(self.entry["id"], "撤回分析")
        assert withdrawn["status"] == STATUS_WITHDRAWN
        assert "重开" in wmsg

        # 统计员同一时间报来 24 人：补录请求与撤回冲突
        result, msg = self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "24", "补录材料": "E37-名册-01"},
        )
        assert result is None
        assert "冲突" in msg
        assert "重开分析" in msg
        # 冲突期间没有任何方案待办
        assert store.rows("improve_plan") == []

        # 撤回态不能直接审核提交
        blocked, bmsg = self.svc.run_action(self.entry["id"], "审核分析")
        assert blocked is None
        assert "不可审核" in bmsg

    def test_reopen_allows_supplement_then_approval(self):
        self.svc.run_action(self.entry["id"], "撤回分析")
        # 重开后审核人能确认：尚无有效补审，分析回到等待补录，需重新补录后才能提交
        reopened, rmsg = self.svc.run_action(self.entry["id"], "重开分析")
        assert reopened["status"] == STATUS_WAITING
        assert "尚无有效补审" in rmsg

        result, _ = self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "24", "补录材料": "E37-名册-01"},
        )
        assert result["status"] == "待审核"
        assert result["参考人数"] == "24"

        approved, _ = self.svc.run_action(self.entry["id"], "审核分析")
        assert approved["status"] == "审核通过"

    def test_reopen_with_confirmed_headcount_goes_back_to_review(self):
        """撤回发生在人数已补录之后时，重开应直接回到待审核。"""
        self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "24", "补录材料": "E37-名册-01"},
        )
        self.svc.run_action(self.entry["id"], "撤回分析")
        reopened, msg = self.svc.run_action(self.entry["id"], "重开分析")
        assert reopened["status"] == "待审核"
        assert "已有有效补审" in msg
        approved, _ = self.svc.run_action(self.entry["id"], "审核分析")
        assert approved["status"] == "审核通过"

    def test_reopen_only_allowed_from_withdrawn(self):
        result, msg = self.svc.run_action(self.entry["id"], "重开分析")
        assert result is None
        assert "无需重开" in msg

    def test_withdraw_then_supplement_conflict_retry_same_material_stays_single(self):
        """冲突后重开，再用同一份材料补录：全程只产生一次有效补审。"""
        self.svc.run_action(self.entry["id"], "撤回分析")
        # 冲突的补录不写入批次
        conflict, _ = self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "24", "补录材料": "E37-名册-01"},
        )
        assert conflict is None
        row = store.find("exam_analysis", self.entry["id"])
        assert row["补录批次"] == []

        self.svc.run_action(self.entry["id"], "重开分析")
        ok, _ = self.svc.run_action(
            self.entry["id"], "补录人数",
            {"参考人数": "24", "补录材料": "E37-名册-01"},
        )
        assert ok is not None
        assert len(ok["补录批次"]) == 1
        assert ok["补录批次"][0]["参考人数"] == 24


class TestExamAnalysisZeroHeadcount:
    """人数确认为零的场次：结案且不派方案。"""

    def setup_method(self):
        store.rows("exam_analysis").clear()
        store.rows("improve_plan").clear()
        self.svc = ExamAnalysisService()

    def test_zero_headcount_at_approval_closes_without_plan(self):
        entry, _ = self.svc.create_entry({
            "考试名称": "停考场次",
            "任课教师": "吴老师",
            "参考人数": "0",
            "难度系数": "0.9",
        })
        result, msg = self.svc.run_action(entry["id"], "审核分析")
        assert result["status"] == STATUS_CLOSED
        assert result["pending"] is False
        assert "不派改进方案" in msg
        assert store.rows("improve_plan") == []

    def test_zero_headcount_via_supplement_closes_without_plan(self):
        entry, _ = self.svc.create_entry({"考试名称": "停考场次", "任课教师": "吴老师"})
        self.svc.run_action(entry["id"], "等待补录人数", {"原因": "考场合并，人数待核"})
        result, msg = self.svc.run_action(
            entry["id"], "补录人数", {"参考人数": "0", "补录材料": "M-0"}
        )
        assert result["status"] == STATUS_CLOSED
        assert "不派改进方案" in msg
        assert store.rows("improve_plan") == []

        # 结案后不能再审核或补录
        again, _ = self.svc.run_action(entry["id"], "审核分析")
        assert again is None
        supplement, _ = self.svc.run_action(entry["id"], "补录人数", {"参考人数": "1"})
        assert supplement is None

    def test_closed_entry_can_be_archived(self):
        entry, _ = self.svc.create_entry({
            "考试名称": "停考场次", "任课教师": "吴老师", "参考人数": "0"
        })
        self.svc.run_action(entry["id"], "审核分析")
        archived, _ = self.svc.run_action(entry["id"], "存档分析")
        assert archived["status"] == "已存档"


class TestExamAnalysisNormalFlowUnaffected:
    """有人数的正常分析与其他考试不受续做流程影响。"""

    def setup_method(self):
        store.rows("exam_analysis").clear()
        store.rows("improve_plan").clear()
        self.svc = ExamAnalysisService()

    def test_normal_high_difficulty_still_creates_plan(self):
        entry, _ = self.svc.create_entry({
            "考试名称": "期末数据结构",
            "任课教师": "郑老师",
            "参考人数": "120",
            "难度系数": "0.72",
        })
        result, _ = self.svc.run_action(entry["id"], "审核分析")
        assert result["status"] == "审核通过"
        plans = [r for r in store.rows("improve_plan") if f"exam:{entry['id']}" in str(r.get("关联反馈"))]
        assert len(plans) == 1
        assert plans[0]["status"] == "待审核" and plans[0]["pending"] is True

    def test_normal_low_difficulty_no_plan(self):
        entry, _ = self.svc.create_entry({
            "考试名称": "平时测验",
            "任课教师": "郑老师",
            "参考人数": "40",
            "难度系数": "0.3",
        })
        result, _ = self.svc.run_action(entry["id"], "审核分析")
        assert result["status"] == "审核通过"
        assert store.rows("improve_plan") == []

    def test_other_exam_remains_reviewable_while_one_waits(self):
        # 甲班 E-37 人数未齐挂起
        waiting, _ = self.svc.create_entry({"考试名称": "E-37 甲班", "任课教师": "周老师"})
        self.svc.run_action(waiting["id"], "等待补录人数", {"原因": "补考名单未到"})

        # 另一班人数已确认，分析正常审核、正常派单
        other, _ = self.svc.create_entry({
            "考试名称": "E-38 乙班",
            "任课教师": "林老师",
            "参考人数": "30",
            "难度系数": "0.65",
        })
        approved, _ = self.svc.run_action(other["id"], "审核分析")
        assert approved["status"] == "审核通过"
        plans = [r for r in store.rows("improve_plan") if f"exam:{other['id']}" in str(r.get("关联反馈"))]
        assert len(plans) == 1
        # 挂起的那场仍原样等待，没有被误派方案
        assert store.find("exam_analysis", waiting["id"])["status"] == STATUS_WAITING
        assert not any(f"exam:{waiting['id']}" in str(r.get("关联反馈")) for r in store.rows("improve_plan"))

    def test_previously_approved_exam_keeps_original_numbers_and_suggestion(self):
        """早先已审核的其他考试按当时人数和建议保留，不被后续补录影响。"""
        early, _ = self.svc.create_entry({
            "考试名称": "历史考试",
            "任课教师": "郑老师",
            "参考人数": "50",
            "难度系数": "0.7",
        })
        self.svc.run_action(early["id"], "审核分析")
        early_row = store.find("exam_analysis", early["id"])
        early_plan = next(
            r for r in store.rows("improve_plan")
            if f"exam:{early['id']}" in str(r.get("关联反馈"))
        )

        # 之后另一场考试补录、改人数，均不影响早先记录
        later, _ = self.svc.create_entry({"考试名称": "新考试", "任课教师": "周老师"})
        self.svc.run_action(later["id"], "等待补录人数", {"原因": "名单晚到"})
        self.svc.run_action(later["id"], "补录人数", {"参考人数": "24", "补录材料": "M-1"})
        self.svc.run_action(later["id"], "审核分析")

        assert store.find("exam_analysis", early["id"])["参考人数"] == "50"
        assert early_row["status"] == "审核通过"
        assert early_plan["改进措施"].startswith("当前难度系数0.7")
