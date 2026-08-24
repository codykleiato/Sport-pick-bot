import logging
import os
import signal
import time
from datetime import datetime, timezone
from threading import Thread

import requests
from flask import Flask, jsonify

# ============================================================
# SPORTS RADAR — 2-LEG PAPER PARLAY CANDIDATES
# Alert only. No Kalshi orders are ever placed.
# ============================================================

KALSHI_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()

CHECK_EVERY_SECONDS = 300
ALERT_COOLDOWN_SECONDS = 3600

MIN_PARLAY_LEG_PROBABILITY = 80
MAX_PARLAY_LEG_PROBABILITY = 90
MIN_VOLUME = 250
MAX_SPREAD_CENTS = 5
MAX_PARLAY_LEGS = 2

REQUEST_TIMEOUT_SECONDS = 20

app = Flask(__name__)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("sports-radar")

RUNNING = True
last_alert_key = ""
last_alert_time = 0


# ============================================================
# BASIC HELPERS
# ============================================================

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def safe_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def cents_text(value):
    if value is None:
        return "N/A"

    return f"{int(value)}¢"


def get_first_value(data, keys, default=None):
    for key in keys:
        value = data.get(key)

        if value is not None:
            return value

    return default


def get_ticker(market):
    return str(market.get("ticker", "unknown"))


def get_title(market):
    return str(
        get_first_value(
            market,
            [
                "title",
                "subtitle",
                "event_title",
                "yes_sub_title",
                "ticker",
            ],
            "Unknown market",
        )
    )


def get_close_time(market):
    return str(
        get_first_value(
            market,
            [
                "close_time",
                "expected_expiration_time",
                "expiration_time",
            ],
            "N/A",
        )
    )


def get_volume(market):
    return safe_int(
        get_first_value(
            market,
            [
                "volume_fp",
                "volume",
                "volume_24h_fp",
                "open_interest_fp",
            ],
            0,
        )
    )


# ============================================================
# SPORTS LABELS
# ============================================================

def get_sport(market):
    text = " ".join([
        str(market.get("ticker", "")),
        str(market.get("title", "")),
        str(market.get("event_title", "")),
        str(market.get("series_ticker", "")),
        str(market.get("category", "")),
    ]).upper()

    labels = [
        ("NFL", "🏈 NFL"),
        ("NCAAF", "🏈 College Football"),
        ("NBA", "🏀 NBA"),
        ("WNBA", "🏀 WNBA"),
        ("NCAAB", "🏀 College Basketball"),
        ("MLB", "⚾ MLB"),
        ("NHL", "🏒 NHL"),
        ("SOCCER", "⚽ Soccer"),
        ("MLS", "⚽ MLS"),
        ("EPL", "⚽ Soccer"),
        ("TENNIS", "🎾 Tennis"),
        ("GOLF", "⛳ Golf"),
        ("UFC", "🥊 MMA"),
        ("MMA", "🥊 MMA"),
        ("BOX", "🥊 Boxing"),
        ("BASEBALL", "⚾ Baseball"),
        ("BASKETBALL", "🏀 Basketball"),
        ("FOOTBALL", "🏈 Football"),
        ("HOCKEY", "🏒 Hockey"),
    ]

    for keyword, label in labels:
        if keyword in text:
            return label

    return None


def is_player_prop(market):
    text = " ".join([
        str(market.get("title", "")),
        str(market.get("ticker", "")),
        str(market.get("subtitle", "")),
    ]).lower()

    prop_words = [
        "points",
        "rebounds",
        "assists",
        "touchdown",
        "passing yards",
        "rushing yards",
        "receiving yards",
        "strikeouts",
        "home run",
        "rbi",
        "goals",
        "shots",
    ]

    return any(word in text for word in prop_words)


# ============================================================
# KALSHI DATA
# ============================================================

def get_price_cents(market, cents_key, dollars_key):
    dollars_value = market.get(dollars_key)

    if dollars_value is not None:
        try:
            return round(float(dollars_value) * 100)
        except (TypeError, ValueError):
            return None

    cents_value = market.get(cents_key)

    if cents_value is not None:
        return safe_int(cents_value, None)

    return None


def get_prices(market):
    yes_bid = get_price_cents(
        market,
        "yes_bid",
        "yes_bid_dollars",
    )
    yes_ask = get_price_cents(
        market,
        "yes_ask",
        "yes_ask_dollars",
    )
    no_bid = get_price_cents(
        market,
        "no_bid",
        "no_bid_dollars",
    )
    no_ask = get_price_cents(
        market,
        "no_ask",
        "no_ask_dollars",
    )

    if yes_ask is None and no_bid is not None:
        yes_ask = 100 - no_bid

    if no_ask is None and yes_bid is not None:
        no_ask = 100 - yes_bid

    return {
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "no_bid": no_bid,
        "no_ask": no_ask,
    }


