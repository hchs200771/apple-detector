"""下載內政部實價登錄 Open Data zip 並解壓到 data/lvr/<季別>/。

內政部提供整批下載（每月 1、11、21 日更新，當季資料會逐步累積）：
  https://plvr.land.moi.gov.tw/DownloadSeason?season=<年季>&type=zip&fileName=lvr_landcsv.zip
  年季格式：民國年 + S + 季，例如 115 年第 2 季 = 115S2。

用法：
  python -m scripts.download_lvr           # 下載最近 4 季（含當季）
  python -m scripts.download_lvr 115S2     # 指定季別

main.py 也會 import 這裡的 ensure_data() 自動保持資料新鮮。
"""
from __future__ import annotations

import datetime as dt
import io
import sys
import time
import zipfile
from pathlib import Path

import requests

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "data" / "lvr"
URL = ("https://plvr.land.moi.gov.tw/DownloadSeason"
       "?season={season}&type=zip&fileName=lvr_landcsv.zip")


def recent_seasons(n: int, today: dt.date | None = None) -> list[str]:
    """最近 n 季的季別字串（含當季，新→舊）。民國年 + S + 季。"""
    today = today or dt.date.today()
    year, quarter = today.year - 1911, (today.month - 1) // 3 + 1
    out = []
    for _ in range(n):
        out.append(f"{year}S{quarter}")
        quarter -= 1
        if quarter == 0:
            year, quarter = year - 1, 4
    return out


def download_season(season: str, out_dir: Path = DEFAULT_DIR) -> int:
    """下載一季並解壓買賣主檔（*_lvr_land_a.csv）到 out_dir/<season>/，回傳檔案數。"""
    dest = out_dir / season
    dest.mkdir(parents=True, exist_ok=True)
    r = requests.get(URL.format(season=season), timeout=180)
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        names = [n for n in z.namelist() if n.endswith("_lvr_land_a.csv")]
        for n in names:
            z.extract(n, dest)
    return len(names)


def ensure_data(out_dir: Path = DEFAULT_DIR, n_seasons: int = 12,
                max_age_days: int = 10) -> None:
    """確保最近 n 季都在，且當季資料不超過 max_age_days 天（過舊就重抓當季）。

    下載失敗只印警告不 raise——舊資料照樣能用，別因為官網掛掉停擺。
    """
    seasons = recent_seasons(n_seasons)
    for i, season in enumerate(seasons):
        dest = out_dir / season
        stale = False
        if dest.is_dir() and any(dest.rglob("*_lvr_land_a.csv")):
            if i <= 1:  # 當季與上季會持續累積新登記（登記比成交慢約一個月），定期重抓
                age = time.time() - dest.stat().st_mtime
                stale = age > max_age_days * 86400
            if not stale:
                continue
        try:
            cnt = download_season(season, out_dir)
            dest.touch()
            print(f"[lvr] 已下載 {season}（{cnt} 個買賣 CSV）")
        except Exception as e:  # noqa: BLE001
            print(f"[lvr][warn] 下載 {season} 失敗：{e}")


def main():
    if len(sys.argv) > 1:
        for season in sys.argv[1:]:
            cnt = download_season(season)
            print(f"已下載 {season}（{cnt} 個買賣 CSV）到 {DEFAULT_DIR / season}")
    else:
        ensure_data()


if __name__ == "__main__":
    main()
