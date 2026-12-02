"""fwstack 离线工具的单元测试：python3 -m unittest discover -s tests。"""
import json
import os
import tempfile
import unittest

from fwstack.analyzer import analyze
from fwstack.deliver import build_config, load_config, save_config, verify_fingerprints
from fwstack.handover import (
    AlarmLedger,
    AlarmReceipt,
    CourseSession,
    DeskQualification,
    DutyPerson,
    HandoverError,
    RestartVoucher,
    ReviewManager,
    receipts_from_replay,
    run_scenario,
    load_scenario,
)
from fwstack.interpreter import ReplayError, replay
from fwstack.model import ISOLATED, SHARED
from fwstack.parser import ParseError, parse_board_file, parse_program_file

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROG = os.path.join(ROOT, "examples/programs/sampler.fw")
PROG_LATE = os.path.join(ROOT, "examples/programs/sampler_late.fw")
PROG_WIDE = os.path.join(ROOT, "examples/programs/sampler_wide.fw")
BOARDS = os.path.join(ROOT, "examples/boards/boards.fwboard")


def board(name):
    return parse_board_file(BOARDS, name)


class ParserTests(unittest.TestCase):
    def test_parses_program_and_board(self):
        prog = parse_program_file(PROG)
        self.assertEqual(set(prog.modes), {"SAMPLE", "CALIB"})
        self.assertEqual(set(prog.isrs), {"high", "low"})
        nano = board("NANO")
        self.assertEqual(nano.ram_total, 1024)
        self.assertEqual([(s, z) for s, z in nano.free_gaps()], [(0, 896)])

    def test_reserved_fragments(self):
        nano_p = board("NANO_P")
        self.assertEqual(nano_p.free_gaps(), [(0, 704), (784, 112)])

    def test_rejects_call_to_handler(self):
        bad = """
        program p {
          mode A entry e;
          irq high handler h arrivals 1 per_period;
          irq low handler l arrivals 1 per_period;
          func e(frame 10 bytes, work 1 us) { call h; }
          func h(frame 10 bytes, work 1 us) {}
          func l(frame 10 bytes, work 1 us) {}
        }"""
        with self.assertRaises(ParseError):
            from fwstack.parser import parse_program_text
            parse_program_text(bad)

    def test_rejects_overlapping_reserves(self):
        bad = """
        board B {
          ram 100 bytes;
          reserve a [10, 30);
          reserve b [20, 40);
          period 100 us;
          deadline high 10 us;
          deadline low 20 us;
        }"""
        from fwstack.parser import parse_boards_text
        with self.assertRaises(ParseError):
            parse_boards_text(bad)


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.prog = parse_program_file(PROG)
        self.nano = board("NANO")

    def test_baseline_numbers(self):
        r = analyze(self.prog, self.nano)
        self.assertTrue(r.ok, r.gaps)
        self.assertEqual(r.mode_reports["SAMPLE"].fg_peak, 344)
        self.assertEqual(r.level_reports["high"].worst_response, 1150)
        self.assertEqual(r.level_reports["low"].worst_response, 1950)
        # 高打断低的嵌套中断栈峰值
        self.assertEqual(r.level_reports["low"].nested_peak, 420)
        # 共享栈：最深前台帧 + 嵌套中断链
        self.assertEqual(r.plans[SHARED].peak, 704)
        # 隔离栈：前台峰值 + 中断栈峰值
        self.assertEqual(r.plans[ISOLATED].peak, 352 + 420)
        self.assertTrue(r.plans[SHARED].fits)
        self.assertTrue(r.plans[ISOLATED].fits)

    def test_late_variant_breaks_high_deadline(self):
        r = analyze(parse_program_file(PROG_LATE), self.nano)
        self.assertFalse(r.ok)
        self.assertTrue(any("响应违约" in g and "high" in g for g in r.gaps))
        self.assertEqual(r.level_reports["high"].worst_response, 1640)

    def test_wide_variant_has_shortest_closed_window(self):
        r_base = analyze(self.prog, self.nano)
        r_wide = analyze(parse_program_file(PROG_WIDE), self.nano)
        self.assertLess(r_wide.level_reports["high"].max_closed,
                        r_base.level_reports["high"].max_closed)
        self.assertEqual(r_wide.level_reports["high"].worst_response, 560)

    def test_fragmentation_blocks_isolated_but_not_shared(self):
        r = analyze(self.prog, board("NANO_P"))
        self.assertTrue(r.plans[SHARED].fits)
        self.assertFalse(r.plans[ISOLATED].fits)
        self.assertTrue(any("碎片" in g for g in r.plans[ISOLATED].gaps))

    def test_pure_fragmentation_despite_sufficient_total(self):
        # NANO_F：空闲总量 800B > 隔离栈 772B，但每块仅 400B，两种接法都失败
        r = analyze(self.prog, board("NANO_F"))
        self.assertEqual(sum(s for _, s in board("NANO_F").free_gaps()), 800)
        self.assertFalse(r.plans[SHARED].fits)
        self.assertFalse(r.plans[ISOLATED].fits)
        for plan in r.plans.values():
            self.assertTrue(all("碎片" in g for g in plan.gaps))

    def test_tight_deadline_board(self):
        r = analyze(parse_program_file(PROG_WIDE), board("MID"))
        self.assertTrue(r.ok, r.gaps)
        r2 = analyze(self.prog, board("MID"))
        self.assertFalse(r2.ok)  # 基线版 W=950，high 响应 1150 > 600


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.prog = parse_program_file(PROG)
        self.board = board("NANO")
        self.result = analyze(self.prog, self.board)

    def test_build_and_replay_shared(self):
        cfg = build_config(self.result, SHARED)
        path = os.path.join(self.tmp, "cfg.json")
        save_config(cfg, path)
        loaded = load_config(path)
        self.assertEqual(verify_fingerprints(loaded, ROOT), [])
        # low 在 sensor_read 调用树内进入，high 再在 low 的 lo_window 内
        # 嵌套（high 启动早于 low 完成即证明嵌套）。实测峰值不得超过静态
        # 分析给出的 704B 安全上界。
        events = [
            {"at": 1000, "level": "low"},
            {"at": 1500, "level": "high"},
            {"at": 1900, "level": "high"},
        ]
        rep = replay(loaded, events, mode="SAMPLE", base_dir=ROOT)
        self.assertTrue(rep.ok, rep.violations)
        self.assertEqual(rep.stack_model, SHARED)
        self.assertLessEqual(rep.peak_bytes, loaded["guarantees"]["shared_peak_bytes"])
        self.assertEqual(loaded["guarantees"]["shared_peak_bytes"], 704)
        self.assertGreater(rep.peak_bytes,
                           loaded["guarantees"]["foreground_peak_bytes"])
        served = [r for r in rep.records if r.state == "served"]
        self.assertEqual(len(served), 3)
        # 高优先级在低级处理期间启动并先于低级完成 -> 嵌套返回
        hi = next(r for r in rep.records if r.level == "high" and r.arrival == 1500)
        lo = rep.records[0]
        self.assertGreater(hi.started, lo.started)
        self.assertLess(hi.finished, lo.finished)
    def test_isolated_capacity_accounting(self):
        cfg = build_config(self.result, ISOLATED)
        events = [{"at": 1000, "level": "low"}, {"at": 1100, "level": "high"}]
        rep = replay(cfg, events, mode="SAMPLE", base_dir=ROOT)
        self.assertTrue(rep.ok, rep.violations)
        # 隔离栈：任一侧物理深度都不超过中断栈 420B
        self.assertLessEqual(rep.peak_bytes, 420)

    def test_replay_rejects_over_bound_event_list(self):
        cfg = build_config(self.result, SHARED)
        events = [{"at": i * 100, "level": "high"} for i in range(3)]
        with self.assertRaises(ReplayError):
            replay(cfg, events, base_dir=ROOT)

    def test_fingerprint_fails_after_program_change(self):
        cfg = build_config(self.result, SHARED)
        # 把交付配置指向“仅移动开放点”的变体，指纹必须失配
        cfg["program"]["path"] = os.path.relpath(PROG_LATE, ROOT)
        problems = verify_fingerprints(cfg, ROOT)
        self.assertEqual(len(problems), 1)
        self.assertIn("指纹失配", problems[0])
        with self.assertRaises(ReplayError):
            replay(cfg, [{"at": 100, "level": "high"}], base_dir=ROOT)

    def test_cannot_deliver_unfit_model(self):
        r = analyze(self.prog, board("NANO_P"))
        with self.assertRaises(ValueError):
            build_config(r, ISOLATED)


