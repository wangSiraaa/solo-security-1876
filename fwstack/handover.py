'''告警交班簿：把离线板机回放器的真实完成历史接成回执、根告警与复核派单。

全部依据教学事件与课程定义，只用标准库，不联网。

核心约定
========

* **真实完成才出回执**：解释器回放里只有 ``state == served`` 且 ``started`` /
  ``finished`` 都齐全的事件才生成回执。``queued``（排队中断）与预览
  （``preview``）一律不算完成，也不参与根告警判定。
* **发生时刻入账**：回执带 ``reported_at``（补报时刻），但排序、分轮、选根
  全部用 ``occurred_at``（该次真实完成时刻）。旧回执晚报不会改变它落在哪一轮。
* **根告警**：同一 (设备, 场次) 的同一轮里，按 ``occurred_at`` 最早的第一个
  有效回执是根告警；同轮其余回执都是重寄（re-send）。
* **重新开始凭联**：课程认可的 ``RestartVoucher`` 在 ``effective_at`` 生效后，
  才允许出现下一轮根告警。凭联之前的完成仍归上一轮。
* **派单**：仅当复核经理持有该当班人、该轮复核时间窗、本班认可该告警种类、
  岗位确有实际空档、且该具名人此前未派过时，才真实开一单。
* **同岗受限**：后一轮可进入候办（wait），但绝不与已开案合并。
* **补正**：更迟到的旧告警若落在同轮且该轮尚未开单，就订正尚未开出的候办；
  已派出去的案只按同轮资料追加订正，保留原责任人与审计线索，不再占新岗。

本模块实现的是“场次核账席先按真实完成历史判根，再给具名复核经办人直接开案”
这一法，并按需支持“根回执迟到时经理提前预留暂配证、收齐根回执并核完轮次后
转正”。分配券错过实际轮次时，撤销它占用的空座。
'''
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from .model import HIGH

# 回放记录的状态（供对照，不作为回执字段）
SERVED = 'served'
QUEUED = 'queued'
DEFERRED = 'deferred_overflow'


class HandoverError(Exception):
    '''交班簿使用错误（配置自相矛盾或操作不合法）。'''


# ---------------------------------------------------------------------------
# 课程、凭联、当班人与复核经理
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CourseSession:
    '''一段教学场次：设备 + 场次 + 产生告警回执的任务等级。'''
    device: str
    session: str
    level: str = HIGH


@dataclass(frozen=True)
class RestartVoucher:
    '''课程认可的重新开始凭联；生效之后才允许形成另一轮根告警。'''
    voucher_id: str
    device: str
    session: str
    effective_at: int
    approved: bool = True


@dataclass(frozen=True)
class DutyPerson:
    '''具名复核经办人：岗位、资格、当班时间窗。'''
    name: str
    position: str
    certs: frozenset[str] = frozenset()
    shifts: tuple[tuple[int, int], ...] = ()

    def on_duty(self, start: int, end: int) -> bool:
        '''是否有一段当班完整覆盖 [start, end]。'''
        return any(s <= start and end <= e for s, e in self.shifts)


@dataclass(frozen=True)
class DeskQualification:
    '''经理另定的开席资格：须占该岗位且持有所需资格。'''
    position: str
    required_cert: str


