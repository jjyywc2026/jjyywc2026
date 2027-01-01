# pages/incubation.py
# -*- coding: utf-8 -*-
"""手机端「孵化室」：蛋篮 / 孵化仓 / 不停机队列 / 破壳待领。

结算与校验全部复用桌面端 incubation_service（拷进 pet_shared/），手机端只
负责展示与点击，所以两端的时间、品质、照料券、腐败口径不会各说各话。
"""

import asyncio
import datetime

import flet as ft

from pet_shared.db_shim import MobilePetDB
from pet_shared.incubation_service import IncubationService
from ui_components import show_toast

_BG = "#0B1220"
_BG2 = "#101B30"
_CARD = "#16213A"
_CARD_HI = "#1E2B49"
_LINE = "#28365A"
_GOLD = "#F2C15A"
_BLUE = "#5B9BFF"
_TEXT = "#E8EEF9"
_SUB = "#93A3BF"
_RED = "#FF6B6B"
_GREEN = "#4ADE80"
_PURPLE = "#B01EFF"
_DIM = "#24314F"

_QUALITY_COLOR = {
    "normal": "#9FB3CE",
    "silver": "#B0D4F6",
    "gold": "#F2C15A",
}


def _bar(pct, height=7, color=_GOLD):
    try:
        pct = max(0.0, min(1.0, float(pct)))
    except (TypeError, ValueError):
        pct = 0.0
    left = max(1, int(round(pct * 100)))
    right = max(1, 100 - left)
    return ft.Row([
        ft.Container(height=height, expand=left, bgcolor=color, border_radius=height),
        ft.Container(height=height, expand=right, bgcolor=_DIM, border_radius=height),
    ], spacing=2)


def _btn(text, on_click, bg=_CARD_HI, fg=_TEXT, expand=True, disabled=False,
         height=42):
    return ft.Container(
        content=ft.Text(text, size=13, color=fg if not disabled else "#6B7A96",
                        weight=ft.FontWeight.W_600, no_wrap=True),
        height=height, expand=expand, bgcolor=bg if not disabled else "#1A2338",
        border_radius=11, alignment=ft.alignment.center,
        on_click=None if disabled else on_click, ink=not disabled,
    )


def _fmt_remain(seconds):
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return "—"
    if seconds <= 0:
        return "即将破壳"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days} 天 {hours} 小时"
    if hours:
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分 {rest % 60} 秒"


def _qcolor(quality_key):
    return _QUALITY_COLOR.get(str(quality_key or "normal"), "#9FB3CE")