class ReplaySemanticsTests(unittest.TestCase):
    def setUp(self):
        self.cfg = build_config(
            analyze(parse_program_file(PROG), board("NANO")), SHARED
        )

    def test_deferred_event_waits_for_open_region(self):
        # 事件在封闭区间（setup 阶段）到达，必须推迟到 sample_window 才启动
        events = [{"at": 100, "level": "high"}]
        rep = replay(self.cfg, events, mode="SAMPLE", base_dir=ROOT)
        self.assertTrue(rep.ok, rep.violations)
        rec = rep.records[0]
        # 封闭区间 950us 后才进入开放区间
        self.assertGreaterEqual(rec.started, 950)
        self.assertEqual(rec.latency, rec.started - rec.arrival)

    def test_deadline_violation_reported(self):
        # 构造一块能装下、但 high 最晚响应卡到 500us 的临时板卡：
        # 静态分析仍达标（最坏响应 560 不达标，故改用 600 交付），
        # 再把配置中的 deadline 收紧到 500，回放必须报告违约。
        wide = parse_program_file(PROG_WIDE)
        tight = board("MID")                      # high deadline 600，最坏 560 达标
        cfg = build_config(analyze(wide, tight), SHARED)
        cfg["guarantees"]["deadline_us"]["high"] = 500
        events = [{"at": 100, "level": "high"}]
        rep = replay(cfg, events, mode="SAMPLE", base_dir=ROOT)
        self.assertFalse(rep.ok)
        self.assertTrue(any("超过最晚响应" in v for v in rep.violations))


