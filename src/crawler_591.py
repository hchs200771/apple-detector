"""591 售屋爬蟲。

591 沒有公開 API，前端打的是內部 JSON endpoint（bff-house.591.com.tw）。
2026-07 驗證：GET /v1/web/sale/list，必要參數 type=2、shType=list、regionid，
publish_day=N 可只取刊登 N 天內的物件（掃新件用這個，不靠排序）。
注意：
  1. 591 會不定期改版，endpoint / 欄位都可能變，這裡要當「會壞、需維護」的東西。
  2. 若被擋（回傳空或 403），把瀏覽器登入後的整串 Cookie 放進 .env 的 P591_COOKIE。
  3. 列表夾雜建案廣告（is_newhouse=1），要跳過。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

import requests

LIST_API = "https://bff-house.591.com.tw/v1/web/sale/list"
HOME_URL = "https://sale.591.com.tw/"
NOMINATIM = "https://nominatim.openstreetmap.org/reverse"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def _community_id(link: str) -> int:
    """'https://market.591.com.tw/37369' -> 37369，無 link 回 0。"""
    m = re.search(r"market\.591\.com\.tw/(\d+)", link)
    return int(m.group(1)) if m else 0


@dataclass
class Listing:
    house_id: str
    title: str
    region_name: str      # 縣市，例如「新竹市」（regionid=4 的物件仍分新竹市/新竹縣）
    section: str          # 行政區，例如「竹北市」
    total_price: float    # 總價（萬元）
    area_ping: float      # 建物坪數（591 的 area，可能含車位）
    main_area: float      # 主建物坪數（mainarea，可能為 0）
    house_age: float      # 屋齡（年）
    shape_name: str       # 型態：電梯大樓 / 公寓 / 透天厝 / 別墅 / 套房
    kind_name: str        # 用途：住宅 / 車位 / 土地 / 廠房...
    community: str        # 社區名稱（可能為空）
    community_id: int     # 591 社區 id（market.591.com.tw/<id>），0 = 無
    address: str          # 路段
    price_has_carport: bool  # 總價是否含車位
    url: str = ""
    unit_price_591: float = 0.0   # 591 算好的單價（萬/坪），可能為 0
    room: str = ""                # 格局，例如「3房2廳2衛」
    floor: str = ""               # 樓層，例如「4F/15F」

    @property
    def unit_price(self) -> float:
        """每坪單價（萬元/坪）。優先用 591 提供的，其次總價/坪數。"""
        if self.unit_price_591 > 0:
            return self.unit_price_591
        return self.total_price / self.area_ping if self.area_ping else 0.0

    @property
    def bedrooms(self) -> int | None:
        """房數，例如「3房2廳2衛」→3。同坪數下房數越多單價越低，比對用。"""
        m = re.match(r"(\d+)房", self.room)
        return int(m.group(1)) if m else None

    @property
    def floor_num(self) -> int | None:
        """所在樓層，例如「4F/15F」→4。公寓（多半無電梯）樓層差價大，
        跟成交案例樓層相近才算強證據。"""
        m = re.match(r"(\d+)F", self.floor)
        return int(m.group(1)) if m else None


class Crawler591:
    def __init__(self, cookie: str = ""):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": HOME_URL,
        })
        if cookie:
            self.s.headers["Cookie"] = cookie
        self._token = ""
        self._detail_cache: dict[str, dict] = {}  # house_id -> 詳情 JSON（一輪內共用）
        self._valuation_cache: dict[str, dict] = {}  # house_id -> 周邊街道比價條件

    def _ensure_token(self):
        """從首頁抓 csrf token（目前 API 不強制，但留著以防改版）。"""
        if self._token:
            return
        try:
            r = self.s.get(HOME_URL, timeout=15)
            m = re.search(r'csrf-token"\s+content="([^"]+)"', r.text)
            if m:
                self._token = m.group(1)
                self.s.headers["X-CSRF-TOKEN"] = self._token
        except requests.RequestException:
            pass

    def fetch_newest(self, regionid: int, limit: int = 60,
                     publish_day: int = 1) -> list[Listing]:
        """抓「首次刊登」publish_day 天內的物件，最多 limit 筆。
        注意 publish_day 看的是 posttime（首刊），舊物件降價/更新不會出現，
        那要靠 fetch_refreshed()。"""
        return self._fetch({"publish_day": publish_day}, regionid, limit)

    def fetch_refreshed(self, regionid: int, limit: int = 60) -> list[Listing]:
        """按「更新時間」新→舊抓（不限刊登日）。剛降價/改內容的舊物件會
        浮到最前面，搭配 storage 記的上次價格做降價偵測。"""
        return self._fetch({"order": "refreshtime", "orderType": "desc"},
                           regionid, limit)

    def _fetch(self, extra_params: dict, regionid: int, limit: int) -> list[Listing]:
        self._ensure_token()
        out: list[Listing] = []
        first_row = 0
        page_size = 30
        while len(out) < limit:
            params = {
                "type": 2,
                "shType": "list",
                "regionid": regionid,
                "firstRow": first_row,
                "totalRows": page_size,
                **extra_params,
            }
            r = self.s.get(LIST_API, params=params, timeout=20)
            r.raise_for_status()
            rows = ((r.json().get("data") or {}).get("house_list")) or []
            got_any = False
            for it in rows:
                if it.get("is_newhouse") or it.get("embed_ad"):
                    continue  # 建案廣告
                got_any = True
                try:
                    out.append(self._parse(it))
                except (KeyError, TypeError, ValueError):
                    continue
            if not got_any or len(rows) < page_size:
                break
            first_row += page_size
            time.sleep(0.5)  # 深掃會翻不少頁，放慢避免被擋
        return out[:limit]

    def fetch_map_road(self, house_id: str) -> str:
        """詳情座標 → OSM 反查含巷弄的路名（如「明湖路1200巷132弄」）。

        591 列表地址常只有路名，但物件實際在巷弄裡，跟大馬路成交不是同一
        市場。詳情 API 的 location.lat/lng 就是詳情頁地圖那個點，用 Nominatim
        反查可拿到精確巷弄。失敗回空字串。只對達標候選呼叫（量少），並
        sleep 1 秒遵守 Nominatim 使用規範。"""
        try:
            loc = self._detail_json(house_id).get("location") or {}
            lat, lng = loc.get("lat"), loc.get("lng")
            if not lat or not lng:
                return ""
            time.sleep(1)
            rr = requests.get(NOMINATIM, params={
                "lat": lat, "lon": lng,
                "format": "jsonv2", "accept-language": "zh-TW", "zoom": 18,
            }, headers={"User-Agent": "apple-detector/0.1"}, timeout=15)
            return str((rr.json().get("address") or {}).get("road") or "")
        except (requests.RequestException, ValueError):
            return ""

    def _detail_json(self, house_id: str) -> dict:
        """詳情 API（頂層就是資料，無 data 包裝），一輪內快取。
        座標（location）與通知前 review（remark/info）共用。"""
        if house_id not in self._detail_cache:
            r = self.s.get("https://bff-house.591.com.tw/v1/web/sale/detail",
                           params={"id": house_id}, timeout=20)
            r.raise_for_status()
            self._detail_cache[house_id] = r.json() or {}
        return self._detail_cache[house_id]

    def fetch_valuation(self, house_id: str) -> dict:
        """591 詳情頁「周邊街道實價登錄」的比價條件
        （bff v2/web/community/sale/detail 的 data.bar.condition）：591 自己
        為該物件算的同街道＋門牌區間（如 keyword=牛埔東路91~120號）。物件
        沒掛社區時，這是最貼近地段的基準來源。回 {} 表示查不到。"""
        if house_id not in self._valuation_cache:
            cond = {}
            try:
                r = self.s.get(
                    "https://bff-house.591.com.tw/v2/web/community/sale/detail",
                    params={"id": house_id}, timeout=15)
                bar = ((r.json().get("data") or {}).get("bar")) or {}
                c = bar.get("condition") or {}
                if all(c.get(k) for k in ("regionid", "sectionid",
                                          "streetid", "keyword")):
                    cond = {"regionid": c.get("regionid"),
                            "sectionid": c.get("sectionid"),
                            "streetid": c["streetid"],
                            "keyword": c["keyword"],
                            "cid": bar.get("cid") or 0}
            except (requests.RequestException, ValueError):
                pass
            self._valuation_cache[house_id] = cond
        return self._valuation_cache[house_id]

    def fetch_detail_text(self, house_id: str) -> str:
        """物件描述（remark）＋資訊表（info）的純文字，供風險關鍵字掃描。
        只取物件內容，不含 591 網站選單（整頁 HTML 會誤中「法拍屋」導覽）。"""
        import html as _html
        j = self._detail_json(house_id)
        parts = [re.sub(r"<[^>]+>", " ", _html.unescape(str(j.get("remark") or "")))]
        for grp in (j.get("info") or {}).values():
            if not isinstance(grp, dict):
                continue
            for f in grp.values():
                if isinstance(f, dict):
                    parts.append(re.sub(r"<[^>]+>", " ", str(f.get("value", ""))))
        return " ".join(parts)

    @staticmethod
    def _parse(it: dict) -> Listing:
        hid = str(it["houseid"])
        return Listing(
            house_id=hid,
            title=it.get("title", ""),
            region_name=str(it.get("region_name", "")),
            section=str(it.get("section_name", "")),
            total_price=float(str(it.get("price", "0")).replace(",", "")),
            area_ping=float(it.get("area") or 0),
            main_area=float(it.get("mainarea") or 0),
            house_age=float(it.get("houseage") or 0),
            shape_name=str(it.get("shape_name", "")),
            kind_name=str(it.get("kind_name", "")),
            community=str(it.get("community_name", "") or ""),
            community_id=_community_id(it.get("community_link") or ""),
            address=str(it.get("address", "") or ""),
            price_has_carport=bool(it.get("price_has_carport")),
            unit_price_591=float(it.get("unitprice") or 0),
            url=f"https://sale.591.com.tw/home/house/detail/2/{hid}.html",
            room=str(it.get("room", "") or ""),
            floor=str(it.get("floor", "") or ""),
        )


if __name__ == "__main__":
    import os
    c = Crawler591(cookie=os.getenv("P591_COOKIE", ""))
    for lst in c.fetch_newest(4, limit=10):
        print(lst.region_name, lst.section, lst.shape_name, f"{lst.house_age:.0f}年",
              lst.total_price, "萬", lst.area_ping, "坪",
              round(lst.unit_price, 1), "萬/坪", lst.community, lst.url)