@dataclass
class ReviewManager:
    '''复核经理持有的整套派单依据。

    * ``persons``：当班人（具名、岗位、资格、当班窗）；
    * ``review_windows``：每轮复核时间窗，键可为轮次；
    * ``recognized_kinds``：本班认可的告警种类；
    * ``vacancies``：现在还空的岗位（岗位 -> 空位数）；
    * ``desk_qualification``：另开一个复核席所需的资格。
    '''
    persons: dict[str, DutyPerson] = field(default_factory=dict)
    review_windows: dict[object, tuple[int, int]] = field(default_factory=dict)
    recognized_kinds: frozenset[str] = frozenset({HIGH})
    vacancies: dict[str, int] = field(default_factory=dict)
    desk_qualification: DeskQualification | None = None
    auto_open_desks: bool = True
    open_desks: dict[str, int] = field(default_factory=dict)

    def empty_positions(self) -> set[str]:
        '''现在还空的岗位。'''
        return {pos for pos, n in self.vacancies.items() if n > 0}

    def review_window(self, device: str, session: str, epoch: int):
        for key in ((device, session, epoch), epoch):
            if key in self.review_windows:
                return self.review_windows[key]
        return None

    def vacancy(self, position: str) -> int:
        return self.vacancies.get(position, 0)

    def open_review_desk(self, person_name: str) -> str:
        '''遵照经理另定的资格及实际空档开启另一个复核席。

        必须同时满足：具名人在册、岗位与资格符合 ``desk_qualification``、
        该岗位当前确有实际空位。否则拒绝开席。
        '''
        person = self.persons.get(person_name)
        if person is None:
            raise HandoverError(f'开席失败：没有具名人 {person_name!r}')
        q = self.desk_qualification
        if q is None:
            raise HandoverError('开席失败：经理未另定开席资格')
        if person.position != q.position:
            raise HandoverError(
                f'开席失败：{person_name} 岗位 {person.position!r} 不是开席岗位 {q.position!r}'
            )
        if q.required_cert not in person.certs:
            raise HandoverError(
                f'开席失败：{person_name} 缺开席资格 {q.required_cert!r}'
            )
        if self.vacancy(person.position) <= 0:
            raise HandoverError(
                f'开席失败：岗位 {person.position!r} 没有实际空档'
            )
        self.vacancies[person.position] = self.vacancy(person.position) - 1
        self.open_desks[person.position] = self.open_desks.get(person.position, 0) + 1
        return f'已在岗位 {person.position!r} 为 {person_name} 开启复核席'


# ---------------------------------------------------------------------------
# 回执与台账对象
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AlarmReceipt:
    '''一条告警回执：设备、场次、真实完成区间、补报时刻。

    ``occurred_at`` 恒等于 ``finished_at``：入账排轮一律用它，绝不用
    ``reported_at``。``voucher_id`` 由交班簿在分轮后回填。
    '''
    device: str
    session: str
    seq: int
    level: str
    started_at: int | None
    finished_at: int | None
    reported_at: int
    preview: bool = False
    voucher_id: str | None = None

    @property
    def occurred_at(self) -> int:
        return -1 if self.finished_at is None else self.finished_at

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.device, self.session, self.seq)

    @property
    def completed(self) -> bool:
        return (not self.preview and self.started_at is not None
                and self.finished_at is not None)

    def with_voucher(self, voucher_id: str | None) -> 'AlarmReceipt':
        return AlarmReceipt(self.device, self.session, self.seq, self.level,
                            self.started_at, self.finished_at, self.reported_at,
                            self.preview, voucher_id)


@dataclass
class ReviewCase:
    '''真实派出的一单复核案。'''
    case_id: str
    device: str
    session: str
    epoch: int
    root_seq: int
    root_level: str
    root_occurred_at: int
    assignee: str
    position: str
    opened_at: int
    corrected_root_seq: int | None = None
    audit: list[dict] = field(default_factory=list)


@dataclass
class WaitItem:
    '''候办件：任何情况下都不与已开案合并。'''
    wait_id: str
    device: str
    session: str
    epoch: int
    root_seq: int
    root_occurred_at: int
    position: str | None
    reason: str
    empty_shift: bool = False
    window: tuple[int, int] | None = None
    audit: list[dict] = field(default_factory=list)


@dataclass
class Reservation:
    '''提前预留的暂配证：可先占空座，收齐真实根回执并核完轮次后才转正。'''
    reservation_id: str
    device: str
    session: str
    epoch: int
    person: str
    position: str
    reserved_at: int
    status: str = 'provisional'            # provisional / promoted / revoked
    holds_seat: bool = False
    promoted_case_id: str | None = None
    audit: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 从回放结果生成回执
# ---------------------------------------------------------------------------

