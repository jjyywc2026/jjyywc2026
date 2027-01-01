# pages/pet_chest.py
# -*- coding: utf-8 -*-
"""手机端「灵宠宝匣」：普通开箱 + 贪心连环，口径与桌面端完全一致。

结算逻辑不在这里重写：直接复用桌面端已验收的 pet_chest_service（拷进
pet_shared/，用 MobilePetDB 这层薄适配桥到手机端 Turso 客户端）。这样两端
的点数、爆率、倍率、砸爆没收口径只有一份代码。
"""

import asyncio
import datetime

import flet as ft

from pet_shared.db_shim import MobilePetDB
from pet_shared.pet_chest_service import ChestService, chain_multiplier
from ui_components import show_toast

# ---------------------------------------------------------------- 配色
_BG = "#0B1220"
_BG2 = "#0F1B31"
_CARD = "#16213A"
_CARD_HI = "#1E2B49"
_LINE = "#28365A"
_GOLD = "#F2C15A"
_GOLD_DEEP = "#C8922F"
_BLUE = "#5B9BFF"
_TEXT = "#E8EEF9"
_SUB = "#93A3BF"
_RED = "#FF6B6B"
_GREEN = "#4ADE80"
_DIM = "#24314F"

_SOURCE_LABEL = {
    "english": "英语答题",
    "word": "单词答题",
    "cihai": "辞海答题",
    "guoxue": "国学答题",
    "question": "答题",
    "chest": "开箱",
}

_VIEW_HOME = "home"
_VIEW_CHAIN = "chain"


def _fmt_int(value) -> str:
    try:
        return f"{int(round(float(value or 0))):,}"
    except (TypeError, ValueError):
        return "0"


def _qty_text(reward) -> str:
    name = str((reward or {}).get("name") or "奖励")
    qty = max(1, int((reward or {}).get("quantity") or 1))
    return f"{name} ×{qty}"


def _split_time(text) -> str:
    text = str(text or "")
    if len(text) >= 16:
        return text[5:16]
    return text


def _bar(pct, height=8, color=_GOLD):
    """细进度条：两段 expand 容器拼，不依赖固定宽度。"""
    try:
        pct = max(0.0, min(1.0, float(pct)))
    except (TypeError, ValueError):
        pct = 0.0
    left = max(1, int(round(pct * 100)))
    right = max(1, 100 - left)
    return ft.Row(
        [
            ft.Container(height=height, expand=left, bgcolor=color, border_radius=height),
            ft.Container(height=height, expand=right, bgcolor=_DIM, border_radius=height),
        ],
        spacing=2,
    )


def _btn(text, on_click, bg=_CARD_HI, fg=_TEXT, expand=True, disabled=False,
         height=46, subtle=None):
    label = ft.Text(text, size=14, color=fg if not disabled else "#6B7A96",
                    weight=ft.FontWeight.W_600, no_wrap=True)
    return ft.Container(
        content=label,
        height=height,
        expand=expand,
        bgcolor=bg if not disabled else "#1A2338",
        border_radius=12,
        alignment=ft.alignment.center,
        on_click=None if disabled else on_click,
        border=None if subtle is None else ft.border.all(1, subtle),
        ink=not disabled,
    )


