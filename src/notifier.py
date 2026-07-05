"""通知：Email（Google Apps Script webhook，同 100-up-and-down-stocks 專案）為主，
Telegram 保留可切換。LINE 之後可加（LINE Notify 已停用，需改 Messaging API）。

介面：
  send_deals(matches, tier_label)  # 命中物件（一次一封/一則彙整）
  send_note(subject, text)         # 心跳、告警等雜項
"""
import json

import requests


class EmailNotifier:
    """打 Google Apps Script webhook 寄信（GAS 端做 MailApp.sendEmail）。
    請求格式沿用 100-up-and-down-stocks/scripts/send-report.ts。"""

    def __init__(self, webhook_url: str, to: str):
        self.webhook_url = webhook_url
        self.to = to

    def _post(self, subject: str, html: str):
        if not self.webhook_url or not self.to:
            print(f"[notifier] 未設定 GAS_WEBHOOK_URL/EMAIL_TO，略過。主旨：{subject}\n{html}")
            return
        r = requests.post(
            self.webhook_url,
            headers={"Content-Type": "text/plain;charset=utf-8"},
            data=json.dumps({"to": self.to, "subject": subject, "htmlBody": html}),
            timeout=30,
        )
        r.raise_for_status()

    def send_deals(self, matches: list, tier_label: str):
        subject = f"🍎 蘋果物件 {len(matches)} 筆（{tier_label}）"
        parts = [f"<p>共 {len(matches)} 筆，門檻：{tier_label}</p>"]
        for m in matches:
            parts.append(_deal_html(m.listing, m.ref, m.discount, m.unit_price,
                                    m.overall_score))
        self._post(subject, "\n".join(parts))

    def send_note(self, subject: str, text: str):
        self._post(subject, f"<p>{text.replace(chr(10), '<br>')}</p>")


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id

    def _send(self, text: str):
        if not self.token or not self.chat_id:
            print("[notifier] 未設定 Telegram token/chat_id，略過。訊息：\n" + text)
            return
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        r = requests.post(url, data={
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "false",
        }, timeout=15)
        r.raise_for_status()

    def send_deals(self, matches: list, tier_label: str):
        for m in matches:
            self._send(format_deal(m.listing, m.ref, m.discount, m.unit_price,
                                   m.overall_score))

    def send_note(self, subject: str, text: str):
        self._send(f"{subject}\n{text}")


def get_notifier(cfg: dict):
    if cfg.get("notify_channel", "email") == "email":
        return EmailNotifier(cfg["gas_webhook_url"], cfg["email_to"])
    return TelegramNotifier(cfg["telegram_bot_token"], cfg["telegram_chat_id"])


def _fmt_roc_date(s: str) -> str:
    """'1150601' -> '115/06/01'；已含 '/' 的（社區實價的 '113/07'）原樣回傳。"""
    s = str(s)
    if "/" in s:
        return s
    s = s.zfill(7)
    return f"{s[:3]}/{s[3:5]}/{s[5:]}"


def _comps_table(comps: list) -> str:
    """把參考價依據的實登成交明細排成表格，讓收信人能自行查核。"""
    if not comps:
        return ""
    cols = list(comps[0].keys())
    th = "".join(f'<th style="padding:3px 8px;border-bottom:1px solid #ccc;'
                 f'text-align:left;white-space:nowrap">{c}</th>' for c in cols)
    trs = []
    for row in comps:
        tds = "".join(f'<td style="padding:3px 8px;border-bottom:1px solid #eee;'
                      f'white-space:nowrap">{row.get(c, "")}</td>' for c in cols)
        trs.append(f"<tr>{tds}</tr>")
    return (
        '<div style="margin-top:6px;font-size:13px;color:#333">依據的實登成交：'
        f'<table style="border-collapse:collapse;margin-top:4px">'
        f"<tr>{th}</tr>{''.join(trs)}</table></div>"
    )


def _deal_html(listing, ref, discount: float, unit_price: float = 0.0,
              overall_score: int = 0) -> str:
    unit = unit_price or listing.unit_price
    adjusted = abs(unit - listing.unit_price) > 0.05  # 有扣車位重算過
    unit_label = "物件單價(扣車位) " if adjusted else "物件單價 "
    carport = "（總價含車位）" if listing.price_has_carport else ""
    community = f"｜{listing.community}" if listing.community else ""
    color = "#e0245e" if discount > 0 else "#657786"
    return (
        f'<div style="margin:12px 0;padding:10px;border-left:4px solid {color}">'
        f"<b>{'低於實登 ' if discount > 0 else '高於實登 '}{abs(discount)*100:.0f}%</b>"
        f"｜信心分數 <b>{overall_score}</b>/100（基準 {ref.confidence_score}/100）"
        f"｜{listing.region_name}{listing.section}{community}<br>"
        f'<a href="{listing.url}">{listing.title}</a><br>'
        f"{listing.shape_name}｜{listing.room}｜{listing.floor}｜"
        f"屋齡{listing.house_age:.0f}年｜"
        f"總價 {listing.total_price:.0f} 萬｜{listing.area_ping:.1f} 坪{carport}<br>"
        f"{unit_label}<b>{unit:.1f}</b> 萬/坪　vs　"
        f"實登參考 <b>{ref.unit:.1f}</b> 萬/坪（{ref.basis}）"
        + (f'　<a href="{ref.basis_url}">查看原始資料</a>' if ref.basis_url else "")
        + f"{_comps_table(ref.comps)}"
        f"</div>"
    )


def format_deal(listing, ref, discount: float, unit_price: float = 0.0,
               overall_score: int = 0) -> str:
    """Telegram 用純文字版。"""
    unit = unit_price or listing.unit_price
    unit_label = "物件單價(扣車位)" if abs(unit - listing.unit_price) > 0.05 else "物件單價"
    carport = "（總價含車位）" if listing.price_has_carport else ""
    community = f"｜{listing.community}" if listing.community else ""
    comps = "\n".join(
        "　" + " ".join(str(v) for v in r.values())
        for r in (ref.comps or []))
    return (
        f"🍎 <b>蘋果物件</b>（低於實登 {discount*100:.0f}%｜"
        f"信心分數 {overall_score}/100，基準 {ref.confidence_score}/100）\n"
        f"{listing.region_name}{listing.section}{community}\n"
        f"{listing.title}\n"
        f"{listing.shape_name}｜{listing.room}｜{listing.floor}｜"
        f"屋齡{listing.house_age:.0f}年｜"
        f"總價 {listing.total_price:.0f} 萬｜{listing.area_ping:.1f} 坪{carport}\n"
        f"{unit_label}：{unit:.1f} 萬/坪\n"
        f"實登參考：{ref.unit:.1f} 萬/坪（{ref.basis}）\n"
        + (f"原始資料：{ref.basis_url}\n" if ref.basis_url else "")
        + f"依據的實登成交：\n{comps}\n"
        f"{listing.url}"
    )
