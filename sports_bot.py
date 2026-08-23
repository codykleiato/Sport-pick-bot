import os
import time
import logging
from threading import Thread

import requests
from flask import Flask

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

# Demo Kalshi only — this bot cannot place orders.
KALSHI_BASE_URL = "https://external-api.demo.kalshi.co/trade-api/v2"

# Check markets every 15 minutes.
CHECK_EVERY_SECONDS = 900

SPORT_WORDS = [
    "nfl",
    "nba",
    "mlb",
    "nhl",
    "football",
    "basketball",
    "baseball",
    "hockey",
]

app = Flask(__name__)

@app.get("/")
def home():
    return "Sports Pick Bot is running."

@app.get("/health")
def health():
    return {"status": "ok"}

def run_web_server():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

def send_discord(message):
    if not DISCORD_WEBHOOK_URL:
        logging.warning("DISCORD_WEBHOOK_URL is missing.")
        return

    response = requests.post(
        DISCORD_WEBHOOK_URL,
        json={"content": message},
        timeout=20,
    )
    response.raise_for_status()

def get_markets():
    response = requests.get(
        f"{KALSHI_BASE_URL}/markets",
        params={"limit": 100, "status": "open"},
        timeout=20,
    )
    response.raise_for_status()
    return response.json().get("markets", [])

def is_sports_market(market):
    text = " ".join([
        str(market.get("ticker", "")),
        str(market.get("title", "")),
        str(market.get("subtitle", "")),
    ]).lower()

    return any(word in text for word in SPORT_WORDS)

def format_market(market):
    title = market.get("title", "Unknown market")
    ticker = market.get("ticker", "Unknown ticker")
    yes_bid = market.get("yes_bid_dollars", "N/A")
    yes_ask = market.get("yes_ask_dollars", "N/A")
    no_bid = market.get("no_bid_dollars", "N/A")
    no_ask = market.get("no_ask_dollars", "N/A")
    close_time = market.get("close_time", "Unknown")

    return (
        f"🏈 **Sports Market Alert**\n"
        f"**Market:** {title}\n"
        f"**Ticker:** `{ticker}`\n"
        f"YES: bid ${yes_bid} | ask ${yes_ask}\n"
        f"NO: bid ${no_bid} | ask ${no_ask}\n"
        f"Closes: {close_time}\n\n"
        f"⚠️ Alert only. Review the event before making any decision."
    )

def scan_once():
    logging.info("Checking Kalshi demo sports markets.")

    markets = get_markets()
    sports_markets = [market for market in markets if is_sports_market(market)]

    if not sports_markets:
        send_discord("🔎 No matching Kalshi demo sports markets found right now.")
        return

    for market in sports_markets[:3]:
        send_discord(format_market(market))
        time.sleep(2)

def bot_loop():
    send_discord("✅ **Sports Pick Bot started.** Checking Kalshi demo sports markets every 15 minutes.")

    while True:
        try:
            scan_once()
        except Exception as error:
            logging.exception("Scanner error")
            try:
                send_discord(f"⚠️ Bot error: `{error}`")
            except Exception:
                pass

        time.sleep(CHECK_EVERY_SECONDS)

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    Thread(target=run_web_server, daemon=True).start()
    bot_loop()