def receipts_from_replay(course: CourseSession, result,
                         report_times: dict[int, int] | None = None,
                         preview_seqs: Iterable[int] = ()) -> list[AlarmReceipt]:
    '''只从真实完成的事件生成回执。

    排队（queued）、被丢弃（deferred_overflow）、预览（preview）都不算完成。
    ``report_times`` 可把某些回执改成迟到补报，但发生时刻始终取真实完成时刻。
    '''
    report_times = report_times or {}
    preview = set(preview_seqs)
    out: list[AlarmReceipt] = []
    for rec in result.records:
        if rec.level != course.level:
            continue
        if rec.seq in preview:
            continue
        if rec.state != SERVED or rec.started is None or rec.finished is None:
            continue
        out.append(AlarmReceipt(
            device=course.device,
            session=course.session,
            seq=rec.seq,
            level=rec.level,
            started_at=rec.started,
            finished_at=rec.finished,
            reported_at=report_times.get(rec.seq, rec.finished),
        ))
    return out


def receipts_from_events(course: CourseSession, cfg: dict, events: list,
                          mode: str | None, base_dir: str,
                          report_times: dict[int, int] | None = None,
                          preview_seqs: Iterable[int] = ()) -> list[AlarmReceipt]:
    '''回放教学事件并只取真实完成的回执。'''
    from .interpreter import replay
    result = replay(cfg, events, mode=mode, base_dir=base_dir)
    return receipts_from_replay(course, result, report_times, preview_seqs)


# ---------------------------------------------------------------------------
# 交班簿
# ---------------------------------------------------------------------------

