"""十二生肖灵宠的纯规则层。

这个模块不读写数据库，只放配置与可复现计算，供孵化服务、灵宠服务和
Pygame 页面共用。所有数值都来自已冻结的施工稿；施工稿未定义的项会
明确标成 ``None`` / ``待接入``，不在结算里假装生效。

坐标说明：
- 百分比统一用小数保存，0.08 表示 +8%。
- 时长/分钟的数值单位是分钟。
- 概率增量统一用“百分点的小数”，0.003 表示 +0.3pp。
"""

from __future__ import annotations

import random
import re
from typing import Dict, Iterable, List, Optional, Tuple

ZODIAC_NAMES = {
    1: "子鼠",
    2: "丑牛",
    3: "寅虎",
    4: "卯兔",
    5: "辰龙",
    6: "巳蛇",
    7: "午马",
    8: "未羊",
    9: "申猴",
    10: "酉鸡",
    11: "戌狗",
    12: "亥猪",
}

# 十二地支的五行归属。这里只做“灵宠是什么五行”的稳定标识，
# 不凭空给数值加成；后续要接相生相克，再单独加结算规则。
ZODIAC_ELEMENTS = {
    1: "水",
    2: "土",
    3: "木",
    4: "木",
    5: "土",
    6: "火",
    7: "火",
    8: "土",
    9: "金",
    10: "金",
    11: "土",
    12: "水",
}
ELEMENT_ORDER = ("金", "木", "水", "火", "土")
ELEMENT_NAMES = {
    "金": "金行",
    "木": "木行",
    "水": "水行",
    "火": "火行",
    "土": "土行",
}
ELEMENT_COLORS = {
    "金": (238, 207, 133),
    "木": (143, 219, 163),
    "水": (126, 192, 235),
    "火": (244, 150, 128),
    "土": (214, 181, 128),
}

# 现实活动层：龙按传说设定为飞行灵兽；鸡是鸟纲，能短距扑飞，归空中。
# 其余十种按现实习性归地面，不按“会不会腾云”或浮空石台的位置来分。
ZODIAC_HABITATS = {
    1: "ground",
    2: "ground",
    3: "ground",
    4: "ground",
    5: "air",
    6: "ground",
    7: "ground",
    8: "ground",
    9: "ground",
    10: "air",
    11: "ground",
    12: "ground",
}
HABITAT_NAMES = {"air": "空中", "ground": "地面"}


def zodiac_element(zodiac: int) -> str:
    """返回生肖的五行字（金/木/水/火/土）；未知生肖返回空串。"""
    try:
        return ZODIAC_ELEMENTS.get(int(zodiac or 0), "")
    except (TypeError, ValueError):
        return ""


def element_name(zodiac: int) -> str:
    """返回可直接上屏的五行名，例如“水行”。"""
    return ELEMENT_NAMES.get(zodiac_element(zodiac), "五行未定")


def element_color(zodiac: int) -> tuple:
    """返回该生肖五行的主题色；未知生肖用中性灰蓝。"""
    return ELEMENT_COLORS.get(zodiac_element(zodiac), (150, 176, 184))


def zodiac_habitat(zodiac: int) -> str:
    """返回生肖的现实活动层：air / ground；未知生肖返回空串。"""
    try:
        return ZODIAC_HABITATS.get(int(zodiac or 0), "")
    except (TypeError, ValueError):
        return ""


def habitat_name(zodiac: int) -> str:
    """返回可直接上屏的活动层名称，例如“空中灵宠”。"""
    return f"{HABITAT_NAMES.get(zodiac_habitat(zodiac), '地面')}灵宠"



PET_NAMES = {
    1: "玄鼠",
    2: "青牛",
    3: "山君",
    4: "玉兔",
    5: "应龙",
    6: "腾蛇",
    7: "天马",
    8: "白泽",
    9: "灵明",
    10: "重明",
    11: "天狗",
    12: "天蓬",
}

# 灵宠赐名：默认名用“生肖名 + 本生肖排名编号”，例如“未羊13号”。
# 12 个汉字足够容纳一个自定义昵称，超出部分在输入框里直接拦住。
PET_NAME_MAX_CHARS = 12


def default_pet_name(zodiac: int, rank: int) -> str:
    """生成默认灵宠名；排名从 1 开始，不会返回空字符串。"""
    base = ZODIAC_NAMES.get(int(zodiac or 0), "灵宠")
    return f"{base}{max(1, int(rank or 1))}号"


def default_name_rank(name: str, zodiac: int) -> Optional[int]:
    """识别「生肖+编号+号」默认名的编号；自定义昵称返回 None。"""
    base = ZODIAC_NAMES.get(int(zodiac or 0), "")
    text = str(name or "").strip()
    if not base or not text.startswith(base):
        return None
    match = re.fullmatch(re.escape(base) + r"(\d+)号", text)
    if not match:
        return None
    try:
        rank = int(match.group(1))
    except (TypeError, ValueError):
        return None
    return rank if rank > 0 else None


def next_default_pet_name(zodiac: int, existing_names: Iterable[str]) -> str:
    """在已占用编号里找最小的空号，避免自动补名撞名。"""
    occupied = set()
    for name in existing_names or ():
        rank = default_name_rank(name, zodiac)
        if rank is not None:
            occupied.add(rank)
    rank = 1
    while rank in occupied:
        rank += 1
    return default_pet_name(zodiac, rank)

# 每只灵宠的独立小传：不用同一生肖的通用文案。
# 破壳来历、灵印性情、首槽习惯、个体小习惯拼成，按个体 id 稳定选习惯；
# 生成后写入 pets.bio_text，洗槽、改名都不会改写这段经历。
BIO_ORIGINS = {
    1: ("粮仓的月光先落在它尾尖，才凝成一点灵光",
        "谷仓的风绕着蛋壳转，尾尖才亮起灵光"),
    2: ("蹄下先聚起一层薄云，它才稳稳落地",
        "蹄声先震开一圈薄云，它才站稳"),
    3: ("第一声低吼就把巢边的风惊动了",
        "虎纹先亮了一下，巢边的风才跟着动"),
    4: ("月宫的药香跟着它一起落进巢里",
        "月影先落进巢里，药香才慢慢散开"),
    5: ("云气绕着蛋壳转了三圈才肯散",
        "雷声在壳里滚了一圈，云气才散开"),
    6: ("梁上的尘光落下来，它却没有脚",
        "梁上垂下一线尘光，它顺着光游出来"),
    7: ("鬃毛里带着细小的电光，一落地就噼啪作响",
        "四蹄先溅起火星，鬃毛才带上电光"),
    8: ("它一睁眼，巢边的草叶都安静了",
        "草叶先朝它弯下去，它才睁开眼"),
    9: ("它手快，先抓住了旁边的灵果",
        "壳一裂，它先翻了个跟头才落地"),
    10: ("双瞳映出晨光，整只巢都亮了一下",
         "第一声啼叫穿透蛋壳，巢里就亮了"),
    11: ("它先绕着巢走了一圈，才肯停下",
         "它先竖起耳朵听了半圈，才肯卧下"),
    12: ("福气太厚，蛋壳裂得比谁都慢",
         "福气太沉，蛋壳裂开时还冒了点暖光"),
}

BIO_INSIGNIA_TRAITS = {
    "su": "性子安静，做事有始有终",
    "xing": "眼睛亮，学东西总先一步",
    "xia": "爱热闹，也最会陪人",
    "yuehua": "性情温润，运气一向不差",
}

BIO_TALENT_TRAITS = {
    "guoxue": "背起诗文来一本正经",
    "cihai": "遇到生僻字非要追到底",
    "danci": "听见新词就跟着念",
    "peiban": "最会安静守在旁边",
    "ruizhi": "学新东西总比别人快半拍",
    "lingqiao": "爪子巧，收拾东西很利落",
    "qinhe": "照料时轻手轻脚",
    "jingxiu": "见不得巢具上有一点毛刺",
    "naihu": "守在巢边最耐得住",
    "xingyun": "常能捡到别人漏掉的小东西",
}

BIO_HABITS = (
    "爱把灵果藏进巢边的石缝",
    "常在午后追着台座上的光斑跑",
    "听见铃响会先竖起耳朵",
    "喜欢把掉落的羽毛一根根码好",
    "睡醒后先绕着巢走一圈",
    "遇到生人就躲到台座后面",
    "爱用尾巴扫平巢边的细砂",
    "总把最圆的那颗灵果留到最后",
    "下雨前会提前把蛋往怀里拢",
    "爱趴在窗边数经过的影子",
    "闻到新草香就会打个滚",
    "会把小石子排成一条线",
    "喜欢把额头贴在温热的蛋壳上",
    "一到夜里就格外精神",
    "捡到亮东西会先叼回巢里",
    "被夸时会假装没听见",
)