class IncubationPage:
    """全屏孵化室：从首页入口以 overlay 打开，返回时移除自己。"""

    TAB_SLOTS = "slots"
    TAB_BASKET = "basket"
    TAB_PENDING = "pending"

    def __init__(self, page: ft.Page, user_data: dict):
        self.page = page
        self.user_data = user_data or {}
        try:
            self.uid = int(self.user_data.get("id") or 0)
        except (TypeError, ValueError):
            self.uid = 0
        self.db = MobilePetDB(getattr(page, "_db", None))
        self.service = IncubationService(self.db, self.uid)

        self.state = {}
        self.tab = self.TAB_SLOTS
        self._busy = False
        self._mounted = False
        self._tickers = []          # [(Text, 剩余秒数)]
        self._tick_task_running = False

        self._content = ft.Column(spacing=10, scroll=ft.ScrollMode.ADAPTIVE,
                                  expand=True)
        self._header_sub = ft.Text("正在读取…", size=10, color="#B9C7DE",
                                   no_wrap=True)
        self.root = ft.Container(
            expand=True, bgcolor=_BG, visible=True,
            content=ft.Column(spacing=0, expand=True, controls=[
                ft.Container(
                    padding=ft.padding.only(left=8, right=12, top=8, bottom=8),
                    content=ft.Row([
                        ft.IconButton(ft.Icons.ARROW_BACK, icon_size=20,
                                      icon_color=_TEXT, on_click=self._on_back,
                                      tooltip="返回"),
                        ft.Column([
                            ft.Text("孵化室", size=17, color=_TEXT,
                                    weight=ft.FontWeight.BOLD, no_wrap=True),
                            self._header_sub,
                        ], spacing=0, tight=True, expand=True),
                        ft.IconButton(ft.Icons.REFRESH, icon_size=19,
                                      icon_color=_SUB, on_click=self._on_refresh,
                                      tooltip="重新读取"),
                    ], spacing=2,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ),
                ft.Container(expand=True,
                             padding=ft.padding.only(left=14, right=14, bottom=14),
                             content=self._content),
            ]),
        )

    # ================================================================ 生命周期
    def open(self):
        try:
            if self.root not in self.page.overlay:
                self.page.overlay.append(self.root)
            self._mounted = True
            self._show_loading("正在打开孵化室…")
            self.page.update()
        except Exception as exc:
            show_toast(self.page, f"打开孵化室失败：{exc}", kind="error")
            return self
        self.page.run_task(self.reload)
        return self

    def close(self):
        self._mounted = False
        self._tickers = []
        try:
            if self.root in self.page.overlay:
                self.page.overlay.remove(self.root)
            self.page.update()
        except Exception:
            pass

    def _on_back(self, e=None):
        if self.tab != self.TAB_SLOTS:
            self.tab = self.TAB_SLOTS
            self._render()
            return
        self.close()

    def _on_refresh(self, e=None):
        self.page.run_task(self.reload)

    # ================================================================ 数据
    async def reload(self):
        if self._busy:
            return
        self._busy = True
        self._show_loading("正在同步孵化进度…")
        try:
            state = await asyncio.to_thread(self.service.load)
            self.state = state or {}
        except Exception as exc:
            self._busy = False
            self._show_error(str(exc))
            return
        self._busy = False
        self._render()

    async def _run(self, hint, fn):
        if self._busy:
            return None
        self._busy = True
        self._header_sub.value = hint
        try:
            self.page.update()
        except Exception:
            pass
        try:
            return await asyncio.to_thread(fn)
        except Exception as exc:
            show_toast(self.page, f"{hint}失败：{exc}", kind="error")
            return None
        finally:
            self._busy = False

    def _apply(self, result, ok_kind="success"):
        """服务层统一返回 (ok, msg, state)，成功时把最新 state 贴回界面。"""
        if not result:
            self._render()
            return
        ok, msg, state = (list(result) + [None, None, None])[:3]
        if isinstance(state, dict) and state.get("slots") is not None:
            self.state = state
        show_toast(self.page, msg or ("完成" if ok else "操作未完成"),
                   kind=ok_kind if ok else "warn")
        self._render()

    # ================================================================ 动作
    def _on_start_egg(self, egg_uid):
        slots = [s for s in self.state.get("slots") or [] if s.get("unlocked")]

        def _pick(slot_no):
            self.page.close(self._sheet_ref)

            async def _flow():
                res = await self._run(
                    "正在放入孵化仓…",
                    lambda: self.service.start(slot_no, egg_uid, state=self.state))
                self._apply(res)

            self.page.run_task(_flow)

        rows = []
        for slot in slots:
            busy = bool(slot.get("egg"))
            queue = slot.get("queue") or []
            queue_max = int(slot.get("queue_max") or 0)
            full = busy and len(queue) >= queue_max
            label = ("空仓 · 立即开孵" if not busy
                     else f"排队 {len(queue)}/{queue_max}")
            rows.append(ft.Container(
                padding=12, border_radius=12, bgcolor=_CARD,
                on_click=None if full else (lambda _, n=int(slot.get("slot")): _pick(n)),
                content=ft.Row([
                    ft.Text(f"第 {int(slot.get('slot') or 0)} 仓", size=13,
                            color=_TEXT, weight=ft.FontWeight.W_600),
                    ft.Container(expand=True),
                    ft.Text("已满" if full else label, size=11,
                            color=_RED if full else _SUB),
                ], spacing=8)))
        self._sheet_ref = ft.BottomSheet(
            content=ft.Container(
                padding=ft.padding.all(16), bgcolor=_BG2,
                content=ft.Column([
                    ft.Text("放进哪个仓？", size=15, color=_TEXT,
                            weight=ft.FontWeight.BOLD),
                    ft.Text("空仓立刻开孵，已有蛋的仓会按仓等级排队。", size=10.5,
                            color=_SUB),
                    ft.Container(height=6),
                ] + rows, spacing=8)),
            is_scroll_controlled=False, enable_drag=True)
        self.page.open(self._sheet_ref)

    def _on_fill_queue(self, slot_no):
        async def _flow():
            res = await self._run(
                "正在补满队列…",
                lambda: self.service.fill_queue(int(slot_no), state=self.state))
            self._apply(res)

        self.page.run_task(_flow)

    def _on_retrieve(self, slot_no, egg_uid):
        async def _flow():
            res = await self._run(
                "正在取出队列里的蛋…",
                lambda: self.service.retrieve_queue(
                    int(slot_no), egg_uid, state=self.state))
            self._apply(res)

        self.page.run_task(_flow)

    def _on_collect_slot(self, slot_no):
        async def _flow():
            res = await self._run(
                "正在迎回灵宠…",
                lambda: self.service.collect(int(slot_no), state=self.state))
            self._apply(res)

        self.page.run_task(_flow)

    def _on_collect_pending(self, egg_uid):
        async def _flow():
            res = await self._run(
                "正在迎回灵宠…",
                lambda: self.service.collect_pending(egg_uid, state=self.state))
            self._apply(res)

        self.page.run_task(_flow)

    def _on_collect_all(self, e=None):
        async def _flow():
            res = await self._run("正在全部迎回…",
                                  lambda: self.service.collect_all(state=self.state))
            self._apply(res)

        self.page.run_task(_flow)

    def _on_break_egg(self, egg_uid):
        async def _flow():
            res = await self._run(
                "正在碎蛋…",
                lambda: self.service.break_egg(egg_uid, state=self.state))
            self._apply(res, ok_kind="info")

        self.page.run_task(_flow)

    def _on_open_ticket(self, slot_no):
        async def _flow():
            res = await self._run(
                "正在启用照料券…",
                lambda: self.service.open_care_ticket(int(slot_no), state=self.state))
            if not res:
                self._render()
                return
            ok, msg, state, event = (list(res) + [None] * 4)[:4]
            if isinstance(state, dict):
                self.state = state
            show_toast(self.page, msg or ("照料事件来了" if ok else "暂无可用照料券"),
                       kind="info" if ok else "warn")
            self._render()
            if ok and event:
                self._open_care_sheet(int(slot_no), event)

        self.page.run_task(_flow)

    def _on_care(self, slot_no, item_key):
        async def _flow():
            try:
                self.page.close(self._care_sheet_ref)
            except Exception:
                pass
            res = await self._run(
                "正在照料…",
                lambda: self.service.care(int(slot_no), item_key, state=self.state))
            self._apply(res)

        self.page.run_task(_flow)

    def _on_abandon_care(self, slot_no):
        async def _flow():
            try:
                self.page.close(self._care_sheet_ref)
            except Exception:
                pass
            res = await self._run(
                "正在放弃照料…",
                lambda: self.service.abandon_care(slot=int(slot_no), state=self.state))
            self._apply(res, ok_kind="info")

        self.page.run_task(_flow)

    def _open_care_sheet(self, slot_no, event=None):
        slot = next((s for s in self.state.get("slots") or []
                     if int(s.get("slot") or 0) == int(slot_no)), None)
        active = (slot or {}).get("active_care") or event or {}
        care_items = self.state.get("care_items") or {}
        keys = list(active.get("item_keys") or [active.get("item_key")] or [])
        rows = []
        for key in keys:
            if not key:
                continue
            info = dict(care_items.get(key) or {})
            name = info.get("name") or key
            owned = int(info.get("quantity") or 0)
            rows.append(ft.Container(
                padding=12, border_radius=12, bgcolor=_CARD,
                on_click=None if owned <= 0 else (
                    lambda _, k=key: self._on_care(slot_no, k)),
                content=ft.Row([
                    ft.Column([
                        ft.Text(name, size=13, color=_TEXT,
                                weight=ft.FontWeight.W_600),
                        ft.Text(str(info.get("description") or active.get("hint") or ""),
                                size=9.5, color=_SUB, max_lines=2),
                    ], spacing=2, expand=True),
                    ft.Text(f"有 {owned}", size=11,
                            color=_GREEN if owned > 0 else "#6B7A96"),
                ], spacing=8)))
        self._care_sheet_ref = ft.BottomSheet(
            content=ft.Container(
                padding=ft.padding.all(16), bgcolor=_BG2,
                content=ft.Column([
                    ft.Row([
                        ft.Text(str(active.get("title") or "照料事件"), size=15,
                                color=_TEXT, weight=ft.FontWeight.BOLD, expand=True),
                        ft.Text(_fmt_remain(active.get("remain")), size=11,
                                color=_RED),
                    ]),
                    ft.Text(str(active.get("hint") or ""), size=10.5, color=_SUB),
                    ft.Container(height=4),
                ] + rows + [
                    ft.Container(height=4),
                    ft.Row([
                        _btn("放弃这次照料", lambda e: self._on_abandon_care(slot_no),
                             bg="#3A1D24", fg="#FFB4B4", height=44),
                    ]),
                    ft.Text("放弃会把这张券记为已用；超时只是结束本次事件，券还回来。",
                            size=9.5, color="#6B7A96"),
                ], spacing=8)),
            is_scroll_controlled=False, enable_drag=True)
        self.page.open(self._care_sheet_ref)

    # ================================================================ 渲染
    def _set(self, controls):
        self._content.controls = controls
        try:
            self.page.update()
        except Exception:
            pass

    def _show_loading(self, text):
        self._header_sub.value = text
        if self.state:
            try:
                self.page.update()
            except Exception:
                pass
            return
        self._set([
            ft.Container(height=40),
            ft.Row([ft.ProgressRing(width=22, height=22, stroke_width=2.4,
                                    color=_GOLD),
                    ft.Text(text, size=13, color=_SUB)], spacing=10,
                   alignment=ft.MainAxisAlignment.CENTER),
            ft.Container(height=40),
        ])

    def _show_error(self, message):
        self._header_sub.value = "读取失败"
        self._set([
            ft.Container(height=20),
            ft.Container(bgcolor=_CARD, border_radius=14, padding=14,
                         content=ft.Column([
                             ft.Row([ft.Icon(ft.Icons.ERROR_OUTLINE, size=18,
                                             color=_RED),
                                     ft.Text("孵化室读取失败", size=14, color=_TEXT,
                                             weight=ft.FontWeight.W_600)], spacing=8),
                             ft.Text(str(message), size=11.5, color=_SUB),
                         ], spacing=8)),
            _btn("重试", self._on_refresh, bg=_GOLD, fg="#1A1206", height=44),
        ])

    def _render(self):
        if not self._mounted:
            return
        state = self.state or {}
        room = state.get("room") or {}
        basket = room.get("basket_eggs") or []
        pending = [p for p in (state.get("pending") or []) if not p.get("spoiled")]
        claimable = [p for p in pending if not p.get("grove_only")]
        slots = state.get("slots") or []
        self._header_sub.value = (
            f"Lv.{int(room.get('level') or 0)} · 蛋篮 {len(basket)}/"
            f"{int(room.get('basket_capacity') or 0)} · 待领 {len(claimable)}"
            if state else "正在读取…")
        self._tickers = []
        controls = [self._room_card(room, basket, claimable)]
        controls.append(self._tabs(len(slots), len(basket), len(pending)))
        if self.tab == self.TAB_BASKET:
            controls.extend(self._basket_cards(basket, room))
        elif self.tab == self.TAB_PENDING:
            controls.extend(self._pending_cards(pending, claimable))
        else:
            controls.extend(self._slot_cards(slots))
        self._set(controls)
        if self._tickers:
            self.page.run_task(self._tick_loop)

    def _room_card(self, room, basket, pending):
        nest = room.get("nest") or {}
        durability = int(nest.get("durability") or 0)
        durability_max = int(nest.get("durability_max") or 0) or 1
        speed = float(room.get("speed") or 0)
        return ft.Container(
            padding=15, border_radius=16, bgcolor=_CARD,
            border=ft.border.all(1, _LINE),
            content=ft.Column([
                ft.Row([
                    ft.Column([
                        ft.Text("星辉温室", size=12, color=_SUB),
                        ft.Row([
                            ft.Text(f"Lv.{int(room.get('level') or 0)}", size=26,
                                    color=_GOLD, weight=ft.FontWeight.BOLD),
                            ft.Text(f"孵化提速 {speed:.0f}%", size=11, color=_GREEN),
                        ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.END),
                    ], spacing=2, expand=True),
                    ft.Column([
                        ft.Text(f"蛋篮 {len(basket)}/{int(room.get('basket_capacity') or 0)}",
                                size=11, color=_TEXT),
                        ft.Text(f"待领 {len(pending)} 枚", size=11,
                                color=_GOLD if pending else _SUB),
                    ], spacing=2, horizontal_alignment=ft.CrossAxisAlignment.END),
                ], spacing=8),
                ft.Container(height=10),
                ft.Row([
                    ft.Text("暖巢耐久", size=10, color=_SUB),
                    ft.Container(expand=True),
                    ft.Text(f"{durability}/{durability_max}", size=10, color=_SUB),
                ]),
                ft.Container(height=4),
                _bar(durability / durability_max if durability_max else 0,
                     color=_GREEN if durability > durability_max * 0.3 else _RED),
                ft.Container(height=8),
                ft.Row([
                    ft.Text(f"碎片 {int(float(room.get('shards') or 0))}", size=10.5,
                            color=_BLUE),
                    ft.Text(f"蛋液 {int(room.get('egg_liquid') or 0)}", size=10.5,
                            color="#7BD0C8"),
                    ft.Container(expand=True),
                    ft.Text(f"四宝产出 · {nest.get('interval_hours') or '-'} 小时/枚",
                            size=10, color="#6B7A96"),
                ], spacing=10),
            ], spacing=0))

    def _tabs(self, slot_count, basket_count, pending_count):
        def _one(label, key, count):
            active = self.tab == key
            return ft.Container(
                expand=True, height=36, border_radius=10,
                bgcolor=_CARD_HI if active else _BG2,
                border=ft.border.all(1, _GOLD if active else _LINE),
                alignment=ft.alignment.center,
                on_click=lambda _: self._switch(key),
                content=ft.Text(f"{label} {count}", size=12,
                                color=_TEXT if active else _SUB,
                                weight=ft.FontWeight.W_600 if active else None,
                                no_wrap=True))
        return ft.Row([
            _one("孵化仓", self.TAB_SLOTS, slot_count),
            _one("蛋篮", self.TAB_BASKET, basket_count),
            _one("待领", self.TAB_PENDING, pending_count),
        ], spacing=8)

    def _switch(self, key):
        self.tab = key
        self._render()

    # ---------------------------------------------------------------- 孵化仓
    def _slot_cards(self, slots):
        if not slots:
            return [self._empty_card("还没有解锁的孵化仓")]
        out = []
        for slot in slots:
            out.append(self._slot_card(slot))
        return out

    def _slot_card(self, slot):
        no = int(slot.get("slot") or 0)
        if not slot.get("unlocked"):
            return ft.Container(
                padding=14, border_radius=14, bgcolor=_BG2,
                border=ft.border.all(1, _LINE),
                content=ft.Row([
                    ft.Icon(ft.Icons.LOCK_OUTLINE, size=16, color="#6B7A96"),
                    ft.Text(f"第 {no} 仓 · Lv.{int(slot.get('unlock_level') or 0)} 解锁",
                            size=12, color=_SUB),
                ], spacing=8))
        egg = slot.get("egg") or {}
        queue = slot.get("queue") or []
        active = slot.get("active_care")
        if not egg:
            return ft.Container(
                padding=14, border_radius=14, bgcolor=_BG2,
                border=ft.border.all(1, _LINE),
                content=ft.Column([
                    ft.Row([
                        ft.Text(f"第 {no} 仓", size=12.5, color=_TEXT,
                                weight=ft.FontWeight.W_600, expand=True),
                        ft.Text("空仓", size=10.5, color=_SUB),
                    ]),
                    ft.Container(height=6),
                    ft.Text("从蛋篮放一枚蛋进来就会立刻开孵。", size=10.5, color=_SUB),
                    ft.Container(height=8),
                    _btn("去蛋篮选蛋", lambda _: self._switch(self.TAB_BASKET),
                         bg=_CARD_HI, height=38),
                ], spacing=0))
        quality = str(egg.get("quality") or "normal")
        name = str(egg.get("name") or "灵蛋")
        progress = float(slot.get("progress") or 0)
        remain = int(slot.get("remain") or 0)
        state_label = str(slot.get("state_label") or "")
        spoil_remain = int(slot.get("spoil_remain") or 0)
        ticket_available = int(slot.get("care_ticket_available") or 0)
        pending_for_slot = int(slot.get("pending_count") or 0)
        queue_max = int(slot.get("queue_max") or 0)

        head = ft.Row([
            ft.Container(width=8, height=8, border_radius=4,
                         bgcolor=_qcolor(quality)),
            ft.Text(f"第 {no} 仓 · {name}", size=12.5, color=_TEXT,
                    weight=ft.FontWeight.W_600, expand=True),
            ft.Text(f"★{int(egg.get('star') or 0) or ''}" if egg.get("star") else "",
                    size=10, color=_GOLD),
        ], spacing=6)

        remain_text = ft.Text(
            "待领取" if pending_for_slot else _fmt_remain(remain), size=10.5,
            color=_GOLD if pending_for_slot else _SUB)
        self._tickers.append((remain_text, remain, pending_for_slot))

        body = [
            head,
            ft.Container(height=8),
            _bar(progress, color=_qcolor(quality)),
            ft.Container(height=5),
            ft.Row([
                ft.Text(f"{progress * 100:.0f}%", size=10.5, color=_SUB),
                ft.Container(expand=True),
                remain_text,
            ]),
        ]
        if spoil_remain and not pending_for_slot:
            body.append(ft.Text(f"腐败倒计时 {_fmt_remain(spoil_remain)}",
                                size=9.5, color=_RED))

        chips = []
        if ticket_available:
            chips.append(ft.Container(
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
                bgcolor="#2A2140", border_radius=9,
                content=ft.Text(f"照料券 {ticket_available} 张待用", size=10,
                                color="#FFD79A")))
        if active:
            chips.append(ft.Container(
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
                bgcolor="#3A1D24", border_radius=9,
                content=ft.Text(f"照料中 · {active.get('name') or ''}",
                                size=10, color="#FFB4B4")))
        if queue:
            chips.append(ft.Container(
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
                bgcolor="#1F2C4A", border_radius=9,
                content=ft.Text(f"排队 {len(queue)}/{queue_max}", size=10,
                                color="#9FB3CE")))
        if chips:
            body.extend([ft.Container(height=6),
                         ft.Row(chips, spacing=6, wrap=True, run_spacing=6)])

        actions = []
        if pending_for_slot:
            actions.append(_btn("领取这枚", lambda _: self._on_collect_slot(no),
                                bg=_GOLD, fg="#1A1206", height=40))
        elif active:
            actions.append(_btn("去照料", lambda _: self._open_care_sheet(no),
                                bg="#3A2E58", fg="#FFE1A6", height=40))
        elif ticket_available:
            actions.append(_btn("开照料事件", lambda _: self._on_open_ticket(no),
                                bg="#3A2E58", fg="#FFE1A6", height=40))
        if queue_max and len(queue) < queue_max and not pending_for_slot:
            actions.append(_btn("补满队列", lambda _: self._on_fill_queue(no),
                                bg=_CARD_HI, height=40))
        if actions:
            body.extend([ft.Container(height=8), ft.Row(actions, spacing=8)])

        if queue:
            rows = []
            for pos, item in enumerate(queue, start=1):
                rows.append(ft.Row([
                    ft.Text(f"{pos}", size=10, color=_SUB, width=14),
                    ft.Text(str(item.get("name") or "灵蛋"), size=11, color=_TEXT,
                            expand=True),
                    ft.Text(_fmt_remain(item.get("remain") or 0), size=9.5,
                            color="#6B7A96"),
                    ft.TextButton("取出",
                                  on_click=lambda _, uid=str(item.get("egg_uid") or ""): self._on_retrieve(no, uid),
                                  style=ft.ButtonStyle(color=_BLUE,
                                                       padding=ft.padding.all(2))),
                ], spacing=4))
            body.extend([ft.Container(height=6),
                         ft.Container(
                             padding=ft.padding.symmetric(horizontal=2, vertical=2),
                             content=ft.Column([
                                 ft.Text("等待队列（按仓等级排序）", size=9.5, color=_SUB)
                             ] + rows, spacing=2))])

        return ft.Container(
            padding=14, border_radius=14, bgcolor=_CARD,
            border=ft.border.all(1, _LINE),
            content=ft.Column(body, spacing=0))

    # ---------------------------------------------------------------- 蛋篮
    def _basket_cards(self, basket, room):
        if not basket:
            return [self._empty_card("蛋篮是空的 · 去灵宠阁收蛋或等巢里出蛋")]
        out = [ft.Container(
            padding=10, border_radius=12, bgcolor=_BG2,
            content=ft.Text(f"蛋篮 {len(basket)}/{int(room.get('basket_capacity') or 0)} · "
                            "点「放入」选择仓，或直接碎蛋换碎片与蛋液",
                            size=10, color=_SUB))]
        for egg in basket:
            quality = str(egg.get("quality") or egg.get("egg_quality") or "normal")
            uid = str(egg.get("egg_uid") or "")
            minutes = int(egg.get("minutes") or 0)
            dur = "—"
            if minutes:
                hours, mins = divmod(minutes, 60)
                dur = f"{hours} 小时 {mins} 分".strip() if hours else f"{mins} 分"
            spoil = int(egg.get("spoil_remain") or 0)
            out.append(ft.Container(
                padding=13, border_radius=14, bgcolor=_CARD,
                border=ft.border.all(1, _LINE),
                content=ft.Column([
                    ft.Row([
                        ft.Container(width=8, height=8, border_radius=4,
                                     bgcolor=_qcolor(quality)),
                        ft.Text(str(egg.get("name") or "灵蛋"), size=12.5,
                                color=_TEXT, weight=ft.FontWeight.W_600, expand=True),
                        ft.Text(dur, size=10.5, color=_SUB),
                    ], spacing=6),
                    *([ft.Text(f"腐败倒计时 {_fmt_remain(spoil)}", size=9.5,
                               color=_RED)] if spoil else []),
                    ft.Container(height=8),
                    ft.Row([
                        _btn("放入孵化仓", lambda _, u=uid: self._on_start_egg(u),
                             bg=_GOLD, fg="#1A1206", height=38),
                        _btn("碎蛋换材料", lambda _, u=uid: self._on_break_egg(u),
                             bg="#2A2140", fg="#FFB4B4", height=38),
                    ], spacing=8),
                ], spacing=0)))
        return out

    # ---------------------------------------------------------------- 待领
    def _pending_cards(self, pending, claimable=None):
        claimable = pending if claimable is None else claimable
        if not pending:
            return [self._empty_card("暂时没有破壳待领的灵宠")]
        head_children = [
            ft.Text(
                (f"{len(claimable)} 枚等你迎回" if claimable
                 else "都已转入觅宠境，去觅宠境领取"),
                size=10.5, color=_SUB, expand=True),
        ]
        if claimable:
            head_children.append(
                ft.TextButton("全部领取", on_click=self._on_collect_all,
                              style=ft.ButtonStyle(color=_GOLD)))
        out = [ft.Container(
            padding=10, border_radius=12, bgcolor=_BG2,
            content=ft.Row(head_children))]
        for item in pending:
            quality = str(item.get("quality") or "normal")
            uid = str(item.get("egg_uid") or "")
            tears = int(item.get("spoil_remain") or 0)
            grove_only = bool(item.get("grove_only"))
            out.append(ft.Container(
                padding=13, border_radius=14, bgcolor=_CARD,
                border=ft.border.all(1, _LINE),
                content=ft.Column([
                    ft.Row([
                        ft.Container(width=8, height=8, border_radius=4,
                                     bgcolor=_qcolor(quality)),
                        ft.Text(str(item.get("name") or "灵蛋"), size=12.5,
                                color=_TEXT, weight=ft.FontWeight.W_600, expand=True),
                        ft.Text("已转觅宠境" if grove_only else "待领取", size=10,
                                color=_SUB if grove_only else _GOLD),
                    ], spacing=6),
                    ft.Text(f"破壳于 {str(item.get('completed_at') or '')[:16]}",
                            size=9.5, color="#6B7A96"),
                    ft.Container(height=8),
                    ft.Row([
                        _btn("迎回灵宠", lambda _, u=uid: self._on_collect_pending(u),
                             bg=_GOLD, fg="#1A1206", height=38,
                             disabled=grove_only),
                    ]),
                    *([ft.Text("这枚已转入觅宠境，要去觅宠境领取。", size=9.5,
                               color="#6B7A96")] if grove_only else []),
                ], spacing=0)))
        return out

    def _empty_card(self, text):
        return ft.Container(
            padding=18, border_radius=14, bgcolor=_BG2,
            content=ft.Text(text, size=11.5, color=_SUB,
                            text_align=ft.TextAlign.CENTER))

    # ---------------------------------------------------------------- 倒计时
    async def _tick_loop(self):
        if self._tick_task_running:
            return
        self._tick_task_running = True
        try:
            while self._mounted and self._tickers:
                await asyncio.sleep(1.0)
                if not self._mounted:
                    return
                changed = False
                for text_obj, remain, pending in list(self._tickers):
                    if pending:
                        continue
                    remain -= 1
                    try:
                        text_obj.value = _fmt_remain(max(0, remain))
                        text_obj.update()
                        changed = True
                    except Exception:
                        return
                    self._tickers = [(t, r - 1 if t is text_obj else r, p)
                                     for t, r, p in self._tickers]
                if not changed:
                    return
        finally:
            self._tick_task_running = False


def open_incubation(page: ft.Page, user_data: dict):
    try:
        return IncubationPage(page, user_data).open()
    except Exception as exc:
        show_toast(page, f"打开孵化室失败：{exc}", kind="error")
        return None

