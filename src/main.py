"""主程式：掃 591 新物件 → 比對實價登錄 → 折扣達標就通知（Email / Telegram）。

門檻分兩層：先看這一輪有沒有低於主門檻（3 成）的，有就只通知那些；
沒有才通知備用門檻（2 成）以上的。

設計成單次執行、搭配 cron（預設每天一次，勿超過 24 小時），不常駐：

  0 8 * * * cd /path/to/apple-detector && .venv/bin/python -m src.main >> run.log 2>&1

每天第一次執行會多發一封日報（昨日各縣市新刊登/更新/符合條件筆數）；
591 連續失敗 3 次會發告警。
"""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import replace

from scripts.download_lvr import ensure_data
from .config import load_config
from .crawler_591 import Crawler591
from .matcher import evaluate
from .notifier import get_notifier
from .price_registry import (Community591, extract_building, extract_road,
                             get_provider)
from .storage import Seen

FAIL_ALERT_AFTER = 3  # 連續失敗幾次發告警


def _required_discount(cfg, ref) -> float:
    """備用門檻。基準一律只用 2024/9 管制後的成交（price_registry 在源頭
    排除管制前資料），所以不再依基準新舊分級。"""
    return cfg.get("discount_threshold_fallback", cfg["discount_threshold"])


def _match_listing(cfg, crawler, provider, community, lst):
    """比對單一物件，新刊登掃描與降價掃描共用。回傳 (狀態, Match|None, 記錄)：
    狀態為 excluded / no_ref（查無參考價）/ miss（未達門檻）/ suspect
    （資料異常）/ low-conf（只有區級粗基準）/ flagged（描述含風險詞）/ hit。
    記錄是給 docs/data.json 用的 dict——連 miss 也帶折扣數字，網頁端才能用
    「低於 X%」自由篩選，不受通知門檻限制。"""
    rec = {
        "house_id": lst.house_id, "city": lst.region_name,
        "section": lst.section, "title": lst.title, "url": lst.url,
        "shape": lst.shape_name, "room": lst.room, "floor": lst.floor,
        "age": lst.house_age, "total_price": lst.total_price,
        "area_ping": lst.area_ping, "community": lst.community,
        "unit_price": None, "ref_unit": None, "discount": None,
        "basis": "", "confidence": None, "overall": None, "status": "",
    }

    def done(status, m=None):
        rec["status"] = status
        if m is not None:
            rec["overall"] = m.overall_score
        return status, m, rec

    if lst.kind_name != "住宅" or any(
            k in lst.title for k in cfg.get("exclude_keywords") or []):
        return done("excluded")

    # 社區優先：物件掛 591 社區時，直接用同社區實價當基準（社區頁
    # 「實價登錄」那份資料，最精準），查不到才退回實價登錄 CSV 分層比對。
    # 口徑統一成「無車位」：基準用扣車位單價；物件含車位的，用該社區
    # 車位行情（中位數）把車位價格/坪數扣掉再算單價。社區沒有車位行情
    # 可扣時整個退回 CSV（含車位單價 vs 扣車位基準會灌水折扣，不能比）
    ref = None
    unit_override = None
    community_skip = ""  # 有社區卻沒用社區基準的原因，標進 basis 讓人看得懂
    if lst.community_id:
        try:
            ref = community.ref_price(lst.community_id, lst.bedrooms,
                                      lst.floor_num, lst.address)
            if ref is None:
                # 有社區但社區管制後零成交（或<2筆）→ 整筆不採用，不退
                # 路段——同社區都沒有可信的新行情了，整條路的更不能代表它
                print(f"[no-ref] {lst.region_name}{lst.section} "
                      f"{lst.title[:20]} 社區「{lst.community}」無113/09後"
                      f"成交，不採用 {lst.url}")
                return done("no_ref")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 查社區 {lst.community} 實價失敗：{e}")
            community_skip = "查社區實價失敗"
    if ref is not None and lst.price_has_carport:
        n_park = 2 if re.search(r"雙車|雙平車|2車位", lst.title) else 1
        living_ping = lst.area_ping - n_park * ref.park_ping
        if ref.park_price > 0 and ref.park_ping > 0 and living_ping >= 8:
            unit_override = (lst.total_price - n_park * ref.park_price) / living_ping
            ref = replace(ref, basis=ref.basis + f"（物件扣{n_park}車位"
                          f"≈{n_park*ref.park_price:.0f}萬/"
                          f"{n_park*ref.park_ping:.1f}坪）")
        else:
            ref = None  # 無法統一口徑 → 退回 CSV 的含車位比法
            community_skip = "社區無車位行情可扣"
    used_community = ref is not None
    if ref is None:
        ref = provider.ref_price(lst.region_name, lst.section,
                                 lst.shape_name, lst.house_age,
                                 lst.price_has_carport, lst.address,
                                 lst.bedrooms, lst.floor_num)
        if ref is not None and community_skip:
            ref.basis += f"·{community_skip}→退比路段"
    if ref is None:
        return done("no_ref")

    def fill_ref(ref, unit_used):
        rec.update(unit_price=round(unit_used, 2), ref_unit=round(ref.unit, 2),
                   discount=round(1 - unit_used / ref.unit, 4) if ref.unit else None,
                   basis=ref.basis, confidence=ref.confidence_score,
                   confident=ref.confident, basis_url=ref.basis_url,
                   comps=ref.comps)  # 成交明細（含型態/樓層/相似度）供網頁核對

    fill_ref(ref, unit_override or lst.unit_price)
    m = evaluate(lst, ref, _required_discount(cfg, ref), unit_override)

    # 防呆：591 坪數欄位偶爾塞整棟/土地面積（例：主建物 26 坪、area 360 坪），
    # 單價被灌水成假便宜；折幅離譜的同樣可疑，只記 log 不通知
    if m and (
        (lst.main_area > 0 and lst.area_ping > lst.main_area * 5)
        or m.discount > 0.60
    ):
        print(f"[suspect] {lst.region_name}{lst.section} {lst.title[:20]} "
              f"折 {m.discount*100:.0f}%（坪數 {lst.area_ping}/主建物 "
              f"{lst.main_area}）疑資料異常，不通知 {lst.url}")
        return done("suspect")

    # 初步達標但列表地址只有路名（沒門牌號）→ 用詳情頁地圖座標反查
    # 精確巷弄重新比對。明湖路這種長路，大馬路門牌跟 1200 巷是不同市場，
    # 只比路名會拿路口成交誤判巷內物件。只在反查路名「延伸」原路名時採用
    # （明湖路→明湖路1200巷），反查出完全不同路名視為座標不可信、不動
    # 591 周邊街道實價驗證：無社區的物件初步達標後，改用 591 詳情頁自己算
    # 的「同街道＋門牌區間」成交（如 牛埔東路91~120號）當基準重比。CSV
    # 同路段是整條路，會混到不同屋齡/建物的成交（例：牛埔東路的老公寓被
    # 路上較新的大樓成交墊高基準，開價高於鄰居還顯示便宜 13%）。口徑處理
    # 跟社區基準一致；周邊成交沒車位資料而物件含車位時，退而當「閘門」：
    # 含車位單價是房屋單價的下限，連下限都沒低於周邊行情該有的折扣，就
    # 確定不便宜，直接擋下
    nearby_done = False
    if m and not used_community:
        val = crawler.fetch_valuation(lst.house_id)
        ref3 = None
        if val:
            try:
                ref3 = community.street_ref(
                    val["regionid"], val["sectionid"], val["streetid"],
                    val["keyword"], lst.bedrooms, lst.floor_num, lst.address,
                    walkup=lst.shape_name == "公寓")
            except Exception as e:  # noqa: BLE001
                print(f"[warn] 查周邊街道實價失敗：{e}")
        if ref3 is not None:
            n_park = 2 if re.search(r"雙車|雙平車|2車位", lst.title) else 1
            living_ping = lst.area_ping - n_park * ref3.park_ping
            if not lst.price_has_carport:
                ref = ref3
                m = evaluate(lst, ref3, _required_discount(cfg, ref3))
                fill_ref(ref3, lst.unit_price)
                nearby_done = True
            elif ref3.park_price > 0 and ref3.park_ping > 0 and living_ping >= 8:
                unit3 = (lst.total_price - n_park * ref3.park_price) / living_ping
                ref = replace(ref3, basis=ref3.basis + f"（物件扣{n_park}車位"
                              f"≈{n_park*ref3.park_price:.0f}萬/"
                              f"{n_park*ref3.park_ping:.1f}坪）")
                m = evaluate(lst, ref, _required_discount(cfg, ref), unit3)
                fill_ref(ref, unit3)
                nearby_done = True
            else:
                gate = ref3.unit * (1 - _required_discount(cfg, ref3))
                if lst.unit_price >= gate:
                    print(f"[nearby] {lst.region_name}{lst.section} "
                          f"{lst.title[:20]} 開價 {lst.unit_price:.1f} 未低於"
                          f"周邊行情 {ref3.unit:.1f}（{ref3.basis}），不通知 {lst.url}")
                    fill_ref(ref3, lst.unit_price)
                    return done("nearby-miss")
                ref.basis += "·已過周邊街道行情檢查"
                nearby_done = True

    addr_used = lst.address
    if m and not nearby_done and not used_community and not extract_building(lst.address):
        road = extract_road(lst.address) or ""
        map_road = crawler.fetch_map_road(lst.house_id)
        if road and map_road.startswith(road) and map_road != road:
            ref2 = provider.ref_price(lst.region_name, lst.section,
                                      lst.shape_name, lst.house_age,
                                      lst.price_has_carport, map_road,
                                      lst.bedrooms, lst.floor_num)
            if ref2:
                print(f"[refine] {lst.title[:20]} 地址 {road} → {map_road}，"
                      f"基準改為（{ref2.basis}）")
                ref = ref2
                addr_used = map_road
                m = evaluate(lst, ref2, _required_discount(cfg, ref2))
                fill_ref(ref2, lst.unit_price)

    # CSV 地段級基準補上 591 街道實價頁連結（社區基準本來就有社區頁連結），
    # 通知信與 docs/data.json 都吃 ref.basis_url
    if not used_community and ref.confident and not ref.basis_url:
        ref.basis_url = community.street_url(
            lst.region_name, lst.section, addr_used)
        rec["basis_url"] = ref.basis_url

    if not m:
        return done("miss")
    if not ref.confident and cfg.get("comp", {}).get(
            "require_community_basis", True):
        # 只有區級以上的粗基準：誤判太多（新舊案混在一起），記 log 不通知
        print(f"[low-conf] {lst.region_name}{lst.section} {lst.title[:20]} "
              f"折 {m.discount*100:.0f}%（基準：{ref.basis}）不通知 {lst.url}")
        return done("low-conf", m)

    # 通知前 review：抓詳情頁全文再檢查一次，物件描述自曝風險關鍵字
    # （凶宅/海砂/地上權/法拍…）就擋下。「非凶宅」「無海砂」等否定寫法不算
    try:
        text = crawler.fetch_detail_text(lst.house_id)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 抓 {lst.house_id} 詳情頁失敗，跳過 review：{e}")
        text = ""
    flags = [kw for kw in cfg.get("detail_review_keywords") or []
             if re.search(rf"(?<![非無不沒有]){re.escape(kw)}", text)]
    if flags:
        print(f"[review] {lst.region_name}{lst.section} {lst.title[:20]} "
              f"折 {m.discount*100:.0f}% 詳情頁提及{flags}，不通知 {lst.url}")
        rec["flags"] = flags
        return done("flagged", m)
    return done("hit", m)