class AlarmLedger:
    '''一台设备一个场次的告警交班簿。'''

    def __init__(self, course: CourseSession, manager: ReviewManager,
                 vouchers: Iterable[RestartVoucher] = ()):
        self.course = course
        self.manager = manager
        self.vouchers: list[RestartVoucher] = sorted(
            (v for v in vouchers
             if v.approved and v.device == course.device and v.session == course.session),
            key=lambda v: (v.effective_at, v.voucher_id),
        )
        self.receipts: dict[tuple[str, str, int], AlarmReceipt] = {}
        self.cases: list[ReviewCase] = []
        self.waits: list[WaitItem] = []
        self.reservations: list[Reservation] = []
        self.audit_log: list[dict] = []
        self._case_by_epoch: dict[int, ReviewCase] = {}
        self._wait_by_epoch: dict[int, WaitItem] = {}
        self._resv_by_epoch: dict[int, Reservation] = {}
        self._case_by_receipt: dict[tuple[str, str, int], str] = {}
        self._assignments: dict[str, str] = {}
        # 场次核账席掌握的真实根点（epoch -> seq），来自“原回放”的完整完成历史；
        # 用于判断预留轮次是否存在、以及暂配证是否已收到真实根回执。
        self.truth_roots: dict[int, int] | None = None

    def use_true_history(self, receipts: Iterable[AlarmReceipt]) -> None:
        '''用一次原始回放的完整回执建立真实根点表。'''
        roots: dict[int, AlarmReceipt] = {}
        for receipt in receipts:
            if not receipt.completed:
                continue
            ep = self.epoch_of(receipt.occurred_at)
            cur = roots.get(ep)
            if cur is None or (receipt.occurred_at, receipt.seq) < (cur.occurred_at, cur.seq):
                roots[ep] = receipt
        self.truth_roots = {ep: r.seq for ep, r in roots.items()}

    # -- 分轮 ---------------------------------------------------------------
    def epoch_of(self, occurred_at: int) -> int:
        '''某发生时刻落在第几轮：生效凭联数量即为轮次。'''
        return sum(1 for v in self.vouchers if v.effective_at <= occurred_at)

    def voucher_for_epoch(self, epoch: int) -> RestartVoucher | None:
        if epoch <= 0:
            return None
        return self.vouchers[epoch - 1]

    def round_roots(self) -> dict[int, AlarmReceipt]:
        '''按真实完成历史给出每轮根点（仅供核账，不改变已派案）。'''
        roots: dict[int, AlarmReceipt] = {}
        for receipt in self.receipts.values():
            if not receipt.completed:
                continue
            ep = self.epoch_of(receipt.occurred_at)
            cur = roots.get(ep)
            if cur is None or (receipt.occurred_at, receipt.seq) < (cur.occurred_at, cur.seq):
                roots[ep] = receipt
        return dict(sorted(roots.items()))

    # -- 入账 ---------------------------------------------------------------
    def add_receipt(self, receipt: AlarmReceipt) -> AlarmReceipt | None:
        '''登记一条回执。

        返回实际入账的回执（已回填轮次凭联）；非法/未完成或重复的返回 None。
        重复登记绝不再占新岗。
        '''
        if receipt.device != self.course.device or receipt.session != self.course.session:
            raise HandoverError(
                f'回执 {receipt.key} 与场次 ({self.course.device},{self.course.session}) 不符'
            )
        if not receipt.completed:
            self._audit('reject_incomplete', receipt.key,
                        '排队中断或预览不得当作完成')
            return None
        if receipt.key in self.receipts:
            self._audit('duplicate_receipt', receipt.key,
                        '同一回执重复送达，按原案处理，不占新座')
            return self.receipts[receipt.key]
        epoch = self.epoch_of(receipt.occurred_at)
        voucher = self.voucher_for_epoch(epoch)
        booked = receipt.with_voucher(voucher.voucher_id if voucher else None)
        self.receipts[booked.key] = booked
        self._audit('book_receipt', booked.key,
                    f'按发生时刻 {booked.occurred_at}us 入第 {epoch} 轮'
                    + (f'（补报于 {booked.reported_at}us）'
                       if booked.reported_at > booked.occurred_at else ''),
                    epoch=epoch, occurred_at=booked.occurred_at,
                    reported_at=booked.reported_at, voucher=booked.voucher_id)
        return booked

    def ingest_replay(self, result, report_times: dict[int, int] | None = None,
                      preview_seqs: Iterable[int] = ()) -> list[AlarmReceipt]:
        '''从一次回放取回执并登记（不结账）。'''
        booked: list[AlarmReceipt] = []
        for receipt in receipts_from_replay(self.course, result, report_times, preview_seqs):
            got = self.add_receipt(receipt)
            if got is not None:
                booked.append(got)
        return booked

    def report(self, receipt: AlarmReceipt) -> str | None:
        '''收一条回执并立即结账；返回它所属案号（未开案则 None）。

        同一回执重投是幂等的：能找到原案，但不会新占岗位。
        '''
        existing = self.receipts.get(receipt.key)
        if existing is not None:
            self._audit('resubmit_original', receipt.key,
                        '经理重投原事件回条：按原案核对，不另占新座')
            self.settle()
            return self._case_by_receipt.get(receipt.key)
        self.add_receipt(receipt)
        self.settle()
        return self._case_by_receipt.get(receipt.key)

    def reserve(self, epoch: int, person_name: str, reserved_at: int) -> Reservation:
        '''根回执送迟时，经理可提前为具名人预留一个空座（暂配证）。

        暂配证先把座位占住（vacancy 减一）；转正时不再重复扣减，
        撤掉占用时把座位还回。
        '''
        person = self.manager.persons.get(person_name)
        if person is None:
            raise HandoverError(f'预留失败：没有具名人 {person_name!r}')
        if self.manager.vacancy(person.position) <= 0:
            raise HandoverError(
                f'预留失败：岗位 {person.position!r} 没有实际空档'
            )
        self.manager.vacancies[person.position] = self.manager.vacancy(person.position) - 1
        resv = Reservation(
            reservation_id=f'resv-{self.course.device}-{self.course.session}-r{epoch}-{person_name}',
            device=self.course.device, session=self.course.session,
            epoch=epoch, person=person_name, position=person.position,
            reserved_at=reserved_at, holds_seat=True,
        )
        self.reservations.append(resv)
        self._resv_by_epoch.setdefault(epoch, resv)
        self._audit('reserve_seat', (self.course.device, self.course.session, -1),
                    f'为 {person_name} 在第 {epoch} 轮预留岗位 {person.position}'
                    '（暂配证，未转正）',
                    epoch=epoch, reservation=resv.reservation_id)
        return resv

    # -- 结账 ---------------------------------------------------------------
    def settle(self) -> None:
        '''按当前回执重算每轮根点，派单或候办，并撤销错过轮次的预留。

        先撤销“已有一轮更晚的真实根、本预留轮却没成为真实轮”的暂配证，
        把空座还回，再按轮次派单/候办——否则被暂配证占住的空座会误挡真实派单。
        '''
        roots = self.round_roots()
        self._revoke_stale_reservations(roots)
        for epoch, root in roots.items():
            self._settle_epoch(epoch, root)

    def _settle_epoch(self, epoch: int, root: AlarmReceipt) -> None:
        case = self._case_by_epoch.get(epoch)
        if case is not None:
            self._bind_epoch_receipts(epoch, case)
            if case.root_seq != root.seq and case.corrected_root_seq != root.seq:
                note = {
                    'kind': 'late_root_correction',
                    'at': root.occurred_at,
                    'from_seq': case.root_seq,
                    'to_seq': root.seq,
                    'note': '同轮更早回执补到，订正根信息；保留原责任及审计线索，不另占岗',
                }
                case.audit.append(note)
                case.corrected_root_seq = root.seq
                self._audit('case_corrected', root.key, note['note'],
                            epoch=epoch, case=case.case_id)
            return

        resv = self._resv_by_epoch.get(epoch)
        if resv is not None and resv.status == 'provisional':
            booked_seqs = {k[2] for k in self.receipts
                           if k[0] == self.course.device and k[1] == self.course.session}
            true_seq = (self.truth_roots.get(epoch)
                        if self.truth_roots is not None else None)
            if true_seq is not None and true_seq not in booked_seqs:
                # 真实根回执尚未收到：暂配证只占座，不转正。
                resv.audit.append({
                    'kind': 'await_true_root', 'epoch': epoch,
                    'expected_seq': true_seq,
                    'note': '尚未收齐该轮真实根回执，暂配证保持未转正',
                })
                self._audit('reservation_awaits_root', root.key,
                            f'预留 {resv.reservation_id} 等第 {epoch} 轮真实根回执 '
                            f'#{true_seq}，暂不转正',
                            epoch=epoch)
                return
            ok, reason = self._promote_eligible(resv.person, epoch, root)
            if ok:
                opened = self._open_case(epoch, root, resv.person, consume_vacancy=False)
                resv.status = 'promoted'
                resv.promoted_case_id = opened.case_id
                resv.audit.append({'kind': 'promoted', 'case': opened.case_id,
                                   'note': '收齐真实根回执并核完轮次后转正'})
                self._audit('promote_reservation', root.key,
                            f'预留 {resv.reservation_id} 转正为 {opened.case_id}',
                            epoch=epoch, case=opened.case_id)
                return
            resv.audit.append({'kind': 'not_promoted', 'reason': reason})
            wait = self._upsert_wait(epoch, root, reason, resv.position,
                                     empty=self._is_empty_shift(epoch, root))
            self._audit('reservation_unpromoted', root.key,
                        f'预留 {resv.reservation_id} 未转正：{reason}',
                        epoch=epoch, wait=wait.wait_id)
            return

        person, reason, empty = self._pick_assignee(epoch, root)
        if person is not None:
            self._open_case(epoch, root, person.name)
            return
        wait = self._upsert_wait(epoch, root, reason, resv.position if resv else None,
                                 empty=empty)
        self._audit('wait_opened', root.key, reason, epoch=epoch, wait=wait.wait_id)

    def _pick_assignee(self, epoch: int, root: AlarmReceipt):
        '''挑一个本轮可真实开案的具名人；返回 (person|None, reason, empty_shift)。

        * 本班未认可该告警种类：全局否决，非空班；
        * 窗口内没有“合格、未派过、当班”的人：空班（可作空班证据）；
        * 有这样的人但岗位没有实际空档：同岗受限，候办而非空班。
        '''
        window = self._window_or_point(epoch, root)
        if root.level not in self.manager.recognized_kinds:
            return None, f'本班未认可告警种类 {root.level!r}', False
        available: list[DutyPerson] = []
        for person in sorted(self.manager.persons.values(), key=lambda p: p.name):
            ok, _ = self._shift_qualified(person, root, window)
            if ok:
                available.append(person)
        if not available:
            return None, '该轮复核时间窗内无合格具名人当班（空班）', True
        for person in available:
            if self.manager.vacancy(person.position) > 0:
                return person, '', False
        pos = available[0].position
        return None, f'同岗位受限（{pos} 无实际空档），后轮候办，不与已开案合并', False

    def _is_empty_shift(self, epoch: int, root: AlarmReceipt) -> bool:
        '''窗口内是否有“合格、未派过、当班”的人；没有即为空班。'''
        if root.level not in self.manager.recognized_kinds:
            return False
        window = self._window_or_point(epoch, root)
        return not any(self._shift_qualified(p, root, window)[0]
                       for p in self.manager.persons.values())

    def _shift_qualified(self, person: DutyPerson, root: AlarmReceipt,
                         window: tuple[int, int]) -> tuple[bool, str]:
        '''在给定复核时间窗内，此人是否“合格且尚未派过”（不考虑当前空档）。'''
        ok, reason = self._common_checks(person, root)
        if not ok:
            return False, reason
        if not person.on_duty(*window):
            return False, f'具名人 {person.name} 不在该轮复核时间窗当班'
        return True, ''

    def _common_checks(self, person: DutyPerson, root: AlarmReceipt):
        if root.level not in self.manager.recognized_kinds:
            return False, f'本班未认可告警种类 {root.level!r}'
        if person.name in self._assignments:
            return False, f'具名人 {person.name} 此前已派过'
        if not self.manager.auto_open_desks and self.manager.open_desks.get(person.position, 0) <= 0:
            return False, f'岗位 {person.position} 尚未开启复核席'
        return True, ''

    def _promote_eligible(self, person_name: str, epoch: int,
                          root: AlarmReceipt) -> tuple[bool, str]:
        person = self.manager.persons.get(person_name)
        if person is None:
            return False, f'没有具名人 {person_name!r}'
        ok, reason = self._common_checks(person, root)
        if not ok:
            return False, reason
        # 座位已由暂配证占住，不再要求 vacancy > 0
        if not person.on_duty(*self._window_or_point(epoch, root)):
            return False, f'具名人 {person_name} 不在该轮复核时间窗当班'
        return True, ''

    def _window_or_point(self, epoch: int, root: AlarmReceipt) -> tuple[int, int]:
        win = self.manager.review_window(self.course.device, self.course.session, epoch)
        if win is not None:
            return win
        return (root.occurred_at, root.occurred_at)

    def _open_case(self, epoch: int, root: AlarmReceipt, assignee: str,
                   consume_vacancy: bool = True) -> ReviewCase:
        person = self.manager.persons[assignee]
        if self.manager.auto_open_desks:
            self.manager.open_desks.setdefault(person.position, 1)
        if consume_vacancy:
            self.manager.vacancies[person.position] = (
                self.manager.vacancy(person.position) - 1)
        case = ReviewCase(
            case_id=f'case-{self.course.device}-{self.course.session}-r{epoch}',
            device=self.course.device, session=self.course.session, epoch=epoch,
            root_seq=root.seq, root_level=root.level,
            root_occurred_at=root.occurred_at, assignee=assignee,
            position=person.position,
            opened_at=self._window_or_point(epoch, root)[0],
        )
        self.cases.append(case)
        self._case_by_epoch[epoch] = case
        self._assignments[assignee] = case.case_id
        self._bind_epoch_receipts(epoch, case)
        self._audit('case_opened', root.key,
                    f'第 {epoch} 轮根告警 {root.seq} 开案给 {assignee}（{person.position}）',
                    epoch=epoch, case=case.case_id)
        return case

    def _bind_epoch_receipts(self, epoch: int, case: ReviewCase) -> None:
        for receipt in self.receipts.values():
            if not receipt.completed:
                continue
            if self.epoch_of(receipt.occurred_at) == epoch:
                self._case_by_receipt[receipt.key] = case.case_id

    def _upsert_wait(self, epoch: int, root: AlarmReceipt, reason: str,
                     position: str | None, empty: bool = False) -> WaitItem:
        window = self.manager.review_window(self.course.device, self.course.session, epoch)
        wait = self._wait_by_epoch.get(epoch)
        if wait is None:
            wait = WaitItem(
                wait_id=f'wait-{self.course.device}-{self.course.session}-r{epoch}',
                device=self.course.device, session=self.course.session, epoch=epoch,
                root_seq=root.seq, root_occurred_at=root.occurred_at,
                position=position, reason=reason, empty_shift=empty, window=window,
            )
            self.waits.append(wait)
            self._wait_by_epoch[epoch] = wait
        else:
            if (root.occurred_at, root.seq) < (wait.root_occurred_at, wait.root_seq):
                wait.audit.append({
                    'kind': 'late_root_correction', 'at': root.occurred_at,
                    'from_seq': wait.root_seq, 'to_seq': root.seq,
                    'note': '尚未开出的候办随之订正为更早的真实根回执',
                })
                wait.root_seq = root.seq
                wait.root_occurred_at = root.occurred_at
            wait.reason = reason
            wait.empty_shift = wait.empty_shift or empty
            if window is not None:
                wait.window = window
        return wait

    def _revoke_stale_reservations(self, roots: dict[int, AlarmReceipt]) -> None:
        '''分配券错过实际轮次即撤掉占用。

        有真实根点表（原回放）时，只撤销“根本不存在这一轮”的预留：它对应
        的课程轮次并未真实发生（例如凭联生效前就完成、被并进上一轮）。
        真实轮次存在、只是根回执尚未送达的预留不撤，继续占座等转正。
        没有真实表时退化为：本预留轮不在已入账根中、且已有更晚一轮，则撤。
        '''
        if self.truth_roots is not None:
            real_epochs = set(self.truth_roots)
            for resv in self.reservations:
                if resv.status == 'provisional' and resv.epoch not in real_epochs:
                    self._revoke(resv, '该轮并未真实发生，分配券错过实际轮次')
            return
        if not roots:
            return
        max_epoch = max(roots)
        for resv in self.reservations:
            if resv.status != 'provisional':
                continue
            if resv.epoch in roots or resv.epoch > max_epoch:
                continue
            self._revoke(resv, '分配券错过实际轮次')

    def _revoke(self, resv: Reservation, note: str) -> None:
        if resv.holds_seat:
            self.manager.vacancies[resv.position] = (
                self.manager.vacancy(resv.position) + 1)
            resv.holds_seat = False
        resv.status = 'revoked'
        resv.audit.append({'kind': 'revoked', 'note': note + '，撤掉占用'})
        self._audit('revoke_reservation', (resv.device, resv.session, -1),
                    f'预留 {resv.reservation_id} 撤销：{note}',
                    epoch=resv.epoch)

    # -- 查询 ---------------------------------------------------------------
    def case_for_receipt(self, seq: int) -> str | None:
        return self._case_by_receipt.get((self.course.device, self.course.session, seq))

    def classify(self, seq_a: int, seq_b: int) -> str:
        '''按原始回放的真实历史判断两条回执是重寄还是实质另开一轮。'''
        key = (self.course.device, self.course.session)
        a = self.receipts.get(key + (seq_a,))
        b = self.receipts.get(key + (seq_b,))
        if a is None or b is None:
            raise HandoverError('两条回执都必须先入账才能判断关系')
        if self.epoch_of(a.occurred_at) == self.epoch_of(b.occurred_at):
            return 'resend'
        return 'separate_round'

    def empty_shift_evidence(self) -> list[dict]:
        '''从已办件里找出空班时刻的证据（含轮次、时间窗与原因）。'''
        evidence: list[dict] = []
        for wait in self.waits:
            if wait.empty_shift:
                evidence.append({
                    'device': wait.device, 'session': wait.session,
                    'epoch': wait.epoch, 'window': wait.window,
                    'root_seq': wait.root_seq, 'reason': wait.reason,
                })
        return evidence

    def history(self) -> list[dict]:
        return list(self.audit_log)

    def _audit(self, kind: str, key, note: str, **extra) -> None:
        entry = {'kind': kind, 'receipt': key, 'note': note}
        entry.update(extra)
        self.audit_log.append(entry)


