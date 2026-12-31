"""实机进程与工作台共用的停滞判定。正常等待阶段暂停计时。"""
from __future__ import annotations

from copy import deepcopy
import re

EXIT_CODE_AUTO_RESTART = 75
SWITCHES = {"shadow_continue_on_timeout": "回执超时按影子继续", "auto_restart_on_stall": "卡住自动重启实机"}
COOLDOWN = 15.
WINDOW = 600.
MAX_RESTARTS = 6


def startup_error(text):
    return bool(re.search(r"最小化|权限不足|拒绝访问|拒绝存取|permission denied|access is denied|(?:err(?:or)?|WinError|错误码?)\s*[=:：]?\s*5\b|(?:未找到|找不到|未发现|未检测到|未连接|没有可用).{0,12}(?:设备|窗口|模拟器)|(?:参数|配置).{0,8}(?:无效|非法|错误)|非法.*(?:参数|配置)|需要管理员权限|模型.*加载失败|permission_denied|npcap_unavailable|unsupported_binary_protocol|encrypted_tls_unreadable|no devices? found|invalid config", text, re.I))


def enabled(control):
    return (control.get("auto_restart_on_stall") is True
            and not any(control.get(k) for k in ("paused", "control_unavailable", "pending_commands", "pause_before_ready")))


def cooldown(history, now):
    history[:] = [t for t in history if now - t < WINDOW]
    if len(history) >= MAX_RESTARTS:
        return None
    return max(.8, COOLDOWN - (now - history[-1])) if history else .8


# 只在持续操作时使用短于静默超时的窗口，单次慢推理不触发。
STALL_SECONDS = 60.
_WAIT = re.compile(
    r"等待(?:联机恢复|阶段切换)|战斗中|进入战斗|战斗阶段|战斗开始|等待(?:战斗|匹配|队友|博士|选奖|开局|下一回合|主人纠正)"
    r"|联机匹配|匹配中|正在匹配|搜寻|搜索队友|对局结算|观战|手动就绪|仅点击一次就绪"
    r"|(?:^|\s)(?:准备就绪|已就绪)(?:$|[，。！\s]|[=:：]True)")
_ACTIVITY = re.compile(
    r"\[托管阶段\] (?:休整|未推进|推进)|\[抓包动作\]|\[影子连打\]|\[回执保护\]|\[自动对账(?:触发|止损)\]"
    r"|已收到本人新回执|抓包已重连")
_ERROR = re.compile("失败|异常|超时|未同步|止损|未变化|未通过|无法核实|未推进")


class _RoundProgress:
    """同一回合只给新状态记一次进度，换位后再换回也无法续期。"""

    def __init__(self):
        self.seen = set()
        self.since = self.latest = None
        self.repeats = 0

    def sample(self, token, now):
        self.latest = now
        if self.since is None or (token is not None and token not in self.seen):
            if token is not None:
                self.seen.add(token)
            self.since, self.repeats = now, 0
            return True
        self.repeats += 1
        return False

    def stalled(self):
        return self.repeats >= 3 and self.latest - self.since >= STALL_SECONDS


def _legacy_token(text):
    # 无结构化快照的旧日志。首次恢复给一次宽限，忽略重复 ACK 的序号、耗时和重连次数。
    if "已收到本人新回执" in text:
        return "ack"
    if _ERROR.search(text):
        return None
    if "[抓包动作]" in text:
        label = text.split("[抓包动作]", 1)[1].strip()
        return re.split(r"(?i)\s*(?:seq|ack|序号|耗时|置信度|概率|第\s*\d+\s*次|重试|时间戳)[=:： #]?", label)[0].strip()
    for marker in ("[托管阶段] 推进", "买后即卖确认", "升本已确认", "自动对账自愈"):
        if marker in text:
            return marker
    return None


class LiveWatch:
    """一个实例只绑定一次启动。休整心跳和重复报错都不算有效推进。"""

    def __init__(self, payload, now):
        self.payload = deepcopy(payload)
        self.active = True
        self.fatal = self.cancelled = False
        self.reason = ""
        self.round = None
        self.reset(now)

    def reset(self, now):
        self.last = self.progress = now
        self.errors = 0
        self.states = _RoundProgress()
        self.structured = False

    def output(self, text, now):
        self.last = now
        if startup_error(text):
            self.fatal = True
        text = text.strip()
        if _WAIT.search(text):
            self.active = False
            self.reset(now)
            return
        state = re.search(r"\[托管状态\] R(\d+) ([0-9a-f]+)", text)
        activity = state or _ACTIVITY.search(text)
        if not self.active:
            # 战斗/选奖期间的迟到回执不能单独恢复计时。
            if not (state or "[托管阶段] 休整" in text or "[抓包动作]" in text):
                return
            self.reset(now)
            self.active = True
        match = state or re.search(r"\bR(\d+)\b", text)
        if match and self.round != match[1] and (not self.structured or state):
            self.round = match[1]
            self.reset(now)
        if state:
            self.structured = True
        token = state[2] if state else None
        if not self.structured:
            token = _legacy_token(text)
        if activity or token or "[托管阶段] 等待" in text:
            if self.states.sample(token, now):
                self.progress, self.errors = now, 0
        if _ERROR.search(text):
            self.errors += 1

    def restart(self, code, control):
        return (self.active and not self.fatal and not self.cancelled and enabled(control)
                and (code == EXIT_CODE_AUTO_RESTART or bool(self.reason)))

    def stalled(self, now, control):
        if self.fatal or self.cancelled or not enabled(control) or not self.active:
            self.reset(now)
            return ""
        if now - self.last >= 180:
            return "休整操作中 180 秒无输出"
        if self.states.stalled():
            return "休整反复操作或回执重复，60 秒没有新状态"
        if self.errors >= 5 and now - self.progress >= 90:
            return "休整连续失败且 90 秒没有推进"
        return ""


class TurnMonitor:
    """由主线程领取重启请求，Maa 回调不直接退出进程。"""

    def __init__(self):
        self.reason = ""
        self.key = None
        self.count = 0
        self.turn = None
        self.states = _RoundProgress()
        self.reported = None

    def sample(self, turn, token, control, now, emit):
        """决策线程内、外共用一条时间线。不要把本地事件序号当作决策步数。"""
        if not enabled(control):
            self.observe(None, "", control, now)
            return
        if turn != self.turn:
            self.turn, self.states = turn, _RoundProgress()
        fresh = self.states.sample(token, now)
        if fresh:
            self.key, self.count, self.reason = None, 0, ""
        elif self.states.stalled():
            self.reason = f"R{turn[1]} 休整反复操作或回执重复，60 秒没有新状态"
        if emit and (fresh or self.reported is None or now - self.reported >= 5):
            self.reported = now
            emit(f"[托管状态] R{turn[1]} {token}")

    def observe(self, key, reason, control, now, *, tracking=False):
        if not reason or not enabled(control):
            self.key, self.count = None, 0
            if not tracking or not enabled(control):
                self.turn = self.reported = None
                self.states = _RoundProgress()
                self.reason = ""
            return
        if key != self.key:
            self.key, self.since, self.count = key, now, 0
        self.count += 1
        if self.count >= 3 and now - self.since >= 20:
            self.reason = str(reason)

    def requested(self, control):
        if not enabled(control):
            self.observe(None, "", control, 0.)
        return self.reason