def process_region(cfg, crawler, provider, community, seen, region,
                   results: list | None = None) -> tuple[int, int, list, dict]:
    """掃新刊登物件。回傳 (掃描數, 略過數, 達備用門檻的 Match 清單,
    依實際縣市分的新刊登數——591 regionid 4 把新竹市/新竹縣合併查，
    這裡用 lst.region_name 拆回來給日報用)。results 給的話收集每筆的
    評估記錄（含 miss），供 docs/data.json。"""
    listings = crawler.fetch_newest(
        region["regionid"], cfg["max_listings_per_region"], cfg.get("publish_day", 1))
    scanned = skipped = 0
    candidates = []
    new_by_city: dict[str, int] = {}
    for lst in listings:
        if not seen.is_new(lst.house_id):
            continue
        scanned += 1
        new_by_city[lst.region_name] = new_by_city.get(lst.region_name, 0) + 1
        seen.set_price(lst.house_id, lst.total_price)  # 記價格供降價偵測
        status, m, rec = _match_listing(cfg, crawler, provider, community, lst)
        if results is not None:
            results.append(rec)
        if status == "no_ref":
            # 查無參考價：先不 mark，資料補上前物件還在 publish_day 窗口內會重試
            continue
        if status == "hit":
            candidates.append(m)  # 通知成功後才 mark，見 run()
            continue
        seen.mark(lst.house_id)
        if status == "excluded":
            skipped += 1
    return scanned, skipped, candidates, new_by_city