# 个体灵纹：用 pet_id 做无重复编码，保证同生肖的每只小传都不同。
BIO_MARK_PARTS = ("左耳后", "右眼角", "前爪心", "尾尖", "颈侧", "额心")
BIO_MARK_COLORS = ("月白", "青金", "赤金", "墨紫", "霜银", "朱砂", "苔青", "琥珀")
BIO_MARK_SHAPES = ("小云纹", "星点", "弧形纹", "双环纹", "细羽纹", "菱纹", "水波纹", "焰纹")
BIO_MARK_SIZES = ("米粒大", "豆粒大", "指甲盖大", "铜钱大")
BIO_MARK_TONES = ("浅", "深")
BIO_MARK_TOTAL = (len(BIO_MARK_PARTS) * len(BIO_MARK_COLORS)
                  * len(BIO_MARK_SHAPES) * len(BIO_MARK_SIZES)
                  * len(BIO_MARK_TONES))

def _bio_mark_text(seed: int) -> str:
    """把编号混排成“部位/颜色/深浅/大小/纹样”的独有灵纹描述。"""
    code = max(0, int(seed or 0))
    part = BIO_MARK_PARTS[code % len(BIO_MARK_PARTS)]
    code //= len(BIO_MARK_PARTS)
    color = BIO_MARK_COLORS[code % len(BIO_MARK_COLORS)]
    code //= len(BIO_MARK_COLORS)
    shape = BIO_MARK_SHAPES[code % len(BIO_MARK_SHAPES)]
    code //= len(BIO_MARK_SHAPES)
    size = BIO_MARK_SIZES[code % len(BIO_MARK_SIZES)]
    code //= len(BIO_MARK_SIZES)
    tone = BIO_MARK_TONES[code % len(BIO_MARK_TONES)]
    return f"{part}有一枚{tone}{color}的{size}的{shape}灵纹"

def pet_bio(pet: Dict, mark_seed: Optional[int] = None) -> str:
    """按个体生成一段小传；同一只灵宠每次得到同一段文字。

    只读 pet 自己的字段，不依赖同生肖的其他灵宠；结果会写进
    bio_text 持久化。id 用于稳定选小习惯和个体灵纹，灵纹不直接显示编号。
    mark_seed 仅供历史去重时换一个灵纹，不改变新宠生成规则。
    """
    zodiac = max(1, min(12, int((pet or {}).get("zodiac") or 1)))
    pet_id = int((pet or {}).get("id") or 0)
    origin_options = BIO_ORIGINS.get(zodiac, ("破壳时带起一阵细小的灵风",))
    origin = origin_options[pet_id % len(origin_options)]
    insignia = str((pet or {}).get("insignia") or "").strip()
    if not insignia:
        insignia = str(insignia_for_pet(pet) or "su")
    talent = str((pet or {}).get("talent_type") or "").strip()
    if not talent:
        slots = (pet or {}).get("talents") or []
        if slots:
            talent = str((slots[0] or {}).get("talent_type") or "")
    insignia_name = INSIGNIAS.get(insignia, {}).get("name", "灵印")
    ins_trait = BIO_INSIGNIA_TRAITS.get(insignia, "性子还没完全定下来")
    talent_trait = BIO_TALENT_TRAITS.get(talent, "")
    habit_index = (pet_id * 7 + zodiac * 13
                   + len(talent) * 5) % len(BIO_HABITS)
    habit = BIO_HABITS[habit_index]
    text = (f"这只{ZODIAC_NAMES.get(zodiac, '灵宠')}灵宠破壳时，{origin}。"
            f"它带着{insignia_name}，{ins_trait}")
    if talent_trait:
        text += f"，{talent_trait}"
    seed = pet_id if mark_seed is None else int(mark_seed)
    text += f"。它{_bio_mark_text(seed)}。"
    return text + f"闲下来时，它{habit}。"


FATE_NAMES = {
    1: "机敏",
    2: "勤耕",
    3: "虎威",
    4: "轻捷",
    5: "龙息",
    6: "蜕皮",
    7: "奔行",
    8: "温和",
    9: "巧手",
    10: "报晓",
    11: "守巢",
    12: "福气",
}

QUALITY_NAMES = {"normal": "普通", "silver": "银", "gold": "金"}
QUALITY_ORDER = {"normal": 0, "silver": 1, "gold": 2}
# 天赋槽值倍率：只作用于天赋，不作用于 12 兽基础四维。
# 金 5★ 对普通 3★ 的天赋总潜力约 2.72 倍（原 3.33 倍）。
QUALITY_COEFF = {"normal": 0.75, "silver": 0.90, "gold": 1.05}
# 基础四维品质系数：普通 1.00、银 1.12、金 1.25。
# 只乘基础表，避免同生肖银蛋/金蛋破壳后面板完全一样。
QUALITY_BASE_COEFF = {"normal": 1.00, "silver": 1.12, "gold": 1.25}
# 历史常量，仅为兼容旧引用保留；破壳已固定 Lv.1，不再按品质送等级。
PET_HATCH_LEVEL = {"normal": 1, "silver": 2, "gold": 2}
# 星级与槽位都按品质封顶：普通 3★/3 槽、银 4★/4 槽、金 5★/5 槽。
QUALITY_STAR_CAP = {"normal": 3, "silver": 4, "gold": 5}
STAR_MAX = max(QUALITY_STAR_CAP.values())
STAR_COEFF = {1: 1.0, 2: 1.1, 3: 1.2, 4: 1.3, 5: 1.4}
MUTATION_COEFF = 1.10
# 槽位上限与星级上限一致，升一星开一槽。
SLOT_CAP = dict(QUALITY_STAR_CAP)
# 蛋巢基础耐久，与 incubation_service.NEST_BASE_DURABILITY 保持一致。
NEST_DURABILITY_BASE = 100.0
# 基础照料＋亲和合计最多放大到 1.20 倍。当前 12 只满配理论上限约
# 1.196 倍，收到 1.20 后与真实上限对齐，同时保留未来加新来源的少量余量。
CARE_BONUS_CAP = 1.20
# 四宝修理：基础修理＋精修天赋＋巧手本命，全场最多削 65% 耗时。
# 与 incubation_service.NEST_REPAIR_BONUS_CAP 保持一致。
REPAIR_BONUS_CAP = 0.65

# 结缘后的「灵犀」：只放大本宠的基础四维，不碰天赋槽、本命和顶栏累计。
# 四档按 0 / 40 / 80 / 100 分段；100 同时解锁小传。
SPIRIT_MAX = 100
SPIRIT_BELL_GAIN = 5
# 档位名称是文案，固定；门槛/倍率/P 贡献都由后台可配（pet_game_config）。
SPIRIT_TIER_NAMES = ("初契", "相契", "深契", "通灵")
SPIRIT_TIER_CAPS = (39, 79, 99, 100)
SPIRIT_TIER_MULTS = (1.00, 1.04, 1.08, 1.12)
# 灵露·静心的 P：每只已上阵、已结缘灵宠按灵犀档位贡献 0 / 1.4% / 2.8% / 4.2%。
# 12 只满灵犀 = 12 × 4.2% = 50.4%；P 不封顶。
SPIRIT_CONTRIBUTION_PCTS = (0.000, 0.014, 0.028, 0.042)


def build_spirit_tiers(caps, values):
    """按“上限 + 档值”重建四档区间；低界 = 上一档上限 + 1。"""
    tiers = []
    low = 0
    for cap, name, value in zip(caps, SPIRIT_TIER_NAMES, values):
        cap = int(cap)
        tiers.append((int(low), cap, str(name), float(value)))
        low = cap + 1
    return tuple(tiers)


SPIRIT_TIERS = build_spirit_tiers(SPIRIT_TIER_CAPS, SPIRIT_TIER_MULTS)
SPIRIT_CONTRIBUTION_TIERS = build_spirit_tiers(SPIRIT_TIER_CAPS,
                                              SPIRIT_CONTRIBUTION_PCTS)


def spirit_stage(value) -> Dict:
    """灵犀当前档位：返回 key/name/multiplier 与下一档门槛。"""
    try:
        current = max(0, min(SPIRIT_MAX, int(value or 0)))
    except (TypeError, ValueError):
        current = 0
    for idx, (low, high, name, mult) in enumerate(SPIRIT_TIERS):
        if low <= current <= high:
            nxt = SPIRIT_TIERS[idx + 1] if idx + 1 < len(SPIRIT_TIERS) else None
            return dict(value=current, name=name, multiplier=float(mult),
                        next_at=(nxt[0] if nxt else None))
    return dict(value=current, name="初契", multiplier=1.0, next_at=40)


