"""双窗口同步滚动引擎。

针对六个已知问题的修复策略：

1. 同步按段落锚点 —— 两侧位置用「段落索引 + 段内进度」换算，不做像素直译，
   避免两边表格/图片高度不同时错位一屏。
2. 位置按内容比例 —— 锚点失效时退化为 scrollTop / (scrollHeight - viewport)
   的内容比例映射，而不是绝对像素。
3. 手动按暂时让出 —— 跟随窗被用户手动滚动时，同步暂停一个冷却期，
   并把状态暴露为 paused，界面据此显示「已暂停」而不是假「已开启」。
4. 高度按加载重算 —— 图片等异步内容加载完成后重建段落偏移表，
   并保持当前段落锚点不动，消除整体偏移。
5. 开关按重新对齐 —— 每次打开同步开关时，立即把跟随窗对齐到
   主导窗当前的段落锚点。
6. 滚动按帧节流 —— 滚动事件按动画帧（约 16.7ms）合并，同帧内 last-wins。

模块分两层：

- 六个 ``sws_*`` 原语函数，各自实现上面一条修复；
- ``load/build/render/validate/metrics/audit/fallback/determinism/replay``
  九个流水线函数，把原语组合成可加载、可校验、可重放的引擎。

所有函数确定性强：同样的输入永远得到同样的输出；只传一个整数时
按种子构造确定性的演示场景，便于测试与重放。
"""

from bisect import bisect_right
from dataclasses import dataclass, field

FRAME_MS = 1000.0 / 60.0          # 一帧的时长（滚动节流窗口）
YIELD_MS = 800.0                  # 手动滚动后同步让出的冷却期
_EPS = 1e-9


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _demo_heights(seed=1, count=12):
    """按种子生成确定性的段落高度表（含高段落，模拟表格/图片）。"""
    seed = int(seed) if isinstance(seed, (int, float)) else 1
    heights = []
    for i in range(count):
        base = 40 + ((seed * 31 + i * 17) % 5) * 12
        if (i + seed) % 4 == 3:      # 每隔几段来一个「表格/图片」高段落
            base += 160 + ((seed + i) % 3) * 40
        heights.append(float(base))
    return heights


def _norm_heights(heights, seed=1):
    """把入参规整成段落高度表：None/数字 -> 演示表，列表 -> 浮点副本。"""
    if heights is None:
        return _demo_heights(seed)
    if isinstance(heights, (int, float)):
        return _demo_heights(seed=int(heights))
    return [float(h) for h in heights]


def _cumsum(heights):
    """段落结束偏移表：offsets[i] 是第 i 段的底部 y 坐标。"""
    offsets, acc = [], 0.0
    for h in heights:
        acc += h
        offsets.append(acc)
    return offsets


# ---------------------------------------------------------------------------
# 原语 1：同步按段落锚点
# ---------------------------------------------------------------------------

def sws_paragraph_anchor(heights=None, scroll_top=0.0):
    """把滚动位置换算成段落锚点。

    返回 ``{"index": 段落索引, "progress": 段内进度 0..1, "offset": 段顶 y}``；
    空文档返回 None（调用方应走比例回退）。
    """
    heights = _norm_heights(heights)
    if not heights:
        return None
    offsets = _cumsum(heights)
    total = offsets[-1]
    y = min(max(float(scroll_top), 0.0), max(total - _EPS, 0.0))
    idx = bisect_right(offsets, y)
    if idx >= len(heights):
        idx = len(heights) - 1
    start = offsets[idx - 1] if idx > 0 else 0.0
    h = heights[idx]
    progress = (y - start) / h if h > _EPS else 0.0
    return {
        "index": idx,
        "progress": min(max(progress, 0.0), 1.0),
        "offset": start,
    }


def _anchor_to_scroll(heights, anchor):
    """段落锚点反解为目标文档里的 scroll_top（越界段落被钳制）。"""
    if not heights or anchor is None:
        return 0.0
    idx = min(anchor["index"], len(heights) - 1)
    offsets = _cumsum(heights)
    start = offsets[idx - 1] if idx > 0 else 0.0
    return start + anchor["progress"] * heights[idx]


# ---------------------------------------------------------------------------
# 原语 2：位置按内容比例
# ---------------------------------------------------------------------------

def sws_content_ratio(scroll_top=0.0, scroll_height=1000.0, viewport_height=200.0):
    """内容比例：scroll_top 占可滚动区间的比例，钳制在 [0, 1]。"""
    span = max(float(scroll_height) - float(viewport_height), _EPS)
    return min(max(float(scroll_top) / span, 0.0), 1.0)