def scan_price_cuts(cfg, crawler, provider, community, seen, region,
                    results: list | None = None) -> tuple[list, dict]:
    """掃「最近更新」的物件（不限刊登日），總價比上次記錄低就重新比對。
    這條路不受已通知去重限制——降過價的舊物件值得再看一次。
    回傳 (Match 清單, 依實際縣市分的降價偵測數)。"""
    listings = crawler.fetch_refreshed(
        region["regionid"], cfg["max_listings_per_region"])
    candidates = []
    updated_by_city: dict[str, int] = {}
    for lst in listings:
        prev = seen.get_price(lst.house_id)
        if prev is None or lst.total_price >= prev:
            seen.set_price(lst.house_id, lst.total_price)
            continue
        updated_by_city[lst.region_name] = updated_by_city.get(lst.region_name, 0) + 1
        status, m, rec = _match_listing(cfg, crawler, provider, community, lst)
        rec["price_cut_from"] = prev
        if results is not None:
            results.append(rec)
        if status == "hit":
            # 標題帶上降價資訊；通知成功後才更新記錄價（見 run()），
            # 失敗或這輪被主門檻排擠時下輪會再偵測到
            lst.title = f"🔻降價 {prev:.0f}→{lst.total_price:.0f}萬｜{lst.title}"
            candidates.append(m)
        else:
            seen.set_price(lst.house_id, lst.total_price)
    return candidates, updated_by_city