def spirit_multiplier(value) -> float:
    """灵犀对本宠基础四维的倍率；只用于 base_stats 出来的四项。"""
    return float(spirit_stage(value)["multiplier"])


def pet_is_bonded(pet: Dict) -> bool:
    """是否已经完成结缘。

    入库灵宠的 intimacy 是“结缘前亲密度”的快照：结缘成功写 100，
    未结缘写 0。旧版本直接改过 spirit，才会出现 intimacy<100 但
    spirit>0 的倒挂；数据修复会把这些按已结缘保留。
    """
    try:
        return int((pet or {}).get("intimacy") or 0) >= 100
    except (TypeError, ValueError):
        return False


def pet_spirit_multiplier(pet: Dict) -> float:
    """只有已结缘的灵宠才吃灵犀倍率；未结缘不能靠旧数据白拿加成。"""
    if not pet_is_bonded(pet):
        return 1.0
    return spirit_multiplier((pet or {}).get("spirit", 0))


def spirit_contribution(value) -> float:
    """单只灵宠给灵露·静心的 P 贡献：0 / 1.4% / 2.8% / 4.2%。"""
    try:
        current = max(0, min(SPIRIT_MAX, int(value or 0)))
    except (TypeError, ValueError):
        current = 0
    for low, high, _name, pct in SPIRIT_CONTRIBUTION_TIERS:
        if low <= current <= high:
            return float(pct)
    return 0.0


def equipped_spirit_bonus(pets: Iterable[Dict]) -> float:
    """只汇总已上阵且已结缘灵宠的灵犀 P；仓库宠不计入。"""
    total = 0.0
    for pet in pets or ():
        if not int(pet.get("equipped") or 0):
            continue
        if not pet_is_bonded(pet):
            continue
        total += spirit_contribution(pet.get("spirit", 0))
    return total


# Lv.20 的四维基础值。照料/孵化/修理是百分比；耐久是固定点。
PET_BASE_LV20 = {
    1: dict(care=0.08, hatch=0.00, repair=0.04, endurance=0.0),
    2: dict(care=0.04, hatch=0.00, repair=0.00, endurance=16.0),
    3: dict(care=0.00, hatch=0.00, repair=0.08, endurance=8.0),
    4: dict(care=0.04, hatch=0.08, repair=0.00, endurance=0.0),
    5: dict(care=0.00, hatch=0.08, repair=0.04, endurance=0.0),
    6: dict(care=0.00, hatch=0.04, repair=0.10, endurance=0.0),
    7: dict(care=0.00, hatch=0.10, repair=0.00, endurance=4.0),
    8: dict(care=0.08, hatch=0.00, repair=0.00, endurance=10.0),
    9: dict(care=0.06, hatch=0.00, repair=0.12, endurance=0.0),
    10: dict(care=0.00, hatch=0.05, repair=0.08, endurance=0.0),
    11: dict(care=0.00, hatch=0.00, repair=0.04, endurance=20.0),
    12: dict(care=0.00, hatch=0.05, repair=0.00, endurance=12.0),
}

PET_LEVEL_MAX = 20

# 上线版升级曲线：前期低、后期逐步抬高，总经验 10,450。
# Lv.1→2 为 70，Lv.19→20 为 1,290；按 300 经验/天约 34.8 天满级。
# 这里用常量表而不是公式，避免取整后总量对不上。
PET_LEVEL_EXP_TABLE = (
    70, 90, 125, 160, 200,
    245, 295, 350, 410, 475,
    545, 620, 700, 785, 875,
    970, 1070, 1175, 1290,
)
PET_LEVEL_TOTAL_EXP = sum(PET_LEVEL_EXP_TABLE)


def exp_to_next(level: int) -> int:
    """当前等级升到下一级所需经验。

    等级上限 20；Lv.20 没有下一级，返回 0。Lv.1～Lv.19 直接查上线版
    常量表，总经验 10,450。后续运营调整只改 ``PET_LEVEL_EXP_TABLE``。
    """
    value = max(1, min(PET_LEVEL_MAX, int(level or 1)))
    if value >= PET_LEVEL_MAX:
        return 0
    return int(PET_LEVEL_EXP_TABLE[value - 1])


def add_pet_exp(level: int, exp: int, gained: int) -> Tuple[int, int]:
    """把经验加到灵宠上，返回 (新等级, 新经验)。"""
    level = max(1, min(PET_LEVEL_MAX, int(level or 1)))
    exp = max(0, int(exp or 0)) + max(0, int(gained or 0))
    while level < PET_LEVEL_MAX:
        need = exp_to_next(level)
        if need <= 0 or exp < need:
            break
        exp -= need
        level += 1
    if level >= PET_LEVEL_MAX:
        level = PET_LEVEL_MAX
        exp = 0
    return level, exp


# 10 条天赋。value 是“100% 槽值”的基础值。
# kind: pct=百分比，minute=分钟，pp=百分点。
TALENTS = {
    "guoxue": dict(name="国学", kind="pct", base=0.01, desc="国学答题学豆 +1%"),
    "cihai": dict(name="辞海", kind="pct", base=0.01, desc="辞海答题学豆 +1%"),
    "danci": dict(name="单词", kind="pct", base=0.01, desc="单词答题学豆 +1%"),
    "peiban": dict(name="陪伴", kind="pct", base=0.01, desc="灵宠经验 +1%（零头累计）"),
    "ruizhi": dict(name="睿智", kind="pct", base=0.02, desc="宝匣点数 +2%"),
    "lingqiao": dict(name="时享", kind="minute", base=6.6, desc="时享 +6.6"),
    "qinhe": dict(name="亲和", kind="pct", base=0.02, desc="照料 +2%"),
    "jingxiu": dict(name="精修", kind="pct", base=0.02, desc="修理 +2%"),
    "naihu": dict(name="耐护", kind="pct", base=0.02, desc="耐久 +2%"),
    "xingyun": dict(name="幸运", kind="pp", base=0.0004, desc="异色/返高品质蛋 +0.04pp"),
}
TALENT_KEYS = tuple(TALENTS.keys())

# 4 灵印：只做“方向增益”，不做第二套品质。
# 四个印的加成比例相同，区别只在各自对应的天赋方向；任意生肖都能带。
INSIGNIAS = {
    "su": dict(
        name="素印", direction="照料",
        talents=("qinhe", "jingxiu", "naihu"),
        color=(150, 220, 178),
        desc="照料、修理、耐久方向的天赋 +20%",
    ),
    "xing": dict(
        name="星印", direction="学科",
        talents=("guoxue", "cihai", "danci"),
        color=(146, 196, 255),
        desc="国学、辞海、单词方向的天赋 +20%",
    ),
    "xia": dict(
        name="霞印", direction="时光 · 陪伴",
        talents=("lingqiao", "peiban"),
        color=(255, 190, 138),
        desc="时享、陪伴方向的天赋 +20%",
    ),
    "yuehua": dict(
        name="月华印", direction="成长 · 福运",
        talents=("ruizhi", "xingyun"),
        color=(214, 178, 255),
        desc="成长、异色/返高品质蛋方向的天赋 +20%",
    ),
}
INSIGNIA_KEYS = tuple(INSIGNIAS.keys())
INSIGNIA_COEFF = 1.20


def insignia_name(key: str) -> str:
    meta = INSIGNIAS.get(str(key or ""))
    return str(meta["name"]) if meta else "未定"


def insignia_color(key: str) -> tuple:
    meta = INSIGNIAS.get(str(key or ""))
    return tuple(meta["color"]) if meta else (128, 150, 172)


def insignia_direction(key: str) -> str:
    meta = INSIGNIAS.get(str(key or ""))
    return str(meta["direction"]) if meta else "未定"


def insignia_for_talent(talent_type: str) -> str:
    """某条天赋属于哪个灵印方向；不属于任何方向时返回空串。"""
    key = str(talent_type or "")
    for insignia, meta in INSIGNIAS.items():
        if key in meta["talents"]:
            return insignia
    return ""


def insignia_matches(insignia: str, talent_type: str) -> bool:
    meta = INSIGNIAS.get(str(insignia or ""))
    return bool(meta) and str(talent_type or "") in meta["talents"]


_INSIGNIA_DESC_BASE = {}


def insignia_boost_text() -> str:
    """灵印匹配的加成文案：跟着 INSIGNIA_COEFF 现算，别再写死 +20%。"""
    pct = (float(INSIGNIA_COEFF) - 1.0) * 100.0
    return f"+{pct:.0f}%"


def refresh_insignia_copy() -> None:
    """把四枚灵印的说明里的百分比改成当前倍率（apply 改倍率后要调一次）。"""
    for key, meta in INSIGNIAS.items():
        desc = str(meta.get("desc") or "")
        base = _INSIGNIA_DESC_BASE.get(key)
        if base is None:
            base = desc.rsplit("+", 1)[0].strip() if "+" in desc else desc
            _INSIGNIA_DESC_BASE[key] = base
        meta["desc"] = f"{base} {insignia_boost_text()}"