def _ratio_to_scroll(ratio, scroll_height, viewport_height):
    span = max(float(scroll_height) - float(viewport_height), 0.0)
    return min(max(float(ratio), 0.0), 1.0) * span


# ---------------------------------------------------------------------------
# 原语 3：手动按暂时让出
# ---------------------------------------------------------------------------

def sws_manual_yield(now_ms=0.0, last_manual_ms=None, cooldown_ms=YIELD_MS):
    """判断同步是否处于「手动让出」的冷却期。

    返回 ``{"paused": bool, "resume_at": 恢复时刻, "remaining_ms": 剩余}``。
    界面应据此显示「已暂停」而不是继续显示「同步中」。
    """
    if last_manual_ms is None:
        return {"paused": False, "resume_at": None, "remaining_ms": 0.0}
    resume_at = float(last_manual_ms) + float(cooldown_ms)
    remaining = resume_at - float(now_ms)
    if remaining > 0:
        return {"paused": True, "resume_at": resume_at, "remaining_ms": remaining}
    return {"paused": False, "resume_at": resume_at, "remaining_ms": 0.0}


# ---------------------------------------------------------------------------
# 原语 4：高度按加载重算
# ---------------------------------------------------------------------------

def sws_height_recalc(old_heights=None, new_heights=None, scroll_top=0.0):
    """内容高度变化（图片加载完成等）后，保持当前段落锚点不动。

    先用旧高度表求出当前锚点，再用新高度表反解新的 scroll_top。
    返回 ``{"scroll_top": 新位置, "anchor": 锚点, "delta": 位移量}``。
    """
    old_heights = _norm_heights(old_heights)
    if new_heights is None:
        # 演示：模拟第 2 段的图片加载完成，长高了 180px
        new_heights = list(old_heights)
        if len(new_heights) > 1:
            new_heights[1] += 180.0
    else:
        new_heights = _norm_heights(new_heights)
    anchor = sws_paragraph_anchor(old_heights, scroll_top)
    new_top = _anchor_to_scroll(new_heights, anchor)
    return {"scroll_top": new_top, "anchor": anchor, "delta": new_top - float(scroll_top)}


# ---------------------------------------------------------------------------
# 原语 5：开关按重新对齐
# ---------------------------------------------------------------------------

def sws_realign(leader_heights=None, leader_scroll=0.0,
                follower_heights=None, follower_viewport=200.0):
    """开关切换（或手动让出结束）时，把跟随窗对齐到主导窗的段落锚点。

    返回跟随窗应设置的 scroll_top 及使用的锚点。
    """
    leader_heights = _norm_heights(leader_heights, seed=1)
    follower_heights = _norm_heights(follower_heights, seed=2)
    anchor = sws_paragraph_anchor(leader_heights, leader_scroll)
    if anchor is None:  # 空文档回退到内容比例
        ratio = sws_content_ratio(leader_scroll, 1.0, 1.0)
        total = sum(follower_heights)
        return {"scroll_top": _ratio_to_scroll(ratio, total, follower_viewport),
                "anchor": None, "mode": "ratio"}
    return {"scroll_top": _anchor_to_scroll(follower_heights, anchor),
            "anchor": anchor, "mode": "anchor"}


# ---------------------------------------------------------------------------
# 原语 6：滚动按帧节流
# ---------------------------------------------------------------------------