def _bump_city(stats: dict, city: str, key: str, n: int = 1):
    stats.setdefault(city, {"new": 0, "updated": 0, "hits": 0})[key] += n


def _write_web_data(cfg, results: list):
    """把這輪所有評估記錄寫成 docs/data.json，供 docs/index.html 純前端篩選。
    每天跑一次時這份就是「過去一天的新刊登＋降價偵測」快照。"""
    # 只放「同社區/同門牌/同巷弄」地段級基準的資料——區級粗基準把不同地段
    # 混在一起比（新舊案、市中心和郊區），折扣數字沒有參考價值；疑資料異常
    # （suspect）和描述含風險詞（flagged）的也不上頁面。跟寄信同一套標準
    results = [r for r in results
               if r.get("confident")
               and r["status"] not in ("suspect", "flagged", "nearby-miss")]
    # 同一物件可能同輪出現兩次（591 分頁偶爾重複、或新刊登+降價掃描都掃到），
    # 留後者（降價掃描帶 price_cut_from）
    dedup = {r["house_id"]: r for r in results}
    out = cfg["root"] / "docs" / "data.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "listings": list(dedup.values()),
    }, ensure_ascii=False), encoding="utf-8")
    print(f"[info] web 資料已更新：{out}（{len(dedup)} 筆）")


def run(cfg, crawler, provider, community, notifier, seen):
    total_scanned = 0
    candidates = []
    failed_regions = []
    city_stats: dict[str, dict] = {}
    results: list = []
    for region in cfg["regions"]:
        try:
            scanned, skipped, cands, new_by_city = process_region(
                cfg, crawler, provider, community, seen, region, results)
            cuts, updated_by_city = scan_price_cuts(
                cfg, crawler, provider, community, seen, region, results)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 抓 {region['name']} 失敗：{e}")
            failed_regions.append(region["name"])
            continue
        total_scanned += scanned
        candidates += cands + cuts
        for city, n in new_by_city.items():
            _bump_city(city_stats, city, "new", n)
        for city, n in updated_by_city.items():
            _bump_city(city_stats, city, "updated", n)
        for m in cands + cuts:
            _bump_city(city_stats, m.listing.region_name, "hits")
        print(f"[info] {region['name']}：新 {scanned} 筆，排除 {skipped}，"
              f"候選 {len(cands)}，降價候選 {len(cuts)}")

    # 分層：主門檻（3 成）有命中就只通知那些；否則通知備用門檻以上的
    primary = cfg["discount_threshold"]
    fallback = cfg.get("discount_threshold_fallback", primary)
    hits = [m for m in candidates if m.discount >= primary]
    tier_label = f"低於實登 {primary*100:.0f}%"
    if not hits:
        hits = candidates
        tier_label = (f"低於實登 {fallback*100:.0f}%"
                      f"（無 {primary*100:.0f}% 命中）")

    notified = 0
    if hits:
        for m in hits:
            print(f"命中（{m.discount*100:.0f}%）：{m.listing.region_name}"
                  f"{m.listing.section} {m.listing.title} {m.listing.url}")
        try:
            notifier.send_deals(hits, tier_label)
            for m in hits:
                seen.mark(m.listing.house_id)
                seen.set_price(m.listing.house_id, m.listing.total_price)
            notified = len(hits)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 通知失敗（下輪重試）：{e}")

    _write_web_data(cfg, results)
    _health_checks(notifier, seen, failed_regions, len(cfg["regions"]))
    _send_daily_digest(notifier, seen, city_stats)


