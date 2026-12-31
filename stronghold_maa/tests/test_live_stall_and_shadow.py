"""Offline regressions for receipt timeouts, repeated turns and PC shop calibration."""
from pathlib import Path
from types import SimpleNamespace as Obj
import os

import cv2
import numpy as np
import pytest

from agent.actions import NativeMaaActions
from agent.alphaark_v040 import layout_options
from agent.geometry import StrongholdGeometry
from agent.live_restart import LiveWatch, TurnMonitor, cooldown
from agent.manual_control import manual_settings
from agent.onnx_brain import resolve_data_dir
from agent.packet_fast import PacketFastController, PacketMatchState, _ready_label
from agent.packet_shadow import Shadow, enabled
from agent.vision import OcrBox, StrongholdVision


def settings(**kwargs):
    return manual_settings(kwargs, board_default="full")


def test_offline_defaults_and_control_guards():
    mc = settings()
    assert not mc["vision_ai_enabled"] and mc["auto_restart_on_stall"] and enabled(mc)
    assert settings(vision_ai_enabled=True)["vision_ai_enabled"]
    assert not enabled(settings(shadow_continue_on_timeout=False))
    assert cooldown([0, 20, 40, 60, 80, 100], 110) is None
    for flag in ("paused", "pending_commands", "control_unavailable"):
        blocked = dict(mc, **{flag: True})
        assert not enabled(blocked)
        assert not LiveWatch({}, 0).stalled(200, blocked)


def test_shadow_upgrade_is_atomic_and_never_writes_to_authority():
    state = PacketMatchState(round_num=6, level=1, money=6, remaining_deploy=0, deploy_cap=4)
    shadow = Shadow(state)
    receipt = Obj(kind="upgrade", upgrade_cost=2)
    screen = Obj(level=2, upgrade_cost=4)
    next_state = shadow.advance(state, receipt, screen)
    assert (next_state.money, next_state.level, next_state.remaining_deploy) == (4, 2, 1)
    assert (state.money, state.level, state.remaining_deploy) == (6, 1, 0)
    with pytest.raises(ValueError):
        shadow.advance(next_state, Obj(kind="upgrade", upgrade_cost=5), screen)
    assert shadow.steps == 1 and shadow.authority is state and next_state.money == 4


@pytest.mark.parametrize("pair", [
    ("[托管阶段] 休整", "[托管阶段] 等待"),
    ("已收到本人新回执 seq=10", "已收到本人新回执 seq=11"),
    ("[托管状态] R6 a1", "[托管状态] R6 b2"),
])
def test_repeating_without_progress(pair):
    watch = LiveWatch({}, 0)
    for i in range(6):
        watch.output(pair[i % 2], i * 16)
    assert watch.stalled(80, settings())
    assert not watch.stalled(81, settings(paused=True))


@pytest.mark.parametrize("wait", ["战斗中", "正在匹配", "等待队友", "等待下一回合"])
def test_waiting_and_long_productive_turns(wait):
    watch = LiveWatch({}, 0)
    for i in range(12):
        watch.output(f"[托管状态] R6 {i:x}", 20 * i)
        assert not watch.stalled(20 * i, settings())
    watch.output(wait, 225)
    watch.output("已收到本人新回执", 250)
    assert not watch.stalled(500, settings())


def test_repeated_swaps_and_receipt_ids_do_not_extend_turn():
    monitor = TurnMonitor()
    state = PacketMatchState(round_num=6, my_seat=1, is_rest_phase=True)
    for i in range(7):
        state.last_seq = i
        state.board_units = {(i % 2, 1): dict(name="卡达")}
        state.board_entity_ids = {(i % 2, 1): 100 + i}
        monitor.sample(*state.rest_progress(), settings(), i * 12, None)
    assert monitor.requested(settings())
    state.round_num += 1
    monitor.sample(*state.rest_progress(), settings(), 80, None)
    assert not monitor.requested(settings())


@pytest.mark.parametrize("level,ms", [("auto", 0), ("fast", 0), ("balanced", 4000), ("deep", 10000)])
def test_unified_native_level_and_coop_budget(level, ms):
    mc = settings(battle_sim_level=level)
    ctrl = Obj(read_control=lambda: mc, is_coop=False, turn_started=0)
    opts, reason = layout_options(ctrl, {"round": 6}, 10)
    assert opts["trial"] and opts["search"] == bool(ms) and opts.get("ms", 0) == ms and not reason
    ctrl.is_coop = True
    assert not layout_options(ctrl, {"round": 6}, 300)[0]["search"]
    mc["battle_sim_rerank"] = False
    assert layout_options(ctrl, {}, 0)[0] == dict(trial=False, search=False)


@pytest.mark.parametrize("text,valid", [
    ("C准备就绪", True), ("准备就绪 C", True), ("准备就绪", True),
    ("已就绪", False), ("取消准备就绪", False), ("未准备就绪", False), ("准备就绪准备就绪", False),
])
def test_pc_ready_label(text, valid):
    assert _ready_label(text) is valid


@pytest.mark.skipif(not os.getenv("STRONGHOLD_R6_FRAME"), reason="optional R6 PC screenshot")
def test_r6_pc_upgrade_and_ready():
    frame = cv2.imdecode(np.frombuffer(Path(os.environ["STRONGHOLD_R6_FRAME"]).read_bytes(), np.uint8),
                         cv2.IMREAD_COLOR)
    h, w = frame.shape[:2]
    assert (w, h) == (960, 540)
    geo = StrongholdGeometry(resolve_data_dir(), roi_config_path=None)
    # Replay only text labels. The image supplies scale, level and the upgrade column.
    labels = {
        geo.roi_top_banner(w, h): [OcrBox("回合6休息一下", 350, 12, 162, 18)],
        geo.roi_ready_button(w, h): [OcrBox("准备就绪C", 881, 68, 56, 34)],
        geo.roi_collapse_label(w, h): [OcrBox("收起", 877, 497, 40, 20)],
    }
    vision = StrongholdVision(geo, resolve_data_dir(), ocr_fn=lambda img, rect: labels.get(rect, []))
    screen = vision.read_state(object(), frame, controls_only=True)
    assert _ready_label(screen.raw_ready) and screen.is_rest_phase and screen.shop_expanded
    assert screen.level == 1 and screen.shop_capacity == 4
    actor = NativeMaaActions(None, geo, w, h, dry_run=True, ui_scale=screen.classic_ui_scale)
    actor.win32_input_mode = "anchored_touch"
    pf = PacketFastController(Obj(), Obj(geo=geo, vision=vision), actor=actor, mapper=Obj())
    pf.state.round_num, pf.state.level, pf.state.shop_capacity = 6, 1, 4
    pf._receipt_context, pf._shop_probe_frame = object(), frame
    pf._detected_ui_scale = pf.state.match_epoch, actor.k
    st = pf.state.to_live_screen_state()
    st.upgrade_button_center = None
    assert pf._calibrate_shop_input(st, "upgrade", lambda: True, None, None)
    x, y = st.upgrade_button_center
    assert 320 < x < 395 and 407 < y < 530
    assert not pf._calibrate_shop_input(st, "upgrade", lambda: False, None, None)