def sws_frame_throttle(events=None, frame_ms=FRAME_MS):
    """把滚动事件流按动画帧合并：同一帧内只保留最后一个（last-wins）。

    ``events`` 是 ``(时间ms, scroll_top)`` 列表；为 None 时用确定性演示流。
    返回 ``{"frames": [(帧号, scroll_top)], "merged": 合并条数,
    "processed": 输出条数}``。
    """
    if events is None or isinstance(events, (int, float)):
        events = [(t * 4.0, float(t * 10)) for t in range(12)]  # 每 4ms 一条
    events = [(float(t), float(y)) for t, y in events]
    frames = []
    for t, y in events:
        frame_no = int(t // frame_ms)
        if frames and frames[-1][0] == frame_no:
            frames[-1] = (frame_no, y)          # 同帧 last-wins
        else:
            frames.append((frame_no, y))
    return {
        "frames": frames,
        "merged": len(events) - len(frames),
        "processed": len(frames),
    }


# ---------------------------------------------------------------------------
# 引擎：把六个原语组合起来
# ---------------------------------------------------------------------------

@dataclass
class PaneState:
    """单侧窗口状态。"""
    name: str
    heights: list
    viewport: float = 200.0
    scroll_top: float = 0.0

    @property
    def scroll_height(self):
        return sum(self.heights)


@dataclass
class ScrollSyncEngine:
    """双窗口同步滚动引擎。"""
    left: PaneState
    right: PaneState
    sync_enabled: bool = False
    leader_name: str = "left"
    last_manual_ms: dict = field(default_factory=lambda: {"left": None, "right": None})
    last_frame_no: int = None
    pending_event: tuple = None
    log: list = field(default_factory=list)

    def pane(self, name):
        return self.left if name == "left" else self.right

    def follower_name(self):
        return "right" if self.leader_name == "left" else "left"

    # -- 原语 6：帧节流 -------------------------------------------------
    def on_scroll(self, pane_name, scroll_top, now_ms, manual=False):
        """滚动事件入口：先按帧节流，再处理同步。"""
        frame_no = int(float(now_ms) // FRAME_MS)
        if self.last_frame_no == frame_no:
            self.pending_event = (pane_name, scroll_top, now_ms, manual)
            return {"throttled": True, "frame": frame_no}
        self.last_frame_no = frame_no
        self.pending_event = None
        return self._dispatch(pane_name, scroll_top, now_ms, manual, frame_no)

    def flush_frame(self, now_ms):
        """帧末冲刷：处理被节流合并掉的最后一个事件。"""
        if self.pending_event is None:
            return None
        pane_name, scroll_top, t, manual = self.pending_event
        self.pending_event = None
        self.last_frame_no = int(float(now_ms) // FRAME_MS)
        return self._dispatch(pane_name, scroll_top, t, manual, self.last_frame_no)

    # -- 原语 1/2/3：同步主逻辑 -----------------------------------------
    def _dispatch(self, pane_name, scroll_top, now_ms, manual, frame_no):
        pane = self.pane(pane_name)
        pane.scroll_top = max(0.0, float(scroll_top))
        self.leader_name = pane_name
        status = {"throttled": False, "frame": frame_no, "leader": pane_name,
                  "paused": False, "synced": False}

        if manual:
            # 原语 3：手动滚动 -> 记录并让出冷却期
            self.last_manual_ms[pane_name] = float(now_ms)

        if not self.sync_enabled:
            self.log.append((frame_no, pane_name, pane.scroll_top, None))
            return status

        follower = self.pane(self.follower_name())
        yield_state = sws_manual_yield(now_ms, self.last_manual_ms[follower.name])
        if yield_state["paused"]:
            # 跟随窗正在手动让出期：不打断用户，状态如实上报 paused
            status["paused"] = True
            self.log.append((frame_no, pane_name, pane.scroll_top, None))
            return status

        # 原语 1：按段落锚点映射；原语 2：空文档回退内容比例
        anchor = sws_paragraph_anchor(pane.heights, pane.scroll_top)
        if anchor is None:
            ratio = sws_content_ratio(pane.scroll_top, pane.scroll_height, pane.viewport)
            follower.scroll_top = _ratio_to_scroll(
                ratio, follower.scroll_height, follower.viewport)
            status["mode"] = "ratio"
        else:
            follower.scroll_top = _anchor_to_scroll(follower.heights, anchor)
            status["mode"] = "anchor"
        status["synced"] = True
        self.log.append((frame_no, pane_name, pane.scroll_top, follower.scroll_top))
        return status

    # -- 原语 5：开关重新对齐 -------------------------------------------
    def toggle_sync(self, on, now_ms=0.0):
        self.sync_enabled = bool(on)
        if not self.sync_enabled:
            return {"enabled": False, "realigned": False}
        leader = self.pane(self.leader_name)
        follower = self.pane(self.follower_name())
        result = sws_realign(leader.heights, leader.scroll_top,
                             follower.heights, follower.viewport)
        follower.scroll_top = result["scroll_top"]
        self.log.append(("realign", self.leader_name, leader.scroll_top,
                         follower.scroll_top))
        return {"enabled": True, "realigned": True, "mode": result["mode"],
                "follower_scroll_top": follower.scroll_top}

    # -- 原语 4：高度重算 -----------------------------------------------
    def recalc_heights(self, pane_name, new_heights):
        pane = self.pane(pane_name)
        result = sws_height_recalc(pane.heights, list(new_heights), pane.scroll_top)
        pane.heights = [float(h) for h in new_heights]
        pane.scroll_top = result["scroll_top"]
        self.log.append(("recalc", pane_name, pane.scroll_top, result["delta"]))
        return result

    # -- 界面状态 --------------------------------------------------------
    def ui_status(self, now_ms=0.0):
        """界面应显示的同步状态：开启且未被手动让出时才显示「同步中」。"""
        if not self.sync_enabled:
            return {"enabled": False, "paused": False, "label": "同步已关闭"}
        follower = self.follower_name()
        yield_state = sws_manual_yield(now_ms, self.last_manual_ms[follower])
        if yield_state["paused"]:
            return {"enabled": True, "paused": True,
                    "label": "同步已暂停（手动滚动中）",
                    "resume_at": yield_state["resume_at"]}
        return {"enabled": True, "paused": False, "label": "同步中"}


# ---------------------------------------------------------------------------
# 流水线：load / build / render / validate / metrics / audit /
#          fallback / determinism / replay
# ---------------------------------------------------------------------------

def load_scrollsync(source=1):
    """加载场景配置。整数种子 -> 确定性演示配置；dict 原样规整。"""
    if isinstance(source, dict):
        config = dict(source)
        config.setdefault("seed", 1)
        config.setdefault("left_count", 12)
        config.setdefault("right_count", 12)
        config.setdefault("viewport", 200.0)
        return config
    seed = int(source) if isinstance(source, (int, float)) else 1
    return {"seed": seed, "left_count": 12, "right_count": 12,
            "viewport": 200.0}


def build_scrollsync(config=1):
    """按配置构建引擎（左右两窗，右侧段落高度不同以模拟异构渲染）。"""
    if not isinstance(config, dict):
        config = load_scrollsync(config)
    seed = config["seed"]
    viewport = float(config["viewport"])
    left = PaneState("left", _demo_heights(seed, config["left_count"]), viewport)
    right = PaneState("right", _demo_heights(seed + 7, config["right_count"]), viewport)
    return ScrollSyncEngine(left=left, right=right)


def render_scrollsync(engine=1):
    """把引擎状态渲染成可展示结构（两侧位置、锚点、状态行）。"""
    if not isinstance(engine, ScrollSyncEngine):
        engine = build_scrollsync(load_scrollsync(engine))
        engine.toggle_sync(True)
    panes = {}
    for pane in (engine.left, engine.right):
        anchor = sws_paragraph_anchor(pane.heights, pane.scroll_top)
        panes[pane.name] = {
            "scroll_top": pane.scroll_top,
            "scroll_height": pane.scroll_height,
            "anchor": anchor,
            "ratio": sws_content_ratio(pane.scroll_top, pane.scroll_height,
                                       pane.viewport),
        }
    return {"panes": panes, "status": engine.ui_status(),
            "leader": engine.leader_name}


def validate_scrollsync(engine=1):
    """校验不变量：比例在 [0,1]、锚点合法、同步中两侧锚点一致。"""
    if not isinstance(engine, ScrollSyncEngine):
        engine = render_scrollsync(engine) and build_scrollsync(load_scrollsync(1))
    errors = []
    for pane in (engine.left, engine.right):
        if pane.scroll_top < 0:
            errors.append(f"{pane.name}: scroll_top 为负")
        ratio = sws_content_ratio(pane.scroll_top, pane.scroll_height, pane.viewport)
        if not 0.0 <= ratio <= 1.0:
            errors.append(f"{pane.name}: 比例越界 {ratio}")
        anchor = sws_paragraph_anchor(pane.heights, pane.scroll_top)
        if anchor is not None and not 0 <= anchor["index"] < len(pane.heights):
            errors.append(f"{pane.name}: 锚点索引越界")
    if engine.sync_enabled:
        la = sws_paragraph_anchor(engine.left.heights, engine.left.scroll_top)
        ra = sws_paragraph_anchor(engine.right.heights, engine.right.scroll_top)
        if la and ra and la["index"] != ra["index"]:
            errors.append("同步开启但两侧段落锚点不一致")
    return {"ok": not errors, "errors": errors}


def metrics_scrollsync(engine=1):
    """统计指标：锚点偏差、节流合并率、事件数。"""
    if not isinstance(engine, ScrollSyncEngine):
        engine = build_scrollsync(load_scrollsync(engine))
    la = sws_paragraph_anchor(engine.left.heights, engine.left.scroll_top)
    ra = sws_paragraph_anchor(engine.right.heights, engine.right.scroll_top)
    anchor_gap = abs(la["index"] - ra["index"]) if la and ra else None
    synced = sum(1 for e in engine.log if len(e) == 4 and e[3] is not None)
    return {
        "anchor_gap": anchor_gap,
        "scroll_gap": abs(engine.left.scroll_top - engine.right.scroll_top),
        "events_logged": len(engine.log),
        "synced_events": synced,
    }


def audit_scrollsync(engine=1):
    """六项修复的体检报告：逐项跑一遍并核对结果。"""
    if not isinstance(engine, ScrollSyncEngine):
        engine = build_scrollsync(load_scrollsync(engine))
    checks = {}

    anchor = sws_paragraph_anchor(engine.left.heights, 137.0)
    checks["paragraph_anchor"] = anchor is not None and 0.0 <= anchor["progress"] <= 1.0

    ratio = sws_content_ratio(50.0, 1000.0, 200.0)
    checks["content_ratio"] = abs(ratio - 50.0 / 800.0) < 1e-9

    y = sws_manual_yield(now_ms=100.0, last_manual_ms=0.0)
    checks["manual_yield"] = y["paused"] and y["resume_at"] == YIELD_MS

    recalc = sws_height_recalc([100.0, 100.0], [100.0, 300.0], scroll_top=150.0)
    checks["height_recalc"] = abs(recalc["scroll_top"] - 250.0) < 1e-9

    aligned = sws_realign([100.0, 100.0], 150.0, [200.0, 200.0])
    checks["realign"] = abs(aligned["scroll_top"] - 300.0) < 1e-9

    throttled = sws_frame_throttle([(0.0, 1.0), (1.0, 2.0), (20.0, 3.0)])
    checks["frame_throttle"] = (throttled["processed"] == 2
                                and throttled["frames"][0][1] == 2.0)

    return {"ok": all(checks.values()), "checks": checks}


def fallback_scrollsync(engine=1):
    """锚点不可用（空文档等）时的比例回退同步。"""
    if not isinstance(engine, ScrollSyncEngine):
        engine = build_scrollsync(load_scrollsync(engine))
    leader = engine.pane(engine.leader_name)
    follower = engine.pane(engine.follower_name())
    ratio = sws_content_ratio(leader.scroll_top, leader.scroll_height, leader.viewport)
    target = _ratio_to_scroll(ratio, follower.scroll_height, follower.viewport)
    return {"mode": "ratio", "ratio": ratio, "scroll_top": target}


def determinism_scrollsync(seed=1):
    """确定性校验：同种子跑两遍完整场景，事件日志必须逐条一致。"""
    def _run():
        engine = build_scrollsync(load_scrollsync(seed))
        engine.toggle_sync(True, now_ms=0.0)
        for t in range(0, 200, 8):           # 半帧间隔，必然触发节流
            engine.on_scroll("left", float(t * 3), float(t))
        engine.flush_frame(200.0)
        engine.recalc_heights("left",
                              [h + (50.0 if i == 2 else 0.0)
                               for i, h in enumerate(engine.left.heights)])
        engine.on_scroll("right", 10.0, 240.0, manual=True)
        engine.on_scroll("left", 500.0, 300.0)
        return engine.log
    first, second = _run(), _run()
    return {"deterministic": first == second, "events": len(first)}


def replay_scrollsync(log_or_seed=1):
    """重放：按种子重建场景并回放事件流，返回最终渲染状态。"""
    seed = log_or_seed if isinstance(log_or_seed, (int, float)) else 1
    engine = build_scrollsync(load_scrollsync(int(seed)))
    engine.toggle_sync(True, now_ms=0.0)
    script = [
        ("scroll", "left", 120.0, 0.0, False),
        ("scroll", "left", 240.0, 4.0, False),    # 同帧，被节流
        ("scroll", "left", 360.0, 20.0, False),
        ("scroll", "right", 30.0, 40.0, True),    # 手动 -> 让出
        ("scroll", "left", 480.0, 60.0, False),   # 冷却期内，不跟随
        ("scroll", "left", 600.0, 900.0, False),  # 冷却结束，恢复同步
    ]
    for _, pane, top, t, manual in script:
        engine.on_scroll(pane, top, t, manual=manual)
    view = render_scrollsync(engine)
    view["replayed_events"] = len(script)
    view["status"] = engine.ui_status(now_ms=900.0)
    return view