def _health_checks(notifier, seen, failed_regions, n_regions):
    """591 連續全掛 → 告警。靜默失效是自用監控最大風險。"""
    if failed_regions and len(failed_regions) == n_regions:
        fails = int(seen.get_meta("consec_fails", "0")) + 1
        seen.set_meta("consec_fails", str(fails))
        if fails == FAIL_ALERT_AFTER:
            try:
                notifier.send_note("⚠️ Apple 偵測器：591 抓取異常",
                                   f"已連續 {fails} 輪抓取失敗，可能被擋或改版，"
                                   "請檢查 P591_COOKIE / crawler_591.py。")
            except Exception as e:  # noqa: BLE001
                print(f"[warn] 告警發送失敗：{e}")
    else:
        seen.set_meta("consec_fails", "0")


def _merge_city_stats(seen, date_str: str, increments: dict) -> dict:
    """同一天可能跑好幾輪，把這輪的城市統計併進當天累計，存進 meta 供日報用。"""
    key = f"citystats:{date_str}"
    current = json.loads(seen.get_meta(key, "{}") or "{}")
    for city, vals in increments.items():
        c = current.setdefault(city, {"new": 0, "updated": 0, "hits": 0})
        for k, v in vals.items():
            c[k] = c.get(k, 0) + v
    seen.set_meta(key, json.dumps(current, ensure_ascii=False))
    return current


def _send_daily_digest(notifier, seen, today_city_stats: dict):
    """每天第一次執行才寄一封日報：前一整天（累計所有輪次）依縣市分的
    新刊登/更新(降價偵測)/符合折扣條件筆數。取代原本只說「運作中」的空
    心跳——沒有數字的存活訊號沒什麼參考價值，不如直接附實際統計。"""
    today = dt.date.today().isoformat()
    _merge_city_stats(seen, today, today_city_stats)
    if seen.get_meta("heartbeat") == today:
        return
    seen.set_meta("heartbeat", today)

    yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    stats = json.loads(seen.get_meta(f"citystats:{yesterday}", "{}") or "{}")
    if not stats:
        text = "昨日沒有掃描紀錄（可能是剛部署第一天）。"
    else:
        total_new = sum(v.get("new", 0) for v in stats.values())
        total_updated = sum(v.get("updated", 0) for v in stats.values())
        total_hits = sum(v.get("hits", 0) for v in stats.values())
        lines = [f"昨日總計：新刊登 {total_new} 筆、更新(降價偵測) {total_updated} 筆、"
                f"符合折扣條件 {total_hits} 筆", ""]
        for city, v in sorted(stats.items(), key=lambda kv: -kv[1].get("new", 0)):
            lines.append(f"{city}：新 {v.get('new', 0)} 筆／更新 {v.get('updated', 0)} "
                        f"筆／符合 {v.get('hits', 0)} 筆")
        text = "\n".join(lines)
    try:
        notifier.send_note(f"📊 Apple 偵測器日報（{yesterday}）", text)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 日報發送失敗：{e}")


def main():
    cfg = load_config()
    ensure_data(cfg["root"] / cfg["lvr_data_dir"],
                cfg.get("lvr_seasons", 4), cfg.get("lvr_max_age_days", 10))
    crawler = Crawler591(cookie=cfg["p591_cookie"])
    provider = get_provider(cfg)
    comp = cfg.get("comp", {})
    community = Community591(recent_n=comp.get("recent_n", 6),
                             min_samples=comp.get("min_samples", 3))
    notifier = get_notifier(cfg)
    seen = Seen(cfg["root"] / "data" / "seen.db")
    run(cfg, crawler, provider, community, notifier, seen)


if __name__ == "__main__":
    main()