refresh_insignia_copy()

def default_insignia(pet_id, talents=()) -> str:
    """旧宠没有灵印时，按首槽天赋方向稳定回退。

    没有天赋或天赋不在四方向里时，按宠物 id 固定落到一个印；
    同一只宠每次读取结果一致，不会因为刷新页面换印。
    """
    for slot in talents or ():
        key = insignia_for_talent(slot.get("talent_type"))
        if key:
            return key
    index = abs(int(pet_id or 0)) % len(INSIGNIA_KEYS)
    return INSIGNIA_KEYS[index]


def insignia_for_pet(pet: Dict) -> str:
    """取一只灵宠的灵印；新库直接读字段，旧库按稳定规则回退。"""
    key = str(pet.get("insignia") or "").strip()
    if key in INSIGNIAS:
        return key
    return default_insignia(pet.get("id"), pet.get("talents") or ())


def talent_value(talent_type: str, roll_pct: float, quality: str, star: int,
                 mutation: bool = False, insignia: str = "") -> float:
    """一个天赋槽的实际值。

    品质/星级/灵印只乘槽值；12 兽基础四维走独立的 QUALITY_BASE_COEFF，
    变异同时乘基础与槽值。星级上限由品质决定，不存在额外高星补偿。
    成色按五档给倍率，100 标准值仍落在极且倍率为 1.00。
    """
    meta = TALENTS.get(str(talent_type))
    if meta is None:
        return 0.0
    factor = talent_grade_value_factor(roll_pct)
    value = float(meta["base"]) * factor
    value *= float(QUALITY_COEFF.get(str(quality), 0.7))
    value *= float(STAR_COEFF.get(int(star or 1), 1.0))
    if mutation:
        value *= MUTATION_COEFF
    if insignia_matches(insignia, talent_type):
        value *= INSIGNIA_COEFF
    return value


def talent_grade_value_bounds(talent_type: str, grade: int, quality: str,
                              star: int, mutation: bool = False,
                              insignia: str = "") -> Tuple[float, float]:
    """某成色档在当前品质/星级/变异/灵印下的实际槽值区间。

    返回 (下限, 上限)。卡面显示的是这一槽的当前点值；这个区间才是
    “粗/精/极/珍/神”这一档本身覆盖的值域，两者不要混成一个数。
    """
    tier = max(1, min(len(TALENT_GRADE_BANDS), int(grade or 1)))
    low, high = TALENT_GRADE_BANDS[tier - 1]
    a = talent_value(talent_type, low, quality, star, mutation, insignia)
    b = talent_value(talent_type, high, quality, star, mutation, insignia)
    return (a, b) if a <= b else (b, a)


def max_star_for(quality: str) -> int:
    """该品质可升到的最高星级：普通 3、银 4、金 5。"""
    return int(QUALITY_STAR_CAP.get(str(quality), STAR_MAX))


def slot_count(star: int, quality: str) -> int:
    """星级对应的天赋槽总数：升一星开一槽，且不超过品质上限。

    普通 3★ 3 槽、银 4★ 4 槽、金 5★ 5 槽。
    """
    star = max(1, int(star or 1))
    return min(star, max_star_for(quality))


# 当前星级 → 升下一星需要的同品质星魂数。后台可配（pet_config.star_soul_cost）。
STAR_SOUL_COST = {1: 1, 2: 2, 3: 4, 4: 8}


def star_soul_cost(star: int) -> int:
    """当前星级升下一星需要的同品质星魂；品质满星时返回 0。"""
    return int(STAR_SOUL_COST.get(int(star or 1), 0))


def souls_to_star(target_star: int, current_star: int) -> int:
    """从当前星级升到目标星级累计还要多少枚星魂；已到位返回 0。"""
    target = max(1, int(target_star or 1))
    current = max(1, int(current_star or 1))
    if target <= current:
        return 0
    return sum(star_soul_cost(star) for star in range(current, target))


# 天赋槽“洗练成色”：不再直接显示 80–120% 的槽值，
# 而是按固定区间落成 5 档。100% 标准值落在“极”（第 3 档）。
TALENT_GRADE_BANDS = ((80, 89), (90, 96), (97, 103),
                      (104, 111), (112, 120))
TALENT_GRADE_NAMES = {1: "粗", 2: "精", 3: "极",
                      4: "珍", 5: "神"}
# 升星新开槽的成色概率（B 方案）：粗 30% / 精 28% / 极 22% /
# 珍 14% / 神 6%。每条新槽独立掷档，再在该档区间内取点值。
TALENT_OPEN_GRADE_WEIGHTS = {1: 30.0, 2: 28.0, 3: 22.0,
                             4: 14.0, 5: 6.0}
# 成色对槽值的实际倍率：极=1.00，粗明显偏低，神明显偏高。
# 同一档内仍保留 0.94–1.06 的洗练差异，但不再让五档看起来只差零点几。
TALENT_GRADE_VALUE_COEFF = {1: 0.68, 2: 0.84, 3: 1.00,
                            4: 1.18, 5: 1.40}
TALENT_GRADE_TIER_SPREAD = 0.12


def talent_grade(roll_pct) -> int:
    """把 80–120 的槽值落成 1–5 档成色；越界按端点夹住。"""
    try:
        roll = float(roll_pct)
    except (TypeError, ValueError):
        roll = 100.0
    value = max(80, min(120, int(roll)))
    for tier, (low, high) in enumerate(TALENT_GRADE_BANDS, 1):
        if low <= value <= high:
            return tier
    return 5


def roll_talent_open_grade(rng=None) -> int:
    """按 B 方案掷新开槽的成色档：30/28/22/14/6。"""
    rng = rng or random
    total = sum(TALENT_OPEN_GRADE_WEIGHTS.values())
    pick = float(rng.random())
    cumulative = 0.0
    for tier, weight in TALENT_OPEN_GRADE_WEIGHTS.items():
        cumulative += float(weight) / total
        # 0.30/0.58/0.80/0.94 这类边界用十进制字面值比较时，
        # 浮点累加会得到 0.579999…；留 1e-9 容差，边界归入高一档。
        if pick < cumulative - 1e-9:
            return int(tier)
    return max(TALENT_OPEN_GRADE_WEIGHTS)


def roll_talent_open_value(rng=None) -> float:
    """先按 B 方案掷成色档，再在该档 80–120 的区间内取一位小数。"""
    rng = rng or random
    tier = roll_talent_open_grade(rng)
    low, high = TALENT_GRADE_BANDS[tier - 1]
    return round(float(rng.uniform(low, high)), 1)


def talent_grade_value_factor(roll_pct) -> float:
    """成色档位对应的实际倍率；同一档内按位置做小幅连续变化。"""
    try:
        roll = float(roll_pct)
    except (TypeError, ValueError):
        roll = 100.0
    roll = max(80.0, min(120.0, roll))
    tier = talent_grade(roll)
    low, high = TALENT_GRADE_BANDS[tier - 1]
    span = float(high - low)
    intra = (roll - low) / span if span > 0 else 0.5
    base = TALENT_GRADE_VALUE_COEFF.get(tier, 1.0)
    return base * (1.0 - TALENT_GRADE_TIER_SPREAD / 2.0
                   + TALENT_GRADE_TIER_SPREAD * intra)


def talent_grade_name(roll_pct) -> str:
    """槽值对应的成色名：粗 / 精 / 极 / 珍 / 神。"""
    return TALENT_GRADE_NAMES[talent_grade(roll_pct)]


def talent_grade_text(roll_pct) -> str:
    """给 UI 用的一行成色口径，例如“极（第3/5档）”。"""
    tier = talent_grade(roll_pct)
    return f"{TALENT_GRADE_NAMES[tier]}（第{tier}/5档）"


def refine_souls(star: int, quality: str = "gold", slots=None) -> int:
    """炼化一只灵宠返还的同品质星魂。

    只按“已经开出的天赋槽”返还：初始 1★ 的首槽免费，从第 2 槽起
    每开一槽分别投入 1/2/4/8 枚，累计到 5★ 正好 15 枚。
    炼化至少返还 1 枚，避免 1★ 空手。

    slots 传入该宠实际持有的天赋槽数；不传时按星级/品质上限换算。
    """
    cap = slot_count(star, quality)
    opened = cap if slots is None else max(1, min(int(slots), cap))
    invested = sum(star_soul_cost(star_no) for star_no in range(1, opened))
    return max(1, int(invested))