# ---------------------------------------------------------------------------
# 场景加载：把教学事件、课程、经理与凭联接成一次回放结账
# ---------------------------------------------------------------------------

def _course_from(spec: dict) -> CourseSession:
    return CourseSession(
        device=spec['device'], session=spec['session'],
        level=spec.get('level', HIGH),
    )


def _manager_from(spec: dict) -> ReviewManager:
    persons: dict[str, DutyPerson] = {}
    for p in spec.get('persons', []):
        persons[p['name']] = DutyPerson(
            name=p['name'], position=p['position'],
            certs=frozenset(p.get('certs', [])),
            shifts=tuple((int(a), int(b)) for a, b in p.get('shifts', [])),
        )
    windows: dict[object, tuple[int, int]] = {}
    for key, win in spec.get('review_windows', {}).items():
        windows[int(key)] = (int(win[0]), int(win[1]))
    dq = spec.get('desk_qualification')
    qualification = None
    if dq:
        qualification = DeskQualification(dq['position'], dq['required_cert'])
    return ReviewManager(
        persons=persons,
        review_windows=windows,
        recognized_kinds=frozenset(spec.get('recognized_kinds', [HIGH])),
        vacancies={k: int(v) for k, v in spec.get('vacancies', {}).items()},
        desk_qualification=qualification,
        auto_open_desks=bool(spec.get('auto_open_desks', True)),
    )


