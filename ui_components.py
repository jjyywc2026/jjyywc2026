import asyncio
import flet as ft


# ---------------------------------------------------------------- 提示
_TOAST_SEQ_ATTR = "_toast_seq"
_TOAST_CTL_ATTR = "_toast_ctl"
_DLG_SLOT_ATTR = "_dlg_toast_slot"
_DLG_OWNER_ATTR = "_dlg_toast_owner"

_TOAST_PALETTE = {
    "info": (ft.Icons.INFO_OUTLINE, "#37474F"),
    "success": (ft.Icons.CHECK_CIRCLE_OUTLINE, "#2E7D32"),
    "error": (ft.Icons.ERROR_OUTLINE, "#C62828"),
    "warn": (ft.Icons.WARNING_AMBER_ROUNDED, "#EF6C00"),
}


def _toast_row(message, kind):
    """提示条内部：图标 + 一行白字。"""
    icon, _ = _TOAST_PALETTE.get(kind, _TOAST_PALETTE["info"])
    return ft.Row(
        [
            ft.Icon(icon, size=16, color=ft.Colors.WHITE),
            ft.Text(str(message), size=12, color=ft.Colors.WHITE, expand=True),
        ],
        spacing=6,
        tight=True,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _find_column(ctl, depth=0):
    """在控件树里往下找第一个 Column（弹窗内容基本都是 Column 包出来的）。"""
    if ctl is None or depth > 4:
        return None
    if isinstance(ctl, ft.Column):
        return ctl
    return _find_column(getattr(ctl, "content", None), depth + 1)


def _new_slot():
    return ft.Container(
        visible=False,
        data="toast_slot",
        bgcolor=_TOAST_PALETTE["info"][1],
        border_radius=10,
        padding=ft.padding.symmetric(vertical=7, horizontal=11),
        margin=ft.margin.only(bottom=9),
    )


def _attach_slot(page, dialog):
    col = _find_column(dialog.content)
    if col is None:
        # 内容不是 Column 结构的弹窗：直接在内容外面包一层 Column 挂槽
        if dialog.content is not None and getattr(dialog.content, "data", None) == "toast_box":
            slot = dialog.content.controls[0]
            slot.visible = False
            setattr(page, _DLG_SLOT_ATTR, slot)
            setattr(page, _DLG_OWNER_ATTR, dialog)
            setattr(page, "_dlg_toast_col", None)
            return slot
        slot = _new_slot()
        try:
            dialog.content = ft.Column(
                [slot, dialog.content], spacing=0, tight=True, data="toast_box"
            )
        except Exception:
            return None
        setattr(page, _DLG_SLOT_ATTR, slot)
        setattr(page, _DLG_OWNER_ATTR, dialog)
        setattr(page, "_dlg_toast_col", None)
        return slot
    # 同一个弹窗被反复打开时复用同一条槽，避免越插越多
    if col.controls and getattr(col.controls[0], "data", None) == "toast_slot":
        slot = col.controls[0]
        slot.visible = False
        setattr(page, _DLG_SLOT_ATTR, slot)
        setattr(page, _DLG_OWNER_ATTR, dialog)
        setattr(page, "_dlg_toast_col", col)
        return slot
    slot = _new_slot()
    try:
        col.controls.insert(0, slot)
    except Exception:
        return None
    setattr(page, _DLG_SLOT_ATTR, slot)
    setattr(page, _DLG_OWNER_ATTR, dialog)
    setattr(page, "_dlg_toast_col", col)
    return slot


def install_dialog_toast_sink(page):
    """给每个编辑弹窗内部顶端装一条提示槽（幂等，启动时调一次）。

    为什么必须这么做：手机上（Flutter）弹窗是独立的浮层，page.overlay 里的
    控件永远在它下面，SnackBar 更是垫底，所以提示会被编辑窗口整块盖住。
    把提示直接放进窗口内部的最上面，就再也不会被挡住，也不会盖住输入框和按钮。
    """
    if getattr(page, "_dlg_toast_installed", False):
        return
    setattr(page, "_dlg_toast_installed", True)

    orig_open = page.open
    orig_close = page.close

    def _open(control):
        try:
            if isinstance(control, ft.AlertDialog):
                _attach_slot(page, control)
        except Exception:
            pass
        return orig_open(control)

    def _close(control):
        try:
            if getattr(page, _DLG_OWNER_ATTR, None) is control:
                setattr(page, _DLG_SLOT_ATTR, None)
                setattr(page, _DLG_OWNER_ATTR, None)
        except Exception:
            pass
        return orig_close(control)

    page.open = _open
    page.close = _close


def show_toast(page, message, kind="info", duration=2.2, top=8):
    """弹一条提示，自动消失。

    两条路径：
    1. 当前有编辑窗口开着 → 提示写进窗口内部顶端的提示槽，永远不会被窗口挡住；
    2. 没有弹窗（普通页面）→ 贴屏幕最上沿显示一条窄提示浮层。
    已不再使用 SnackBar：它的层级最低，在任何弹窗下都会被盖住。
    """
    icon, color = _TOAST_PALETTE.get(kind, _TOAST_PALETTE["info"])

    slot = getattr(page, _DLG_SLOT_ATTR, None)
    owner = getattr(page, _DLG_OWNER_ATTR, None)
    if slot is not None and owner is not None and getattr(owner, "open", False):
        try:
            slot.content = _toast_row(message, kind)
            slot.bgcolor = color
            slot.visible = True
            page.update()
            # 表单较长、用户滚到了下面时，把视口带回顶部，保证提示看得见
            col = getattr(page, "_dlg_toast_col", None)
            if col is not None and getattr(col, "scroll", None) not in (None, ft.ScrollMode.HIDDEN):
                async def _reveal():
                    try:
                        await col.scroll_to(offset=0, duration=120)
                    except Exception:
                        pass

                page.run_task(_reveal)
            seq = getattr(page, _TOAST_SEQ_ATTR, 0) + 1
            setattr(page, _TOAST_SEQ_ATTR, seq)

            async def _hide_in_dialog():
                await asyncio.sleep(duration)
                if getattr(page, _TOAST_SEQ_ATTR, 0) != seq:
                    return
                try:
                    slot.visible = False
                    page.update()
                except Exception:
                    pass

            page.run_task(_hide_in_dialog)
            return slot
        except Exception:
            pass

    toast = ft.Container(
        content=_toast_row(message, kind),
        bgcolor=color,
        border_radius=16,
        padding=ft.padding.symmetric(vertical=8, horizontal=14),
        top=top, left=20, right=20,
        shadow=ft.BoxShadow(blur_radius=14, color="#40000000",
                            offset=ft.Offset(0, 3)),
    )

    overlay = getattr(page, "overlay", None)
    if overlay is None:
        try:
            page.open(ft.SnackBar(ft.Text(str(message)),
                                  duration=int(duration * 1000)))
        except Exception:
            pass
        return toast

    old = getattr(page, _TOAST_CTL_ATTR, None)
    try:
        if old is not None and old in overlay:
            overlay.remove(old)
    except Exception:
        pass

    try:
        overlay.append(toast)
        page.update()
    except Exception:
        try:
            page.open(ft.SnackBar(ft.Text(str(message)),
                                  duration=int(duration * 1000)))
        except Exception:
            pass
        return toast

    setattr(page, _TOAST_CTL_ATTR, toast)
    seq = getattr(page, _TOAST_SEQ_ATTR, 0) + 1
    setattr(page, _TOAST_SEQ_ATTR, seq)

    async def _auto_hide():
        await asyncio.sleep(duration)
        if getattr(page, _TOAST_SEQ_ATTR, 0) != seq:
            return
        try:
            if toast in overlay:
                overlay.remove(toast)
            page.update()
        except Exception:
            pass

    try:
        page.run_task(_auto_hide)
    except Exception:
        pass
    return toast


def snack_page(page, message, kind="info", duration=2.6):
    """给不继承 AdminBaseTab 的页面用的简写。"""
    return show_toast(page, message, kind=kind, duration=duration)


class LoadingOverlay:
    """
    全局加载遮罩，覆盖在页面最上层，内容居中。
    """
    def __init__(self, page: ft.Page):
        self.page = page
        # 遮罩容器：全屏，半透明黑
        self.container = ft.Container(
            expand=True,
            visible=False,
            bgcolor="#80000000",  # 50% 透明度黑
            content=ft.Column(
                [
                    ft.ProgressRing(
                        width=40,
                        height=40,
                        stroke_width=4,
                        color=ft.Colors.BLUE_500,
                    ),
                    ft.Text(
                        "加载中...",
                        size=16,
                        color=ft.Colors.WHITE,
                        weight=ft.FontWeight.W_500,
                    ),
                ],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,  # 水平居中
                alignment=ft.MainAxisAlignment.CENTER,             # 垂直居中（关键）
                spacing=15,
            ),
            alignment=ft.alignment.center,  # 容器内居中（备用）
        )
        # 添加到页面覆盖层（最高层级，覆盖所有内容）
        try:
            if hasattr(self.page, 'overlay') and self.page.overlay is not None:
                self.page.overlay.append(self.container)
        except Exception as e:
            print(f"[LoadingOverlay] overlay append failed: {e}")

    def show(self, message: str = "加载中..."):
        """显示加载遮罩，可自定义提示文字"""
        self.container.content.controls[1].value = message
        self.container.visible = True
        self.page.update()

    def hide(self):
        """隐藏加载遮罩"""
        self.container.visible = False
        self.page.update()

    def dispose(self):
        """从页面移除遮罩（可选）"""
        try:
            if hasattr(self.page, 'overlay') and self.page.overlay is not None:
                if self.container in self.page.overlay:
                    self.page.overlay.remove(self.container)
                    self.page.update()
        except Exception:
            pass