def fetch_open_markets():
    response = requests.get(
        f"{KALSHI_BASE_URL}/markets",
        params={
            "status": "open",
            "limit": 1000,
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()

    data = response.json()
    return data.get("markets", [])


# ============================================================
# CANDIDATE RULES
# ============================================================

def build_candidate(market):
    sport = get_sport(market)

    if not sport:
        return None

    # Avoid player props for the initial version.
    if is_player_prop(market):
        return None

    volume = get_volume(market)

    if volume < MIN_VOLUME:
        return None

    prices = get_prices(market)

    yes_bid = prices["yes_bid"]
    yes_ask = prices["yes_ask"]
    no_bid = prices["no_bid"]
    no_ask = prices["no_ask"]

    candidates = []

    if yes_bid is not None and yes_ask is not None:
        yes_mid = round((yes_bid + yes_ask) / 2)
        yes_spread = yes_ask - yes_bid

        candidates.append({
            "side": "BUY YES",
            "probability": yes_mid,
            "entry_price": yes_ask,
            "spread": yes_spread,
        })

    if no_bid is not None and no_ask is not None:
        no_mid = round((no_bid + no_ask) / 2)
        no_spread = no_ask - no_bid

        candidates.append({
            "side": "BUY NO",
            "probability": no_mid,
            "entry_price": no_ask,
            "spread": no_spread,
        })

    qualified = [
        candidate
        for candidate in candidates
        if (
            MIN_PARLAY_LEG_PROBABILITY
            <= candidate["probability"]
            <= MAX_PARLAY_LEG_PROBABILITY
            and candidate["spread"] <= MAX_SPREAD_CENTS
        )
    ]

    if not qualified:
        return None

    best = max(
        qualified,
        key=lambda candidate: candidate["probability"],
    )

    best.update({
        "ticker": get_ticker(market),
        "title": get_title(market),
        "sport": sport,
        "volume": volume,
        "close_time": get_close_time(market),
        "prices": prices,
    })

    return best


def choose_two_independent_legs(markets):
    candidates = []

    for market in markets:
        candidate = build_candidate(market)

        if candidate:
            candidates.append(candidate)

    candidates.sort(
        key=lambda candidate: (
            candidate["probability"],
            candidate["volume"],
            -candidate["spread"],
        ),
        reverse=True,
    )

    selected = []
    used_titles = set()

    for candidate in candidates:
        normalized_title = candidate["title"].lower().strip()

        if normalized_title in used_titles:
            continue

        selected.append(candidate)
        used_titles.add(normalized_title)

        if len(selected) >= MAX_PARLAY_LEGS:
            break

    return selected, len(candidates)


# ============================================================
# DISCORD
# ============================================================

def post_discord(payload):
    if not DISCORD_WEBHOOK_URL:
        raise RuntimeError(
            "DISCORD_WEBHOOK_URL is missing in Render."
        )

    response = requests.post(
        DISCORD_WEBHOOK_URL,
        json=payload,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


def build_startup_message():
    return {
        "username": "Sports Radar",
        "embeds": [{
            "title": "✅ SPORTS RADAR ONLINE",
            "description": (
                "Scanning open Kalshi sports markets for "
                "two-leg paper-parlay candidates.\n\n"
                "Alert-only mode: no orders are placed."
            ),
            "color": 0x5865F2,
            "timestamp": now_iso(),
        }],
    }


def build_no_bet_message(scanned, qualified):
    return {
        "username": "Sports Radar",
        "embeds": [{
            "title": "🟡 SPORTS RADAR | NO BET",
            "description": (
                "No two-leg paper parlay was posted.\n\n"
                "There are not enough separate sports markets "
                "meeting the quality rules right now."
            ),
            "color": 0xF59E0B,
            "fields": [
                {
                    "name": "📊 Scan Results",
                    "value": (
                        f"Open markets scanned: **{scanned:,}**\n"
                        f"Qualified legs: **{qualified} / 2 needed**"
                    ),
                    "inline": False,
                },
                {
                    "name": "✅ Required Per Leg",
                    "value": (
                        f"Market-implied chance: "
                        f"**{MIN_PARLAY_LEG_PROBABILITY}%–"
                        f"{MAX_PARLAY_LEG_PROBABILITY}%**\n"
                        f"Volume: **{MIN_VOLUME:,}+**\n"
                        f"Spread: **{MAX_SPREAD_CENTS}¢ or less**"
                    ),
                    "inline": False,
                },
            ],
            "timestamp": now_iso(),
        }],
    }


def build_parlay_message(legs):
    first = legs[0]
    second = legs[1]

    combined_probability = round(
        (
            first["probability"] / 100
        ) * (
            second["probability"] / 100
        ) * 100,
        1,
    )

    estimated_return_on_20 = round(
        20 / (combined_probability / 100),
        2,
    )
    estimated_profit_on_20 = round(
        estimated_return_on_20 - 20,
        2,
    )

    return {
        "username": "Sports Radar",
        "embeds": [{
            "title": "🏆 2-LEG PAPER PARLAY CANDIDATE",
            "description": (
                "**Paper-tracking alert only — no order is placed.**\n\n"
                "Every leg must win. Market-implied chances are "
                "estimates, not guarantees."
            ),
            "color": 0x22C55E,
            "fields": [
                {
                    "name": f"1️⃣ {first['sport']} | {first['side']}",
                    "value": (
                        f"**{first['title']}**\n"
                        f"Implied chance: **{first['probability']}%**\n"
                        f"Entry price: **{cents_text(first['entry_price'])}**\n"
                        f"Volume: **{first['volume']:,}** | "
                        f"Spread: **{first['spread']}¢**\n"
                        f"Ticker: `{first['ticker']}`"
                    ),
                    "inline": False,
                },
                {
                    "name": f"2️⃣ {second['sport']} | {second['side']}",
                    "value": (
                        f"**{second['title']}**\n"
                        f"Implied chance: **{second['probability']}%**\n"
                        f"Entry price: **{cents_text(second['entry_price'])}**\n"
                        f"Volume: **{second['volume']:,}** | "
                        f"Spread: **{second['spread']}¢**\n"
                        f"Ticker: `{second['ticker']}`"
                    ),
                    "inline": False,
                },
                {
                    "name": "📈 Paper Parlay Estimate",
                    "value": (
                        f"Combined implied chance: "
                        f"**{combined_probability}%**\n"
                        f"$20 illustration: about "
                        f"**${estimated_return_on_20:.2f} total return**\n"
                        f"Approximate profit: "
                        f"**${estimated_profit_on_20:.2f}**\n"
                        f"Before fees, price movement, and spread."
                    ),
                    "inline": False,
                },
                {
                    "name": "⚠️ Safety Rule",
                    "value": (
                        "Do not chase losses or assume this will win. "
                        "Skip it if the price changes, the lineup/news "
                        "changes, or you cannot afford the full loss."
                    ),
                    "inline": False,
                },
            ],
            "timestamp": now_iso(),
        }],
    }


# ============================================================
# SCAN LOOP
# ============================================================

def can_send(alert_key):
    if alert_key != last_alert_key:
        return True

    return (
        time.time() - last_alert_time
        >= ALERT_COOLDOWN_SECONDS
    )


def scan_once():
    global last_alert_key
    global last_alert_time

    markets = fetch_open_markets()
    legs, qualified_count = choose_two_independent_legs(markets)

    if len(legs) < 2:
        alert_key = f"no-bet-{qualified_count}"

        if can_send(alert_key):
            post_discord(
                build_no_bet_message(
                    len(markets),
                    qualified_count,
                )
            )
            last_alert_key = alert_key
            last_alert_time = time.time()

        logger.info(
            "Scan complete | markets=%s | qualified=%s | NO BET",
            len(markets),
            qualified_count,
        )
        return

    alert_key = "|".join(
        f"{leg['ticker']}:{leg['side']}"
        for leg in legs
    )

    if can_send(alert_key):
        post_discord(build_parlay_message(legs))
        last_alert_key = alert_key
        last_alert_time = time.time()

        logger.info(
            "Paper parlay sent | %s",
            alert_key,
        )
    else:
        logger.info(
            "Same parlay candidate is on cooldown."
        )


# ============================================================
# RENDER HEALTH SERVER
# ============================================================

@app.get("/")
def home():
    return jsonify({
        "service": "Sports Radar",
        "mode": "paper-parlay-alerts-only",
        "status": "running",
    })


@app.get("/health")
def health():
    return jsonify({
        "ok": True,
        "time": now_iso(),
    })


def run_web_server():
    port = int(os.getenv("PORT", "10000"))

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False,
    )


# ============================================================
# START
# ============================================================

def stop_handler(signum, frame):
    global RUNNING
    RUNNING = False
    logger.info("Sports Radar stopping.")


def main():
    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)

    Thread(
        target=run_web_server,
        daemon=True,
    ).start()

    try:
        post_discord(build_startup_message())
        logger.info("Discord startup message sent.")
    except Exception:
        logger.exception("Discord startup message failed.")

    while RUNNING:
        try:
            scan_once()
        except Exception:
            logger.exception("Sports scan failed.")

        for _ in range(CHECK_EVERY_SECONDS):
            if not RUNNING:
                break

            time.sleep(1)

    logger.info("Sports Radar stopped.")


if __name__ == "__main__":
    main()