"""實價登錄參考價 provider（可抽換）。

用內政部開放資料的季度 CSV（免費、權威、無條款風險）：
  下載頁：https://plvr.land.moi.gov.tw/DownloadOpenData
  scripts/download_lvr.py 會抓最近幾季 zip 解壓到 lvr_data_dir/<季別>/。

CSV 命名：縣市代碼 + _lvr_land_a.csv（買賣）。代碼：
  a=台北市 f=新北市 h=桃園市 o=新竹市 j=新竹縣 k=苗栗縣
  b=台中市 d=台南市 e=高雄市 ...

比對邏輯（給 matcher 當參考價）：
  同縣市＋同行政區＋同建物型態＋屋齡±N年 → 取最近 recent_n 筆的單價中位數。
  樣本不足依序放寬：屋齡 → 型態。新竹市的實登不分行政區，自動退回全市。
  單價用官方「單價元平方公尺」欄（已排除車位），比總價/總面積準。

之後若改接社區行情 API，實作同樣的 .ref_price() 介面替換即可。
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

# 縣市 -> 內政部 CSV 檔名前綴
CITY_CODE = {
    "台北市": "a", "臺北市": "a",
    "新北市": "f",
    "桃園市": "h",
    "新竹市": "o",
    "新竹縣": "j",
    "苗栗縣": "k",
    "台中市": "b", "臺中市": "b",
    "台南市": "d", "臺南市": "d",
    "高雄市": "e",
}

# 591 shape_name -> 實價登錄「建物型態」前綴
SHAPE_TO_LVR = {
    "電梯大樓": ("住宅大樓", "華廈"),
    "華廈": ("華廈", "住宅大樓"),
    "公寓": ("公寓",),
    "透天厝": ("透天厝",),
    "別墅": ("透天厝",),
    "套房": ("套房",),
}

M2_PER_PING = 3.305785

# 2024/9 央行第七波房市信用管制上路，之後量縮盤跌，管制前的成交價是
# 「跟房市高點比」，直接排除不用——比對基準只取 2024/9（民國113年09月）
# 以後的成交；管制後樣本不夠該層就作廢（換下一層，或整筆查無參考價）。
MARKET_CORRECTION_ROC_YM = 11309  # 民國113年09月

_FULLWIDTH = str.maketrans("０１２３４５６７８９", "0123456789")
# 路段鍵含「段」「巷」「弄」：中正路254巷 和 中正路 是不同世界（透天巷弄 vs
# 大馬路店面）；同一條大巷裡 47號 和 132弄 也常是不同社區（例：明湖路1200巷）
_ROAD_RE = re.compile(
    r"(.*?(?:路|街|大道)(?:[一二三四五六七八九十]段)?(?:[0-9]+巷)?(?:[0-9]+弄)?)")


def _strip_admin(addr: str) -> str:
    a = str(addr).translate(_FULLWIDTH)
    a = re.sub(r"^.*?(?:市|縣)", "", a, count=1)                # 去縣市
    a = re.sub(r"^[一-鿿]{1,3}?(?:區|鎮|鄉|市)", "", a, count=1)  # 去行政區
    return a


def extract_road(addr: str) -> str | None:
    """從門牌/地址抽路段，例如 '新竹市新竹市東大路二段16號' -> '東大路二段'。"""
    m = _ROAD_RE.match(_strip_admin(addr))
    road = m.group(1) if m else None
    return road if road and 0 < len(road) <= 12 else None


def extract_building(addr: str) -> str | None:
    """抽「路段+號」當同棟鍵，例如 '港北二街20號12樓之3' -> '港北二街20號'。
    地址沒有到「號」就回 None（591 列表地址常只有路名）。"""
    a = _strip_admin(addr)
    m = _ROAD_RE.match(a)
    if not m:
        return None
    rest = a[m.end():]
    num = re.match(r"((?:[0-9]+巷)?(?:[0-9]+弄)?[0-9]+號)", rest)
    return f"{m.group(1)}{num.group(1)}" if num else None


@dataclass
class RefPrice:
    unit: float                 # 參考單價（萬/坪），取 comps 中位數
    n: int                      # 樣本數
    basis: str                  # 比對基準說明，放進通知讓人判斷可信度
    latest: list                # 最近 1-2 筆 [(民國年月日字串, 單價), ...]
    confident: bool = False     # True = 同門牌/同路段/同社區基準（社區級證據，才夠格發通知）
    comps: list = None          # 依據的成交明細（dict 列表），完整放進通知供人工查核
    park_price: float = 0.0     # 該社區每車位行情（萬，中位數；0 = 無資料）
    park_ping: float = 0.0      # 該社區每車位坪數（中位數；0 = 無資料）
    basis_url: str = ""         # 可點開核對原始資料的連結（目前只有社區基準有）
    confidence_score: int = 50  # 基準可信度 0-100，見 _confidence_score()


def _roc_date(s) -> int:
    """民國日期字串 '1150601' -> 1150601，壞值回 0。"""
    try:
        return int(str(s).strip())
    except (ValueError, TypeError):
        return 0


def _fmt_date(d) -> str:
    """1150601 -> '115/06/01'"""
    s = str(int(d)).zfill(7)
    return f"{s[:3]}/{s[3:5]}/{s[5:]}"


def _short_addr(addr: str) -> str:
    """去掉重複的縣市/行政區前綴，門牌短一點好讀。"""
    return _strip_admin(addr)


def _fmt_floor(floor_txt, elevator) -> str:
    """公寓（多半無電梯）樓層差價很大：一樓最貴，往上爬樓梯意願遞減，
    折扣看起來大常常只是因為樓層比實登案例高。標「(無電梯)」讓人一眼看出
    要不要打折看待這個折扣。"""
    txt = str(floor_txt).strip()
    if not txt or txt == "nan":
        return "-"
    if txt == "全":
        txt = "全棟"
    if str(elevator).strip() == "無":
        txt += "(無電梯)"
    return txt


_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
            "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_floor_to_int(floor_txt) -> int | None:
    """中文樓層數字轉整數，例如 '五層'→5、'十四層'→14。'全'（透天整棟）或
    多筆層數合併（如 '一層，二層'，取第一個）等解析不出來的回 None。"""
    txt = str(floor_txt).replace("層", "").strip()
    txt = re.split("[，,]", txt)[0]
    if not txt or txt in ("全", "騎樓"):
        return None
    if txt == "十":
        return 10
    if txt.startswith("十"):
        return 10 + _CN_DIGIT.get(txt[1:], 0)
    if "十" in txt:
        tens, ones = txt.split("十", 1)
        return _CN_DIGIT.get(tens, 1) * 10 + _CN_DIGIT.get(ones, 0)
    return _CN_DIGIT.get(txt)


def _int_or_none(s) -> int | None:
    """'10樓' -> 10，解析不出來回 None。"""
    m = re.search(r"\d+", str(s))
    return int(m.group()) if m else None


def _roc_ym(d) -> int:
    """民國日期(如 1150601)或年/月字串(如 '115/06') -> 年*100+月（如 11506）。"""
    s = str(d)
    if "/" in s:
        y, m = s.split("/")[:2]
        return int(y) * 100 + int(m)
    s = s.zfill(7)
    return int(s[:3]) * 100 + int(s[3:5])


def _months_ago(ym: int) -> int:
    """年*100+月 -> 距今幾個月，供成交時效評分用。"""
    today = dt.date.today()
    cur = (today.year - 1911) * 12 + today.month
    comp = (ym // 100) * 12 + (ym % 100)
    return max(0, cur - comp)


def _comp_similarity(months_ago: int | None, same_building: bool,
                     floor_diff: int | None, room_diff: int | None) -> int:
    """單筆成交案例跟這次要比的物件像不像，0-100 分，四項獨立相加。
    查不到的項目算 0 分（不是中性）——查不到就沒辦法確認像不像，分數
    自然只能算沒加到那一項，如實反映「這筆能確認的相似證據有多少」：

      時效（最多 40）：市場一直在動，越近的成交越有參考價值
        ≤3個月 40 / ≤6個月 30 / ≤12個月 15 / ≤24個月 5 / 更早 0
      同門牌（25）：跟物件是同一棟，最強的直接證據
      同樓層（最多 20）：公寓尤其樓層差價大 —— 同樓層 20 / 差1層 12 / 差2-3層 5
      同房型（最多 15）：同坪數房數差越少越可比 —— 房數相同 15 / 差1房 7
    """
    score = 0
    if months_ago is not None:
        if months_ago <= 3:
            score += 40
        elif months_ago <= 6:
            score += 30
        elif months_ago <= 12:
            score += 15
        elif months_ago <= 24:
            score += 5
    if same_building:
        score += 25
    if floor_diff is not None:
        if floor_diff == 0:
            score += 20
        elif floor_diff == 1:
            score += 12
        elif floor_diff <= 3:
            score += 5
    if room_diff is not None:
        if room_diff == 0:
            score += 15
        elif room_diff == 1:
            score += 7
    return score


def _match_rate(values, target) -> float | None:
    """values 裡跟 target 相差 ≤1 的比例（None 值不列入分母）。
    找不到可比對的值就回 None（中性，不影響信心分數）。"""
    usable = [v for v in values if v is not None]
    if target is None or not usable:
        return None
    return sum(1 for v in usable if abs(v - target) <= 1) / len(usable)


def _confidence_score(tier_weight: int, n: int, target_n: int,
                      room_match_rate: float | None,
                      floor_match_rate: float | None, walkup: bool) -> int:
    """基準可信度 0-100。純資訊用途，不影響是否通知——只是把「這個基準
    有多像真的同類型物件」量化給人看，公式簡單、每項理由都在通知裡看得到：
      - 起點是比對層級（同門牌/同社區最高，不分型態最低）
      - 樣本數不足 recent_n 扣 10
      - 房型跟成交案例差很多扣 10、大多相符加 5
      - 樓層跟成交案例差很多扣 15（無電梯公寓）/5（有電梯），大多相近則加分
    （2024/9 管制前成交已在源頭排除，不再是扣分項）
    """
    score = tier_weight
    if n < target_n:
        score -= 10
    if room_match_rate is not None:
        score += 5 if room_match_rate >= 0.8 else (-10 if room_match_rate <= 0.3 else 0)
    if floor_match_rate is not None:
        bonus, penalty = (10, 15) if walkup else (5, 5)
        if floor_match_rate >= 0.6:
            score += bonus
        elif floor_match_rate <= 0.2:
            score -= penalty
    return max(0, min(100, score))


class OfficialCsvProvider:
    def __init__(self, data_dir: str, seasons: int = 4,
                 age_tolerance: int = 5, recent_n: int = 6, min_samples: int = 3):
        self.data_dir = Path(data_dir)
        self.seasons = seasons
        self.age_tol = age_tolerance
        self.recent_n = recent_n
        self.min_samples = min_samples
        self._df: pd.DataFrame | None = None

    # ---------- 載入 ----------

    def _load(self) -> pd.DataFrame:
        if self._df is not None:
            return self._df
        frames = []
        season_dirs = sorted((d for d in self.data_dir.iterdir() if d.is_dir()),
                             reverse=True)[:self.seasons] if self.data_dir.is_dir() else []
        seen_codes = {}
        for city, code in CITY_CODE.items():
            seen_codes.setdefault(code, city.replace("臺", "台"))
        for sdir in season_dirs:
            for code, city in seen_codes.items():
                path = sdir / f"{code}_lvr_land_a.csv"
                if path.exists():
                    frames.append(self._ingest(city, path))
        if not frames:
            self._df = pd.DataFrame(
                columns=["city", "section", "date", "shape", "age", "unit", "serial"])
        else:
            df = pd.concat(frames, ignore_index=True)
            # 跨季去重（同一筆成交可能重複出現在重抓的當季檔）
            self._df = df.drop_duplicates(subset="serial")
        return self._df

    @staticmethod
    def _ingest(city: str, path: Path) -> pd.DataFrame:
        df = pd.read_csv(path, encoding="utf-8", low_memory=False)
        # 第一列是英文欄名，跳過
        if len(df) and str(df.iloc[0].get("鄉鎮市區", "")).startswith("The"):
            df = df.iloc[1:]

        # 只留含建物的買賣（排除純土地、純車位）
        df = df[df["交易標的"].astype(str).str.contains("建物", na=False)]

        # 官方單價欄（元/平方公尺，已排除車位）-> 萬/坪
        unit = pd.to_numeric(df["單價元平方公尺"], errors="coerce") * M2_PER_PING / 10000

        # 含車位單價：總價/總面積（跟 591 列表的算法一致，供含車位物件比對）
        total = pd.to_numeric(df["總價元"], errors="coerce")
        area_ping = pd.to_numeric(
            df["建物移轉總面積平方公尺"], errors="coerce") / M2_PER_PING
        unit_incl = (total / 10000) / area_ping
        has_car = df["交易標的"].astype(str).str.contains("車位", na=False)

        date = df["交易年月日"].map(_roc_date)

        # 屋齡：民國建築完成年 -> 現在
        roc_now = dt.date.today().year - 1911
        by = pd.to_numeric(
            df["建築完成年月"].astype(str).str.strip().str[:-4], errors="coerce")
        age = roc_now - by

        out = pd.DataFrame({
            "city": city,
            "section": df["鄉鎮市區"].astype(str).str.strip(),
            "date": date,
            "shape": df["建物型態"].astype(str),
            "age": age,
            "unit": unit,
            "unit_incl": unit_incl.where((unit_incl > 0) & (unit_incl < 500)),
            "has_car": has_car,
            "total": total / 10000,          # 總價（萬）
            "area": area_ping,               # 建物移轉總面積（坪，含車位）
            "addr": df["土地位置建物門牌"].astype(str),
            "road": df["土地位置建物門牌"].map(extract_road),
            "building": df["土地位置建物門牌"].map(extract_building),
            "floor": df["移轉層次"].astype(str),
            "elevator": df["電梯"].astype(str),
            "room": pd.to_numeric(df["建物現況格局-房"], errors="coerce"),
            "serial": df["編號"].astype(str),
        })
        return out[(out["unit"] > 0) & (out["unit"] < 500) & (out["date"] > 0)]

    # ---------- 查詢 ----------

    def ref_price(self, region_name: str, section: str,
                  shape_name: str = "", age: float | None = None,
                  has_carport: bool = False, address: str = "",
                  bedrooms: int | None = None, floor: int | None = None
                  ) -> RefPrice | None:
        """含車位的物件用「含車位成交的 總價/總面積」當基準（跟 591 列表算法一致），
        否則用官方單價欄（已排除車位）。兩邊口徑一致才不會系統性誤判。
        比對層級由窄到寬：同路段（準社區）→ 同型態+屋齡 → 同型態 → 不分型態。
        bedrooms/floor 用來算信心分數（見 _confidence_score），不影響是否
        通知；房型足夠樣本時會優先取同房型的成交（同坪數房數越多單價越低）。"""
        df = self._load()
        city = region_name.replace("臺", "台")
        sub = df[df["city"] == city]
        if sub.empty:
            return None

        # 只用 2024/9 房市管制後的成交——管制前是跟高點比，直接排除
        sub = sub[sub["date"] >= MARKET_CORRECTION_ROC_YM * 100]

        # 行政區：新竹市實登不分區，區名對不上就退回全縣市
        scoped = sub[sub["section"] == section]
        area_label = section
        if scoped.empty:
            scoped, area_label = sub, city
        scoped = scoped[~scoped["shape"].str.startswith("其他")]

        prefixes = SHAPE_TO_LVR.get(shape_name)
        building = extract_building(address) if address else None
        road = extract_road(address) if address else None

        def shape_filter(d):
            """同型態過濾——同路段也要過：路口店面/透天/大樓的單價是不同世界。"""
            return d[d["shape"].str.startswith(prefixes)] if prefixes else d

        # (標籤, 篩選, 最少樣本, 是否社區級證據, 信心分數起點)
        tiers = []
        if building:
            # 同路段+同號 = 同一棟，1 筆就是直接證據
            tiers.append((f"同門牌{building}",
                          lambda d: shape_filter(d[d["building"] == building]),
                          1, True, 95))
        if road:
            # 同路段 ≈ 準社區；屋齡放寬到 ±10 年，避免同路段新舊案互比
            def road_tier(d, road=road):
                cand = shape_filter(d[d["road"] == road])
                if age is not None:
                    cand = cand[(cand["age"] - age).abs().le(self.age_tol * 2)]
                return cand
            tiers.append((f"同路段{road}", road_tier, 2, True, 80))
        if prefixes and age is not None:
            tiers.append((f"{shape_name}·屋齡±{self.age_tol}年",
                          lambda d: d[d["shape"].str.startswith(prefixes)
                                      & (d["age"] - age).abs().le(self.age_tol)],
                          self.min_samples, False, 55))
        if prefixes:
            tiers.append((f"{shape_name}",
                          lambda d: d[d["shape"].str.startswith(prefixes)],
                          self.min_samples, False, 35))
        tiers.append(("不分型態", lambda d: d, self.min_samples, False, 15))

        chosen, basis, confident, tier_weight = None, "", False, 15
        metric, metric_label = "unit", ""
        for label, fn, min_n, conf, weight in tiers:
            cand = fn(scoped)
            if len(cand) < min_n:
                continue
            # 房型偏好：同房數（同坪數下房數越多單價越低）樣本夠的話優先用，
            # 比全部型態混著比更貼近同類物件；樣本不夠就整層照舊，不強篩
            room_note = ""
            if bedrooms is not None:
                same_room = cand[cand["room"] == bedrooms]
                if len(same_room) >= min_n:
                    cand, room_note = same_room, "·同房型"
            # 口徑：含車位物件優先跟同樣含車位的成交比（總價/總面積），
            # 該層沒有含車位樣本就退用官方單價（低估折扣，寧可漏不誤報）
            if has_carport:
                car = cand[cand["has_car"] & cand["unit_incl"].notna()]
                if len(car) >= min_n:
                    cand, m_metric, m_label = car, "unit_incl", "含車位"
                else:
                    m_metric, m_label = "unit", "不含車位口徑"
            else:
                m_metric, m_label = "unit", ""
            # 樣本少又價差懸殊（如混到店面/特殊交易）→ 這層不可信，換下一層
            recent = cand.sort_values("date", ascending=False).head(self.recent_n)
            units = recent[m_metric].dropna()
            if len(units) < min_n:
                continue
            if len(units) <= 3 and units.max() / units.min() > 2.0:
                continue
            chosen, metric, metric_label = recent, m_metric, m_label
            basis, confident, tier_weight = label + room_note, conf, weight
            break
        if chosen is None:
            return None

        comps = chosen
        latest = [(str(int(r.date)), round(float(getattr(r, metric)), 1))
                  for r in comps.head(2).itertuples()]
        if metric_label:
            basis = f"{metric_label}·{basis}"
        detail = [{
            "日期": _fmt_date(r.date),
            "門牌": _short_addr(r.addr),
            "樓層": _fmt_floor(r.floor, r.elevator),
            "型態": str(r.shape).split("(")[0],
            "屋齡": f"{r.age:.0f}" if pd.notna(r.age) else "-",
            "總價": f"{r.total:,.0f}萬",
            "坪數": f"{r.area:.1f}",
            "單價": f"{getattr(r, metric):.1f}萬/坪",
            "相似度": _comp_similarity(
                _months_ago(_roc_ym(r.date)),
                bool(building) and r.building == building,
                (lambda cf: abs(cf - floor) if (floor is not None and cf is not None) else None)(
                    _cn_floor_to_int(r.floor)),
                (abs(int(r.room) - bedrooms)
                 if (bedrooms is not None and pd.notna(r.room)) else None),
            ),
        } for r in comps.itertuples()]
        room_rate = _match_rate(
            [None if pd.isna(v) else v for v in comps["room"]], bedrooms)
        floor_rate = _match_rate(
            [_cn_floor_to_int(f) for f in comps["floor"]], floor)
        walkup = shape_name == "公寓" or (comps["elevator"] == "無").mean() > 0.5
        score = _confidence_score(tier_weight, len(comps), self.recent_n,
                                  room_rate, floor_rate, walkup)
        return RefPrice(
            unit=float(comps[metric].median()),
            n=len(comps),
            basis=f"{area_label}·{basis}·最近{len(comps)}筆",
            latest=latest,
            confident=confident,
            comps=detail,
            confidence_score=score,
        )


class Community591:
    """591 社區實價（bff-market.591.com.tw，就是 market.591.com.tw/<id>/price 那頁的資料）。

    物件本身帶社區 id 時，這是最精準的基準：同社區、同口徑
    （單價 = 總價/含車位建坪，跟 591 列表的 unitprice 一致）。
    是內部 API，會改版；壞掉時 main 會自動退回實價登錄 CSV 比對。"""

    URL = "https://bff-market.591.com.tw/v1/price/list"

    # 591 的縣市代碼（4 = 新竹縣市合併）
    REGION_ID = {"新竹市": 4, "新竹縣": 4, "桃園市": 6, "苗栗縣": 7}

    def __init__(self, recent_n: int = 6, max_age_months: int = 36,
                min_samples: int = 3):
        import uuid
        import requests as _rq
        self.recent_n = recent_n
        self.max_age_months = max_age_months
        self.min_samples = min_samples
        # 成交原始列表快取（一輪內共用）：key = 社區id 或 ("street", 街id, 門牌區間)
        self._cache: dict = {}
        self._street_cache: dict[tuple, str] = {}  # (region,section,街道) -> 連結
        self.s = _rq.Session()
        self.s.headers.update({
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://market.591.com.tw/",
            "device": "pc",                 # search/match API 必帶（缺一不可）
            "deviceid": str(uuid.uuid4()),
        })

    def street_url(self, region_name: str, section: str, address: str) -> str:
        """591 實價登錄「街道頁」連結（?regionId&sectionId&streetId），給
        CSV 同路段/同門牌基準當核對入口——頁面列出該路全部社區與成交均價。
        street id 用 591 的 search/match（搜尋框自動完成）API 反查，依
        (縣市,區,街道) 快取。街道頁是「路」級，road 的巷弄尾碼會被剝掉。
        查不到回空字串（通知/網頁就不放連結）。"""
        import time
        road = extract_road(address) or ""
        street = re.sub(r"[0-9]+巷(?:[0-9]+弄)?$", "", road)
        rid = self.REGION_ID.get(region_name)
        if not street or not rid:
            return ""
        key = (region_name, section, street)
        if key in self._street_cache:
            return self._street_cache[key]
        url = ""
        try:
            time.sleep(0.3)
            r = self.s.get("https://bff-market.591.com.tw/v1/search/match",
                           params={"_from": "pc", "regionid": rid,
                                   "keyword": street}, timeout=15)
            items = ((r.json().get("data") or {}).get("items")) or []
            streets = [it for it in items
                       if it.get("search_type_key") == "street"
                       and it.get("region") == region_name
                       and it.get("street") == street]
            # 同名街道可能跨區（明湖路在東區/香山區都有），優先同行政區，
            # 其次挑成交筆數最多的
            same_sec = [it for it in streets if it.get("section") == section]
            streets = same_sec or streets
            streets.sort(key=lambda it: -(it.get("price_count") or 0))
            if streets:
                it = streets[0]
                url = (f"https://market.591.com.tw/?regionId={it['regionid']}"
                       f"&sectionId={it['sectionid']}&streetId={it['streetid']}")
        except Exception:  # noqa: BLE001
            pass
        self._street_cache[key] = url
        return url

    def _items(self, community_id: int) -> list:
        """社區成交原始列表，網路請求依社區快取——同社區的不同物件
        （房型/樓層不同）只做本地重算，不重打 API。"""
        if community_id not in self._cache:
            import time
            time.sleep(0.5)  # 低頻執行時一輪會查上百個社區，連發容易被擋
            # split_park=1 = 社區頁的「單價扣除車位」：unit_price 變成扣車位
            # 單價，另有 real_park_total_price / real_park_area（車位價格與
            # 坪數，含估算）。trans_type=1 = 成屋期成交（排除預售期合約價）。
            r = self.s.get(self.URL, params={
                "community_id": community_id, "split_park": 1, "trans_type": 1,
            }, timeout=15)
            r.raise_for_status()
            self._cache[community_id] = ((r.json().get("data") or {})
                                         .get("items")) or []
        return self._cache[community_id]

    def ref_price(self, community_id: int, bedrooms: int | None = None,
                 floor: int | None = None, address: str = "") -> RefPrice | None:
        return self._ref_from_items(
            self._items(community_id), bedrooms, floor, address,
            basis_prefix="同社區591實價",
            # 跟通知比對用的是同一份資料（split_park/trans_type 參數一致），
            # 點開就是逐列可核對的表格，跟 591 社區頁「實價登錄」分頁一樣
            basis_url=f"https://market.591.com.tw/{community_id}/price"
                      f"?trans_type=1&split_park=1",
            walkup=False)  # 掛社區 id 的幾乎都是有電梯的大樓/華廈

    def street_ref(self, regionid: int, sectionid: int, streetid: int,
                  keyword: str, bedrooms: int | None = None,
                  floor: int | None = None, address: str = "",
                  walkup: bool = False) -> RefPrice | None:
        """591「周邊街道實價登錄」——同街道＋門牌區間（如「牛埔東路91~120號」，
        區間是 591 詳情頁自己算的，見 crawler.fetch_valuation）。物件沒掛
        社區時這比 CSV 整條路精準：整條路會混到不同屋齡/建物的成交。
        condition=1 = 網頁上的「剔除特殊/一樓交易」（一樓最貴，混入會拉高基準）。"""
        key = ("street", streetid, keyword)
        if key not in self._cache:
            import time
            time.sleep(0.5)
            r = self.s.get(self.URL, params={
                "regionid": regionid, "sectionid": sectionid,
                "streetid": streetid, "keyword": keyword, "condition": 1,
                "split_park": 1, "trans_type": 1,
            }, timeout=15)
            r.raise_for_status()
            self._cache[key] = ((r.json().get("data") or {}).get("items")) or []
        from urllib.parse import quote
        url = (f"https://market.591.com.tw/{streetid}/price?regionid={regionid}"
               f"&sectionid={sectionid}&streetid={streetid}"
               f"&keyword={quote(keyword)}&condition=1")
        return self._ref_from_items(
            self._cache[key], bedrooms, floor, address,
            basis_prefix=f"591周邊街道實價({keyword})", basis_url=url,
            walkup=walkup)

    def _ref_from_items(self, items: list, bedrooms: int | None,
                       floor: int | None, address: str,
                       basis_prefix: str, basis_url: str,
                       walkup: bool) -> RefPrice | None:
        listing_building = extract_building(address) if address else None
        today = dt.date.today()
        roc_ym_now = (today.year - 1911) * 12 + today.month
        pool = []  # 蒐集 max_age_months 內全部成交，之後才依房型篩選/取最近 N 筆
        for it in items:  # API 已按成交時間新到舊
            if it.get("is_special"):
                continue  # 親友/特殊交易
            m = re.match(r"(\d{2,3})-(\d{1,2})", str(it.get("month", "")))
            if not m:
                continue
            if roc_ym_now - (int(m.group(1)) * 12 + int(m.group(2))) > self.max_age_months:
                break
            # 只用 2024/9 房市管制後的成交（API 新到舊，碰到更早的直接停）
            if int(m.group(1)) * 100 + int(m.group(2)) < MARKET_CORRECTION_ROC_YM:
                break
            try:
                unit = float(str(it["unit_price"]["price"]).replace(",", ""))
            except (KeyError, TypeError, ValueError):
                continue
            if unit <= 0:
                continue
            # 車位行情（每車位的價格/坪數，供把刊登物件也扣成無車位口徑）
            park_txt, pp_total, pa_total = "", 0.0, 0.0
            if str(it.get("has_park")) == "1":
                pc = int(it.get("park_count") or 1) or 1
                try:
                    pp = float(str(it.get("real_park_total_price") or 0)
                               .replace(",", "")) / pc
                    pa = float((it.get("real_park_area") or {}).get("area") or 0) / pc
                except (TypeError, ValueError):
                    pp = pa = 0
                pp_total, pa_total = pp * pc, pa * pc
                est = "估" if (it.get("real_park_total_price_v") or {}).get(
                    "estimate") else ""
                park_txt = f"{pc}個 {pp_total:.0f}萬{est}/{pa_total:.1f}坪"
            date = f"{m.group(1)}/{m.group(2).zfill(2)}"
            addr = str(it.get("address", ""))
            pool.append({
                "date": date, "unit": unit, "room": it.get("room_search"),
                "floor": _int_or_none(it.get("shift_floor")),
                "building": extract_building(addr),
                "park_price": pp_total, "park_ping": pa_total,
                "detail": {
                    "日期": date,
                    "門牌": addr.replace(" | ", "｜"),
                    "樓層": f"{it.get('shift_floor', '')}/{it.get('total_floor', '')}",
                    "總價": f"{it.get('total_price_v', '')}萬",
                    "坪數(不含車位)": str((it.get("building_area") or {}).get("area", "")),
                    "車位": park_txt or str(it.get("park_type_str", "")),
                    "單價(扣車位)": f"{unit:.1f}萬/坪",
                },
            })
        if len(pool) < 2:
            # 管制後成交太少（0-1 筆），不足以當基準 → 呼叫端退回其他比法
            # （CSV 那邊同樣只用管制後成交，各層有自己的最少樣本數）
            return None

        # 房型偏好：同房數樣本夠的話優先用（同坪數房數越多單價越低）
        room_note = ""
        rows = pool
        if bedrooms is not None:
            same_room = [p for p in pool if p["room"] == bedrooms]
            if len(same_room) >= self.min_samples:
                rows, room_note = same_room, "·同房型"
        rows = rows[:self.recent_n]

        def _median(vals):
            vals = sorted(vals)
            n = len(vals)
            return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2

        basis = f"{basis_prefix}·扣車位{room_note}·最近{len(rows)}筆"

        for p in rows:
            p["detail"]["相似度"] = _comp_similarity(
                _months_ago(_roc_ym(p["date"])),
                bool(listing_building) and p["building"] == listing_building,
                (abs(p["floor"] - floor) if (floor is not None and p["floor"] is not None)
                 else None),
                (abs(p["room"] - bedrooms) if (bedrooms is not None and p["room"] is not None)
                 else None),
            )

        park_prices = [p["park_price"] for p in rows if p["park_price"] > 0]
        park_pings = [p["park_ping"] for p in rows if p["park_ping"] > 0]
        room_rate = _match_rate([p["room"] for p in rows], bedrooms)
        floor_rate = _match_rate([p["floor"] for p in rows], floor)
        score = _confidence_score(90, len(rows), self.recent_n,
                                  room_rate, floor_rate, walkup=walkup)

        return RefPrice(
            unit=_median([p["unit"] for p in rows]),
            n=len(rows),
            basis=basis,
            latest=[(p["date"], p["unit"]) for p in rows[:2]],
            confident=True,
            comps=[p["detail"] for p in rows],
            park_price=_median(park_prices) if park_prices else 0.0,
            park_ping=_median(park_pings) if park_pings else 0.0,
            confidence_score=score,
            basis_url=basis_url,
        )


def get_provider(cfg: dict):
    if cfg.get("price_provider") == "official_csv":
        comp = cfg.get("comp", {})
        return OfficialCsvProvider(
            cfg["root"] / cfg["lvr_data_dir"],
            seasons=cfg.get("lvr_seasons", 4),
            age_tolerance=comp.get("age_tolerance", 5),
            recent_n=comp.get("recent_n", 6),
            min_samples=comp.get("min_samples", 3),
        )
    raise ValueError(f"未知的 price_provider: {cfg.get('price_provider')}")