HANDOVER = os.path.join(ROOT, "examples/handover")


def _cfg():
    return build_config(analyze(parse_program_file(PROG), board("NANO")), SHARED)


def _scenario(name):
    return load_scenario(os.path.join(HANDOVER, name))


class HandoverReceiptTests(unittest.TestCase):
    """回执只取真实完成：排队/预览不算完成。"""

    def test_only_served_events_become_receipts(self):
        cfg = _cfg()
        # 三个 high：承诺上界只允许 2，改用 2 个并额外构造一个排队事件更直接。
        course = CourseSession("devA", "s", "high")
        rep = replay(cfg, [{"at": 1000, "level": "high"},
                           {"at": 1200, "level": "high"}],
                     mode="SAMPLE", base_dir=ROOT)
        receipts = receipts_from_replay(course, rep)
        self.assertEqual(len(receipts), 2)
        for r in receipts:
            self.assertTrue(r.completed)
            self.assertEqual(r.occurred_at, r.finished_at)

    def test_incomplete_and_preview_are_rejected(self):
        mgr = ReviewManager(
            persons={"a": DutyPerson("a", "rev", frozenset({"r1"}), ((0, 9000),))},
            review_windows={0: (0, 9000)}, vacancies={"rev": 1})
        led = AlarmLedger(CourseSession("devB", "s", "high"), mgr, [])
        self.assertIsNone(led.add_receipt(AlarmReceipt("devB", "s", 0, "high", None, None, 900)))
        self.assertIsNone(led.add_receipt(
            AlarmReceipt("devB", "s", 1, "high", 100, 200, 200, preview=True)))
        self.assertEqual(led.cases, [])
        kinds = [e["kind"] for e in led.history()]
        self.assertEqual(kinds.count("reject_incomplete"), 2)


class HandoverRoundTests(unittest.TestCase):
    """按原回放的真实完成历史判断重寄 / 实质另开。"""

    def test_same_round_is_resend_one_case(self):
        led = run_scenario(_scenario("same_round_resend.json"), _cfg(), base_dir=ROOT)
        self.assertEqual(len(led.cases), 1)
        self.assertEqual(led.cases[0].root_seq, 0)
        self.assertEqual(led.classify(0, 1), "resend")
        # 重投首轮原事件回条：找回原案，不新占岗位
        self.assertEqual(led.case_for_receipt(0), led.cases[0].case_id)
        self.assertEqual(len(led.cases), 1)

    def test_voucher_after_second_completion_makes_two_rounds(self):
        led = run_scenario(_scenario("separate_round_two_cases.json"), _cfg(), base_dir=ROOT)
        self.assertEqual(len(led.cases), 2)
        self.assertEqual([c.root_seq for c in led.cases], [0, 1])
        self.assertEqual(led.classify(0, 1), "separate_round")
        self.assertEqual(led.cases[0].assignee, "alice")
        self.assertEqual(led.cases[1].assignee, "bob")

    def test_resubmitting_original_does_not_occupy_new_seat(self):
        cfg = _cfg()
        led = run_scenario(_scenario("separate_round_two_cases.json"), cfg, base_dir=ROOT)
        before = dict(led.manager.vacancies)
        original = led.receipts[("devA", "t-2024-06", 0)]
        case_id = led.report(original)
        self.assertEqual(case_id, "case-devA-t-2024-06-r0")
        self.assertEqual(len(led.cases), 2)
        self.assertEqual(led.manager.vacancies, before)
        self.assertTrue(any(e["kind"] == "resubmit_original" for e in led.history()))


