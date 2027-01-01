# pages/admin/item_management.py
import flet as ft
from .base import AdminBaseTab


# 分类图标映射
CATEGORY_ICONS = {
    '礼包': ft.Icons.CARD_GIFTCARD, '礼物': ft.Icons.CARD_GIFTCARD,
    '钥匙': ft.Icons.VPN_KEY, '钥匙道具': ft.Icons.VPN_KEY,
    '材料': ft.Icons.SETTINGS, '素材': ft.Icons.SETTINGS,
    '消耗品': ft.Icons.LOCAL_DRINK, '药水': ft.Icons.LOCAL_DRINK,
    '装备': ft.Icons.SHIELD, '武器': ft.Icons.COLORIZE,
    '特殊卡片': ft.Icons.STYLE, '卡片': ft.Icons.STYLE,
    '普通': ft.Icons.INVENTORY_2, '道具': ft.Icons.INVENTORY_2,
    '碎片': ft.Icons.EXTENSION, '宝石': ft.Icons.DIAMOND,
    '宠物': ft.Icons.PETS, '坐骑': ft.Icons.DIRECTIONS_BIKE,
    '称号': ft.Icons.MILITARY_TECH, '时装': ft.Icons.CHECKROOM,
    '货币': ft.Icons.PAYMENTS, '卡券': ft.Icons.CONFIRMATION_NUMBER,
    '宝箱': ft.Icons.INVENTORY,
}

# 品质渐变（从浅到深）
QUALITY_GRADIENTS = {
    '普通': ['#E0E0E0', '#9E9E9E'],
    '优秀': ['#C8E6C9', '#4CAF50'],
    '稀有': ['#BBDEFB', '#2196F3'],
    '史诗': ['#E1BEE7', '#9C27B0'],
    '传说': ['#FFE0B2', '#FF9800'],
    '神器': ['#FFCDD2', '#F44336'],
    '高级': ['#DCEDC8', '#8BC34A'],
    '神秘': ['#FFCDD2', '#D32F2F'],
    '传奇': ['#FFECB3', '#FFC107'],
}


def _category_icon(category):
    if not category:
        return ft.Icons.INVENTORY_2
    return CATEGORY_ICONS.get(category, CATEGORY_ICONS.get(str(category).strip(), ft.Icons.INVENTORY_2))