def base_stats(zodiac: int, level: int, mutation: bool = False,
               quality: str = "normal") -> Dict[str, float]:
    """12 兽当前等级的基础四维。

    Lv.1 拿 Lv.20 总值的 5%，每升 1 级 +5%；即 level/20。
    品质只乘基础表：普通 1.00、银 1.12、金 1.25；变异再乘 1.10。
    破壳固定 Lv.1，不再按品质或变异补等级；等级只能由玩家用经验池升级。
    """
    meta = PET_BASE_LV20.get(int(zodiac))
    if meta is None:
        return dict(care=0.0, hatch=0.0, repair=0.0, endurance=0.0)
    quality = str(quality or "normal")
    level = max(1, min(PET_LEVEL_MAX, int(level or 1)))
    if mutation:
        # 变异体的品质口径统一为金；破壳仍固定 Lv.1，不再额外补到 Lv.2。
        quality = "gold"
    ratio = level / float(PET_LEVEL_MAX)
    factor = (ratio
              * float(QUALITY_BASE_COEFF.get(quality, 1.0))
              * (MUTATION_COEFF if mutation else 1.0))
    return {key: float(value) * factor for key, value in meta.items()}


FATE_TIER_STARTS = (3, 5, 7, 9, 12)
FATE_QUALITY_BONUS = {"normal": 0, "silver": 1, "gold": 2}


def fate_level(quality: str, equipped_same_quality: int) -> int:
    """本命等级：按上阵同品质数量查表，不看同生肖数量。

    五档起算点由 ``FATE_TIER_STARTS`` 给出（默认 3 / 5 / 7 / 9 / 12），
    品质补差由 ``FATE_QUALITY_BONUS`` 给出（银 +1、金 +2，封顶 7 级）。
    """
    count = max(0, int(equipped_same_quality or 0))
    quality = str(quality or "normal")
    starts = sorted(int(v) for v in FATE_TIER_STARTS)
    if not starts or count < starts[0]:
        return 0
    tier = sum(1 for start in starts if count >= start)
    bonus = int((FATE_QUALITY_BONUS or {}).get(quality, 0) or 0)
    return max(1, min(FATE_LEVEL_COUNT, tier + bonus))


def fate_cap(quality: str) -> int:
    """该品质在当前档位表下的本命等级上限（普通=档位数，银/金再加补差）。"""
    bonus = int((FATE_QUALITY_BONUS or {}).get(str(quality or "normal"), 0) or 0)
    tiers = len(list(FATE_TIER_STARTS or ())) or FATE_LEVEL_COUNT
    return max(1, min(FATE_LEVEL_COUNT, tiers + bonus))


def fate_tier_bounds() -> list:
    """把档位起点换成「区间」文案用的 (low, high)，最后一档 high=None 表示无上限。"""
    starts = sorted(int(v) for v in FATE_TIER_STARTS)
    bounds = []
    for index, low in enumerate(starts):
        high = starts[index + 1] - 1 if index + 1 < len(starts) else None
        bounds.append((low, high))
    return bounds


def fate_tier_hint_text() -> str:
    """悬停帮助用：档位区间 + 各品质等级范围，全部按当前配置现算。"""
    bounds = fate_tier_bounds()
    if not bounds:
        return "本命按同品质上阵数量升档；仓库和未上阵不计数。"
    band_text = "/".join(f"{low}–{high}" if high is not None else f"≥{low}"
                        for low, high in bounds)
    ranges = []
    for quality, name in (("normal", "普通"), ("silver", "银"), ("gold", "金")):
        cap = fate_cap(quality)
        top = min(FATE_LEVEL_COUNT, 1 + int(
            (FATE_QUALITY_BONUS or {}).get(quality, 0) or 0))
        ranges.append(f"{name}{top}–{cap}级" if top < cap else f"{name}{cap}级")
    return (f"同品质上阵 {band_text} 只对应第1–{len(bounds)}档；"
            + "、".join(ranges))


def fate_starts_text() -> str:
    return " / ".join(str(int(v)) for v in sorted(FATE_TIER_STARTS))


# 本命 1→7 级的效果。整数/百分比/百分点按各自语义。
# 原施工稿里“成长点、阶段奖励、灵光、灵露、返蛋计时、秒修”没有
# 可结算的底层系统，这里统一改成现有系统已经能落地的效果：
# 2 灵宠经验、4 答题玩家经验%、5 宝匣进度、6 收蛋碎片、8 照料效果、9 修理速度、
# 10 收蛋学豆、12 异色/返高品质蛋概率。数值沿用原来的强度档位。
FATE_VALUES = {
    1: (1, 1, 1, 2, 2, 2, 2),                 # 单蛋照料上限 +N 次
    2: (1, 1, 1, 2, 2, 3, 4),                 # 每局灵宠经验 +N
    3: (2, 3, 4, 5, 6, 7, 8),                 # 单词每 10 题学豆 +N
    4: (0.02, 0.02, 0.03, 0.03, 0.04, 0.04, 0.05),  # 单词/国学每局答题玩家经验 +N%
    5: (0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.10),  # 宝匣进度 +N%
    6: (0.030, 0.038, 0.046, 0.054, 0.062, 0.070, 0.080),  # 收蛋碎片
    7: (-0.02, -0.03, -0.04, -0.05, -0.06, -0.08, -0.10),  # 总孵化时长
    8: (0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08),  # 单次照料效果 +N%
    9: (0.20, 0.23, 0.26, 0.30, 0.33, 0.36, 0.40),         # 修理速度
    10: (1, 1, 1, 2, 2, 2, 3),                # 每枚蛋学豆 +N
    11: (30, 35, 40, 45, 50, 55, 60),          # 耐久上限
    12: (0.010, 0.012, 0.014, 0.016, 0.018, 0.020, 0.024),  # 异色/返高品质蛋 pp
}

# 宝匣/经验本命的前置天赋：没有上阵对应天赋时，本命不结算。
# 2 勤耕、4 轻捷吃陪伴；5 龙息吃睿智。其他本命不受影响。
FATE_TALENT_REQUIREMENTS = {
    2: "peiban",
    4: "peiban",
    5: "ruizhi",
}

# 本命 1–12 的效果名与数值口径，后台面板按它标注单位、校验类型：
# int = 次数/点数整数；pct = 百分比（库里存 0–1 小数）；pp = 百分点（同样存小数）。
FATE_EFFECT_LABELS = {
    1: "单蛋照料上限",
    2: "每局灵宠经验",
    3: "每 10 题学豆",
    4: "每局玩家经验",
    5: "宝匣点数",
    6: "收蛋碎片产出",
    7: "总孵化时长",
    8: "单次照料效果",
    9: "修理速度",
    10: "每枚蛋学豆",
    11: "耐久上限",
    12: "异色/返蛋概率",
}
FATE_VALUE_KINDS = {
    1: "int", 2: "int", 3: "int", 4: "pct", 5: "pct", 6: "pp",
    7: "pct_down", 8: "pct", 9: "pct", 10: "int", 11: "int", 12: "pp",
}
# 每条的合法区间（按库里的原始单位，int 就是整数，百分比就是 0–1 小数）。
FATE_VALUE_LIMITS = {
    1: (0, 9), 2: (0, 99), 3: (0, 999), 4: (0.0, 1.0), 5: (0.0, 5.0),
    6: (0.0, 1.0), 7: (-1.0, 0.0), 8: (0.0, 1.0), 9: (0.0, 5.0),
    10: (0, 99), 11: (0, 999), 12: (0.0, 1.0),
}
FATE_LEVEL_COUNT = 7


def fate_talent_requirement(zodiac: int) -> str:
    """本命结算要求的上阵天赋 key；不要求时返回空串。"""
    return FATE_TALENT_REQUIREMENTS.get(int(zodiac or 0), "")


def fate_talent_requirement_text(zodiac: int) -> str:
    """本命前置条件的统一文案；没有前置条件时返回空串。"""
    key = fate_talent_requirement(zodiac)
    if not key:
        return ""
    name = str((TALENTS.get(key) or {}).get("name") or key)
    return f"需{name}天赋上阵"


# 本命状态只认这四个口径，页面不要各自拼“暂不生效”之类的临时文案。
FATE_STATE_LABELS = {
    "inactive": "未激活",
    "blocked": "条件未满足",
    "preview": "上阵后激活",
    "active": "已激活",
    "pending": "效果待接入",
}


def fate_state_key(level: int, gate_met: bool = True,
                   equipped: bool = True, pending: bool = False) -> str:
    """把本命等级、前置天赋、是否上阵收敛成唯一状态。"""
    if int(level or 0) <= 0:
        return "inactive"
    if pending:
        return "pending"
    if not bool(gate_met):
        return "blocked"
    if not bool(equipped):
        return "preview"
    return "active"


