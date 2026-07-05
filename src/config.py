"""設定載入：讀 config.yaml 與 .env。"""
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

load_dotenv(ROOT / ".env")


def load_config() -> dict:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    cfg["telegram_bot_token"] = os.getenv("TELEGRAM_BOT_TOKEN", "")
    cfg["telegram_chat_id"] = os.getenv("TELEGRAM_CHAT_ID", "")
    cfg["gas_webhook_url"] = os.getenv("GAS_WEBHOOK_URL", "")
    cfg["email_to"] = os.getenv("EMAIL_TO", "")
    cfg["p591_cookie"] = os.getenv("P591_COOKIE", "")
    cfg["root"] = ROOT
    return cfg
