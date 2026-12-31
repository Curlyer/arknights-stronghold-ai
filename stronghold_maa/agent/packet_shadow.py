"""一个休整回合内的临时推演。保留独立的报文底稿，不生成成交回执或实体号。"""
from __future__ import annotations

from copy import deepcopy
from contextlib import nullcontext

from .geometry import PixelPoint
from .packet_ocr_review import pending_buy_button


class ShadowStop(Exception):
    pass


class ShadowSync(Exception):
    pass


KINDS = {"layout", "bench", "equip", "sell", "sell_equip", "freeze", "upgrade", "buy", "refresh"}


def enabled(control):
    return (control.get("shadow_continue_on_timeout") is True and not control.get("paused")
            and not control.get("pending_commands") and not control.get("control_unavailable"))


def _move(s, src, dst, facing):
    def maps(pos):
        return (s.board_units, s.board_entity_ids) if isinstance(pos, tuple) else (s.bench_units, s.bench_entity_ids)

    def put(pos, unit, uid, direction=None):
        units, ids = maps(pos)
        if unit is None:
            return
        unit = dict(unit)
        if isinstance(pos, tuple):
            unit.pop("slot", None)
            unit["facing"] = direction or unit.get("facing", "right")
        else:
            unit.pop("facing", None)
            unit["slot"] = pos
        units[pos] = unit
        if uid is not None:
            ids[pos] = uid

    a, ai = maps(src)
    b, bi = maps(dst)
    if (src not in a or dst is None or dst in s.summon_board_cells or a[src].get("is_summon")
            or b.get(dst, {}).get("is_summon")):
        raise ValueError("站位或整备格不明")
    unit, uid = a.pop(src), ai.pop(src, None)
    other, oid = b.pop(dst, None), bi.pop(dst, None)
    put(dst, unit, uid, facing)
    put(src, other, oid)


def _buy(s, r):
    card = r.shop[r.slot]
    cost = card.get("price")
    if (card.get("bought") or card.get("uncertain") or not card.get("name")
            or type(cost) is not int or cost < 0 or not 0 <= cost <= s.money):
        raise ValueError("卡名或价格不明")
    s.money -= cost
    s.shop_cards[r.slot] = dict(card, bought=True)
    unit = {k: v for k, v in card.items() if k not in ("slot", "price", "bought")}
    unit.setdefault("elite", False)
    if card["kind"] == "equipment":
        pos = next(i for i in range(5) if i not in s.equip_bag)
        s._apply_equip_list([dict(unit, slot=pos)], incremental=True)
        return False
    copies = [(units, ids, pos) for units, ids in ((s.board_units, s.board_entity_ids),
                                                  (s.bench_units, s.bench_entity_ids))
              for pos, old in units.items() if old.get("name") == card["name"]
              and not old.get("elite") and not old.get("is_summon")]
    if len(copies) == 2 and not unit["elite"]:
        (keep, ki, a), (remove, ri, b) = copies
        merged = list(keep[a].get("equip_items", [])) + list(remove[b].get("equip_items", []))
        if len(merged) > 2:
            raise ValueError("合成返还装备不明")
        keep[a] = dict(keep[a], elite=True, equip_items=merged, equips=[x["name"] for x in merged])
        ki.pop(a, None)
        remove.pop(b)
        ri.pop(b, None)
        return True
    pos = next(i for i in range(10) if i not in s.bench_units)
    s._apply_bench_list([dict(unit, slot=pos)], incremental=True)
    return False


def _shelf(screen, s, promo):
    cards = screen.shop_cards
    if (not screen.shop_expanded or screen.shop_layout_conflict or screen.uncertain_shop_slots or screen.sold_shop_slots
            or not cards or bool(screen.in_promo_pick) != promo):
        return []
    count = 3 if promo else (s.shop_capacity or screen.shop_capacity or len(s.shop_cards))
    if (count not in range(3, 7) or set(cards) != set(range(6-count, 6))
            or screen.money != s.money or screen.level != s.level):
        return []
    result = []
    for i, card in cards.items():
        if (not 0 <= i < 6 or card.slot != i or card.bought or card.uncertain or not card.name
                or card.kind not in ("operator", "equipment") or card.confidence < .85
                or type(card.price) is not int or (card.price != 0 if promo else card.price <= 0)):
            return []
        result.append(dict(slot=i, name=card.name, price=card.price, kind=card.kind))
    if all((s.shop_cards.get(x["slot"]) or {}).get("name") == x["name"] for x in result):
        return []
    return result


