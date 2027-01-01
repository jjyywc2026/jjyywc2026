"""十二生肖灵宠的数据库服务。

职责边界：
- 只负责 pets / pet_talent_slots / pet_wallet 的读写与事务；
- 蛋的孵化、收蛋、变异判定仍在 incubation_service；
- 收蛋时要和蛋结算在同一个事务里，所以提供 build_new_pet_statements()，
  由孵化服务把语句拼进自己的 batch，不在这里单独提交。
"""

from __future__ import annotations

import math
import random
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from .pet_feeding import BOND_ITEMS, BOND_ITEM_NAMES, PET_HOUSE_BOND_ITEM
from .pet_rules import (
    INSIGNIA_KEYS,
    INSIGNIAS,
    PET_LEVEL_MAX,
    QUALITY_NAMES,
    TALENT_KEYS,
    TALENTS,
    ZODIAC_NAMES,
    base_stats,
    care_cap_for_egg,
    combined_stats,
    exp_to_next,
    fate_level,
    fate_pending,
    fate_state_hint,
    fate_state_key,
    fate_state_text,
    fate_talent_requirement_text,
    fate_text,
    fate_value,
    insignia_for_pet,
    insignia_for_talent,
    learning_bonus,
    max_star_for,
    next_default_pet_name,
    pet_bio,
    pet_is_bonded,
    pet_quality_for_egg,
    refine_souls,
    roll_talent_open_value,
    score_breakdown,
    slot_count,
    star_soul_cost,
    talent_value,
    equipped_learning_bonus,
    equipped_spirit_bonus,
    equipped_has_talent,
    fate_talent_gate_met,
    fate_talent_requirement,
)


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_time(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


# 「灵犀铃」在结缘后继续使用：每次 +5 灵犀，100 时解锁小传。
# 旧字段 intimacy 保留为觅宠境结缘前的亲密度记录，灵宠阁不再读它。
# 这四个值现在是后台可配的单一来源：亲密度在 pet_feeding，灵犀在 pet_rules。
from .pet_feeding import AFFINITY_MAX  # noqa: E402,F401
from .pet_rules import SPIRIT_BELL_GAIN, SPIRIT_MAX  # noqa: E402,F401

# 灵宠首屏要用的只读查询。SQL 文本必须与 load()/item_counts() 完全一致，
# 入口预热按 (SQL, 参数) 建缓存键；两边拼法不同就会白白多等一个云端往返。
PET_ITEM_NAMES = ("灵犀铃", "洗槽砂", "锁值符") + BOND_ITEM_NAMES
SQL_PETS_ALL = (
    "SELECT id, zodiac, quality, star, level, mutation, locked, "
    "first_protected, equipped, bio_unlocked, intimacy, spirit, "
    "COALESCE(bio_text, ''), COALESCE(pet_name, ''), COALESCE(insignia, '') "
    "FROM pets WHERE user_id = ? ORDER BY zodiac, quality, id")
SQL_TALENTS_ALL = (
    "SELECT t.id, t.pet_id, t.slot_index, t.talent_type, t.roll_pct, "
    "t.value_locked FROM pet_talent_slots t "
    "JOIN pets p ON p.id = t.pet_id "
    "WHERE p.user_id = ? ORDER BY t.pet_id, t.slot_index")
SQL_WALLET_ALL = "SELECT quality, souls FROM pet_wallet WHERE user_id = ?"
SQL_EXP_POOL = "SELECT exp FROM pet_exp_pool WHERE user_id = ?"
SQL_PET_CODEX = (
    "SELECT zodiac, quality, star, level, mutation, COALESCE(pet_name, ''), "
    "COALESCE(insignia, ''), spirit, intimacy "
    "FROM pet_codex WHERE user_id = ? ORDER BY zodiac")

# 上阵灵宠的“学习类天赋 + 本命学豆/灵宠经验”一次取全：只有一条 SQL、一次往返。
# 答题页开局要读它拿山君本命的学豆值，拆成 pets + pet_talent_slots 两条
# 就要两次往返（各约 190ms），所以这里直接 LEFT JOIN 合掉。
SQL_EQUIPPED_LEARNING = (
    "SELECT p.id, p.zodiac, p.quality, p.star, p.mutation, "
    "COALESCE(p.insignia, ''), "
    "COALESCE(t.talent_type, ''), COALESCE(t.roll_pct, 100) "
    "FROM pets p LEFT JOIN pet_talent_slots t ON t.pet_id = p.id "
    "WHERE p.user_id = ? AND p.equipped = 1 "
    "ORDER BY p.id, t.slot_index")


def _item_counts_sql(names=PET_ITEM_NAMES):
    """灵宠道具持有量查询；参数顺序固定，预取与页面读必须共用。"""
    names = tuple(str(name) for name in names)
    placeholders = ",".join("?" for _ in names)
    return ("SELECT i.name, ui.quantity FROM user_items ui "
            "JOIN items i ON i.id = ui.item_id "
            "WHERE ui.user_id = ? AND i.category = '灵宠道具' "
            f"AND i.name IN ({placeholders})")


def _stock_counts_sql(names=PET_ITEM_NAMES):
    """新版 pet_item_stock 的灵宠道具持有量；与旧 user_items 合并展示。"""
    names = tuple(str(name) for name in names)
    placeholders = ",".join("?" for _ in names)
    return ("SELECT i.name, SUM(s.quantity) FROM pet_item_stock s "
            "JOIN items i ON i.id = s.item_id "
            "WHERE s.user_id = ? AND i.category = '灵宠道具' "
            f"AND i.name IN ({placeholders}) GROUP BY i.name")



class PetService:
    """灵宠仓库、上阵、升星、洗槽、炼化。"""

    def __init__(self, db, user_id: int, now_fn=None, rng=None):
        self.db = db
        self.user_id = int(user_id)
        self.now_fn = now_fn or datetime.now
        self.rng = rng or random

    @staticmethod
    def _apply_fate_status(pet: Dict, fate_lv: int,
                           pets: List[Dict]) -> None:
        """把本命等级、前置条件和激活状态拆成稳定字段。

        页面只读这几个字段，不再自己拼“暂不生效”：
        - ``fate_desc``：纯效果文案，不含状态后缀；
        - ``fate_state``：inactive / blocked / active / preview / pending；
        - ``fate_state_label``：未激活 / 条件未满足 / 已激活；
        - ``fate_state_hint``：为什么没激活，或激活后是否已计入；
        - ``fate_effective``：只有真正上阵且前置满足才为 True。
        """
        zodiac = int(pet.get("zodiac") or 0)
        equipped = bool(pet.get("equipped"))
        gate_met = fate_talent_gate_met(zodiac, pets)
        pending = bool(fate_pending(zodiac) and fate_lv > 0)
        state = fate_state_key(
            fate_lv, gate_met=gate_met, equipped=equipped, pending=pending)
        requirement = fate_talent_requirement_text(zodiac)
        desc = fate_text(zodiac, fate_lv)
        pet["fate_desc"] = desc
        pet["fate_name"] = desc  # 兼容旧字段：只放效果，不夹状态后缀
        pet["fate_state"] = state
        pet["fate_state_label"] = fate_state_text(state)
        pet["fate_state_hint"] = fate_state_hint(
            zodiac, fate_lv, gate_met=gate_met,
            equipped=equipped, pending=pending)
        pet["fate_requirement"] = requirement
        pet["fate_gate_reason"] = (
            requirement if state == "blocked" else "")
        pet["fate_effective"] = state == "active"
        pet["fate_pending"] = pending

    @staticmethod
    def first_screen_queries(user_id, with_items=True):
        """灵宠阁首屏要读的几条互不依赖 SQL，供入口预热整批取回。

        顺序与 load(with_items=True) 一致；少一条都让预取整批失效。
        """
        uid = [user_id]
        queries = [
            (SQL_PETS_ALL, uid),
            (SQL_TALENTS_ALL, uid),
            (SQL_WALLET_ALL, uid),
            (SQL_EXP_POOL, uid),
        ]
        if with_items:
            queries.append((_item_counts_sql(), [user_id, *PET_ITEM_NAMES]))
            queries.append((_stock_counts_sql(), [user_id, *PET_ITEM_NAMES]))
        # 图鉴留档放最后：旧库还没建 pet_codex 时，load() 可以把它当
        # 可选查询吞掉，不让整页灵宠因为一张新表打不开。
        queries.append((SQL_PET_CODEX, uid))
        return queries

    # ---------------------------------------------------------------- helpers
    def _query(self, sql, params=()):
        return self.db.execute_query(sql, params) or []

    def _multi_rows(self, queries, optional_last=False):
        """一次往返读多条互不依赖的 SQL；云端走 pipeline，本地逐条。

        load() 以前是 pets → pet_talent_slots → pet_wallet 三次串行往返。
        云端每次约 190ms，领 40 枚蛋时光读灵宠就要半秒多。这里把三条
        无依赖的查询合并成一次请求；失败才退回逐条，结果口径不变。
        入口预热过的快照直接在进程内命中，不再发 HTTP。

        optional_last 用于道具量这类缺表也不能挡住详情页的查询：可以是
        True（只容错最后一条）或整数（容错最后 N 条）。旧库没有
        user_items / pet_item_stock 时两条道具查询都按空结果处理。
        """
        optional_count = 1 if optional_last is True else int(optional_last or 0)
        take = getattr(self.db, "take_prefetched_many", None)
        if callable(take):
            cached = take(queries)
            if cached is not None and len(cached) == len(queries):
                return cached
        cloud = getattr(self.db, "cloud", None)
        conn = None
        # 手机端适配层：一次 pipeline 往返读全部首屏查询（每人约省 4 次往返）
        many = getattr(self.db, "fetch_many", None)
        if callable(many):
            try:
                results = many(queries)
            except Exception:
                results = None
            if isinstance(results, list) and len(results) == len(queries):
                return results
        if cloud is not None and getattr(cloud, "use_turso", False):
            conn = getattr(cloud, "conn", None)
        elif getattr(self.db, "use_turso", False):
            conn = getattr(self.db, "conn", None)
        if conn is not None:
            try:
                results = conn.execute_multi_query(queries)
            except Exception:
                results = None
            if isinstance(results, list) and len(results) == len(queries):
                return [result.get("rows") or [] for result in results]
        parts = []
        for index, (sql, params) in enumerate(queries):
            try:
                parts.append(self._query(sql, params))
            except Exception:
                if optional_count and index >= len(queries) - optional_count:
                    parts.append([])
                else:
                    raise
        return parts

    def _batch(self, statements):
        return self.db.execute_batch(statements)

    def _rand(self) -> float:
        try:
            return float(self.rng.random())
        except AttributeError:
            return random.random()

    def _uniform(self, low, high) -> float:
        try:
            return float(self.rng.uniform(low, high))
        except AttributeError:
            return random.uniform(low, high)

    def _choice(self, values):
        values = list(values)
        if not values:
            return None
        try:
            return self.rng.choice(values)
        except AttributeError:
            return random.choice(values)

    # ---------------------------------------------------------------- schema
    def ensure(self) -> None:
        result = self.db.ensure_incubation_schema()
        if isinstance(result, dict) and not any(result.values()):
            raise RuntimeError("灵宠表结构初始化失败")
        if not getattr(self.db, "_pet_insignia_backfilled", False):
            self._backfill_legacy_insignia()
        self._ensure_exp_remainder()

    def _ensure_exp_remainder(self) -> None:
        """惰性建小数经验余量表；建失败就退回旧取整口径，不阻断领经验。"""
        if getattr(self.db, "_pet_exp_remainder_ready", False):
            return
        try:
            self._batch([(
                "CREATE TABLE IF NOT EXISTS pet_exp_remainder ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "user_id INTEGER NOT NULL, "
                "source_key TEXT NOT NULL, "
                "remainder_after REAL NOT NULL DEFAULT 0, "
                "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "UNIQUE (user_id, source_key))", ())])
            self.db._pet_exp_remainder_ready = True
        except Exception:
            self.db._pet_exp_remainder_ready = False


    def _backfill_legacy_insignia(self) -> None:
        """旧宠没有灵印字段时，按首槽方向补一次并写回，避免洗槽后换印。"""
        try:
            rows = self._query(
                "SELECT p.id, COALESCE((SELECT t.talent_type FROM pet_talent_slots t "
                "WHERE t.pet_id = p.id ORDER BY t.slot_index LIMIT 1), '') "
                "FROM pets p WHERE p.user_id = ? AND COALESCE(p.insignia, '') = ''",
                (self.user_id,))
            statements = []
            for pet_id, first_talent in rows:
                key = insignia_for_talent(first_talent)
                if not key:
                    key = insignia_for_pet(dict(id=int(pet_id)))
                statements.append((
                    "UPDATE pets SET insignia = ? WHERE id = ? "
                    "AND COALESCE(insignia, '') = ''", (key, int(pet_id))))
            if statements:
                self.db.execute_batch(statements)
            setattr(self.db, "_pet_insignia_backfilled", True)
        except Exception:
            # 补列/旧库异常不能挡住灵宠页；读侧仍有稳定回退。
            pass

    # ---------------------------------------------------------------- read
    def _talent_rows(self, pet_ids: List[int]) -> Dict[int, List[Dict]]:
        if not pet_ids:
            return {}
        placeholders = ",".join("?" for _ in pet_ids)
        rows = self._query(
            "SELECT id, pet_id, slot_index, talent_type, roll_pct, value_locked "
            f"FROM pet_talent_slots WHERE pet_id IN ({placeholders}) "
            "ORDER BY pet_id, slot_index", tuple(pet_ids))
        result = {}
        for row in rows:
            result.setdefault(int(row[1]), []).append(dict(
                id=int(row[0]), pet_id=int(row[1]), slot_index=int(row[2]),
                talent_type=str(row[3]), roll_pct=float(row[4] or 100),
                value_locked=bool(row[5]),
            ))
        return result

    def _wallet(self) -> Dict[str, int]:
        result = {"normal": 0, "silver": 0, "gold": 0}
        for row in self._query(
                "SELECT quality, souls FROM pet_wallet WHERE user_id = ?",
                (self.user_id,)):
            quality = str(row[0])
            if quality in result:
                result[quality] = max(0, int(row[1] or 0))
        return result

    def load(self, with_items: bool = False) -> Dict:
        """读灵宠快照；with_items=True 时把首屏道具量并入同一次往返。

        入口预热缓存命中时四条都从内存取，不再发 HTTP；未命中时云端也只需
        一次 pipeline，而不是 pets 三点读 + 道具单独一次。
        """
        self.ensure()
        queries = self.first_screen_queries(self.user_id, with_items=with_items)
        # 图鉴留档是最后一条，旧库缺表时按空结果处理；道具两条也在末尾。
        parts = self._multi_rows(
            queries, optional_last=3 if with_items else 1)
        rows, talent_rows, wallet_rows, pool_rows = parts[:4]
        items_rows = parts[4] if with_items and len(parts) > 4 else []
        stock_rows = parts[5] if with_items and len(parts) > 5 else []
        codex_rows = (parts[6] if with_items and len(parts) > 6
                      else (parts[4] if not with_items and len(parts) > 4
                            else [])) or []
        pets = []
        for row in rows:
            pets.append(dict(
                id=int(row[0]), user_id=self.user_id, zodiac=int(row[1]),
                quality=str(row[2]), star=int(row[3] or 1),
                level=int(row[4] or 1), exp=0,
                mutation=bool(row[5]), locked=bool(row[6]),
                first_protected=bool(row[7]), equipped=bool(row[8]),
                bio_unlocked=bool(row[9]), intimacy=int(row[10] or 0),
                spirit=int(row[11] or 0),
                bio_text=str(row[12] or "").strip(),
                pet_name=str(row[13] or "").strip(),
                insignia=str(row[14] or "").strip(),
            ))
        talents = {}
        for row in talent_rows:
            talents.setdefault(int(row[1]), []).append(dict(
                id=int(row[0]), pet_id=int(row[1]), slot_index=int(row[2]),
                talent_type=str(row[3]), roll_pct=float(row[4] or 100),
                value_locked=bool(row[5]),
            ))
        for pet in pets:
            pet["talents"] = talents.get(pet["id"], [])
            pet["insignia"] = insignia_for_pet(pet)
        # v21 之前的老宠没有个体小传：首次读到时按本宠字段生成并回写一次。
        # 生成只用 id/生肖/灵印/首槽，不引用同生肖其他灵宠，后面洗槽也不改写。
        missing_bio = [pet for pet in pets if not pet.get("bio_text")]
        if missing_bio:
            statements = []
            for pet in missing_bio:
                text = pet_bio(pet)
                pet["bio_text"] = text
                statements.append((
                    "UPDATE pets SET bio_text = ? WHERE user_id = ? AND id = ?",
                    (text, self.user_id, pet["id"])))
            try:
                self._batch(statements)
            except Exception:
                # 回写失败不挡读：本次先用内存里的文案，下次再补。
                pass
        wallet = {"normal": 0, "silver": 0, "gold": 0}
        for row in wallet_rows:
            quality = str(row[0])
            if quality in wallet:
                wallet[quality] = max(0, int(row[1] or 0))
        exp_pool = max(0, int(pool_rows[0][0] or 0)) if pool_rows else 0
        agg = self._aggregate_pets(pets)
        by_zodiac = agg["by_zodiac"]
        equipped = agg["equipped"]

        # 图鉴“曾收录”留档：每个生肖一条，品质/星级只作展示快照。
        # 现存灵宠仍按实时数据展示；炼化到一只不剩时回退到这条留档。
        codex_records = {}
        for row in codex_rows:
            zodiac_no = int(row[0] or 0)
            if not 1 <= zodiac_no <= 12:
                continue
            codex_records[zodiac_no] = dict(
                id=0, zodiac=zodiac_no, quality=str(row[1] or "normal"),
                star=int(row[2] or 1), level=int(row[3] or 1),
                mutation=bool(row[4]), pet_name=str(row[5] or "").strip(),
                insignia=str(row[6] or "").strip(),
                spirit=int(row[7] or 0), intimacy=int(row[8] or 0),
                equipped=False, locked=False, first_protected=False,
                talents=[], bio_text="", archived=True)
        codex = {zodiac_no: bool(by_zodiac.get(zodiac_no)
                                 or codex_records.get(zodiac_no))
                 for zodiac_no in range(1, 13)}
        equipped_learning = agg["equipped_learning"]
        ruizhi_bonus = agg["ruizhi_bonus"]
        spirit_p_bonus = agg["spirit_p_bonus"]
        dragon_bonus = agg["dragon_bonus"]
        result = dict(
            pets=pets, by_zodiac=by_zodiac, equipped=equipped,
            wallet=wallet, fate_levels=agg["fate_levels"],
            codex=codex, codex_count=sum(1 for v in codex.values() if v),
            codex_records=codex_records,
            equipped_by_quality=agg["equipped_by_quality"],
            exp_pool=exp_pool,
            equipped_learning=equipped_learning,
            ruizhi_bonus=ruizhi_bonus,
            dragon_bonus=dragon_bonus,
            spirit_p_bonus=spirit_p_bonus,
            chest_bonus_preview=ruizhi_bonus + dragon_bonus + spirit_p_bonus,
            care_cap_bonus=agg["care_cap_bonus"],
        )
        if with_items:
            result["item_counts"] = self._merge_counts(
                self._counts_from_rows(items_rows, PET_ITEM_NAMES),
                self._counts_from_rows(stock_rows, PET_ITEM_NAMES))
        return result

    def _aggregate_pets(self, pets: List[Dict]) -> Dict:
        """给每只宠补派生字段（四维/学习/评分/槽位…）并算出上阵聚合。

        `load()` 与「只改一格后本地补算」共用这一份逻辑：洗槽/锁槽这类
        只动一个天赋槽的写操作，可以直接在原地补算，不必再回云端重读一遍
        全量名册（少一次往返，也不会出现“评分为旧值”的错位）。
        """
        equipped_by_quality = {"normal": 0, "silver": 0, "gold": 0}
        for pet in pets:
            if pet["equipped"]:
                equipped_by_quality[pet["quality"]] = equipped_by_quality.get(
                    pet["quality"], 0) + 1
        fate_levels = {}
        for pet in pets:
            if pet["equipped"]:
                fate_levels[pet["id"]] = fate_level(
                    pet["quality"], equipped_by_quality.get(pet["quality"], 0))
        for pet in pets:
            fate_lv = fate_levels.get(pet["id"], 0)
            pet["fate_level"] = fate_lv
            self._apply_fate_status(pet, fate_lv, pets)
            pet["stats"] = combined_stats(pet, pet["talents"], fate_lv)
            pet["learning"] = learning_bonus(
                pet["talents"], pet["quality"], pet["star"], pet["mutation"],
                pet["insignia"])
            pet["score"] = score_breakdown(pet, pet["talents"], pet["stats"])
            pet["slot_count"] = slot_count(pet["star"], pet["quality"])
            pet["exp_next"] = exp_to_next(pet["level"])
            pet["talent_value_max"] = max(
                [talent_value(s["talent_type"], s["roll_pct"], pet["quality"],
                              pet["star"], pet["mutation"], pet["insignia"])
                 for s in pet["talents"]] or [0])
        by_zodiac = {zodiac: [] for zodiac in range(1, 13)}
        for pet in pets:
            by_zodiac.setdefault(pet["zodiac"], []).append(pet)
        equipped = {pet["zodiac"]: pet for pet in pets if pet["equipped"]}
        equipped_learning = equipped_learning_bonus(pets)
        ruizhi_bonus = float(equipped_learning.get("ruizhi", 0.0))
        spirit_p_bonus = equipped_spirit_bonus(pets)
        # 龙·龙息只加宝匣进度，不进四维、不进学习加成；且必须先有
        # 上阵的睿智天赋，否则本命不结算。
        has_ruizhi = equipped_has_talent(pets, "ruizhi")
        dragon_bonus = sum(
            float(fate_value(5, fate_levels.get(p["id"], 0)) or 0.0)
            for p in pets if has_ruizhi and p["equipped"] and p["zodiac"] == 5)
        care_cap_bonus = sum(
            int(fate_value(1, fate_levels.get(p["id"], 0)) or 0)
            for p in pets if p["equipped"] and p["zodiac"] == 1)
        return dict(
            by_zodiac=by_zodiac, equipped=equipped,
            equipped_by_quality=equipped_by_quality, fate_levels=fate_levels,
            equipped_learning=equipped_learning, ruizhi_bonus=ruizhi_bonus,
            spirit_p_bonus=spirit_p_bonus, dragon_bonus=dragon_bonus,
            care_cap_bonus=care_cap_bonus,
        )

    def _state_with_slot_change(self, state: Dict, pet_id: int,
                                slot_index: int, **changes) -> Dict:
        """在既有快照上改一格天赋，并把这只宠与上阵聚合一起补算。

        只用于洗槽/锁槽：这两件事都只动一个 `pet_talent_slots` 行，返回的
        新快照可以由旧快照原地推出，等价于重新 `load()` 一次的结果，
        但省掉一次云端往返。传入的 state 不会被修改。
        """
        if not isinstance(state, dict) or not state.get("pets"):
            # 手上没有完整名册（旧调用方/演示态）就退回整表重读，绝不返回假快照。
            return self.load()
        target = int(pet_id)
        index = int(slot_index)
        pets = []
        found = False
        for pet in state.get("pets") or ():
            # 每只都先浅拷贝一份：`_aggregate_pets` 会往 pet 里写派生字段，
            # 直接在页面正在绘制的那批 dict 上写会跨线程改同一对象
            # （主线程迭代时可能撞上“dictionary changed size during iteration”）。
            copy = dict(pet)
            copy["talents"] = [dict(s) for s in pet.get("talents") or ()]
            if int(pet.get("id") or 0) == target:
                found = True
                for slot in copy["talents"]:
                    if int(slot.get("slot_index") or 0) == index:
                        slot.update(changes)
            pets.append(copy)
        if not found:
            return self.load()
        merged = dict(state)
        merged["pets"] = pets
        merged.update(self._aggregate_pets(pets))
        return merged

    def _equipped_peiban_bonus(self) -> float:
        """所有已上阵灵宠的“陪伴”总加成，用于答题经验入池。

        只统计 equipped=1；仓库宠不计。多个陪伴槽直接相加，不做封顶。
        """
        pets_rows, talent_rows = self._multi_rows([
            (SQL_PETS_ALL, [self.user_id]),
            (SQL_TALENTS_ALL, [self.user_id]),
        ])
        talents_by_pet = {}
        for row in talent_rows:
            talents_by_pet.setdefault(int(row[1]), []).append(dict(
                talent_type=str(row[3]), roll_pct=float(row[4] or 100)))
        bonus = 0.0
        for row in pets_rows:
            if not bool(row[8]):
                continue
            pet = dict(id=int(row[0]), zodiac=int(row[1]), quality=str(row[2]),
                       star=int(row[3] or 1), mutation=bool(row[5]),
                       insignia=str(row[14] or "").strip())
            bonus += float(learning_bonus(
                talents_by_pet.get(pet["id"], []), pet["quality"], pet["star"],
                pet["mutation"], insignia_for_pet(pet)).get("peiban", 0.0))
        return bonus

    def equipped_learning_snapshot(self) -> Dict[str, object]:
        """上阵灵宠的累计加成快照：与灵宠阁顶栏“天赋累计”同一口径。

        顶栏是把每只上阵宠每个槽的 ``talent_value`` 相加，这里复用
        ``learning_bonus`` 与 ``equipped_learning_bonus``，所以答题侧拿到的
        就是玩家在顶栏看到的那个数，不会出现“顶栏 +5.93%、答题按 1% 算”。

        “山君本命：单词每 10 题学豆 +N”只在生肖 3 生效；同一生肖只能上阵一只，
        所以它是那一只的本命值，不随上阵只数叠加。生肖 2（青牛）每局给灵宠固定经验；
        生肖 4（玉兔）每局给答题玩家经验百分比，也都在这里一次取全；两者都要求先有
        上阵的陪伴天赋，否则本命不结算。
        只读不写，不做建表迁移，可以在后台线程调用。
        """
        rows = self._multi_rows([(SQL_EQUIPPED_LEARNING, [self.user_id])])[0]
        pets, by_id = [], {}
        for row in rows or ():
            pet_id = int(row[0])
            pet = by_id.get(pet_id)
            if pet is None:
                pet = dict(id=pet_id, zodiac=int(row[1]), quality=str(row[2]),
                           star=int(row[3] or 1), mutation=bool(row[4]),
                           insignia=str(row[5] or "").strip(),
                           equipped=True, talents=[])
                by_id[pet_id] = pet
                pets.append(pet)
            talent_type = str(row[6] or "")
            if talent_type:
                pet["talents"].append(dict(talent_type=talent_type,
                                           roll_pct=float(row[7] or 100)))
        result = {key: 0.0 for key in ("guoxue", "cihai", "danci", "peiban", "ruizhi")}
        result.update(beans_per_10=0, exp_flat_per_round=0,
                      exp_pct_per_round=0.0, player_exp_pct=0.0,
                      equipped_count=len(pets))
        if not pets:
            return result
        counts = {"normal": 0, "silver": 0, "gold": 0}
        for pet in pets:
            counts[pet["quality"]] = counts.get(pet["quality"], 0) + 1
        result.update(equipped_learning_bonus(pets))
        has_peiban = equipped_has_talent(pets, "peiban")
        for pet in pets:
            level = fate_level(pet["quality"], counts.get(pet["quality"], 0))
            if level <= 0:
                continue
            if pet["zodiac"] == 3:
                result["beans_per_10"] += int(fate_value(3, level) or 0)
            elif pet["zodiac"] == 2 and has_peiban:
                result["exp_flat_per_round"] += int(fate_value(2, level) or 0)
            elif pet["zodiac"] == 4 and has_peiban:
                result["player_exp_pct"] += float(fate_value(4, level) or 0.0)
        return result

    def grant_exp(self, source: str, source_key: str, base_exp: int = 10) -> Dict:
        """把一局答题经验写进灵宠经验池。

        ``source_key`` 必须是全局唯一业务键（通常 round_token）。ledger 唯一索引
        + AFTER INSERT 触发器保证：重复补写只加一次，池里不会多出来。
        返回值里的 ``granted`` 按 ledger 实际插入行数计算；重复结算返回
        ``granted=False``、``duplicate=True``，不会再报“又获得经验”。

        加成口径：
        - 陪伴天赋 → 乘在灵宠基础经验上；
        - 青牛本命 → 每局固定灵宠经验，直接加在结果上；
        - 玉兔本命 → 已改到答题玩家经验，不再进灵宠经验池。
        青牛本命必须先有上阵的陪伴天赋才结算，否则固定经验为 0。
        百分比不足 1 点的零头写进 pet_exp_remainder 逐局累计，攒够 1 点
        再进经验池；否则 10×1.01 会被 round 成 10，面板上的 +1% 永远不生效。
        没有上阵加成时 ``amount`` 仍严格等于 ``base_exp``（70→70）。
        """
        self.ensure()
        base = max(0, int(base_exp or 0))
        if base <= 0:
            return {"granted": False, "amount": 0, "bonus": 0.0,
                    "growth": 0, "duplicate": False}
        snapshot = self.equipped_learning_snapshot()
        peiban = float(snapshot.get("peiban", 0.0) or 0.0)
        growth = int(snapshot.get("exp_flat_per_round", 0) or 0)
        bonus = peiban
        key = str(source_key or "").strip()
        if not key:
            return {"granted": False, "amount": 0, "bonus": bonus,
                    "growth": growth, "duplicate": False}

        use_remainder = bool(getattr(self.db, "_pet_exp_remainder_ready", False))
        if use_remainder:
            # 先一次读“上一笔小数余量 + 本业务键是否已结算”，
            # 云端走 multi-query 只多一个往返；重复结算直接返回，不碰余量。
            rows = self._multi_rows([
                ("SELECT remainder_after FROM pet_exp_remainder "
                 "WHERE user_id = ? ORDER BY id DESC LIMIT 1", (self.user_id,)),
                ("SELECT 1 FROM pet_exp_ledger "
                 "WHERE user_id = ? AND source_key = ? LIMIT 1",
                 (self.user_id, key)),
            ])
            if rows[1]:
                return {"granted": False, "amount": 0, "bonus": bonus,
                        "growth": growth, "duplicate": True}
            prev_remainder = 0.0
            try:
                if rows[0]:
                    prev_remainder = max(0.0, float(rows[0][0][0] or 0.0))
            except (TypeError, ValueError, IndexError):
                prev_remainder = 0.0
            total = prev_remainder + float(base) * (1.0 + bonus) + float(growth)
            amount = max(0, int(math.floor(total + 1e-9)))
            remainder = max(0.0, total - amount)
        else:
            amount = max(0, int(round(float(base) * (1.0 + bonus))) + growth)
            remainder = 0.0
        if amount <= 0:
            return {"granted": False, "amount": 0, "bonus": bonus,
                    "growth": growth, "duplicate": False}
        statements = [
            ("INSERT OR IGNORE INTO pet_exp_pool (user_id, exp) VALUES (?, 0)",
             (self.user_id,)),
            ("INSERT OR IGNORE INTO pet_exp_ledger "
             "(user_id, source, source_key, base_exp, exp, bonus) "
             "VALUES (?, ?, ?, ?, ?, ?)",
             (self.user_id, str(source), key, base, amount, bonus)),
        ]
        if use_remainder:
            statements.append((
                "INSERT OR IGNORE INTO pet_exp_remainder "
                "(user_id, source_key, remainder_after) VALUES (?, ?, ?)",
                (self.user_id, key, remainder)))
        affected = self._batch(statements)
        # 触发器 trg_pet_exp_ledger_add 只在 ledger 真正插入时加一次池经验。
        # 重复 source_key 会被 INSERT OR IGNORE 忽略，触发器不触发；这里按
        # ledger 的实际影响行数返回，不能把“重复结算”报成“又获得经验”。
        inserted = bool(affected and len(affected) >= 2
                        and int(affected[1] or 0) > 0)
        if not inserted:
            return {"granted": False, "amount": 0, "bonus": bonus,
                    "growth": growth, "duplicate": True}
        return {"granted": True, "amount": amount, "bonus": bonus,
                "growth": growth, "duplicate": False}

    def level_up(self, pet_id: int) -> Tuple[bool, str, Optional[Dict]]:
        """消耗经验池给指定灵宠升 1 级；返回 (ok, msg, 新状态)。"""
        self.ensure()
        rows = self._query(
            "SELECT level FROM pets WHERE user_id = ? AND id = ?",
            (self.user_id, int(pet_id)))
        if not rows:
            return False, "找不到这只灵宠", None
        level = max(1, int(rows[0][0] or 1))
        if level >= PET_LEVEL_MAX:
            return False, f"已满级 Lv.{PET_LEVEL_MAX}", None
        cost = exp_to_next(level)
        pool = self._query(SQL_EXP_POOL, (self.user_id,))
        have = max(0, int(pool[0][0] or 0)) if pool else 0
        if have < cost:
            return False, f"经验池 {have}/{cost}，还差 {cost - have}", None
        self._batch([
            ("UPDATE pet_exp_pool SET exp = exp - ?, "
             "updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
             (cost, self.user_id)),
            ("UPDATE pets SET level = level + 1, exp = 0 "
             "WHERE user_id = ? AND id = ?",
             (self.user_id, int(pet_id))),
        ])
        return True, f"升级成功 · Lv.{level + 1}", self.load()

    @staticmethod
    def _counts_from_rows(rows, names=PET_ITEM_NAMES):
        """把 (name, quantity) 行折成页面用的持有量。"""
        names = tuple(str(name) for name in names)
        counts = {name: 0 for name in names}
        for name, quantity in rows or ():
            name = str(name)
            if name in counts:
                counts[name] = max(0, int(quantity or 0))
        return counts

    @staticmethod
    def _merge_counts(old_counts, new_counts):
        merged = dict(old_counts)
        for name, quantity in (new_counts or {}).items():
            merged[name] = max(0, int(merged.get(name, 0) or 0)) + max(
                0, int(quantity or 0))
        return merged

    def _restate_equip_state(self, state: Dict) -> None:
        """上阵标记写成功后，就地重算派生字段，省掉一次完整 load。"""
        pets = state.get("pets") or []
        equipped_by_quality = {"normal": 0, "silver": 0, "gold": 0}
        for pet in pets:
            if pet.get("equipped"):
                equipped_by_quality[pet["quality"]] = equipped_by_quality.get(
                    pet["quality"], 0) + 1
        fate_levels = {}
        for pet in pets:
            if pet.get("equipped"):
                fate_levels[pet["id"]] = fate_level(
                    pet["quality"], equipped_by_quality.get(pet["quality"], 0))
        for pet in pets:
            fate_lv = fate_levels.get(pet["id"], 0)
            pet["fate_level"] = fate_lv
            self._apply_fate_status(pet, fate_lv, pets)
            pet["stats"] = combined_stats(pet, pet["talents"], fate_lv)
            pet["learning"] = learning_bonus(
                pet["talents"], pet["quality"], pet["star"], pet["mutation"],
                pet.get("insignia") or insignia_for_pet(pet))
            pet["score"] = score_breakdown(pet, pet["talents"], pet["stats"])
            pet["talent_value_max"] = max(
                [talent_value(s["talent_type"], s["roll_pct"], pet["quality"],
                              pet["star"], pet["mutation"],
                              pet.get("insignia") or insignia_for_pet(pet))
                 for s in pet["talents"]] or [0])
        state["equipped_by_quality"] = equipped_by_quality
        state["fate_levels"] = fate_levels
        state["equipped"] = {pet["zodiac"]: pet for pet in pets
                             if pet.get("equipped")}
        learning = equipped_learning_bonus(pets)
        state["equipped_learning"] = learning
        state["ruizhi_bonus"] = float(learning.get("ruizhi", 0.0))
        state["spirit_p_bonus"] = equipped_spirit_bonus(pets)
        state["dragon_bonus"] = sum(
            float(fate_value(5, fate_levels.get(p["id"], 0)) or 0.0)
            for p in pets
            if equipped_has_talent(pets, "ruizhi")
            and p.get("equipped") and p["zodiac"] == 5)
        state["chest_bonus_preview"] = (
            state["ruizhi_bonus"] + state["dragon_bonus"]
            + state["spirit_p_bonus"])
        state["care_cap_bonus"] = sum(
            int(fate_value(1, fate_levels.get(p["id"], 0)) or 0)
            for p in pets if p.get("equipped") and p["zodiac"] == 1)

    def equipped_pets_for_incubation(self) -> List[Dict]:
        """给孵化服务用的轻量上阵快照，含天赋与本命等级。"""
        state = self.load()
        equipped = [dict(pet) for pet in state["equipped"].values()]
        for pet in equipped:
            pet["fate_level"] = state["fate_levels"].get(pet["id"], 0)
        return equipped

    def wallet(self) -> Dict[str, int]:
        return self._wallet()

    # ---------------------------------------------------------------- new pet
    def build_new_pet_statements(self, egg_uid: str, egg_key: str,
                                 quality: str, zodiac: int, mutation: bool,
                                 pet_id: Optional[int] = None,
                                 first_protected: Optional[bool] = None,
                                 intimacy: int = 0, pet_name: str = "",
                                 preset_insignia: Optional[str] = None,
                                 preset_talent: Optional[str] = None,
                                 preset_roll: Optional[float] = None
                                 ) -> Tuple[List[Tuple], Dict]:
        """生成收蛋事务里的灵宠语句。

        返回 (statements, info)。pet_id 预分配，避免 execute_batch 无法
        取回 last_insert_rowid 的问题；单人游戏下不会和别的进程抢 id。
        批量收蛋时由调用方一次查出 MAX(id) 和已有灵宠数量，再逐枚传入
        pet_id / first_protected，避免每枚蛋都多打两次数据库往返。
        pet_name 为空时按本生肖已有数量补默认名「未羊13号」。
        破壳固定 Lv.1、0 经验；品质/变异不再赠送等级或经验，后续经验
        只能从三科答题进入共享池并由玩家手动升级。
        """
        self.ensure()
        quality = str(quality or pet_quality_for_egg(egg_key))
        # 变异个体的品质统一为金；基础四维另有保底，不能让银/普通蛋
        # 变异后仍停在 Lv.1，反而低于同品质正常破壳的金蛋。
        if mutation:
            quality = "gold"
        zodiac = max(1, min(12, int(zodiac or 1)))
        if pet_id is None:
            # pets.id 是全局主键：必须取全表 MAX(id)，不能只取本用户，
            # 否则新账号会拿到 1 号并与别的用户已占用的 id 冲突。
            rows = self._query(
                "SELECT COALESCE(MAX(id), 0) FROM pets",
                ())
            pet_id = int(rows[0][0] or 0) + 1 if rows else 1
        pet_id = int(pet_id)
        if first_protected is None:
            existing = self._query(
                "SELECT COUNT(*) FROM pets WHERE user_id = ? AND zodiac = ? AND quality = ?",
                (self.user_id, zodiac, quality))
            first_protected = 1 if not existing or int(existing[0][0] or 0) == 0 else 0
        first_protected = 1 if first_protected else 0
        # 图鉴已改为“曾收录”留档，first_protected 只为兼容旧库保留，
        # 不再参与炼化拦截，也不在 UI 上显示为“图鉴保护”。
        # 破壳不再按品质/变异补等级或经验：所有新宠从 Lv.1、0 经验开始。
        level, exp = 1, 0
        intimacy = max(0, min(100, int(intimacy or 0)))
        pet_name = str(pet_name or "").strip()
        if not pet_name:
            name_rows = self._query(
                "SELECT COALESCE(pet_name, '') FROM pets "
                "WHERE user_id = ? AND zodiac = ?",
                (self.user_id, zodiac))
            pet_name = next_default_pet_name(
                zodiac, [row[0] for row in name_rows or ()])
        # 灵印在生成灵宠时定下：4 选 1，任意生肖都可能带任意印。
        # 首槽从本印方向的天赋里随机，后续槽仍全随机；灵印只放大匹配天赋。
        insignia = str(preset_insignia or "").strip()
        if insignia not in INSIGNIAS:
            insignia = self._choice(INSIGNIA_KEYS) or INSIGNIA_KEYS[0]
        # 觅宠境预览会先把灵印/首槽掷好；结缘时原样复用同一组值，
        # 否则玩家在卡面看到的“国学”会变成领回后的“时享”。
        talent_type = str(preset_talent or "").strip()
        if talent_type not in INSIGNIAS[insignia]["talents"]:
            talent_type = self._choice(INSIGNIAS[insignia]["talents"])
        try:
            roll_pct = float(preset_roll)
        except (TypeError, ValueError):
            roll_pct = 0.0
        if not 80.0 <= roll_pct <= 120.0:
            roll_pct = round(self._uniform(80.0, 120.0), 1)
        # 小传在收蛋时一次定稿并入库，之后洗槽、改名都不重写。
        bio_text = pet_bio(dict(
            id=pet_id, zodiac=zodiac, quality=quality,
            mutation=bool(mutation), insignia=insignia,
            talent_type=talent_type))
        statements = [(
            "INSERT INTO pets "
            "(id, user_id, zodiac, quality, star, level, exp, mutation, locked, "
            "first_protected, equipped, bio_unlocked, intimacy, spirit, bio_text, "
            "pet_name, insignia, created_at) "
            "VALUES (?, ?, ?, ?, 1, ?, ?, ?, 0, ?, 0, 0, ?, 0, ?, ?, ?, ?)",
            (pet_id, self.user_id, zodiac, quality, level, exp,
             1 if mutation else 0, first_protected, intimacy, bio_text, pet_name,
             insignia, _now_text()))]
        statements.append((
            "INSERT INTO pet_talent_slots "
            "(pet_id, slot_index, talent_type, roll_pct, value_locked, created_at) "
            "VALUES (?, 1, ?, ?, 0, ?)",
            (pet_id, talent_type, roll_pct, _now_text())))
        # 新宠立刻进图鉴留档；只有品质更高、同品质星更高时才覆盖旧记录，
        # 避免后来孵出的低品质个体把已收录的高品质展示打回去。
        statements.append((
            "INSERT INTO pet_codex "
            "(user_id, zodiac, quality, star, level, mutation, pet_name, "
            " insignia, spirit, intimacy, collected_at, updated_at) "
            "VALUES (?, ?, ?, 1, 1, ?, ?, ?, 0, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT(user_id, zodiac) DO UPDATE SET "
            "quality = excluded.quality, star = excluded.star, "
            "level = excluded.level, mutation = excluded.mutation, "
            "pet_name = excluded.pet_name, insignia = excluded.insignia, "
            "spirit = excluded.spirit, intimacy = excluded.intimacy, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE (CASE excluded.quality WHEN 'gold' THEN 2 "
            "        WHEN 'silver' THEN 1 ELSE 0 END) > "
            "      (CASE pet_codex.quality WHEN 'gold' THEN 2 "
            "        WHEN 'silver' THEN 1 ELSE 0 END) "
            "   OR (excluded.quality = pet_codex.quality "
            "       AND excluded.star > pet_codex.star)",
            (self.user_id, zodiac, quality, 1 if mutation else 0, pet_name,
             insignia, intimacy)))
        info = dict(
            pet_id=pet_id, zodiac=zodiac, quality=quality, mutation=bool(mutation),
            level=level, exp=exp, star=1, first_protected=bool(first_protected),
            talent_type=talent_type, roll_pct=roll_pct, insignia=insignia,
            slot_count=1, egg_uid=egg_uid, egg_key=egg_key, intimacy=intimacy,
            pet_name=pet_name, bio_text=bio_text,
        )
        return statements, info

    def pet_from_info(self, info: Dict) -> Dict:
        """把收蛋时预生成的 info 组一只完整灵宠，字段口径和 load() 一致。

        新宠不占编队、没有本命等级，所以只补它自己的面板数据；上层不需要
        为了“拿到这只新宠”再回库把 156 只灵宠全读一遍。
        """
        pet = dict(
            id=int(info["pet_id"]), user_id=self.user_id,
            zodiac=int(info["zodiac"]), quality=str(info["quality"]),
            star=int(info.get("star") or 1), level=int(info.get("level") or 1),
            exp=int(info.get("exp") or 0), mutation=bool(info.get("mutation")),
            locked=False, first_protected=bool(info.get("first_protected")),
            equipped=False, bio_unlocked=False,
            intimacy=max(0, min(100, int(info.get("intimacy") or 0))),
            spirit=max(0, min(SPIRIT_MAX, int(info.get("spirit") or 0))),
            bio_text=str(info.get("bio_text") or "").strip(),
            pet_name=str(info.get("pet_name") or "").strip(),
            insignia=str(info.get("insignia") or "").strip(),
            talents=[dict(
                id=0, pet_id=int(info["pet_id"]), slot_index=1,
                talent_type=str(info["talent_type"]),
                roll_pct=float(info.get("roll_pct") or 100),
                value_locked=False,
            )],
        )
        return self._decorate_pet(pet, 0)

    def _decorate_pet(self, pet: Dict, fate_lv: int) -> Dict:
        """和 load() 相同的派生字段，供单只新宠直接复用。"""
        pet["fate_level"] = int(fate_lv or 0)
        self._apply_fate_status(pet, pet["fate_level"], [pet])
        pet["insignia"] = insignia_for_pet(pet)
        if not pet.get("bio_text"):
            pet["bio_text"] = pet_bio(pet)
        pet["stats"] = combined_stats(pet, pet["talents"], pet["fate_level"])
        pet["learning"] = learning_bonus(
            pet["talents"], pet["quality"], pet["star"], pet["mutation"],
            pet["insignia"])
        pet["score"] = score_breakdown(pet, pet["talents"], pet["stats"])
        pet["slot_count"] = slot_count(pet["star"], pet["quality"])
        pet["exp_next"] = exp_to_next(pet["level"])
        pet["talent_value_max"] = max(
            [talent_value(s["talent_type"], s["roll_pct"], pet["quality"],
                          pet["star"], pet["mutation"], pet["insignia"])
             for s in pet["talents"]] or [0])
        return pet

    def apply_new_pets_to_state(self, state: Dict, infos: List[Dict]) -> Dict:
        """把刚入库的新宠直接并进页面状态，省掉收蛋后的整库回读。

        只追加、不重排：新宠未上阵，编队、本命等级、孵化加成都不会变。
        图鉴只在调用方本来就有 codex 时更新，避免拿“上阵快照”冒充全图鉴。
        """
        if not infos:
            return state
        pets = list(state.get("pets") or ())
        known = {int(p.get("id") or 0) for p in pets}
        added = []
        for info in infos:
            pet_id = int(info.get("pet_id") or 0)
            if pet_id <= 0 or pet_id in known:
                continue
            pet = self.pet_from_info(info)
            known.add(pet_id)
            pets.append(pet)
            added.append(pet)
        if not added:
            return state
        state["pets"] = pets

        by_zodiac = state.get("by_zodiac")
        if not isinstance(by_zodiac, dict):
            by_zodiac = {zodiac: [] for zodiac in range(1, 13)}
            for pet in pets:
                by_zodiac.setdefault(pet["zodiac"], []).append(pet)
        else:
            for pet in added:
                by_zodiac.setdefault(pet["zodiac"], []).append(pet)
        state["by_zodiac"] = by_zodiac

        codex = state.get("codex")
        if isinstance(codex, dict):
            for pet in added:
                codex[pet["zodiac"]] = True
            state["codex"] = codex
            state["codex_count"] = sum(1 for value in codex.values() if value)
        return state

    # ---------------------------------------------------------------- equip
    def equip(self, pet_id: int, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        state = state or self.load()
        pet = next((p for p in state["pets"] if p["id"] == int(pet_id)), None)
        if pet is None:
            return False, "没有这只灵宠", state
        if pet["equipped"]:
            return False, "这只灵宠已经上阵", state
        zodiac = pet["zodiac"]
        old = state["equipped"].get(zodiac)
        statements = [
            ("UPDATE pets SET equipped = 0 WHERE user_id = ? AND zodiac = ?",
             (self.user_id, zodiac)),
            ("UPDATE pets SET equipped = 1 WHERE user_id = ? AND id = ?",
             (self.user_id, int(pet_id))),
        ]
        self._batch(statements)
        for item in state["pets"]:
            if item["zodiac"] == zodiac:
                item["equipped"] = 0
        pet["equipped"] = 1
        self._restate_equip_state(state)
        message = f"「{self._name(pet)}」已上阵{ZODIAC_NAMES.get(zodiac, zodiac)}位"
        if old:
            message += f" · 原灵宠「{self._name(old)}」回到仓库"
        return True, message, state

    def unequip(self, zodiac: int,
                state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        state = state or self.load()
        pet = state["equipped"].get(int(zodiac))
        if pet is None:
            return False, "这个生肖位没有上阵灵宠", state
        self._batch([
            ("UPDATE pets SET equipped = 0 WHERE user_id = ? AND zodiac = ?",
             (self.user_id, int(zodiac)))])
        pet["equipped"] = 0
        self._restate_equip_state(state)
        return True, f"「{self._name(pet)}」已卸下", state

    # ---------------------------------------------------------------- star
    def star_up(self, pet_id: int) -> Tuple[bool, str, Dict]:
        state = self.load()
        pet = next((p for p in state["pets"] if p["id"] == int(pet_id)), None)
        if pet is None:
            return False, "没有这只灵宠", state
        cap = max_star_for(pet["quality"])
        if pet["star"] >= cap:
            return False, (f"{QUALITY_NAMES.get(pet['quality'], pet['quality'])}"
                           f"品质最高 {cap} 星，不能继续升星"), state
        cost = star_soul_cost(pet["star"])
        wallet = state["wallet"].get(pet["quality"], 0)
        if wallet < cost:
            return False, (f"{QUALITY_NAMES.get(pet['quality'], pet['quality'])}"
                           f"星魂不足，还差 {cost - wallet}"), state
        new_star = pet["star"] + 1
        old_slots = slot_count(pet["star"], pet["quality"])
        new_slots = slot_count(new_star, pet["quality"])
        add_count = max(0, new_slots - old_slots)
        used_types = {s["talent_type"] for s in pet["talents"]}
        available = [key for key in TALENT_KEYS if key not in used_types]
        new_types = []
        for _ in range(add_count):
            if not available:
                break
            picked = self._choice(available)
            available.remove(picked)
            new_types.append(picked)
        next_index = max([s["slot_index"] for s in pet["talents"]] or [0]) + 1
        statements = [
            ("UPDATE pet_wallet SET souls = souls - ? "
             "WHERE user_id = ? AND quality = ? AND souls >= ?",
             (cost, self.user_id, pet["quality"], cost)),
            ("UPDATE pets SET star = ? WHERE user_id = ? AND id = ?",
             (new_star, self.user_id, int(pet_id))),
        ]
        for offset, talent_type in enumerate(new_types):
            statements.append((
                "INSERT INTO pet_talent_slots "
                "(pet_id, slot_index, talent_type, roll_pct, value_locked, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                (int(pet_id), next_index + offset, talent_type,
                 roll_talent_open_value(self.rng), _now_text())))
        affected = self._batch(statements)
        if affected and not all(int(v or 0) > 0 for v in affected[:2]):
            return False, "升星失败：星魂或灵宠状态已变化，请刷新", state
        message = f"「{self._name(pet)}」升到 {new_star}★"
        if new_types:
            message += f" · 新开 {len(new_types)} 个天赋槽"
        return True, message, self.load()

    # ---------------------------------------------------------------- wash
    def _item_id(self, name: str) -> Optional[int]:
        rows = self._query(
            "SELECT id FROM items WHERE name = ? AND category = '灵宠道具' LIMIT 1",
            (name,))
        return int(rows[0][0]) if rows else None

    def _item_quantity(self, item_id: int) -> int:
        old_rows = self._query(
            "SELECT quantity FROM user_items WHERE user_id = ? AND item_id = ?",
            (self.user_id, int(item_id)))
        old = max(0, int(old_rows[0][0] or 0)) if old_rows else 0
        try:
            stock_rows = self._query(
                "SELECT quantity FROM pet_item_stock "
                "WHERE user_id = ? AND item_id = ?",
                (self.user_id, int(item_id)))
        except Exception:
            stock_rows = []
        stock = sum(max(0, int(row[0] or 0)) for row in stock_rows)
        return old + stock

    def item_counts_result(self, names=PET_ITEM_NAMES):
        """返回 (数量, 错误文案)。只有确属旧库缺表才算 0，网络错误要显式报出。"""
        names = tuple(str(name) for name in names)
        if not names:
            return {}, None
        try:
            rows = self._query(_item_counts_sql(names), (self.user_id, *names))
        except Exception as exc:
            if "no such table" in str(exc).lower():
                # 只读演示库/旧存档可能没有 items 表；这类情况按 0 展示。
                return {name: 0 for name in names}, None
            return ({name: 0 for name in names},
                    "道具数量读取失败，请重开灵宠阁后重试")
        counts = self._counts_from_rows(rows, names)
        try:
            stock_rows = self._query(_stock_counts_sql(names), (self.user_id, *names))
            counts = self._merge_counts(
                counts, self._counts_from_rows(stock_rows, names))
        except Exception as exc:
            if "no such table" not in str(exc).lower():
                return ({name: 0 for name in names},
                        "道具数量读取失败，请重开灵宠阁后重试")
        return counts, None

    def item_counts(self, names=PET_ITEM_NAMES) -> Dict[str, int]:
        """页面展示用：一次取回几种灵宠道具的持有量。"""
        return self.item_counts_result(names)[0]

    def _consume_item_statement(self, item_id: int, count: int = 1):
        """扣灵宠道具：先扣旧 user_items，不足再扣新 pet_item_stock。

        校验口径 ``_item_quantity`` 是 ``user_items + pet_item_stock`` 合计，
        扣减必须覆盖同一范围，否则道具只在新库存（v24 暖巢补给/商城/觅宠掉落）
        时会出现“校验通过、扣减 0 行”的白送。1 件走两表兜底，多件仍走旧表。
        """
        if int(count) == 1:
            return self._consume_one_bell_statement(item_id)
        return (
            "UPDATE user_items SET quantity = quantity - ? "
            "WHERE user_id = ? AND item_id = ? AND quantity >= ?",
            (int(count), self.user_id, int(item_id), int(count)))

    def _consume_one_bell_statement(self, item_id: int):
        """优先扣旧 user_items，旧库存为 0（或不足）时再扣新 pet_item_stock。

        返回 None 表示两处都没有可用库存，调用方必须据此中止操作。
        """
        old_rows = self._query(
            "SELECT quantity FROM user_items WHERE user_id = ? AND item_id = ?",
            (self.user_id, int(item_id)))
        if old_rows and int(old_rows[0][0] or 0) >= 1:
            # 这里必须直接返回扣旧库存的语句。回到 _consume_item_statement
            # 会再次进入本函数，形成无限递归；有旧库存时摇铃会直接 RecursionError。
            return (
                "UPDATE user_items SET quantity = quantity - 1 "
                "WHERE user_id = ? AND item_id = ? AND quantity >= 1",
                (self.user_id, int(item_id)))
        try:
            stock_rows = self._query(
                "SELECT id FROM pet_item_stock WHERE user_id = ? AND item_id = ? "
                "AND quantity >= 1 ORDER BY item_type, id LIMIT 1",
                (self.user_id, int(item_id)))
        except Exception:
            stock_rows = []
        if not stock_rows:
            return None
        stock_id = int(stock_rows[0][0])
        return (
            "UPDATE pet_item_stock SET quantity = quantity - 1, updated_at = ? "
            "WHERE id = ? AND user_id = ? AND item_id = ? AND quantity >= 1",
            (_now_text(), stock_id, self.user_id, int(item_id)))

    def set_value_lock(self, pet_id: int, slot_index: int, locked: bool,
                       state: Optional[Dict] = None):
        """锁定一个天赋槽。

        字段名仍是 value_locked（兼容旧库），但语义是“锁这一格的天赋”：
        锁定后洗槽不会换掉这个槽的天赋类型，只重随属性值（掷点）。

        `state` 传了就只改这一格并本地补算新快照，省掉收尾的整表重读；
        不传（旧调用方/离线测试）仍按原样重读一次全量。
        """
        ctx = self._slot_write_context(pet_id, "锁值符")
        if not ctx["pet_exists"]:
            return False, "没有这只灵宠", self._unchanged_state(state)
        slot = next((s for s in ctx["slots"]
                     if int(s["slot_index"]) == int(slot_index)), None)
        if slot is None:
            return False, "没有这个天赋槽", self._unchanged_state(state)
        if bool(slot["value_locked"]) == bool(locked):
            return False, "已经是当前锁定状态", self._unchanged_state(state)
        statements = [(
            "UPDATE pet_talent_slots SET value_locked = ? WHERE id = ? AND pet_id = ?",
            (1 if locked else 0, slot["id"], int(pet_id)))]
        if locked:
            if not ctx["item_id"]:
                return False, "缺少锁值符物品定义，请先补物品表", self._unchanged_state(state)
            if int(ctx["item_total"]) < 1:
                return False, "缺少锁值符，请先到学豆商城购买", self._unchanged_state(state)
            consume = self._consume_statement_from(ctx)
            if consume is None:
                return False, "缺少锁值符，请先到学豆商城购买", self._unchanged_state(state)
            statements.insert(0, consume)
        self._batch(statements)
        message = ("已锁定此槽天赋，洗槽只重随属性值" if locked
                   else "已解锁此槽天赋，洗槽会重随类型与属性值")
        return True, message, self._state_with_slot_change(
            state, pet_id, slot_index, value_locked=bool(locked))

    def wash_slot(self, pet_id: int, slot_index: int = None,
                  state: Optional[Dict] = None):
        """洗槽：只洗**选中的那一格**。

        锁值符锁的是这一格的天赋：没锁 → 类型与掷点一起重随；
        已锁 → 天赋类型保持不变，只重随属性值（所以锁了槽也照样能洗，
        旧实现直接报「该槽已锁天赋，先解锁再洗槽」才是 bug）。

        `state` 传了就只改这一格并本地补算新快照（页面手上本来就有完整
        名册），不再回云端重读一次；不传仍按原样整表重读。
        """
        ctx = self._slot_write_context(pet_id, "洗槽砂")

        # 拒绝路径才需要一份“没改动的快照”，成功路径直接用本地补算。
        def fail(message):
            return False, message, self._unchanged_state(state)

        if not ctx["pet_exists"]:
            return fail("没有这只灵宠")
        slots = list(ctx["slots"])
        if not slots:
            return fail("这只灵宠还没有天赋槽，先升星解锁")
        if slot_index is None:
            return fail("先在天赋页选中一个槽再洗槽")
        index = int(slot_index)
        slot = next((s for s in slots if int(s["slot_index"]) == index), None)
        if slot is None:
            return fail("这个天赋槽还没解锁，先升星开槽")
        if not ctx["item_id"]:
            return fail("缺少洗槽砂物品定义，请先补物品表")
        if int(ctx["item_total"]) < 1:
            return fail("缺少洗槽砂，请先到学豆商城购买")
        consume = self._consume_statement_from(ctx)
        if consume is None:
            return fail("缺少洗槽砂，请先到学豆商城购买")
        current = slot["talent_type"]
        locked = bool(slot["value_locked"])
        new_roll = round(self._uniform(80.0, 120.0), 1)
        if locked:
            # 锁天赋：只洗属性值，类型照旧写回，保证一行都不改类型。
            new_type = current
        else:
            # pet_talent_slots 上有 UNIQUE (pet_id, talent_type)：同一只宠不能
            # 带两个同类型天赋槽。所以候选必须避开**所有**别的槽（不只是已锁
            # 的那些），否则洗出重复类型会撞唯一键，整批事务回滚、玩家只看到
            # 「操作失败」。类型不够时才放宽到「允许仍是原类型」。
            used = {s["talent_type"] for s in slots if s is not slot}
            candidates = [k for k in TALENT_KEYS
                          if k not in used and k != current]
            if not candidates:
                candidates = [k for k in TALENT_KEYS if k not in used]
            if not candidates:
                return fail("这只灵宠的天赋槽已经占满所有天赋类型，换不了新的")
            new_type = self._choice(candidates)
        self._batch([
            consume,
            ("UPDATE pet_talent_slots SET talent_type = ?, roll_pct = ? "
             "WHERE id = ? AND pet_id = ?",
             (new_type, new_roll, slot["id"], int(pet_id))),
        ])
        name = TALENTS[new_type]["name"]
        if locked:
            msg = (f"洗槽完成 · 槽{index} {name} {new_roll:.0f}%"
                   f"（天赋已锁定，类型不变，只重随属性值）")
        elif new_type == current:
            msg = f"洗槽完成 · 槽{index} {name} {new_roll:.0f}%（类型仍是原天赋）"
        else:
            msg = (f"洗槽完成 · 槽{index} {TALENTS[current]['name']} → {name}"
                   f" {new_roll:.0f}%")
        return True, msg, self._state_with_slot_change(
            state, pet_id, index, talent_type=new_type, roll_pct=new_roll)

    def _slot_write_context(self, pet_id: int, item_name: str) -> Dict:
        """洗槽/锁槽的前置数据：**一次往返**读齐所有要用的东西。

        原来是 load 一次 + items 一次 + user_items 一次 + pet_item_stock 一次 +
        扣减前再把 user_items 查一次，云端每个查询都是一个往返，点一下洗槽
        要排 7～8 个往返。这些查询互相不依赖，合并成一条 pipeline 后只剩 1 个，
        写入也仍然只有一批事务。
        """
        queries = [
            ("SELECT id FROM pets WHERE user_id = ? AND id = ?",
             [self.user_id, int(pet_id)]),
            ("SELECT id, slot_index, talent_type, roll_pct, value_locked "
             "FROM pet_talent_slots WHERE pet_id = ? ORDER BY slot_index",
             [int(pet_id)]),
            ("SELECT i.id, COALESCE(u.quantity, 0) FROM items i "
             "LEFT JOIN user_items u ON u.item_id = i.id AND u.user_id = ? "
             "WHERE i.name = ? AND i.category = '灵宠道具' LIMIT 1",
             [self.user_id, str(item_name)]),
            ("SELECT s.id, s.quantity FROM pet_item_stock s "
             "JOIN items i ON i.id = s.item_id "
             "WHERE s.user_id = ? AND i.name = ? AND i.category = '灵宠道具' "
             "AND s.quantity >= 1 ORDER BY s.item_type, s.id",
             [self.user_id, str(item_name)]),
        ]
        pet_rows, slot_rows, item_rows, stock_rows = self._multi_rows(
            queries, optional_last=1)
        slots = [dict(id=int(row[0]), pet_id=int(pet_id),
                      slot_index=int(row[1]), talent_type=str(row[2]),
                      roll_pct=float(row[3] or 100),
                      value_locked=bool(row[4]))
                 for row in slot_rows]
        item_id = int(item_rows[0][0]) if item_rows else None
        old_qty = max(0, int(item_rows[0][1] or 0)) if item_rows else 0
        stock = [(int(row[0]), max(0, int(row[1] or 0))) for row in stock_rows]
        return dict(
            pet_exists=bool(pet_rows), slots=slots, item_id=item_id,
            old_qty=old_qty, stock=stock,
            item_total=old_qty + sum(qty for _, qty in stock),
        )

    def _consume_statement_from(self, ctx: Dict):
        """按已读到的两处库存决定扣哪一条；都没有可用库存时返回 None。

        口径与 `_consume_one_bell_statement` 一致（先扣旧 user_items，
        旧库存为 0 再扣新 pet_item_stock），只是不再重复查库。
        """
        if int(ctx.get("old_qty") or 0) >= 1:
            return (
                "UPDATE user_items SET quantity = quantity - 1 "
                "WHERE user_id = ? AND item_id = ? AND quantity >= 1",
                (self.user_id, ctx["item_id"]))
        for stock_id, qty in ctx.get("stock") or ():
            if qty >= 1:
                return (
                    "UPDATE pet_item_stock SET quantity = quantity - 1, "
                    "updated_at = ? WHERE id = ? AND user_id = ? "
                    "AND item_id = ? AND quantity >= 1",
                    (_now_text(), stock_id, self.user_id, ctx["item_id"]))
        return None

    def _unchanged_state(self, state: Optional[Dict]) -> Dict:
        """写没发生时的返回快照：有外部传入就用它，否则重新整表读一次。"""
        if isinstance(state, dict) and state.get("pets"):
            return state
        return self.load()

    # ---------------------------------------------------------------- affinity
    def use_affinity_bell(self, pet_id: int):
        """摇响「灵犀铃」，给结缘后的灵宠加灵犀。

        灵犀是结缘后的独立条：0–100，只放大本宠的基础四维；满 100 时
        同时解锁小传。铃仍是觅宠境死亡掉落的消耗品，没有物品定义或数量
        不足时明确报错，不静默加值。
        """
        state = self.load()
        pet = next((p for p in state["pets"] if p["id"] == int(pet_id)), None)
        if pet is None:
            return False, "没有这只灵宠", state
        if not pet_is_bonded(pet):
            return False, f"「{self._name(pet)}」尚未结缘，结缘后才能摇铃", state
        item_id = self._item_id("灵犀铃")
        if not item_id:
            return False, "缺少灵犀铃物品定义，请先补物品表", state
        if self._item_quantity(item_id) < 1:
            return False, "没有灵犀铃 · 去孵化室领暖巢补给，或灵宠离谷时拾得", state
        current = max(0, int(pet.get("spirit", 0) or 0))
        if current >= SPIRIT_MAX:
            return False, f"「{self._name(pet)}」的灵犀已满", state
        gain = min(SPIRIT_BELL_GAIN, SPIRIT_MAX - current)
        after = min(SPIRIT_MAX, current + gain)
        bio_unlocked = 1 if after >= SPIRIT_MAX else int(
            pet.get("bio_unlocked") or 0)
        consume = self._consume_one_bell_statement(item_id)
        if consume is None:
            return False, "没有灵犀铃 · 去孵化室领暖巢补给，或灵宠离谷时拾得", state
        self._batch([
            consume,
            ("UPDATE pets SET spirit = ?, bio_unlocked = ? "
             "WHERE user_id = ? AND id = ?",
             (after, bio_unlocked, self.user_id, int(pet_id))),
        ])
        message = f"摇响灵犀铃 ·「{self._name(pet)}」灵犀 +{gain}"
        if after >= SPIRIT_MAX and not pet.get("bio_unlocked"):
            message += " · 小传已解锁"
        return True, message, self.load()

    def bond_pet(self, pet_id: int, item_name: Optional[str] = None):
        """给已经领回、但还没结缘的灵宠补一次结缘。

        灵宠阁走独立规则：只认「觅宠灵契书」，选中后直接结缘，
        不再要求亲密度先满 100；「觅宠结缘信物」留给觅宠境使用。
        """
        state = self.load()
        pet = next((p for p in state["pets"] if p["id"] == int(pet_id)), None)
        if pet is None:
            return False, "没有这只灵宠", state
        if pet_is_bonded(pet):
            return False, f"「{self._name(pet)}」已经结缘了", state
        if item_name:
            if str(item_name) not in BOND_ITEMS:
                return False, "这件道具不能用于结缘", state
            if str(item_name) != PET_HOUSE_BOND_ITEM:
                return False, (f"「{item_name}」用于觅宠境结缘，"
                               f"灵宠阁补结缘请用「{PET_HOUSE_BOND_ITEM}」"), state
            candidates = (str(item_name),)
        else:
            candidates = (PET_HOUSE_BOND_ITEM,)
        chosen = ""
        item_id = 0
        for name in candidates:
            current_id = self._item_id(name)
            if current_id and self._item_quantity(current_id) > 0:
                chosen, item_id = str(name), int(current_id)
                break
        if not chosen:
            return False, (f"背包里没有「{PET_HOUSE_BOND_ITEM}」，"
                           "灵宠阁补结缘需要它（不限亲密度）"), state
        consume = self._consume_one_bell_statement(item_id)
        if consume is None:
            return False, f"背包里的「{chosen}」不足 1 件", state
        self._batch([
            consume,
            ("UPDATE pets SET intimacy = 100 "
             "WHERE user_id = ? AND id = ? AND intimacy < 100",
             (self.user_id, int(pet_id))),
        ])
        return (True,
                f"「{self._name(pet)}」已结缘 · 消耗「{chosen}」",
                self.load())

    # ---------------------------------------------------------------- refine
    def set_locked(self, pet_id: int) -> Tuple[bool, str, Dict]:
        state = self.load()
        pet = next((p for p in state["pets"] if p["id"] == int(pet_id)), None)
        if pet is None:
            return False, "没有这只灵宠", state
        new_value = 0 if pet["locked"] else 1
        self._batch([
            ("UPDATE pets SET locked = ? WHERE user_id = ? AND id = ?",
             (new_value, self.user_id, int(pet_id)))])
        return True, ("已加锁" if new_value else "已解锁"), self.load()

    def refine(self, pet_id: int, confirm_five: bool = False,
               state: Optional[Dict] = None,
               pet: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """炼化一只灵宠。

        页面已经持有最新快照时，把 state/pet 一起传进来，避免为了校验再读
        一次全量灵宠；删除成功后也直接在快照上摘掉这只，不再回读数据库。
        """
        state = state if state is not None else self.load()
        if pet is None:
            pet = next((p for p in state["pets"] if p["id"] == int(pet_id)), None)
        if pet is None:
            return False, "没有这只灵宠", state
        if pet["locked"]:
            return False, "已加锁的灵宠不能炼化", state
        if pet.get("equipped"):
            return False, "上阵中的灵宠不能炼化，请先卸下", state
        if pet["star"] >= 5 and not confirm_five:
            return False, "五星及以上灵宠炼化需要二次确认", state
        souls = refine_souls(pet["star"], pet["quality"],
                            slots=len(pet.get("talents") or []))
        self._batch([
            # 炼化前先把这只的最终状态写进图鉴留档，保证它是同生肖
            # 最后一只时，图鉴仍显示“已收录”，而不是退回未收录。
            ("INSERT INTO pet_codex "
             "(user_id, zodiac, quality, star, level, mutation, pet_name, "
             " insignia, spirit, intimacy, collected_at, updated_at) "
             "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, "
             "        CURRENT_TIMESTAMP) "
             "ON CONFLICT(user_id, zodiac) DO UPDATE SET "
             "quality = excluded.quality, star = excluded.star, "
             "level = excluded.level, mutation = excluded.mutation, "
             "pet_name = excluded.pet_name, insignia = excluded.insignia, "
             "spirit = excluded.spirit, intimacy = excluded.intimacy, "
             "updated_at = CURRENT_TIMESTAMP "
             "WHERE (CASE excluded.quality WHEN 'gold' THEN 2 "
             "        WHEN 'silver' THEN 1 ELSE 0 END) > "
             "      (CASE pet_codex.quality WHEN 'gold' THEN 2 "
             "        WHEN 'silver' THEN 1 ELSE 0 END) "
             "   OR (excluded.quality = pet_codex.quality "
             "       AND excluded.star > pet_codex.star) "
             "   OR (excluded.quality = pet_codex.quality "
             "       AND excluded.star = pet_codex.star "
             "       AND excluded.level > pet_codex.level)",
             (self.user_id, int(pet["zodiac"]), pet["quality"],
              int(pet["star"] or 1), int(pet.get("level") or 1),
              1 if pet.get("mutation") else 0, self._name(pet),
              str(pet.get("insignia") or ""), int(pet.get("spirit") or 0),
              int(pet.get("intimacy") or 0))),
            ("DELETE FROM pet_talent_slots WHERE pet_id = ?", (int(pet_id),)),
            ("DELETE FROM pets WHERE user_id = ? AND id = ?",
             (self.user_id, int(pet_id))),
            ("INSERT INTO pet_wallet (user_id, quality, souls) VALUES (?, ?, ?) "
             "ON CONFLICT(user_id, quality) DO UPDATE SET souls = souls + ?",
             (self.user_id, pet["quality"], souls, souls)),
        ])
        self._remove_pet_from_state(state, pet, souls)
        return (True,
                f"「{self._name(pet)}」已炼化 · "
                f"{QUALITY_NAMES.get(pet['quality'], pet['quality'])}星魂 +{souls}",
                state)

    @staticmethod
    def _remove_pet_from_state(state: Dict, pet: Dict, souls: int) -> None:
        """把炼化结果就地合并进已有快照，保持和 load() 同一套派生字段。"""
        pet_id = int(pet["id"])
        zodiac = int(pet.get("zodiac") or 0)
        quality = str(pet.get("quality") or "normal")
        state["pets"] = [p for p in state.get("pets", [])
                         if int(p.get("id") or 0) != pet_id]
        cats = state.get("by_zodiac", {}).get(zodiac)
        if cats is not None:
            state["by_zodiac"][zodiac] = [
                p for p in cats if int(p.get("id") or 0) != pet_id]
        equipped = state.get("equipped") or {}
        if int((equipped.get(zodiac) or {}).get("id") or 0) == pet_id:
            equipped.pop(zodiac, None)
        wallet = state.setdefault("wallet", {})
        wallet[quality] = max(0, int(wallet.get(quality, 0) or 0)) + int(souls)
        # 图鉴“曾收录”不受炼化影响：把这只的最终状态留档，再按
        # 现存灵宠或留档是否有记录重算 12 格。
        records = state.setdefault("codex_records", {})
        old = records.get(zodiac)
        rank = {"normal": 0, "silver": 1, "gold": 2}
        from .pet_rules import PET_NAMES
        if (old is None
                or rank.get(quality, 0) > rank.get(str(old.get("quality")), 0)
                or (quality == str(old.get("quality"))
                    and int(pet.get("star") or 1) > int(old.get("star") or 1))
                or (quality == str(old.get("quality"))
                    and int(pet.get("star") or 1) == int(old.get("star") or 1)
                    and int(pet.get("level") or 1) > int(old.get("level") or 1))):
            records[zodiac] = dict(
                id=0, zodiac=zodiac, quality=quality,
                star=int(pet.get("star") or 1), level=int(pet.get("level") or 1),
                mutation=bool(pet.get("mutation")),
                pet_name=(str(pet.get("pet_name") or "").strip()
                          or PET_NAMES.get(zodiac, "灵宠")),
                insignia=str(pet.get("insignia") or ""),
                spirit=int(pet.get("spirit") or 0),
                intimacy=int(pet.get("intimacy") or 0),
                equipped=False, locked=False, first_protected=False,
                talents=[], bio_text="", archived=True)
        codex = {zodiac_no: bool(state.get("by_zodiac", {}).get(zodiac_no)
                                 or records.get(zodiac_no))
                 for zodiac_no in range(1, 13)}
        state["codex"] = codex
        state["codex_count"] = sum(1 for value in codex.values() if value)
        # 炼化本身不允许上阵/加锁个体（refine 已拦），这里仍按剩余灵宠重算
        # 本命与加成：页面持有的快照必须与 load() 同一口径，否则顶栏的
        # 陪伴/学豆/照料上限会继续按已消失的灵宠算。
        pets_left = state.get("pets", [])
        equipped_by_quality = {"normal": 0, "silver": 0, "gold": 0}
        for left in pets_left:
            if left.get("equipped"):
                equipped_by_quality[left["quality"]] = (
                    equipped_by_quality.get(left["quality"], 0) + 1)
        fate_levels = {}
        for left in pets_left:
            if left.get("equipped"):
                fate_levels[left["id"]] = fate_level(
                    left["quality"],
                    equipped_by_quality.get(left["quality"], 0))
        for left in pets_left:
            left["fate_level"] = fate_levels.get(left["id"], 0)
            PetService._apply_fate_status(
                left, left["fate_level"], pets_left)
            left["stats"] = combined_stats(
                left, left.get("talents", []), left["fate_level"])
            left["score"] = score_breakdown(
                left, left.get("talents", []), left["stats"])
            left["learning"] = learning_bonus(
                left.get("talents", []), left["quality"], left["star"],
                left.get("mutation", False),
                str(left.get("insignia") or ""))
        state["fate_levels"] = fate_levels
        state["equipped_by_quality"] = equipped_by_quality
        learning = equipped_learning_bonus(pets_left)
        state["equipped_learning"] = learning
        state["ruizhi_bonus"] = float(learning.get("ruizhi", 0.0))
        state["spirit_p_bonus"] = equipped_spirit_bonus(pets_left)
        has_ruizhi = equipped_has_talent(pets_left, "ruizhi")
        state["dragon_bonus"] = sum(
            float(fate_value(5, fate_levels.get(left["id"], 0)) or 0.0)
            for left in pets_left
            if has_ruizhi and left.get("equipped") and left["zodiac"] == 5)
        state["chest_bonus_preview"] = (state["ruizhi_bonus"]
                                        + state["dragon_bonus"]
                                        + state["spirit_p_bonus"])
        state["care_cap_bonus"] = sum(
            int(fate_value(1, fate_levels.get(left["id"], 0)) or 0)
            for left in pets_left if left.get("equipped") and left["zodiac"] == 1)

    # ---------------------------------------------------------------- misc
    @staticmethod
    def _name(pet: Dict) -> str:
        from .pet_rules import PET_NAMES
        return (str(pet.get("pet_name") or "").strip()
                or PET_NAMES.get(int(pet.get("zodiac") or 0), "灵宠"))