class HandoverDutyTests(unittest.TestCase):
    """当班、时间窗、空档与空班证据。"""

    def test_second_shift_without_qualified_person_opens_no_second_case(self):
        led = run_scenario(_scenario("second_shift_empty.json"), _cfg(), base_dir=ROOT)
        self.assertEqual(len(led.cases), 1)
        self.assertEqual(led.cases[0].root_seq, 0)
        self.assertEqual(len(led.waits), 1)
        wait = led.waits[0]
        self.assertEqual(wait.epoch, 1)
        self.assertTrue(wait.empty_shift)
        evidence = led.empty_shift_evidence()
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["epoch"], 1)
        self.assertEqual(evidence[0]["window"], (1700, 5000))

    def test_same_position_limit_waits_not_merges(self):
        # 只有一个岗位一个空位：第二轮因无空档候办，绝不与第一案合并。
        mgr = ReviewManager(
            persons={
                "a": DutyPerson("a", "rev", frozenset({"r1"}), ((0, 9000),)),
                "b": DutyPerson("b", "rev", frozenset({"r1"}), ((0, 9000),)),
            },
            review_windows={0: (0, 9000), 1: (0, 9000)},
            recognized_kinds=frozenset({"high"}),
            vacancies={"rev": 1},
        )
        led = AlarmLedger(CourseSession("devA", "s", "high"), mgr,
                          [RestartVoucher("rv1", "devA", "s", 1600)])
        r0 = AlarmReceipt("devA", "s", 0, "high", 1000, 1400, 1400)
        r1 = AlarmReceipt("devA", "s", 1, "high", 2000, 2400, 2400)
        led.add_receipt(r0)
        led.use_true_history([r0, r1])
        led.settle()
        led.add_receipt(r1)
        led.settle()
        self.assertEqual(len(led.cases), 1)
        self.assertEqual(len(led.waits), 1)
        self.assertFalse(led.waits[0].empty_shift)
        self.assertIn("同岗位受限", led.waits[0].reason)

    def test_open_second_desk_requires_qualification_and_vacancy(self):
        mgr = ReviewManager(
            persons={
                "lead": DutyPerson("lead", "desk", frozenset({"lead"}), ((0, 9000),)),
                "plain": DutyPerson("plain", "desk", frozenset(), ((0, 9000),)),
            },
            vacancies={"desk": 1},
            desk_qualification=DeskQualification("desk", "lead"),
        )
        with self.assertRaises(HandoverError):
            mgr.open_review_desk("plain")
        self.assertIn("开启复核席", mgr.open_review_desk("lead"))
        with self.assertRaises(HandoverError):
            mgr.open_review_desk("lead")     # 已无空档


class HandoverCorrectionTests(unittest.TestCase):
    """旧回执补报按发生时刻入账；未开单订正、已派案只订正不占岗。"""

    def test_late_receipt_corrects_unopened_wait(self):
        # 当班只覆盖后半段，覆盖不了整窗 -> 空班，只形成候办，不开单。
        mgr = ReviewManager(
            persons={"a": DutyPerson("a", "rev", frozenset({"r1"}), ((3000, 4000),))},
            review_windows={0: (0, 4000)}, vacancies={"rev": 1})
        led = AlarmLedger(CourseSession("devA", "s", "high"), mgr, [])
        later = AlarmReceipt("devA", "s", 1, "high", 2000, 2100, 2100)
        led.add_receipt(later)
        led.use_true_history([later])
        led.settle()
        self.assertEqual(len(led.waits), 1)
        self.assertEqual(led.waits[0].root_seq, 1)
        # 更早完成的旧回执晚报：按发生时刻 1500 入账，订正尚未开出的候办
        older = AlarmReceipt("devA", "s", 0, "high", 1400, 1500, 9000)
        led.add_receipt(older)
        led.settle()
        self.assertEqual(len(led.cases), 0)
        self.assertEqual(led.waits[0].root_seq, 0)
        self.assertTrue(any(a["kind"] == "late_root_correction"
                            for a in led.waits[0].audit))

    def test_late_receipt_corrects_dispatched_case_without_new_seat(self):
        mgr = ReviewManager(
            persons={
                "a": DutyPerson("a", "rev", frozenset({"r1"}), ((0, 9000),)),
                "b": DutyPerson("b", "rev", frozenset({"r1"}), ((0, 9000),)),
            },
            review_windows={0: (0, 9000)}, vacancies={"rev": 2})
        led = AlarmLedger(CourseSession("devA", "s", "high"), mgr, [])
        first = AlarmReceipt("devA", "s", 1, "high", 2000, 2100, 2100)
        led.add_receipt(first)
        led.use_true_history([first])
        led.settle()
        self.assertEqual(len(led.cases), 1)
        case_id = led.cases[0].case_id
        vac_before = dict(mgr.vacancies)
        older = AlarmReceipt("devA", "s", 0, "high", 1400, 1500, 9000)
        led.add_receipt(older)
        led.settle()
        self.assertEqual(len(led.cases), 1)              # 不另占岗
        self.assertEqual(led.cases[0].case_id, case_id)  # 保留原案
        self.assertEqual(led.cases[0].assignee, "a")     # 保留原责任人
        self.assertEqual(led.cases[0].corrected_root_seq, 0)
        self.assertEqual(mgr.vacancies, vac_before)
        self.assertEqual(led.case_for_receipt(0), case_id)