def fate_state_text(state: str) -> str:
    return FATE_STATE_LABELS.get(str(state or ""), "未激活")


def fate_state_hint(zodiac: int, level: int, gate_met: bool = True,
                    equipped: bool = True, pending: bool = False) -> str:
    """状态的补充说明：为什么没激活、或激活后是否已计入。"""
    state = fate_state_key(level, gate_met, equipped, pending)
    if state == "inactive":
        return "同品质上阵满 3 只后激活"
    if state == "blocked":
        req = fate_talent_requirement_text(zodiac)
        return f"{req}后才生效" if req else "前置条件未满足"
    if state == "preview":
        return "未上阵 · 预览"
    if state == "pending":
        return "部分效果待接入"
    return "已上阵 · 计入"


def equipped_has_talent(pets: Iterable[Dict], talent_key: str) -> bool:
    """是否有已上阵灵宠带着指定天赋；仓库宠和未上阵宠不算。"""
    key = str(talent_key or "")
    if not key:
        return False
    for pet in pets or ():
        if not int((pet or {}).get("equipped") or 0):
            continue
        for slot in (pet or {}).get("talents") or ():
            if str((slot or {}).get("talent_type") or "") == key:
                return True
    return False


def fate_talent_gate_met(zodiac: int, pets: Iterable[Dict]) -> bool:
    """该生肖本命的前置天赋是否满足；无前置要求时恒为 True。"""
    key = fate_talent_requirement(zodiac)
    return not key or equipped_has_talent(pets, key)


# 12 条本命都已有实际结算出口；保留集合是为了以后新加本命时
# 仍能把“未接入”状态显式标出来，不再靠文案硬说生效。
FATE_PENDING = set()


def fate_value(zodiac: int, level: int):
    if int(level or 0) <= 0:
        return None
    values = FATE_VALUES.get(int(zodiac))
    if not values:
        return None
    return values[min(len(values), max(1, int(level))) - 1]


def fate_text(zodiac: int, level: int) -> str:
    zodiac = int(zodiac or 0)
    if int(level or 0) <= 0:
        return "未激活"
    value = fate_value(zodiac, level)
    if value is None:
        return "未激活"
    if zodiac == 1:
        return f"每枚蛋可照料次数 +{value} 次"
    if zodiac == 2:
        return f"每局灵宠经验 +{value} 点"
    if zodiac == 3:
        return f"每完成 10 道单词题，学豆 +{value}"
    if zodiac == 4:
        return f"单词 / 国学每局答题玩家经验 +{value * 100:.0f}%"
    if zodiac == 5:
        return f"宝匣点数 +{value * 100:.0f}%"
    if zodiac == 6:
        return f"收蛋碎片产出 +{value * 100:.1f}%"
    if zodiac == 7:
        return f"总孵化时长缩短 {abs(value) * 100:.0f}%"
    if zodiac == 8:
        return f"单次照料效果 +{value * 100:.0f}%"
    if zodiac == 9:
        return f"四宝修理耗时缩短 {abs(value) * 100:.0f}%"
    if zodiac == 10:
        return f"每枚蛋学豆 +{value}"
    if zodiac == 11:
        return f"蛋巢耐久上限 +{value}"
    if zodiac == 12:
        return f"异色变异/返高品质蛋概率各 +{value * 100:.1f}pp"
    return "未激活"


def fate_pending(zodiac: int) -> bool:
    return int(zodiac or 0) in FATE_PENDING


# 收蛋变异：基础概率（按蛋品质）与每次成功照料给的百分点；后台可在
# 「孵化室配置」里改。都按「概率的小数」存，0.003 = +0.3pp。
MUTATION_BASE_CHANCE = {"normal": 0.004, "silver": 0.008, "gold": 0.012}
MUTATION_CARE_PP = 0.003
# 旧调用只传 ``mouse_equipped=True``（不知道鼠本命现在几级）时的兜底加成，
# 与新调用传 ``care_cap_bonus`` 的口径分开，避免把「+2」当成固定设计值。
MUTATION_MOUSE_FALLBACK_CAP = 2


def mutation_base_chance(egg_quality: str) -> float:
    return float(MUTATION_BASE_CHANCE.get(str(egg_quality),
                                          MUTATION_BASE_CHANCE.get("normal", 0.0)))


def _care_bonus(mouse_equipped: bool = False, care_cap_bonus=None) -> int:
    """鼠本命额外照料次数：优先用真实本命等级给的 bonus，其次旧布尔兜底。"""
    if care_cap_bonus is None:
        return MUTATION_MOUSE_FALLBACK_CAP if mouse_equipped else 0
    try:
        return max(0, int(care_cap_bonus))
    except (TypeError, ValueError):
        return 0


def mutation_chance(egg_quality: str, care_count: int, luck_pp: float = 0.0,
                    mouse_equipped: bool = False,
                    care_cap_bonus=None) -> float:
    """收蛋时的一次变异概率。

    基础概率按品质从 ``MUTATION_BASE_CHANCE`` 读，每次成功照料加
    ``MUTATION_CARE_PP``（默认 +0.3pp），幸运按百分点直接累加。
    照料次数先按本品质上限 + 鼠本命加成夹住；满照料时幸运仍然生效。
    ``care_cap_bonus`` 要传 ``incubation_mods["care_cap_bonus"]``（鼠本命按等级
    +1/+2）；只传 ``mouse_equipped`` 的旧调用按 ``MUTATION_MOUSE_FALLBACK_CAP`` 兜底。
    """
    base = mutation_base_chance(egg_quality)
    max_cares = care_base_cap(egg_quality) + _care_bonus(mouse_equipped,
                                                         care_cap_bonus)
    chance = base + float(MUTATION_CARE_PP) * max(
        0, min(max_cares, int(care_count or 0)))
    chance += max(0.0, float(luck_pp or 0.0))
    return max(0.0, min(1.0, chance))


def mutation_cap(egg_quality: str, mouse_equipped: bool = False,
                 care_cap_bonus=None) -> float:
    """只算“照料次数”能贡献到的上限，不含幸运。

    实际变异概率请用 ``mutation_chance``；幸运会在满照料后继续叠加，
    不再受这个值限制。
    """
    base = mutation_base_chance(egg_quality)
    cares = care_base_cap(egg_quality) + _care_bonus(mouse_equipped,
                                                     care_cap_bonus)
    return base + float(MUTATION_CARE_PP) * cares


def configure_mutation(base_chance=None, care_pp=None) -> Dict[str, object]:
    """后台配置入口：改收蛋变异的基础概率与每次照料的百分点。"""
    global MUTATION_CARE_PP
    if isinstance(base_chance, dict):
        for key in ("normal", "silver", "gold"):
            if key not in base_chance:
                continue
            try:
                value = max(0.0, float(base_chance[key]))
            except (TypeError, ValueError):
                continue
            MUTATION_BASE_CHANCE[key] = value
    try:
        value = float(care_pp)
        MUTATION_CARE_PP = max(0.0, value)
    except (TypeError, ValueError):
        pass
    return mutation_snapshot()


def mutation_snapshot() -> Dict[str, object]:
    return {
        "base_chance": {key: float(value)
                        for key, value in MUTATION_BASE_CHANCE.items()},
        "care_pp": float(MUTATION_CARE_PP),
        "mouse_fallback_cap": int(MUTATION_MOUSE_FALLBACK_CAP),
    }


def egg_exp(egg_key: str) -> int:
    return {"normal": 10, "silver": 20, "gold": 40}.get(str(egg_key), 0)


def care_cap_for_egg(egg_quality: str, mouse_equipped: bool = False,
                     care_cap_bonus=None) -> int:
    return care_base_cap(egg_quality) + _care_bonus(mouse_equipped,
                                                    care_cap_bonus)


# 单颗蛋的照料事件基础上限（按蛋品质）；后台可在「孵化室配置」里改。
CARE_BASE_CAP = {"normal": 1, "silver": 2, "gold": 3}


def care_base_cap(egg_quality: str) -> int:
    return CARE_BASE_CAP.get(str(egg_quality), CARE_BASE_CAP.get("normal", 1))


def pet_quality_for_egg(egg_key: str) -> str:
    return {"normal": "normal", "silver": "silver", "gold": "gold"}.get(
        str(egg_key), "normal")