class PetChestPage:
    """全屏宝匣页：从首页入口以 overlay 方式打开，返回时移除自己。"""

    def __init__(self, page: ft.Page, user_data: dict):
        self.page = page
        self.user_data = user_data or {}
        try:
            self.uid = int(self.user_data.get("id") or 0)
        except (TypeError, ValueError):
            self.uid = 0
        self.client = getattr(page, "_db", None)
        self.db = MobilePetDB(self.client)
        self.service = ChestService(self.db, self.uid)

        self.data = {}
        self.view = _VIEW_HOME
        self.result = None          # 普通开箱结果 / 连环结算结果
        self._busy = False
        self._mounted = False

        self._content = ft.Column(spacing=10, scroll=ft.ScrollMode.ADAPTIVE,
                                  expand=True)
        self._header_sub = ft.Text("正在读取…", size=10, color="#B9C7DE",
                                   no_wrap=True)
        self.root = ft.Container(
            expand=True,
            bgcolor=_BG,
            visible=True,
            content=ft.Column(
                spacing=0,
                expand=True,
                controls=[
                    ft.Container(
                        padding=ft.padding.only(left=8, right=12, top=8, bottom=10),
                        content=ft.Row(
                            [
                                ft.IconButton(
                                    ft.Icons.ARROW_BACK, icon_size=20,
                                    icon_color=_TEXT, on_click=self._on_back,
                                    tooltip="返回"),
                                ft.Column(
                                    [
                                        ft.Text("灵宠宝匣", size=17, color=_TEXT,
                                                weight=ft.FontWeight.BOLD,
                                                no_wrap=True),
                                        self._header_sub,
                                    ],
                                    spacing=0, tight=True, expand=True),
                                ft.IconButton(
                                    ft.Icons.REFRESH, icon_size=19,
                                    icon_color=_SUB, on_click=self._on_refresh,
                                    tooltip="重新读取"),
                            ],
                            spacing=2,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                    ),
                    ft.Container(
                        expand=True,
                        padding=ft.padding.only(left=14, right=14, bottom=14),
                        content=self._content,
                    ),
                ],
            ),
        )

    # ================================================================ 生命周期
    def open(self):
        """挂到 page.overlay 最上层并开始读数据。"""
        try:
            overlay = self.page.overlay
            if self.root not in overlay:
                overlay.append(self.root)
            self._mounted = True
            self._show_loading("正在读取宝匣…")
            self.page.update()
        except Exception as exc:
            show_toast(self.page, f"打开宝匣失败：{exc}", kind="error")
            return self
        self.page.run_task(self.reload)
        return self

    def close(self):
        self._mounted = False
        try:
            if self.root in self.page.overlay:
                self.page.overlay.remove(self.root)
            self.page.update()
        except Exception:
            pass

    def _on_back(self, e=None):
        if self.view != _VIEW_HOME:
            self.view = _VIEW_HOME
            self.result = None
            self._render()
            return
        self.close()

    def _on_refresh(self, e=None):
        self.page.run_task(self.reload)

    # ================================================================ 数据
    def _load_sync(self) -> dict:
        """一次读到首屏要的全部数据；能合并的都让服务层合并成 pipeline。"""
        svc = self.service
        snap = svc.snapshot()
        meta = svc.meta()
        chain = svc.chain_state()
        ledger = svc.ledger(8)
        return {"snap": snap, "meta": meta, "chain": chain, "ledger": ledger}

    async def reload(self):
        if self._busy:
            return
        self._busy = True
        self._show_loading("正在读取宝匣…")
        try:
            data = await asyncio.to_thread(self._load_sync)
            self.data = data
        except Exception as exc:
            self._busy = False
            self._show_error(str(exc))
            return
        self._busy = False
        self.result = None
        self.view = _VIEW_CHAIN if self.data.get("chain") else _VIEW_HOME
        self._render()

    async def _run(self, hint, fn):
        """统一跑一次服务层调用：置忙 → 线程里执行 → 解除。"""
        if self._busy:
            return None
        self._busy = True
        self._show_loading(hint)
        try:
            return await asyncio.to_thread(fn)
        except Exception as exc:
            show_toast(self.page, f"{hint}失败：{exc}", kind="error")
            return None
        finally:
            self._busy = False

    # ================================================================ 动作
    def _on_open_one(self, e=None):
        snap = self.data.get("snap") or {}
        if int(snap.get("ready") or 0) <= 0:
            show_toast(self.page, "点数还不够开 1 箱", kind="warn")
            return
        bonus = snap.get("bonus_pct")

        async def _flow():
            res = await self._run(
                "正在抡锤开箱…",
                lambda: self.service.open_one(bonus_pct=bonus))
            if not res:
                self._render()
                return
            ok, msg, detail = res
            if not ok:
                show_toast(self.page, msg, kind="warn")
                self._render()
                return
            self._absorb(detail)
            self.result = {
                "kind": "open", "msg": msg,
                "rewards": (detail or {}).get("rewards") or [],
                "seq": (detail or {}).get("chest_seq"),
            }
            self.view = _VIEW_HOME
            self._render()
            show_toast(self.page, msg, kind="success")

        self.page.run_task(_flow)

    def _on_open_all(self, e=None):
        snap = self.data.get("snap") or {}
        ready = int(snap.get("ready") or 0)
        if ready <= 0:
            show_toast(self.page, "点数还不够开 1 箱", kind="warn")
            return
        bonus = snap.get("bonus_pct")
        limit = max(1, min(100, ready))

        async def _flow():
            res = await self._run(
                f"正在连开 {limit} 箱…",
                lambda: self.service.open_all(bonus_pct=bonus, limit=limit))
            if not res:
                self._render()
                return
            ok, msg, detail = res
            detail = detail if isinstance(detail, dict) else {}
            if detail.get("snapshot"):
                self.data["snap"] = detail["snapshot"]
            if not ok:
                show_toast(self.page, msg, kind="warn")
            else:
                merged = {}
                for reward in detail.get("rewards") or []:
                    name = str(reward.get("name") or "奖励")
                    merged[name] = merged.get(name, 0) + max(
                        1, int(reward.get("quantity") or 1))
                self.result = {
                    "kind": "open_all", "msg": msg,
                    "count": int(detail.get("opened") or 0),
                    "rewards": [{"name": name, "quantity": qty}
                                for name, qty in merged.items()],
                }
                show_toast(self.page, msg, kind="success")
            self.view = _VIEW_HOME
            self._render()

        self.page.run_task(_flow)

    def _on_chain_start(self, e=None):
        snap = self.data.get("snap") or {}
        if int(snap.get("ready") or 0) <= 0:
            show_toast(self.page, "点数还不够开 1 箱", kind="warn")
            return

        async def _flow():
            res = await self._run(
                "正在锁箱…", lambda: self.service.chain_start())
            if not res:
                self._render()
                return
            ok, msg, payload = res
            if not ok or not payload:
                show_toast(self.page, msg or "连环未能开始", kind="warn")
                self._render()
                return
            self.data["chain"] = payload
            self.view = _VIEW_CHAIN
            self.result = None
            self._render()
            show_toast(self.page, msg or "箱已锁好 · 先看箱，再决定砸不砸", kind="info")

        self.page.run_task(_flow)

    def _on_chain_flip(self, e=None):
        chain = self.data.get("chain") or {}
        chain_id = str(chain.get("chain_id") or "")
        if not chain_id:
            return
        shown_layer = int(chain.get("layer") or 1)

        async def _flow():
            res = await self._run(
                "正在抡锤砸下一层…",
                lambda: self.service.chain_flip(chain_id, expect_layer=shown_layer))
            if not res:
                self._render()
                return
            ok, msg, payload = res
            if not payload:
                show_toast(self.page, msg or "砸层失败，请重试", kind="warn")
                self._render()
                return
            self._absorb(payload)
            status = str(payload.get("status") or "open")
            if status == "open":
                self.data["chain"] = payload
                self.view = _VIEW_CHAIN
                self._render()
                if msg:
                    show_toast(self.page, msg, kind="info")
                return
            # 砸爆 / 到顶自动结算 / 已被另一端结束：都收束到结果卡
            self.data["chain"] = None
            self.result = {"kind": "chain_finish", "status": status,
                           "msg": msg, "payload": payload}
            self.view = _VIEW_HOME
            self._render()
            show_toast(self.page, msg, kind="warn" if status == "boom" else "success")

        self.page.run_task(_flow)

    def _on_chain_cash(self, e=None):
        chain = self.data.get("chain") or {}
        chain_id = str(chain.get("chain_id") or "")
        if not chain_id:
            return

        async def _flow():
            res = await self._run("正在收手落袋…",
                                  lambda: self.service.chain_cash(chain_id))
            if not res:
                self._render()
                return
            ok, msg, payload = res
            if payload:
                self._absorb(payload)
            if not ok:
                show_toast(self.page, msg or "收手失败，请重试", kind="warn")
                self._render()
                return
            self.data["chain"] = None
            self.result = {"kind": "chain_finish",
                           "status": str((payload or {}).get("status") or "cashed"),
                           "msg": msg, "payload": payload}
            self.view = _VIEW_HOME
            self._render()
            show_toast(self.page, msg, kind="success")

        self.page.run_task(_flow)

    def _absorb(self, payload):
        """把服务层返回里的权威快照贴回本地，少回读一次云端。"""
        if not isinstance(payload, dict):
            return
        snap = payload.get("snapshot")
        if isinstance(snap, dict) and snap.get("ready") is not None:
            self.data["snap"] = snap

    # ================================================================ 渲染
    def _set(self, controls):
        self._content.controls = controls
        try:
            self.page.update()
        except Exception:
            pass

    def _show_loading(self, text="正在读取…"):
        self._header_sub.value = text
        if self.data:
            # 已有内容时不清屏，只在顶部压一条提示，避免闪白
            return
        self._content.controls = [
            ft.Container(height=40),
            ft.Row([ft.ProgressRing(width=22, height=22, stroke_width=2.4,
                                    color=_GOLD),
                    ft.Text(text, size=13, color=_SUB)], spacing=10,
                   alignment=ft.MainAxisAlignment.CENTER),
            ft.Container(height=40),
        ]
        try:
            self.page.update()
        except Exception:
            pass

    def _show_error(self, message):
        self._header_sub.value = "读取失败"
        self._set([
            ft.Container(height=30),
            ft.Container(
                bgcolor=_CARD, border_radius=14, padding=14,
                content=ft.Column([
                    ft.Row([ft.Icon(ft.Icons.ERROR_OUTLINE, size=18, color=_RED),
                            ft.Text("读取宝匣失败", size=14, color=_TEXT,
                                    weight=ft.FontWeight.W_600)], spacing=8),
                    ft.Text(str(message), size=12, color=_SUB),
                ], spacing=8)),
            _btn("重试", self._on_refresh, bg=_GOLD, fg="#1A1206", expand=False,
                 height=42),
        ])

    def _render(self):
        if not self._mounted:
            return
        snap = self.data.get("snap") or {}
        chain = self.data.get("chain")
        self._header_sub.value = (
            f"宝匣点数 {_fmt_int(snap.get('points'))} · 可开 {int(snap.get('ready') or 0)} 箱"
            if snap else "正在读取…")
        if self.view == _VIEW_CHAIN and chain:
            self._render_chain(chain)
        else:
            self._render_home()

    # ---------------------------------------------------------------- 首页
    def _render_home(self):
        snap = self.data.get("snap") or {}
        meta = self.data.get("meta") or {}
        chain = self.data.get("chain")
        ledger = self.data.get("ledger") or []
        controls = []

        if self.result:
            controls.append(self._result_card(self.result))
        controls.append(self._points_card(snap))
        if chain:
            controls.append(self._chain_banner(chain))
        controls.append(self._action_card(snap, meta, chain))
        controls.append(self._pool_card(meta))
        if ledger:
            controls.append(self._ledger_card(ledger))
        controls.append(ft.Container(
            padding=6,
            content=ft.Text("每箱开出「抽取数」种不重复奖励，全部直接进背包。"
                            "砸爆按后台配置没收，请量力而行。",
                            size=10.5, color="#6B7A96"),
        ))
        self._set(controls)

    def _points_card(self, snap):
        points = float(snap.get("points") or 0)
        centi = float(snap.get("points_centi") or points * 100)
        per_chest_centi = float(snap.get("centi_per_chest") or 10000)
        per_point = float(snap.get("centi_per_point") or 100) or 100
        per_chest_points = per_chest_centi / per_point
        ready = int(snap.get("ready") or 0)
        inside = max(0.0, centi % per_chest_centi) if per_chest_centi else 0.0
        need = max(0.0, (per_chest_centi - inside) / per_point) if per_chest_centi else 0
        pct = (inside / per_chest_centi) if per_chest_centi else 0.0
        bonus = float(snap.get("bonus_pct") or 0)

        caption = (f"下一箱还差 {need:.0f} 点" if need > 0
                   else f"已够开 {ready} 箱 · 再攒 {per_chest_points:.0f} 点又多 1 箱")
        return ft.Container(
            padding=16, border_radius=16, bgcolor=_CARD,
            border=ft.border.all(1, _LINE),
            content=ft.Column([
                ft.Row([
                    ft.Column([
                        ft.Text("宝匣点数", size=11, color=_SUB),
                        ft.Row([
                            ft.Text(_fmt_int(points), size=32, color=_GOLD,
                                    weight=ft.FontWeight.BOLD),
                            ft.Text("点", size=13, color=_SUB),
                        ], spacing=4, vertical_alignment=ft.CrossAxisAlignment.END),
                    ], spacing=2, expand=True),
                    ft.Column([
                        ft.Container(
                            padding=ft.padding.symmetric(horizontal=10, vertical=6),
                            bgcolor="#1F2C4A", border_radius=20,
                            content=ft.Text(f"可开 {ready} 箱", size=12,
                                            color=_GOLD if ready else _SUB,
                                            weight=ft.FontWeight.W_600)),
                        ft.Text(f"已开 {int(snap.get('opened_total') or 0)} 箱",
                                size=10, color=_SUB),
                    ], spacing=4, horizontal_alignment=ft.CrossAxisAlignment.END),
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Container(height=10),
                _bar(pct),
                ft.Container(height=6),
                ft.Row([
                    ft.Text(caption, size=10.5, color=_SUB, expand=True),
                    ft.Text(f"{per_chest_points:.0f} 点 = 1 箱", size=10.5,
                            color="#6B7A96"),
                ]),
                *([ft.Container(height=4),
                   ft.Text(f"灵宠加成已计入（+{bonus:.0f}%）", size=10,
                           color=_GREEN)] if bonus > 0 else []),
            ], spacing=0))

    def _chain_banner(self, chain):
        layer = int(chain.get("layer") or 1)
        return ft.Container(
            padding=ft.padding.symmetric(horizontal=14, vertical=12),
            border_radius=14, bgcolor="#2A2140",
            border=ft.border.all(1, "#5B4A8A"),
            on_click=self._on_continue_chain,
            content=ft.Row([
                ft.Icon(ft.Icons.LOCAL_FIRE_DEPARTMENT, size=18, color="#FFB74D"),
                ft.Column([
                    ft.Text(f"上一手贪心连环还没收 · 第 {layer} 层",
                            size=12.5, color=_TEXT, weight=ft.FontWeight.W_600),
                    ft.Text(f"已落袋 {int(chain.get('kept_count') or 0)} 件 ×"
                            f"{int(chain.get('mult') or 1)} · 点这里继续",
                            size=10.5, color="#C6B8E8"),
                ], spacing=1, expand=True),
                ft.Icon(ft.Icons.CHEVRON_RIGHT, size=18, color="#C6B8E8"),
            ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
        )

    def _on_continue_chain(self, e=None):
        self.view = _VIEW_CHAIN
        self.result = None
        self._render()

    def _action_card(self, snap, meta, chain):
        ready = int(snap.get("ready") or 0)
        chain_enabled = bool((meta.get("chain") or {}).get("enabled"))
        opened = int(snap.get("opened_total") or 0)
        buttons = [
            _btn("砸 1 箱", self._on_open_one, bg=_GOLD, fg="#1A1206",
                 disabled=ready <= 0),
        ]
        row = [buttons[0]]
        if ready > 1:
            row.append(_btn(f"连开 {ready} 箱", self._on_open_all, bg=_CARD_HI))
        if chain_enabled and not chain:
            row.append(_btn("贪心连环", self._on_chain_start, bg="#2A2140",
                            fg="#FFD79A", subtle="#5B4A8A"))
        return ft.Container(
            padding=14, border_radius=16, bgcolor=_CARD,
            border=ft.border.all(1, _LINE),
            content=ft.Column([
                ft.Row(row, spacing=10),
                ft.Container(height=8),
                ft.Text(
                    ("点数不够就去答题攒点。" if ready <= 0 else
                     f"第 {opened + 1} 箱等着开 · "
                     + ("连环起手只有 1 件，每多砸一层多 1 件，按层数乘倍率。"
                        if chain_enabled else "贪心连环已在后台关闭。")),
                    size=10.5, color=_SUB),
            ], spacing=0))

    def _pool_card(self, meta):
        pool = [dict(r) for r in (meta.get("pool") or []) if r.get("enabled", 1)]
        if not pool:
            return ft.Container()
        total = sum(max(0.0, float(r.get("weight") or 0)) for r in pool) or 1.0
        draw_count = int(meta.get("draw_count") or 0)
        rows = []
        for reward in pool:
            weight = max(0.0, float(reward.get("weight") or 0))
            lo = int(reward.get("min_quantity") or 1)
            hi = int(reward.get("max_quantity") or lo)
            qty = f"×{lo}" if lo == hi else f"×{lo}~{hi}"
            rows.append(ft.Row([
                ft.Container(width=6, height=6, border_radius=3, bgcolor=_GOLD),
                ft.Text(str(reward.get("name") or "奖励"), size=12, color=_TEXT,
                        expand=True),
                ft.Text(qty, size=11, color=_SUB),
                ft.Text(f"{weight / total * 100:.0f}%", size=11, color=_BLUE,
                        width=44, text_align=ft.TextAlign.RIGHT),
            ], spacing=8))
        return ft.Container(
            padding=14, border_radius=16, bgcolor=_CARD,
            border=ft.border.all(1, _LINE),
            content=ft.Column([
                ft.Row([
                    ft.Text("本箱奖池", size=13, color=_TEXT,
                            weight=ft.FontWeight.W_600, expand=True),
                    ft.Text(f"每箱抽 {draw_count} 种", size=10.5, color=_SUB),
                ]),
                ft.Container(height=8),
            ] + rows, spacing=6))

    def _ledger_card(self, ledger):
        rows = []
        for row in ledger[:6]:
            source = _SOURCE_LABEL.get(str(row.get("source") or ""), "答题")
            pts = float(row.get("centi") or 0) / 100.0
            rows.append(ft.Row([
                ft.Text(source, size=11, color=_SUB, width=58),
                ft.Text(f"+{pts:.0f} 点", size=12, color=_GREEN, expand=True),
                ft.Text(_split_time(row.get("created_at")), size=10, color="#6B7A96"),
            ], spacing=6))
        return ft.Container(
            padding=14, border_radius=16, bgcolor=_BG2,
            content=ft.Column([
                ft.Text("最近攒点", size=12.5, color=_TEXT,
                        weight=ft.FontWeight.W_600),
                ft.Container(height=6),
            ] + rows, spacing=5))

    def _result_card(self, result):
        kind = result.get("kind")
        msg = str(result.get("msg") or "")
        rewards = [dict(r) for r in (result.get("rewards") or [])]
        payload = result.get("payload") or {}
        status = str(result.get("status") or "")
        chips = []
        if rewards:
            for reward in rewards:
                chips.append(ft.Container(
                    padding=ft.padding.symmetric(horizontal=9, vertical=5),
                    bgcolor="#1F2C4A", border_radius=10,
                    content=ft.Text(_qty_text(reward), size=11.5, color="#FFE1A6")))
        if status == "boom":
            title, color = "整手砸没 · 一件不剩", _RED
            lost = [dict(r) for r in (payload.get("lost_items") or [])]
            if lost:
                chips = [ft.Container(
                    padding=ft.padding.symmetric(horizontal=9, vertical=5),
                    bgcolor="#3A1D24", border_radius=10,
                    content=ft.Text(_qty_text(item), size=11.5, color="#FFB4B4"))
                    for item in lost]
        elif kind == "chain_finish":
            kept = int(payload.get("kept_count") or 0)
            mult = int(payload.get("mult") or 1)
            title = f"已落袋 {kept} 件 ×{mult} → {kept * mult} 件"
            color = _GREEN
            if not rewards:
                chips = [ft.Container(
                    padding=ft.padding.symmetric(horizontal=9, vertical=5),
                    bgcolor="#1F2C4A", border_radius=10,
                    content=ft.Text(_qty_text(r), size=11.5, color="#FFE1A6"))
                    for r in (payload.get("items") or [])]
        elif kind == "open_all":
            title = f"连开 {int(result.get('count') or 0)} 箱完成"
            color = _GREEN
        else:
            seq = result.get("seq")
            title = f"第 {seq} 箱已开" if seq else "开箱完成"
            color = _GREEN
        return ft.Container(
            padding=14, border_radius=16, bgcolor=_CARD_HI,
            border=ft.border.all(1, _GOLD_DEEP),
            content=ft.Column([
                ft.Row([
                    ft.Text(title, size=13.5, color=color,
                            weight=ft.FontWeight.W_600, expand=True),
                    ft.IconButton(ft.Icons.CLOSE, icon_size=16, icon_color=_SUB,
                                  on_click=self._on_dismiss_result),
                ], spacing=4),
                ft.Text(msg, size=11, color=_SUB),
                *([ft.Container(height=6),
                   ft.Row(chips, spacing=6, wrap=True,
                          run_spacing=6)] if chips else []),
                ft.Container(height=4),
                ft.Text("奖励已进背包 · 到「仓库 / 我的」查收", size=10,
                        color="#6B7A96"),
            ], spacing=2))

    def _on_dismiss_result(self, e=None):
        self.result = None
        self._render()

    # ---------------------------------------------------------------- 连环
    def _render_chain(self, chain):
        layer = max(1, int(chain.get("layer") or 1))
        max_layers = max(2, int(chain.get("max_layers") or 4))
        items = [dict(i) for i in (chain.get("items") or [])]
        mult = int(chain.get("mult") or 1)
        next_pct = float(chain.get("next_boom_pct") or 0)
        boom_all = bool(chain.get("boom_all", True))
        controls = [
            self._chain_head(layer, max_layers, items, mult),
            self._ladder(chain, layer, max_layers),
            self._kept_card(items, mult),
            self._chain_buttons(chain, layer, max_layers, items, mult,
                                next_pct, boom_all),
        ]
        self._set(controls)

    def _chain_head(self, layer, max_layers, items, mult):
        return ft.Container(
            padding=16, border_radius=16,
            gradient=ft.LinearGradient(
                begin=ft.alignment.top_left, end=ft.alignment.bottom_right,
                colors=["#2A2140", "#161B2E"]),
            border=ft.border.all(1, "#5B4A8A"),
            content=ft.Column([
                ft.Row([
                    ft.Text("贪心连环", size=15, color="#FFD79A",
                            weight=ft.FontWeight.BOLD, expand=True),
                    ft.Container(
                        padding=ft.padding.symmetric(horizontal=10, vertical=4),
                        bgcolor="#3A2E58", border_radius=12,
                        content=ft.Text(f"第 {layer} / {max_layers} 层", size=11,
                                        color="#FFE1A6")),
                ]),
                ft.Container(height=8),
                ft.Row([
                    ft.Column([
                        ft.Text("已落袋", size=10.5, color="#C6B8E8"),
                        ft.Text(f"{len(items)} 件", size=22, color=_TEXT,
                                weight=ft.FontWeight.BOLD),
                    ], spacing=1, expand=True),
                    ft.Container(width=1, height=34, bgcolor="#3A2E58"),
                    ft.Column([
                        ft.Text("当前倍率", size=10.5, color="#C6B8E8"),
                        ft.Text(f"×{mult}", size=22, color=_GOLD,
                                weight=ft.FontWeight.BOLD),
                    ], spacing=1, expand=True,
                       horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                    ft.Container(width=1, height=34, bgcolor="#3A2E58"),
                    ft.Column([
                        ft.Text("收手可得", size=10.5, color="#C6B8E8"),
                        ft.Text(f"{len(items) * mult} 件", size=22, color=_GREEN,
                                weight=ft.FontWeight.BOLD),
                    ], spacing=1, expand=True,
                       horizontal_alignment=ft.CrossAxisAlignment.END),
                ]),
            ], spacing=0))

    def _ladder(self, chain, layer, max_layers):
        pcts = list(chain.get("boom_pcts") or [])
        cap = int(chain.get("mult_cap") or 0)
        cells = []
        for i in range(1, max_layers + 1):
            try:
                pct = float(pcts[min(max(0, i - 2), len(pcts) - 1)]) if pcts else 0.0
            except (TypeError, ValueError):
                pct = 0.0
            if i <= 1:
                pct = 0.0
            done = i <= layer
            cur = i == layer
            bg = "#2C3A5C" if cur else ("#1B2740" if not done else "#233257")
            cells.append(ft.Container(
                expand=True, height=54, bgcolor=bg, border_radius=10,
                border=ft.border.all(1, _GOLD if cur else "#2A3A5E"),
                alignment=ft.alignment.center,
                content=ft.Column([
                    ft.Text(f"{i}层", size=11, color=_GOLD if cur else _SUB,
                            weight=ft.FontWeight.W_600),
                    ft.Text("×" + str(chain_multiplier(i, cap)), size=10,
                            color="#FFE1A6" if cur else "#7E8CA6"),
                    ft.Text(f"{pct:.0f}%" if pct > 0 else "—", size=9,
                            color=_RED if pct > 0 else "#5E6C86"),
                ], spacing=0, horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    alignment=ft.MainAxisAlignment.CENTER)))
        return ft.Container(
            padding=12, border_radius=14, bgcolor=_BG2,
            content=ft.Column([
                ft.Text("阶梯 · 每层砸爆率与倍率", size=11, color=_SUB),
                ft.Container(height=6),
                ft.Row(cells, spacing=4),
            ], spacing=0))

    def _kept_card(self, items, mult):
        if not items:
            return ft.Container(
                padding=12, border_radius=14, bgcolor=_BG2,
                content=ft.Text("箱子里还没有东西 · 先砸第 1 层", size=11,
                                color=_SUB))
        chips = [ft.Container(
            padding=ft.padding.symmetric(horizontal=9, vertical=5),
            bgcolor="#1F2C4A", border_radius=10,
            content=ft.Text(f"{_qty_text(i)} ×{mult}", size=11.5, color="#FFE1A6"))
            for i in items]
        return ft.Container(
            padding=12, border_radius=14, bgcolor=_BG2,
            content=ft.Column([
                ft.Text(f"已落袋 {len(items)} 件（收手时按 ×{mult} 发放）",
                        size=11, color=_SUB),
                ft.Container(height=6),
                ft.Row(chips, spacing=6, wrap=True, run_spacing=6),
            ], spacing=0))

    def _chain_buttons(self, chain, layer, max_layers, items, mult,
                       next_pct, boom_all):
        keep = len(items) * mult
        next_mult = int(chain.get("next_mult") or chain_multiplier(layer + 1, 0))
        top = layer >= max_layers
        risk = (f"再砸第 {layer + 1} 层：砸爆率 {next_pct:.0f}% · 成功后 ×{next_mult}"
                if not top else "已到最高层 · 只能收手")
        warn = ("砸爆就整手全没（含起手那件）" if boom_all
                else "砸爆只没收这一层新抽的")
        return ft.Container(
            padding=14, border_radius=16, bgcolor=_CARD,
            border=ft.border.all(1, _LINE),
            content=ft.Column([
                ft.Text(risk, size=11.5, color=_TEXT),
                ft.Text(warn, size=10, color=_RED if boom_all else _SUB),
                ft.Container(height=10),
                ft.Row([
                    _btn(f"抡锤砸第 {layer + 1} 层", self._on_chain_flip,
                         bg=_GOLD, fg="#1A1206", disabled=top, height=48),
                    _btn(f"见好就收 · {keep} 件", self._on_chain_cash,
                         bg="#1E3A2B", fg=_GREEN, subtle="#2F6B48", height=48),
                ], spacing=10),
                ft.Container(height=6),
                ft.Text("点错也没关系：砸爆或到顶会自动结算，不会重复发放。",
                        size=10, color="#6B7A96"),
            ], spacing=0))


def open_pet_chest(page: ft.Page, user_data: dict):
    """首页入口：打开全屏宝匣页。"""
    try:
        return PetChestPage(page, user_data).open()
    except Exception as exc:
        show_toast(page, f"打开宝匣失败：{exc}", kind="error")
        return None
