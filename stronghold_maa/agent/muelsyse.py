"""缪尔赛思买后即卖。抓包核对新增实体，纯识图核对新增格和详情。"""
from __future__ import annotations

import time

from .packet_receipts import PendingReceipt, _free_page, _full_frame, _ordinary, operator_ids, sale_entity

MUELSYSE = "缪尔赛思"
STAND_IN = "郁金香"


def enabled(control: dict) -> bool:
    return (control.get("auto_sell_muelsyse", True) is True
            and not control.get("paused") and not control.get("pending_commands")
            and not control.get("control_unavailable"))


def matches(name: str, entry: dict, aliases: dict | None = None) -> bool:
    """补位只认本局协议身份，不从 OCR 的中文名推测。条目明确否定时地图不能覆盖。"""
    if entry.get("is_summon") or entry.get("uncertain"):
        return False
    marked = entry.get("is_stand_in")
    canonical = entry.get("canonical_name")
    if name == MUELSYSE:
        return marked is not True and canonical in (None, "", MUELSYSE)
    if name != STAND_IN or marked is False:
        return False
    mapped = (aliases or {}).get(name)
    if (canonical and canonical != MUELSYSE) or (mapped and mapped != MUELSYSE):
        return False
    return (marked is True and canonical == MUELSYSE) or mapped == MUELSYSE


def new_slot(before, after) -> int | None:
    old, current = set(before), set(after)
    added = current - old
    if len(added) != 1 or not old < current or not current <= set(range(10)):
        return None
    return next(iter(added))


def pending_merge(purchase, name: str) -> bool:
    """第三张可能先短暂出现在整备区，之后才合成精锐。"""
    copies = (*purchase.bench.values(), *purchase.board.values())
    return sum(c.get("name") == name and not c.get("elite") and not c.get("is_summon")
               for c in copies) >= 2


def packet_target(purchase, state) -> tuple[int, str, int] | None:
    """已确认买入后，检查同一回合唯一新增的普通干员。原有同名副本不参与候选。"""
    card = purchase.shop.get(purchase.slot) or {}
    name = card.get("name")
    if (purchase.kind != "buy" or purchase.rejected or card.get("kind") != "operator" or card.get("bought")
            or not matches(name, card, state.stand_in_map) or pending_merge(purchase, name)
            or (purchase.epoch, purchase.round, purchase.seat) != (state.match_epoch, state.round_num, state.my_seat)
            or not state.round_num or type(state.money) is not int
            or state.is_battle or state.is_ready or state.is_spectating
            or state.decision_active or not (state.is_rest_phase or state.in_promo_pick)):
        return None
    slot = new_slot(purchase.bench, state.bench_units)
    if slot is None:
        return None
    unit = state.bench_units[slot]
    if (unit.get("name") != name or not matches(name, unit, state.stand_in_map)
            or unit.get("elite") or unit.get("equips") or unit.get("equip_items")):
        return None
    # 新买的同名副本可能落在棋盘，旧副本退回新增格。只比卡名或空槽会卖掉旧干员。
    if (purchase.board != state.board_units or purchase.board_entity_ids != state.board_entity_ids
            or purchase.overflow_before.keys() != state.overflow_entity_ids
            or any(state.bench_units.get(i) != old
                   or state.bench_entity_ids.get(i) != purchase.bench_entity_ids.get(i)
                   for i, old in purchase.bench.items())):
        return None
    before = operator_ids(purchase.bench, purchase.bench_entity_ids, purchase.board, purchase.board_entity_ids)
    after = operator_ids(state.bench_units, state.bench_entity_ids, state.board_units, state.board_entity_ids)
    uid = sale_entity(state, slot=slot, name=name)
    if (uid is None or before is None or after is None or after - before != {uid}
            or uid in purchase.bench_entity_ids.values() or uid in purchase.overflow_before):
        return None
    return slot, name, uid