def _vouchers_from(spec: dict, course: CourseSession) -> list[RestartVoucher]:
    return [
        RestartVoucher(
            voucher_id=v['voucher_id'], device=course.device, session=course.session,
            effective_at=int(v['effective_at']), approved=bool(v.get('approved', True)),
        )
        for v in spec.get('vouchers', [])
    ]


def run_scenario(scenario: dict, cfg: dict, base_dir: str = '.') -> AlarmLedger:
    '''执行一个交班场景。

    回放只在第一次需要时发生；``steps`` 决定回执按什么先后送进交班簿
    （用于演示根回执迟到、经理提前预留、旧回执重寄等）。
    无 ``steps`` 时把全部已取回执一次性登记并结账。
    '''
    course = _course_from(scenario['course'])
    manager = _manager_from(scenario['manager'])
    ledger = AlarmLedger(course, manager, _vouchers_from(scenario, course))

    report_times = {int(k): int(v) for k, v in scenario.get('report_times', {}).items()}
    preview_seqs = [int(s) for s in scenario.get('preview_seqs', [])]

    # 一次性从“原始回放”得到真实完成历史（发生时刻只来自这里）。
    known: dict[int, AlarmReceipt] = {}
    if scenario.get('receipts'):
        for item in scenario['receipts']:
            r = AlarmReceipt(
                device=course.device, session=course.session,
                seq=int(item['seq']), level=item.get('level', course.level),
                started_at=item.get('started_at'), finished_at=item.get('finished_at'),
                reported_at=int(item.get('reported_at', item.get('finished_at', 0))),
                preview=bool(item.get('preview', False)),
            )
            known[r.seq] = r
    else:
        events = scenario.get('events')
        if events is None and scenario.get('events_path'):
            import json
            with open(scenario['events_path'], 'r', encoding='utf-8') as fh:
                events = json.load(fh)
        if events is not None:
            for r in receipts_from_events(course, cfg, events, scenario.get('mode'),
                                          base_dir, report_times, preview_seqs):
                known[r.seq] = r

    steps = scenario.get('steps')
    ledger.use_true_history(known.values())
    if not steps:
        for r in known.values():
            ledger.add_receipt(r)
        for r in scenario.get('reservations', []):
            ledger.reserve(int(r['epoch']), r['person'], int(r['reserved_at']))
        ledger.settle()
        return ledger

    for step in steps:
        op = step['op']
        if op in ('ingest', 'report'):
            trigger_settle = op == 'report' or step.get('settle', False)
            for seq in step['seqs']:
                receipt = known.get(int(seq))
                if receipt is None:
                    raise HandoverError(f'场景引用了未从回放取得的回执 #{seq}')
                if op == 'report':
                    ledger.report(receipt)
                else:
                    ledger.add_receipt(receipt)
            if op == 'ingest' and trigger_settle:
                ledger.settle()
        elif op == 'reserve':
            ledger.reserve(int(step['epoch']), step['person'], int(step['reserved_at']))
        elif op == 'settle':
            ledger.settle()
        elif op == 'open_desk':
            ledger.manager.open_review_desk(step['person'])
            ledger._audit('desk_opened', (course.device, course.session, -1),
                          f'为 {step["person"]} 开启复核席')
        else:
            raise HandoverError(f'未知场景步骤 {op!r}')

    ledger.settle()
    return ledger


def load_scenario(path: str) -> dict:
    import json
    with open(path, 'r', encoding='utf-8') as fh:
        return json.load(fh)