class Shadow:
    def __init__(self, state):
        self.authority = state
        self.turn = state.match_epoch, state.round_num, state.my_seat, state.mode_id
        self.steps = 0
        self.finish_shop = False
        self.receipt = None

    def advance(self, state, r, screen):
        # 整步校验后再提交，不让半次合成或槽位解析失败污染账本。
        s = deepcopy(state)
        old_count = len(s.board_units)
        kind = r.kind
        merged = False
        if kind == "review":
            # 无法定位出售实体时只核对阶段，不更改阵容或余额。
            self.finish_shop = True
        elif kind == "layout":
            _move(s, r.origin if r.origin is not None else r.slot, r.target, r.facing)
        elif kind == "bench":
            _move(s, r.origin, r.slot, None)
        elif kind == "equip":
            units = s.board_units if isinstance(r.recipient, tuple) else s.bench_units
            target = units[r.recipient]
            item = s.equip_bag.pop(r.slot)
            if len(target.get("equips") or []) >= 2 or item["name"] == "简易通讯机":
                raise ValueError("替换或招募结果不明")
            s.equip_entity_ids.pop(r.slot, None)
            target.setdefault("equips", []).append(item["name"])
            target.setdefault("equip_items", []).append(dict(name=item["name"], elite=item.get("elite", False)))
        elif kind in ("sell", "sell_equip"):
            if kind == "sell_equip":
                units, ids, pos = s.equip_bag, s.equip_entity_ids, r.slot
            elif r.origin is not None:
                units, ids, pos = s.board_units, s.board_entity_ids, r.origin
            else:
                units, ids, pos = s.bench_units, s.bench_entity_ids, r.slot
            unit = units.pop(pos)
            if not unit.get("name") or unit.get("is_summon") or unit.get("uncertain"):
                raise ValueError("出售对象不明")
            ids.pop(pos, None)
            for gear in unit.get("equip_items", []):
                dest = next(i for i in range(5) if i not in s.equip_bag)
                s._apply_equip_list([dict(gear, slot=dest)], incremental=True)
            s.money = screen.money if type(screen.money) is int and screen.money > s.money else s.money + 1
        elif kind == "freeze":
            s.frozen = not r.frozen
        elif kind == "upgrade":
            if type(r.upgrade_cost) is not int or not 0 <= r.upgrade_cost <= s.money or not 1 <= s.level < 6:
                raise ValueError("升本费用不明")
            s.money -= r.upgrade_cost
            s.level += 1
            s.shop_capacity = 5 if s.level < 4 else 6
            s.upgrade_cost = screen.upgrade_cost if screen.level == s.level else None
            if s.deploy_cap is not None:
                s.deploy_cap += 1
            if s.remaining_deploy is not None:
                s.remaining_deploy += 1
        elif kind == "refresh":
            if s.free_refreshes:
                s.free_refreshes -= 1
            else:
                s.money -= s.refresh_cost if s.refresh_cost is not None else 1
            s.frozen = False
        elif kind == "buy":
            merged = _buy(s, r)
        else:
            raise ValueError("不支持的动作")
        if kind == "refresh" or (kind == "buy" and (merged or r.promo or screen.in_promo_pick)):
            promo = bool(screen.in_promo_pick or (merged and not r.promo))
            shelf = _shelf(screen, s, promo)
            s.in_promo_pick = bool(promo and shelf)
            s._apply_shop_list(shelf)
            if not shelf:
                self.finish_shop = True
        if s.remaining_deploy is not None:
            s.remaining_deploy = max(0, s.remaining_deploy + old_count - len(s.board_units))
        s.hand_full = len(s.bench_units) >= 10 or bool(s.overflow_entity_ids)
        if s.money is not None and s.money < 0:
            raise ValueError("影子余额不足")
        self.steps += 1
        self.receipt = r
        if self.steps >= 48:
            self.finish_shop = True
        return s


def inspect_once(pf, r, context, live_state, current):
    """只取一帧，所有识别共用同一张图。输入前再排一次迟到报文。"""
    actor, vision = pf.actor, pf.owner.vision
    def can_touch():
        if not current():
            return False
        pf.owner._check_auto_input()
        return True

    job = actor.ctrl.post_screencap().wait()
    img = job.get() if job.succeeded else None
    if img is None or img.shape[:2] != (actor.h, actor.w) or not img.any():
        return None, "画面不可用"
    cache = getattr(vision, "same_frame_ocr", None)
    with cache(context, img) if callable(cache) else nullcontext():
        random = r.kind in ("buy", "refresh", "upgrade")
        screen = vision.read_state(context, img, k=actor.k, read_shop=random, controls_only=not random,
                                   read_covenants=False, read_hp=False)
        if (screen.is_battle or screen.is_ready or screen.round_num not in (None, r.round)
                or vision.read_reward_decision_screen(context, img, coop_mode=pf.state.is_coop_mode)):
            return None, "阶段已变化"
        if not screen.is_rest_phase and not screen.in_promo_pick:
            return None, "未确认休整"
        cancel = vision.read_equip_replace_cancel(context, img)
        if cancel is not None:
            if can_touch():
                actor.click(cancel, "影子取消满装替换")
            return None, "装备替换已取消"
        cross = vision.find_facing_cancel_button_fast(img)
        if cross is not None or vision.has_facing_prompt(context, img):
            if r.kind == "layout" and r.target and r.facing in ("left", "right", "up", "down") and not r.aim_sent:
                start, end = pf.owner.geo.facing_aim_segment(*r.target, r.facing, actor.w, actor.h)
                if can_touch():
                    actor.aim_on_tile(start, end, label="补滑朝向")
                    r.aim_sent = True
                return screen, "补滑朝向"
            if cross is not None and can_touch():
                actor.click(PixelPoint(*cross), "影子取消残留轮盘")
            return None, "残留轮盘"
        if (r.kind == "buy" and not r.confirm_sent and screen.in_promo_pick == r.promo
                and vision.has_detail_panel(img)):
            pt = pending_buy_button(r, owner=pf.owner, actor=actor, context=context, trace=pf.trace, frame=img)
            if pt is not None and can_touch():
                actor.click(pt, "影子确认购买")
                r.confirm_sent = True
                return screen, "确认购买"
        if vision.has_detail_panel(img):
            if can_touch():
                actor.dismiss_detail_safe(set(pf.state.board_units) | set(pf.state.summon_board_cells),
                                          pf.owner.geo, shop_expanded=screen.shop_expanded)
            return screen, "关闭详情"
        if not screen.shop_expanded and r.kind in ("buy", "refresh", "upgrade", "freeze") and can_touch():
            actor.ensure_shop_open(False)
            return screen, "打开商店"
        return screen, "状态核查"