class ManualOffer:
    """只跟踪一次满员复核。306 腾位、354 领取均按各自刚应用后的快照核对。"""

    def __init__(self, before, slot):
        self.before = before
        self.slot = slot
        self.purchase = self.after = self.target = None
        self.vacancy = None
        self.confirmed_at = None

    @staticmethod
    def allowed(control):
        return (control.get("auto_sell_muelsyse") is True and enabled(control)
                and not control.get("pause_before_ready"))

    @classmethod
    def start(cls, before, control):
        if (not before.trade_mode or not before.seat or not before.round or not before.promo
                or not cls.allowed(control) or not _free_page(before.shop) or type(before.money) is not int
                or set(before.bench) != set(range(10)) or before.equip_entity_ids.keys() != before.bag.keys()
                or before.bench_entity_ids.keys() != before.bench.keys()
                or before.board_entity_ids.keys() != before.board.keys()):
            return None
        operators = operator_ids(before.bench, before.bench_entity_ids, before.board, before.board_entity_ids)
        gear = list(before.equip_entity_ids.values())
        if (operators is None or any(type(uid) is not int or uid <= 0 for uid in gear)
                or len(set(gear)) != len(gear) or operators.intersection(gear)):
            return None
        for slot, card in before.shop.items():
            if card["name"] == MUELSYSE and matches(MUELSYSE, card) and _ordinary(card):
                return cls(before, slot)
        return None

    def observe(self, event, state):
        p = event.payload or {}
        r = self.purchase or self.before
        if (r.interrupted(state) or state.mode_id != r.mode_id or state.is_spectating
                or not state.is_rest_phase or not state.roster_known or state.level != r.level
                or state.decision_active or state.yielding_after_cancel or p.get("restored_from_cache")
                or p.get("error") or p.get("ok") is False or p.get("success") is False):
            return False
        # 长时间手动选择期间可有 310 心跳，不允许借状态包拼库存。
        if event.kind == "round_sync" and p.get("source_msg") == 310:
            return (p.get("seat", r.seat) == p.get("my_seat", r.seat) == r.seat
                    and p.get("view_seat") in (None, r.seat) and p.get("round_num", r.round) == r.round
                    and p.get("mode_id", r.mode_id) == r.mode_id and p.get("level", r.level) == r.level
                    and state.in_promo_pick == (self.after is None) and p.get("is_rest_phase") is not False
                    and not any(k in p for k in ("units", "bench", "equip_bag", "shop_cards", "money",
                                                "free_refreshes", "frozen", "overflow_bench"))
                    and not any(p.get(k) for k in ("is_ready", "is_battle", "is_decision_phase",
                                                   "is_spectating", "unknown_ids", "incremental")))
        if self.after is not None or p.get("mode_id") != r.mode_id or not _full_frame(r, event, state):
            return False
        if self.purchase is None:
            vacated = r.bench.keys() - state.bench_units.keys()
            if (not state.in_promo_pick or state.money != r.money + 1 or r.shop != state.shop_cards
                    or r.board != state.board_units or r.board_entity_ids != state.board_entity_ids
                    or len(vacated) != 1):
                return False
            pos, = vacated
            if (not _ordinary(r.bench[pos]) or state.bench_units != {i: u for i, u in r.bench.items() if i != pos}
                    or state.bench_entity_ids != {i: u for i, u in r.bench_entity_ids.items() if i != pos}):
                return False
            self.vacancy = pos
            self.purchase = PendingReceipt(state, "buy", slot=self.slot)
            return True

        # 召唤物可引用本体编号；仅对本次新实体要求原始库存中唯一，且未复用卖出的编号。
        if (state.in_promo_pick or state.money != r.money or p.get("action") not in ("buy", "receipt")
                or p.get("incremental") is not False
                or type(p.get("ack_seq")) is not int or p["ack_seq"] <= r.shop_ack_floor
                or not state.shop_cards or not all(c["price"] > 0 for c in state.shop_cards.values())):
            return False
        target = packet_target(r, state)
        if not target or target[0] != self.vacancy or target[2] in self.before.bench_entity_ids.values():
            return False
        pos, _, uid = target
        if r.inventory_id(event, "bench", pos, state.bench_units[pos]) != uid:
            return False
        self.confirmed_at = time.monotonic()
        self.target = target
        self.after = PendingReceipt(state, "buy")
        return True

    def current(self, state):
        from .packet_ocr_review import shop_snapshot_current

        return (self.after is not None and time.monotonic() - self.confirmed_at <= 8.
                and self.after.mode_id == state.mode_id
                and shop_snapshot_current(self.after, state) and self.after.summons == state.summon_board_cells
                and self.after.equip_entity_ids == state.equip_entity_ids
                and packet_target(self.purchase, state) == self.target)

    def sale_confirmed(self, event, state, prev_seq):
        """卖出后必须回到领取前的九格阵容，保留原有同名干员及其实体编号。"""
        if event is None or event.seq <= prev_seq:
            return False
        p, r = event.payload, self.purchase
        return (p.get("seat") == p.get("my_seat") == r.seat and p.get("round_num") == r.round
                and p.get("inventory_observed") is True and p.get("roster_known") is True
                and not p.get("incremental") and not p.get("unknown_ids") and not p.get("restored_from_cache")
                and isinstance(p.get("bench"), list) and len(p["bench"]) == len(r.bench)
                and all(isinstance(u, dict) and type(u.get("slot")) is int
                        and u.get("entity_id") == r.bench_entity_ids.get(u["slot"]) for u in p["bench"])
                and {u["slot"] for u in p["bench"]} == r.bench.keys()
                and not r.interrupted(state) and state.mode_id == r.mode_id
                and not state.is_spectating and not state.decision_active and not state.in_promo_pick
                and state.money == p.get("money") == r.money + 1
                and state.bench_units == r.bench and state.bench_entity_ids == r.bench_entity_ids
                and state.board_units == r.board and state.board_entity_ids == r.board_entity_ids
                and state.equip_bag == r.bag and state.equip_entity_ids == r.equip_entity_ids
                and state.summon_board_cells == r.summons and not state.overflow_entity_ids)