class HandoverReservationTests(unittest.TestCase):
    """根回执迟到可提前预留；收齐真实根回执并核完轮次才转正。"""

    def test_late_root_promotes_provisional_certificate(self):
        led = run_scenario(_scenario("late_root_reservation.json"), _cfg(), base_dir=ROOT)
        self.assertEqual(len(led.cases), 2)
        self.assertEqual(led.cases[1].assignee, "bob")
        resv = led.reservations[0]
        self.assertEqual(resv.status, "promoted")
        self.assertEqual(resv.promoted_case_id, led.cases[1].case_id)

    def test_provisional_holds_until_true_root_arrives(self):
        mgr = ReviewManager(
            persons={"a": DutyPerson("a", "rev", frozenset({"r1"}), ((0, 9000),)),
                     "b": DutyPerson("b", "rev", frozenset({"r1"}), ((0, 9000),))},
            review_windows={0: (0, 9000), 1: (0, 9000)},
            recognized_kinds=frozenset({"high"}), vacancies={"rev": 2})
        led = AlarmLedger(CourseSession("devA", "s", "high"), mgr,
                          [RestartVoucher("rv1", "devA", "s", 1600)])
        root0 = AlarmReceipt("devA", "s", 0, "high", 1000, 1400, 1400)
        root1 = AlarmReceipt("devA", "s", 5, "high", 2000, 2400, 2400)
        led.use_true_history([root0, root1])
        led.reserve(1, "b", 1700)
        led.add_receipt(root0)
        led.settle()
        self.assertEqual(led.reservations[0].status, "provisional")  # 未收到真实根
        self.assertEqual(len(led.cases), 1)                          # 第 0 轮正常开单
        led.add_receipt(root1)
        led.settle()
        self.assertEqual(led.reservations[0].status, "promoted")
        self.assertEqual(len(led.cases), 2)

    def test_reservation_for_nonexistent_round_is_revoked(self):
        mgr = ReviewManager(
            persons={"a": DutyPerson("a", "rev", frozenset({"r1"}), ((0, 9000),))},
            review_windows={0: (0, 9000), 1: (0, 9000)},
            recognized_kinds=frozenset({"high"}), vacancies={"rev": 1})
        led = AlarmLedger(CourseSession("devA", "s", "high"), mgr,
                          [RestartVoucher("rv1", "devA", "s", 1600)])
        led.use_true_history([])                # 真实历史里没有第 1 轮
        led.reserve(1, "a", 1700)
        self.assertEqual(mgr.vacancy("rev"), 0)  # 暂配证先占座
        led.add_receipt(AlarmReceipt("devA", "s", 0, "high", 1000, 1400, 1400))
        led.settle()
        self.assertEqual(led.reservations[0].status, "revoked")
        self.assertFalse(led.reservations[0].holds_seat)

    def test_late_old_alarm_fixture_corrects_wait(self):
        led = run_scenario(_scenario("late_old_alarm_correction.json"), _cfg(), base_dir=ROOT)
        # 只形成候办，不开单；旧告警按发生时刻订正候办根。
        self.assertEqual(len(led.cases), 0)
        self.assertEqual(len(led.waits), 1)
        self.assertEqual(led.waits[0].root_seq, 0)
        self.assertTrue(any(a["kind"] == "late_root_correction"
                            for a in led.waits[0].audit))
        self.assertEqual(led.round_roots()[0].seq, 0)

    def test_provisional_never_promoted_fixture(self):
        led = run_scenario(_scenario("provisional_never_promoted.json"), _cfg(), base_dir=ROOT)
        self.assertEqual(len(led.cases), 1)                  # 只有第 0 轮开单
        resv = led.reservations[0]
        self.assertEqual(resv.status, "provisional")         # 一直未转正
        self.assertIsNone(resv.promoted_case_id)
        self.assertTrue(resv.holds_seat)                     # 该轮真实发生，不撤占


if __name__ == "__main__":
    unittest.main()