def combined_stats(pet: Dict, talents: Iterable[Dict],
                   fate_lv: int = 0) -> Dict[str, float]:
    """一只灵宠的面板四维：基础 + 天赋槽 + 已接入的本命。"""
    zodiac = int(pet.get("zodiac") or 1)
    level = int(pet.get("level") or 1)
    mutation = bool(pet.get("mutation"))
    base = base_stats(zodiac, level, mutation, pet.get("quality", "normal"))
    # 灵犀只放大基础四维；天赋槽、本命和顶栏累计都不吃这个倍率。
    # 未结缘的旧数据即使 spirit>0 也不生效，避免绕过结缘门禁白拿加成。
    factor = pet_spirit_multiplier(pet)
    if factor != 1.0:
        for key in ("care", "hatch", "repair", "endurance"):
            base[key] = float(base.get(key, 0.0)) * factor
    totals = dict(base)
    totals["endurance_pct"] = 0.0
    for slot in talents or ():
        key = str(slot.get("talent_type") or "")
        value = talent_value(key, slot.get("roll_pct", 100),
                             pet.get("quality", "normal"),
                             pet.get("star", 1), mutation,
                             insignia_for_pet(pet))
        if key in ("guoxue", "cihai", "danci", "peiban", "ruizhi"):
            # 学习类天赋不进入四维，单独由 learning_bonus 暴露。
            continue
        if key == "qinhe":
            totals["care"] += value
        elif key == "jingxiu":
            totals["repair"] += value
        elif key == "naihu":
            totals["endurance_pct"] += value
        elif key == "lingqiao":
            # 时享单独暴露，不混进四维。
            continue
    # 四维本命只在“已上阵”时计入，且必须和孵化室实际修正同源：
    # 8 温和进照料、9 巧手进修理、11 守巢进耐久。此前只接了 11，
    # 会出现个人面板看不到温和/巧手、但孵化室实际已生效的割裂。
    if fate_lv > 0 and int(pet.get("equipped") or 0):
        if zodiac == 8:
            totals["care"] += float(fate_value(8, fate_lv) or 0)
        elif zodiac == 9:
            totals["repair"] += abs(float(fate_value(9, fate_lv) or 0))
        elif zodiac == 11:
            totals["endurance"] += float(fate_value(11, fate_lv) or 0)
    # 面板展示的是“本宠最终贡献”，和孵化室的全场封顶对齐：
    # 单宠再高也不会突破照料 +120%、修理缩短 65% 的上限。
    totals["care"] = min(CARE_BONUS_CAP, max(0.0, totals.get("care", 0.0)))
    totals["repair"] = min(REPAIR_BONUS_CAP,
                           max(0.0, totals.get("repair", 0.0)))
    return totals


SUBJECT_TALENT_KEYS = ("guoxue", "cihai", "danci")


def subject_score_multiplier(snapshot: Dict, key: str) -> float:
    """学科天赋对答题学豆的倍率；只认 0~100%，缺键/异常按 1.0。

    对应 ``TALENTS["guoxue"/"cihai"/"danci"]``。三个答题模块必须共用
    这一个入口，避免某个模块写成 +1 倍或漏乘。
    """
    if str(key) not in SUBJECT_TALENT_KEYS:
        return 1.0
    try:
        value = float((snapshot or {}).get(str(key), 0.0) or 0.0)
    except (TypeError, ValueError):
        return 1.0
    return 1.0 + max(0.0, min(1.0, value))


def learning_bonus(talents: Iterable[Dict], quality: str, star: int,
                   mutation: bool = False, insignia: str = "") -> Dict[str, float]:
    """学习类天赋的汇总，供答题/成长模块按需查询。"""
    result = {key: 0.0 for key in ("guoxue", "cihai", "danci", "peiban", "ruizhi")}
    for slot in talents or ():
        key = str(slot.get("talent_type") or "")
        if key in result:
            result[key] += talent_value(key, slot.get("roll_pct", 100),
                                        quality, star, mutation, insignia)
    return result


def equipped_learning_bonus(pets: Iterable[Dict]) -> Dict[str, float]:
    """只汇总已上阵灵宠的学习类天赋；仓库宠不计入。

    睿智按每只上阵灵宠的天赋槽实际值累加，不设上限；12 只满配时
    理论最高约 69.1%（每个槽仍走品质/星级/成色/灵印/变异系数）。
    """
    result = {key: 0.0 for key in ("guoxue", "cihai", "danci", "peiban", "ruizhi")}
    for pet in pets or ():
        if not int(pet.get("equipped") or 0):
            continue
        values = learning_bonus(
            pet.get("talents") or (),
            pet.get("quality", "normal"),
            int(pet.get("star") or 1),
            bool(pet.get("mutation")),
            insignia_for_pet(pet))
        for key in result:
            result[key] += float(values.get(key, 0.0))
    return result


def equipped_ruizhi_bonus(pets: Iterable[Dict]) -> float:
    """已上阵灵宠的睿智总加成；只进宝匣点数，不封顶。"""
    return float(equipped_learning_bonus(pets).get("ruizhi", 0.0))


# 宝匣点数：英语/国学 2 点/局（每局 10 题，即 0.2 点/题），辞海 6 点/卷。
# 内部统一用 0.01 点整数（centi），只在整批结算时乘一次总加成并四舍五入，
# 不能每局先向下取整再相加。100 点 = 1 箱。
CHEST_CENTI_PER_POINT = 100
CHEST_POINTS_PER_CHEST = 100
CHEST_CENTI_PER_CHEST = 10000
CHEST_QUESTIONS_PER_ROUND = 10
CHEST_POINTS_PER_ROUND = {"english": 2.0, "guoxue": 2.0, "cihai": 6.0}
CHEST_POINTS_PER_QUESTION = {"english": 0.2, "guoxue": 0.2}
CHEST_POINTS_PER_VOLUME = {"cihai": 6.0}

# 宝匣默认奖池：云端 pet_chest_reward_pool 为空时的一级兜底。
# 一箱默认抽 2 种不同道具；后台可改抽取数量、权重、数量区间和启停。
CHEST_DEFAULT_DRAW_COUNT = 2
CHEST_DEFAULT_DISTINCT_ITEMS = True
CHEST_DEFAULT_REWARDS = (
    dict(item_id=2, name="学豆卡", quantity=200, weight=25, kind="学豆",
         min_quantity=200, max_quantity=200),
    dict(item_id=4, name="学星卡", quantity=2, weight=20, kind="学星",
         min_quantity=2, max_quantity=2),
    dict(item_id=1004, name="晶钻碎片", quantity=3, weight=20, kind="晶钻",
         min_quantity=3, max_quantity=3),
    dict(item_id=1003, name="双倍经验卡", quantity=1, weight=12, kind="经验",
         min_quantity=1, max_quantity=1),
    dict(item_id=1002, name="双倍学豆卡", quantity=1, weight=10, kind="双倍",
         min_quantity=1, max_quantity=1),
    dict(item_id=1001, name="限时赋能卡", quantity=1, weight=8, kind="赋能",
         min_quantity=1, max_quantity=1),
    dict(item_id=3, name="幸运转盘抽奖券", quantity=2, weight=5, kind="抽奖",
         min_quantity=2, max_quantity=2),
)


def configure_chest(english_per_question=None, guoxue_per_question=None,
                    cihai_per_volume=None,
                    points_per_chest=None) -> Dict[str, object]:
    """后台配置入口：改宝匣的点数换算（答题给点 → 多少点换 1 箱）。

    ``CHEST_CENTI_PER_CHEST`` 是派生量（点数 × 100 的定点整数），必须一起重算；
    ``pet_chest_service`` 顶部按值 import 过它，由 ``pet_config`` 再补 setattr。
    """
    global CHEST_CENTI_PER_CHEST, CHEST_POINTS_PER_CHEST

    def _num(value):
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return None

    value = _num(english_per_question)
    if value is not None:
        CHEST_POINTS_PER_QUESTION["english"] = value
    value = _num(guoxue_per_question)
    if value is not None:
        CHEST_POINTS_PER_QUESTION["guoxue"] = value
    value = _num(cihai_per_volume)
    if value is not None:
        CHEST_POINTS_PER_VOLUME["cihai"] = value
    try:
        chest = int(round(float(points_per_chest)))
    except (TypeError, ValueError):
        chest = None
    if chest and chest > 0:
        CHEST_POINTS_PER_CHEST = chest
    CHEST_CENTI_PER_CHEST = CHEST_POINTS_PER_CHEST * CHEST_CENTI_PER_POINT
    CHEST_POINTS_PER_ROUND.update({
        key: round(CHEST_POINTS_PER_QUESTION[key] * CHEST_QUESTIONS_PER_ROUND, 4)
        for key in CHEST_POINTS_PER_QUESTION})
    if "cihai" in CHEST_POINTS_PER_VOLUME:
        CHEST_POINTS_PER_ROUND["cihai"] = CHEST_POINTS_PER_VOLUME["cihai"]
    return chest_snapshot()