def label(slot: int, name: str) -> str:
    title = name if name == MUELSYSE else f"{name}（补位→{MUELSYSE}）"
    return f"买后即卖 · 整备 #{slot}「{title}」"


def sell_from_screen(owner, context, actor, capture, *, name, slot, before, money, turn,
                     actions, log, can_touch=None, verified_detail=None) -> int | None:
    """纯识图只查新增格，抓包复核优先复用同一次详情。售后核对空位和回款，不重发。"""
    from .drag_shop import OcrDragShop

    if (context is None or actor.dry_run or turn is None
            or slot in before or slot not in range(10) or slot in owner.live_bench_summon_slots):
        return None
    # OCR 不携带编号。原有同名副本可能刚移入新增格，点击详情也无法区分。
    board = getattr(owner, "board_unit_records", {})
    bench = getattr(owner, "live_bench_slots", ())
    if ((isinstance(board, dict) and name in board.values())
            or (isinstance(bench, (list, tuple)) and any(i in before and nm == name for i, nm in bench))):
        log(f"[买后即卖] 原阵容已有同名「{name}」，无法区分新旧，保留")
        return None
    expected = set(before) | {slot}
    vis = owner.vision

    def permitted():
        control = owner.read_manual_control()
        return (enabled(control) and control.get("click_inspect_uncertain", True)
                and (can_touch is None or can_touch()))

    def observe(frame):
        if (frame is None or not getattr(frame, "size", 0)
                or frame.shape[:2] != (actor.h, actor.w) or vis.has_detail_panel(frame)):
            return None
        with vis.same_frame_ocr(context, frame):
            state = vis.read_state(context, frame, k=actor.k, read_shop=False, controls_only=True,
                                   preserve_camera=True, read_covenants=False)
            # 只读阶段时 read_state 不解析商店开合和余额，必须从同一帧另读。
            if (not state.is_rest_phase or state.is_battle or state.is_ready
                    or owner._state_round_token(state) != turn
                    or not vis.is_shop_expanded(context, frame, k=actor.k)):
                return None
            occupied = set(vis.detect_occupied_bench_slots(frame, k=actor.k))
            return state, occupied, vis.read_money(context, frame, k=actor.k)

    if not permitted():
        return None
    detail = verified_detail
    if detail is None:
        first = capture()
        seen = observe(first)
        if seen is not None and money is None:
            # 免费领取动画可能挡住原余额。只用领取后、查名前后都一致的读数。
            money = seen[2]
        if seen is None or money is None or seen[1:] != (expected, money):
            log(f"[买后即卖] 整备 #{slot} 或余额尚未确认，未出售")
            return None
        point = owner.geo.bench_slot_point(slot, actor.w, actor.h, shop_expanded=True, k=actor.k)
        owner._check_auto_input("click_inspect_uncertain")
        if not permitted():
            return None
        detail = owner.inspect_point_via_detail(
            context, actor.ctrl, actor, point, expected_kind="operator", before_image=first,
            shop_expanded=True, label=f"买后即卖整备#{slot}", retry_blank_operator=True, retry_operator_level=True,
        )
        actor._sleep(240)
    if (not detail or detail.panel_opened is not True or detail.kind != "operator"
            or detail.name != name or detail.confidence < .85 or detail.elite != 0 or detail.equips):
        log(f"[买后即卖] 整备 #{slot} 未确认是无装备的普通「{name}」，保留")
        return None

    seen = observe(capture())
    if seen is None or money is None or seen[1:] != (expected, money) or not permitted():
        log("[买后即卖] 查名后画面或设置已变化，未出售")
        return None
    owner._check_auto_input("auto_sell_muelsyse")
    text = label(slot, name)
    log(f"[识图动作] {text}")
    # 购买可能刚好结束了免费三选一，不能沿用购买前的商店状态。
    previous = actor.drag_view
    try:
        actor.drag_view = OcrDragShop(owner, context, seen[0])
        actor.sell_bench_unit(slot, shop_expanded=True)
    finally:
        actor.drag_view = previous
    actions.append(text)
    last = None
    for _ in range(6):
        actor._sleep(180)
        seen = observe(capture())
        if seen is None or seen[1] != set(before) or seen[2] != money + 1:
            last = None
            continue
        if seen[2] == last:
            log(f"[买后即卖确认] 整备 #{slot} 已空，余额 {money} → {last}")
            return last
        last = seen[2]
    owner._pause_for_verification(f"「{name}」买后即卖结果待核对，未重发出售")