class ItemManagementTab(AdminBaseTab):
    """物品管理：增删改查"""

    def __init__(self, page):
        super().__init__(page)
        self._list_view = None
        self._search_tf = None
        # 分类/品质缓存：打开编辑弹窗时不再临时查云端（原来两次 fetch 会卡住主线程）
        self._categories = []
        self._qualities = []
        self._default_categories = ["普通", "钥匙", "礼包", "材料", "消耗品", "装备", "特殊卡片"]
        self._default_qualities = ["普通", "高级", "稀有", "史诗", "传奇", "神秘"]
        self._stat_vals = {}

    def _build_stats(self):
        def tile(key, label, color):
            val = ft.Text("0", size=14, weight=ft.FontWeight.BOLD, color=color)
            self._stat_vals[key] = val
            return ft.Container(
                content=ft.Column([
                    val,
                    ft.Text(label, size=9, color=ft.Colors.GREY_600),
                ], spacing=0, tight=True,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                expand=True, padding=ft.padding.symmetric(vertical=4),
                bgcolor=self._hex_bg("#4a9eff", 0.10), border_radius=8)

        return ft.Container(
            content=ft.Row([
                tile('total', '物品数', '#1565C0'),
                tile('cat', '分类数', '#2E7D32'),
                tile('quality', '品质种类', '#6A1B9A'),
                tile('stack', '可堆叠', '#EF6C00'),
            ], spacing=4),
            padding=4, bgcolor=ft.Colors.WHITE, border_radius=10)

    def build(self):
        search_row, self._search_tf = self._search_bar("搜索物品", "输入物品名称或ID", self._do_search)
        add_btn = ft.IconButton(
            ft.Icons.ADD, icon_size=22, tooltip="新增物品",
            on_click=self._add_item,
            style=ft.ButtonStyle(bgcolor=ft.Colors.GREEN_600, color=ft.Colors.WHITE,
                                 shape=ft.RoundedRectangleBorder(radius=8),
                                 padding=ft.padding.all(8)),
        )
        self._list_view = ft.ListView(spacing=2, expand=True)
        return ft.Column([
            ft.Row([ft.Container(content=search_row, expand=True), add_btn], spacing=6,
                   vertical_alignment=ft.CrossAxisAlignment.CENTER),
            self._build_stats(),
            self._list_view,
        ], spacing=4, expand=True)

    async def load_data(self):
        await self._load_items()

    def _do_search(self, keyword):
        self._search_loading_show(True)
        self.page.run_task(self._load_items, keyword)

    async def _load_items(self, keyword=None):
        import asyncio
        await asyncio.sleep(0.05)

        def _query():
            try:
                if keyword and keyword.strip():
                    kw = f"%{keyword.strip()}%"
                    return self.db.fetch_all(
                        "SELECT * FROM items WHERE name LIKE ? OR CAST(id AS TEXT) LIKE ? ORDER BY id",
                        [kw, kw]), None
                else:
                    return self.db.fetch_all("SELECT * FROM items ORDER BY category, id"), None
            except Exception as e:
                return None, str(e)

        rows, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载失败: {err}")
            return
        # 顶部统计：与当前列表口径一致（搜索结果也算当前口径）
        try:
            total = len(rows or [])
            cats = {str(r.get('category')).strip() for r in (rows or []) if r.get('category')}
            quals = {str(r.get('quality')).strip() for r in (rows or []) if r.get('quality')}
            stackable = sum(1 for r in (rows or [])
                            if str(r.get('stackable')).lower() in ('1', 'true'))
            for key, val in (('total', total), ('cat', len(cats)),
                             ('quality', len(quals)), ('stack', stackable)):
                lbl = (self._stat_vals or {}).get(key)
                if lbl is not None:
                    lbl.value = str(val)
        except Exception as e:
            print(f"[物品] 统计失败: {e}")
        # 顺手缓存分类/品质，供编辑弹窗直接使用（只在全量列表时刷新，避免被搜索结果覆盖）
        if not (keyword and keyword.strip()):
            try:
                self._categories = sorted({str(r.get('category')).strip()
                                           for r in (rows or []) if r.get('category')})
                self._qualities = sorted({str(r.get('quality')).strip()
                                          for r in (rows or []) if r.get('quality')})
            except Exception:
                pass
        tiles = []
        import os
        assets_dir = getattr(self.page, 'assets_dir', '') or os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'assets')
        for r in rows or []:
            img_id = r.get('image_id') or ''
            quality = r.get('quality', '普通')
            q_color = self.QUALITY_COLORS.get(quality, "#9E9E9E")
            q_grad = QUALITY_GRADIENTS.get(quality, QUALITY_GRADIENTS['普通'])
            cat = r.get('category', '')
            cat_icon = _category_icon(cat)

            # 检查图片是否存在
            img_path = None
            if img_id:
                for ext in ('.png', '.jpg'):
                    p = os.path.join(assets_dir, f"{img_id}{ext}")
                    if os.path.exists(p):
                        img_path = f"{img_id}{ext}"
                        break

            if img_path:
                # 有图片：品质边框+阴影+圆角
                leading = ft.Container(
                    width=40, height=40, border_radius=8,
                    border=ft.border.all(2.5, q_color),
                    shadow=ft.BoxShadow(blur_radius=6, color=q_color + "60", offset=ft.Offset(0, 2)),
                    content=ft.Image(src=img_path, width=36, height=36, fit=ft.ImageFit.COVER,
                                      border_radius=ft.border_radius.all(5)),
                    clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
                )
            else:
                # 无图片：品质渐变背景+分类图标
                leading = ft.Container(
                    width=40, height=40, border_radius=8,
                    border=ft.border.all(2.5, q_color),
                    gradient=ft.LinearGradient(
                        begin=ft.alignment.top_center, end=ft.alignment.bottom_center,
                        colors=q_grad),
                    shadow=ft.BoxShadow(blur_radius=6, color=q_color + "60", offset=ft.Offset(0, 2)),
                    alignment=ft.alignment.center,
                    content=ft.Icon(cat_icon, color=ft.Colors.WHITE, size=20),
                )
            tiles.append(self._list_tile(
                leading,
                ft.Row([
                    ft.Text(f"{r['name']}", size=13, weight=ft.FontWeight.W_600, color=q_color),
                    self._quality_chip(quality),
                ], spacing=4),
                ft.Text(f"ID:{r['id']} · {cat} · 价值:{r.get('value',0)} · 堆叠:{r.get('max_stack','-')}",
                        size=10, color=ft.Colors.GREY_500),
                trailing=ft.IconButton(ft.Icons.DELETE, icon_size=16, icon_color=ft.Colors.RED_400,
                                       on_click=lambda e, item=r: self._delete_item(item)),
                on_click=lambda e, item=r: self._edit_item(item),
                leading_width=44,
            ))
        if not tiles:
            tiles.append(self._empty("暂无物品"))
        self._list_view.controls = tiles
        self._search_loading_show(False)
        self.page.update()

    def _add_item(self, e=None):
        self._open_form(None)

    def _edit_item(self, item):
        self._open_form(item)

    def _open_form(self, item):
        is_edit = item is not None
        # 分类/品质用列表页缓存，避免在这里同步查云端卡住弹窗
        categories = list(self._categories) or []
        for c in self._default_categories:
            if c not in categories:
                categories.append(c)
        qualities = list(self._qualities) or list(self._default_qualities)
        if is_edit and item.get('category') and item['category'] not in categories:
            categories.append(item['category'])
        if is_edit and item.get('quality') and item['quality'] not in qualities:
            qualities.append(item['quality'])

        fields = [
            ("物品名称", "name", item.get('name') if is_edit else "", "text"),
            ("分类", "category", item.get('category') if is_edit else (categories[0] if categories else "普通"),
             categories),
            ("品质", "quality", item.get('quality') if is_edit else "普通",
             qualities),
            ("图片ID", "image_id", item.get('image_id') if is_edit else "", "text"),
            ("价值", "value", item.get('value') if is_edit else 0, "number"),
            ("最大堆叠", "max_stack", item.get('max_stack') if is_edit else 99, "number"),
            ("描述", "description", item.get('description') if is_edit else "", "textarea"),
        ]

        def on_submit(data):
            try:
                name = data['name'].strip()
                if not name:
                    self.snack("物品名称不能为空")
                    return
                category = data['category'] or "普通"
                quality = data['quality'] or "普通"
                image_id = (data.get('image_id') or "").strip()
                try:
                    value = int(str(data['value']).strip() or 0)
                    max_stack = int(str(data['max_stack']).strip() or 99)
                except (TypeError, ValueError):
                    self.snack("价值 / 最大堆叠必须填整数")
                    return
                if value < 0:
                    self.snack("价值不能为负数")
                    return
                if max_stack < 1:
                    self.snack("最大堆叠至少为 1，否则物品无法获得")
                    return
                desc = data['description'] or ""
                if is_edit:
                    self.db.execute(
                        """UPDATE items SET name=?, category=?, quality=?, image_id=?, value=?, max_stack=?, description=?
                           WHERE id=?""",
                        [name, category, quality, image_id, value, max_stack, desc, item['id']])
                    before = {k: item.get(k) for k in ['name','category','quality','image_id','value','max_stack','description']}
                    after = {'name': name, 'category': category, 'quality': quality,
                             'image_id': image_id, 'value': value, 'max_stack': max_stack, 'description': desc}
                    self._log_operation("edit_item", "item", target_id=item['id'],
                                        target_name=name, details=f"分类:{category}",
                                        before_state=before, after_state=after)
                    self.snack(f"已更新: {name}")
                else:
                    self.db.execute(
                        """INSERT INTO items (name, category, quality, image_id, value, stackable, max_stack, description)
                           VALUES (?, ?, ?, ?, ?, 1, ?, ?)""",
                        [name, category, quality, image_id, value, max_stack, desc])
                    self._log_operation("add_item", "item", target_name=name,
                                        details=f"分类:{category},价值:{value}",
                                        after_state={'name': name, 'category': category, 'quality': quality,
                                                     'value': value, 'max_stack': max_stack})
                    self.snack(f"已新增: {name}")
                self.page.run_task(self._load_items)
            except Exception as ex:
                self.snack(f"保存失败: {ex}")

        self.form_dialog("编辑物品" if is_edit else "新增物品", fields, on_submit)

    def _delete_item(self, item):
        self.confirm_and_run(
            "删除物品", f"确定删除「{item['name']}」(ID:{item['id']})吗？此操作不可恢复。",
            self._do_delete, item['id'],
            success_msg="已删除", loading_msg="删除中...")

    async def _do_delete(self, item_id):
        # 删除前检查引用：否则用户背包、礼包奖池里会留下指向不存在物品的孤儿记录
        n_used = n_gift = 0
        try:
            row = self.db.fetch_one(
                "SELECT COUNT(*) AS c FROM user_items WHERE item_id=?", [item_id]) or {}
            n_used = int(row.get('c') or 0)
        except Exception:
            pass
        try:
            row = self.db.fetch_one(
                "SELECT COUNT(*) AS c FROM gift_pack_rules WHERE gift_item_id=? OR drop_item_id=?",
                [item_id, item_id]) or {}
            n_gift = int(row.get('c') or 0)
        except Exception:
            pass
        if n_used or n_gift:
            raise Exception(
                f"该物品仍被 {n_used} 条用户背包记录、{n_gift} 条礼包规则引用；"
                f"请先在背包/礼包配置里清理，或把物品下架而不是删除")
        self.db.execute("DELETE FROM items WHERE id=?", [item_id])
        self._log_operation("delete_item", "item", target_id=item_id)
        await self._load_items()