def chest_snapshot() -> Dict[str, object]:
    return {
        "english_per_question": float(CHEST_POINTS_PER_QUESTION["english"]),
        "guoxue_per_question": float(CHEST_POINTS_PER_QUESTION["guoxue"]),
        "cihai_per_volume": float(CHEST_POINTS_PER_VOLUME["cihai"]),
        "points_per_chest": int(CHEST_POINTS_PER_CHEST),
        "centi_per_chest": int(CHEST_CENTI_PER_CHEST),
    }


def chest_base_points(subject: str, units: float = 1.0) -> float:
    """按题数/卷数折算宝匣基础点。

    - 英语/国学：每题点数 × 题数（默认 0.2 × 题数，即 2 点/局 10 题）
    - 辞海：每卷点数 × 卷数（默认 6 点/卷）
    """
    key = str(subject or "").strip().lower()
    units = max(0.0, float(units or 0))
    if key in CHEST_POINTS_PER_QUESTION:
        return CHEST_POINTS_PER_QUESTION[key] * units
    if key in CHEST_POINTS_PER_VOLUME:
        return CHEST_POINTS_PER_VOLUME[key] * units
    raise ValueError(f"未知宝匣科目: {subject}")


def chest_points_centi(subject: str, units: float, bonus_pct: float = 0.0) -> int:
    """一次科目结算的宝匣点数，返回 0.01 点整数。

    ``units`` 应是同一科目本次要一起结算的总题数/总卷数；本函数只做
    一次 ``base × (1 + 睿智 + 灵露P)`` 再四舍五入，避免逐局截断。
    """
    base = chest_base_points(subject, units)
    total = base * (1.0 + max(0.0, float(bonus_pct or 0.0)))
    return int(round(total * CHEST_CENTI_PER_POINT))


def chest_ready_count(points_centi: int) -> int:
    """当前可开宝箱数：100 点 = 1 箱，向下取整。"""
    return max(0, int(points_centi or 0) // CHEST_CENTI_PER_CHEST)


def chest_points_display(points_centi: int) -> str:
    """UI 显示：保留一位小数，内部始终是 centi 整数。"""
    return f"{max(0, int(points_centi or 0)) / CHEST_CENTI_PER_POINT:.1f}"


def score_breakdown(pet: Dict, talents: Iterable[Dict], stats: Dict[str, float]) -> Dict:
    """兼容入口：灵宠综合评分统一转到 ``pet_score.score_pet``。

    历史上这里只给明细、不给总分；现在由独立评分模块按品质、星级、
    等级、四维、天赋、本命、变异和结缘八个维度计算 0~100 总分。
    """
    from pet_score import score_pet
    return score_pet(pet, talents, stats)


def incubation_modifiers(equipped: Iterable[Dict], fate_levels: Dict[int, int]) -> Dict:
    """上阵灵宠对孵化室的修正。

    ``fate_levels`` 以宠物 id 为键；只统计 equipped=1 的宠物。

    四维接线：
    - 基础照料 + 亲和天赋 → ``care_bonus``，用于单次照料效果；
    - 基础耐久 + 本命守巢固定值 → ``endurance_fixed``；
    - 耐护天赋 → ``endurance_pct``；
    - 两者合成 ``endurance_cap``（相对基础 100 的最终增量），
      现有 ``nest_durability_max`` 直接加它即可。

    非四维本命：
    - 2/4 由 ``PetService.grant_exp`` 消费（固定经验/经验百分比）；
    - 3 由英语答题结算消费；
    - 5 由 ``PetService.load`` 汇总进宝匣加成；
    - 10 由收蛋结算并入 ``extras``。
    """
    result = dict(
        hatch_bonus=0.0,
        repair_bonus=0.0,
        shard_bonus=0.0,
        time_reduction=0.0,
        care_cap_bonus=0,
        care_bonus=0.0,
        luck_pp=0.0,
        endurance_cap=0,
        endurance_fixed=0.0,
        endurance_pct=0.0,
        beans_per_10=0,
        beans_per_egg=0,
        exp_flat_per_round=0,
        pending=[],
    )
    pets = list(equipped or ())
    # 青牛灵宠经验本命也要有上阵陪伴才结算；这里先判一次，
    # 避免 12 兽预览把“有本命但没陪伴”的经验算进去。
    has_peiban = equipped_has_talent(pets, "peiban")
    for pet in pets:
        if not int(pet.get("equipped") or 0):
            continue
        zodiac = int(pet.get("zodiac") or 0)
        level = int(pet.get("level") or 1)
        mutation = bool(pet.get("mutation"))
        base = base_stats(zodiac, level, mutation, pet.get("quality", "normal"))
        # 灵犀放大的是本宠基础四维；这里必须和详情页同源，
        # 否则会出现“面板涨了、孵化室实际没变”的假加成。
        factor = pet_spirit_multiplier(pet)
        if factor != 1.0:
            for key in ("care", "hatch", "repair", "endurance"):
                base[key] = float(base.get(key, 0.0)) * factor
        result["hatch_bonus"] += base["hatch"]
        result["repair_bonus"] += float(base.get("repair") or 0.0)
        result["care_bonus"] += max(0.0, float(base.get("care") or 0.0))
        result["endurance_fixed"] += max(0.0, float(base.get("endurance") or 0.0))
        for slot in pet.get("talents") or ():
            key = str(slot.get("talent_type") or "")
            value = talent_value(key, slot.get("roll_pct", 100),
                                 pet.get("quality", "normal"),
                                 pet.get("star", 1), mutation,
                                 insignia_for_pet(pet))
            if key == "qinhe":
                # 亲和加单次照料效果，不加照料次数。
                result["care_bonus"] += max(0.0, float(value or 0.0))
            elif key == "xingyun":
                result["luck_pp"] += value
            elif key == "jingxiu":
                # 精修天赋直接缩短四宝修理时间，和灵宠“修理”属性同口径累加。
                result["repair_bonus"] += abs(float(value or 0.0))
            elif key == "naihu":
                result["endurance_pct"] += max(0.0, float(value or 0.0))
        fate_lv = int(fate_levels.get(int(pet.get("id") or 0), 0) or 0)
        if fate_lv <= 0:
            continue
        if zodiac == 1:
            result["care_cap_bonus"] += int(fate_value(1, fate_lv) or 0)
        elif zodiac == 2 and has_peiban:
            # 每局灵宠经验，由 PetService.grant_exp 直接加固定经验；
            # 没有上阵陪伴天赋时，勤耕本命不结算。
            result["exp_flat_per_round"] += int(fate_value(2, fate_lv) or 0)
        elif zodiac == 3:
            # 单词每 10 题学豆，由英语答题结算即时发。
            result["beans_per_10"] += int(fate_value(3, fate_lv) or 0)
        elif zodiac == 6:
            result["shard_bonus"] += float(fate_value(6, fate_lv) or 0)
        elif zodiac == 7:
            result["time_reduction"] += abs(float(fate_value(7, fate_lv) or 0))
        elif zodiac == 8:
            # 温和：加单次照料效果，和亲和天赋同口径，受 CARE_BONUS_CAP 限制。
            result["care_bonus"] += float(fate_value(8, fate_lv) or 0)
        elif zodiac == 9:
            # 巧手：加四宝修理速度，和精修天赋同口径，nest_repair_bonus 封顶。
            result["repair_bonus"] += abs(float(fate_value(9, fate_lv) or 0))
        elif zodiac == 10:
            # 报晓：每枚蛋固定学豆，收蛋结算时并入 extras。
            result["beans_per_egg"] += int(fate_value(10, fate_lv) or 0)
        elif zodiac == 11:
            result["endurance_fixed"] += float(fate_value(11, fate_lv) or 0)
        elif zodiac == 12:
            # 福气：异色/返高品质蛋概率，百分点直接加到 luck_pp。
            result["luck_pp"] += float(fate_value(12, fate_lv) or 0)
        elif fate_pending(zodiac):
            result["pending"].append(zodiac)
    fixed = max(0.0, float(result["endurance_fixed"]))
    pct = max(0.0, float(result["endurance_pct"]))
    total = (NEST_DURABILITY_BASE + fixed) * (1.0 + pct)
    result["endurance_cap"] = max(
        0, int(round(total - NEST_DURABILITY_BASE)))
    result["care_bonus"] = min(
        CARE_BONUS_CAP, max(0.0, float(result["care_bonus"])))
    result["repair_bonus"] = min(
        REPAIR_BONUS_CAP, max(0.0, float(result["repair_bonus"])))
    return result


def fmt_pct(value, digits: int = 1) -> str:
    try:
        return f"{float(value) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def fmt_signed_pct(value, digits: int = 1) -> str:
    try:
        number = float(value) * 100
    except (TypeError, ValueError):
        return "—"
    return f"{number:+.{digits}f}%"


def rarity_stars(star: int) -> str:
    return "★" * max(0, min(STAR_MAX, int(star or 1)))

