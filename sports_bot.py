import csv
import json
import logging
import os
import signal
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Thread

import requests
from flask import Flask, jsonify

# ============================================================
# SETTINGS
# ============================================================

KALSHI_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()

CHECK_EVERY_SECONDS = int(os.getenv("CHECK_EVERY_SECONDS", "60"))
LIVE_GAME_CHECK_SECONDS = int(os.getenv("LIVE_GAME_CHECK_SECONDS", "30"))
LIVE_PRICE_MOVE_CENTS = int(os.getenv("LIVE_PRICE_MOVE_CENTS", "5"))
LIVE_TRACK_HOURS = int(os.getenv("LIVE_TRACK_HOURS", "8"))

MIN_FAVORITE_PROBABILITY = int(
    os.getenv("MIN_FAVORITE_PROBABILITY", "70")
)
MIN_VOLUME = int(os.getenv("MIN_VOLUME", "100"))
MAX_SPREAD_CENTS = int(os.getenv("MAX_SPREAD_CENTS", "8"))
MAX_ALERTS_PER_SCAN = int(os.getenv("MAX_ALERTS_PER_SCAN", "3"))
ALERT_COOLDOWN_SECONDS = int(
    os.getenv("ALERT_COOLDOWN_SECONDS", "14400")
)

STATE_FILE = Path("sports_state.json")
PICK_LOG_FILE = Path("pick_log.csv")

app = Flask(__name__)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("sports-radar")

RUNNING = True


# ============================================================
# STATE
# ============================================================

def default_state():
    return {
        "status": "starting",
        "last_alert_by_ticker": {},
        "last_scan_at": None,
        "live_tracked_markets": {},
    }


def load_state():
    if not STATE_FILE.exists():
        return default_state()

    try:
        with STATE_FILE.open("r", encoding="utf-8") as file:
            saved = json.load(file)

        state = default_state()
        state.update(saved)
        return state
    except Exception:
        logger.exception("Could not read saved state.")
        return default_state()


def save_state(state):
    try:
        with STATE_FILE.open("w", encoding="utf-8") as file:
            json.dump(state, file, indent=2)
    except Exception:
        logger.exception("Could not save state.")


# ============================================================
# BASIC HELPERS
# ============================================================

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def first_value(data, keys, default=None):
    for key in keys:
        value = data.get(key)
        if value is not None:
            return value
    return default


def dollars_to_cents(value, default=None):
    if value is None:
        return default

    try:
        return int(
            (Decimal(str(value)) * Decimal("100")).quantize(
                Decimal("1")
            )
        )
    except (InvalidOperation, ValueError, TypeError):
        return default


def cents_to_text(value):
    if value is None:
        return "N/A"

    return f"{int(value)}¢"


def get_market_ticker(market):
    return str(market.get("ticker", "unknown-ticker"))


def get_series_ticker(market):
    return str(market.get("series_ticker", "")).strip()


def get_kalshi_market_url(market):
    series_ticker = get_series_ticker(market)

    if not series_ticker:
        return "https://kalshi.com/markets"

    return f"https://kalshi.com/markets/{series_ticker.lower()}"


def get_market_title(market):
    return str(first_value(
        market,
        [
            "title",
            "subtitle",
            "yes_sub_title",
            "event_title",
            "ticker",
        ],
        "Unknown Kalshi market",
    ))


def get_volume(market):
    raw_volume = first_value(
        market,
        [
            "volume",
            "volume_fp",
            "volume_24h",
            "open_interest",
        ],
        0,
    )

    try:
        return int(Decimal(str(raw_volume)))
    except (InvalidOperation, ValueError, TypeError):
        return 0


def get_close_time(market):
    return str(first_value(
        market,
        [
            "close_time",
            "expiration_time",
            "expected_expiration_time",
        ],
        "N/A",
    ))


# ============================================================
# SPORT / PROP LABELS
# ============================================================

def get_sport_name(market):
    text = " ".join([
        str(market.get("ticker", "")),
        str(market.get("title", "")),
        str(market.get("event_title", "")),
        str(market.get("category", "")),
        str(market.get("series_ticker", "")),
    ]).upper()

    sport_map = [
        ("MLB", "⚾ MLB"),
        ("NFL", "🏈 NFL"),
        ("NCAAF", "🏈 College Football"),
        ("NBA", "🏀 NBA"),
        ("NCAAB", "🏀 College Basketball"),
        ("NHL", "🏒 NHL"),
        ("MLS", "⚽ MLS"),
        ("EPL", "⚽ Soccer"),
        ("SOCCER", "⚽ Soccer"),
        ("TENNIS", "🎾 Tennis"),
        ("GOLF", "⛳ Golf"),
        ("UFC", "🥊 MMA"),
        ("MMA", "🥊 MMA"),
        ("BOX", "🥊 Boxing"),
    ]

    for keyword, label in sport_map:
        if keyword in text:
            return label

    return "🏟️ Sports"


def looks_like_sports_market(market):
    text = " ".join([
        str(market.get("ticker", "")),
        str(market.get("title", "")),
        str(market.get("event_title", "")),
        str(market.get("category", "")),
        str(market.get("series_ticker", "")),
    ]).upper()

    sports_words = [
        "MLB",
        "NFL",
        "NBA",
        "NHL",
        "NCAAB",
        "NCAAF",
        "SOCCER",
        "MLS",
        "EPL",
        "TENNIS",
        "GOLF",
        "UFC",
        "MMA",
        "BOXING",
        "BASEBALL",
        "BASKETBALL",
        "FOOTBALL",
        "HOCKEY",
    ]

    return any(word in text for word in sports_words)


def is_player_prop(market):
    text = " ".join([
        str(market.get("ticker", "")),
        str(market.get("title", "")),
        str(market.get("event_title", "")),
        str(market.get("subtitle", "")),
        str(market.get("yes_sub_title", "")),
    ]).lower()

    prop_words = [
        "player",
        "points",
        "rebounds",
        "assists",
        "3-pointer",
        "three pointer",
        "passing yards",
        "rushing yards",
        "receiving yards",
        "receptions",
        "touchdown",
        "strikeouts",
        "hits",
        "home run",
        "runs",
        "rbi",
        "goals",
        "shots",
        "blocks",
        "steals",
    ]

    return any(word in text for word in prop_words)


def get_bet_type(market):
    if is_player_prop(market):
        return "👤 PLAYER PROP"

    return "🏆 GAME / TEAM PICK"


# ============================================================
# LIVE KALSHI DATA
# ============================================================

def fetch_open_markets():
    response = requests.get(
        f"{KALSHI_BASE_URL}/markets",
        params={
            "status": "open",
            "limit": 1000,
        },
        timeout=20,
    )
    response.raise_for_status()

    payload = response.json()
    return payload.get("markets", [])


def get_live_market(ticker):
    response = requests.get(
        f"{KALSHI_BASE_URL}/markets/{ticker}",
        timeout=15,
    )
    response.raise_for_status()

    payload = response.json()
    return payload.get("market", payload)


def fetch_orderbook(ticker):
    response = requests.get(
        f"{KALSHI_BASE_URL}/markets/{ticker}/orderbook",
        timeout=15,
    )
    response.raise_for_status()

    payload = response.json()

    return payload.get(
        "orderbook_fp",
        payload.get("orderbook", payload),
    )


def get_best_bid_cents(levels):
    if not levels:
        return None

    # Kalshi order-book levels are ascending;
    # the final element is the highest/best bid.
    last_level = levels[-1]

    if isinstance(last_level, list) and len(last_level) >= 1:
        return dollars_to_cents(last_level[0])

    if isinstance(last_level, dict):
        raw_price = first_value(
            last_level,
            [
                "price_dollars",
                "price",
                "price_cents",
            ],
            None,
        )

        if raw_price is None:
            return None

        if "cents" in str(last_level):
            return safe_int(raw_price, None)

        return dollars_to_cents(raw_price)

    return None


def get_market_quote_cents(market, keys):
    value = first_value(market, keys, None)

    if value is None:
        return None

    key_text = " ".join(keys).lower()

    if "dollars" in key_text:
        return dollars_to_cents(value)

    return safe_int(value, None)


def get_prices(market):
    ticker = get_market_ticker(market)

    yes_bid = get_market_quote_cents(
        market,
        ["yes_bid", "yes_bid_dollars", "yes_price"],
    )
    no_bid = get_market_quote_cents(
        market,
        ["no_bid", "no_bid_dollars", "no_price"],
    )

    try:
        orderbook = fetch_orderbook(ticker)

        yes_levels = first_value(
            orderbook,
            ["yes_dollars", "yes", "yes_bids", "yes_orders"],
            [],
        )
        no_levels = first_value(
            orderbook,
            ["no_dollars", "no", "no_bids", "no_orders"],
            [],
        )

        live_yes_bid = get_best_bid_cents(yes_levels)
        live_no_bid = get_best_bid_cents(no_levels)

        if live_yes_bid is not None:
            yes_bid = live_yes_bid

        if live_no_bid is not None:
            no_bid = live_no_bid

    except Exception:
        logger.warning(
            "Orderbook unavailable for %s; using market quote.",
            ticker,
        )

    yes_ask = 100 - no_bid if no_bid is not None else None
    no_ask = 100 - yes_bid if yes_bid is not None else None

    yes_mid = None
    no_mid = None

    if yes_bid is not None and yes_ask is not None:
        yes_mid = round((yes_bid + yes_ask) / 2)

    if no_bid is not None and no_ask is not None:
        no_mid = round((no_bid + no_ask) / 2)

    yes_spread = (
        yes_ask - yes_bid
        if yes_bid is not None and yes_ask is not None
        else 999
    )

    no_spread = (
        no_ask - no_bid
        if no_bid is not None and no_ask is not None
        else 999
    )

    return {
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "yes_mid": yes_mid,
        "yes_spread": yes_spread,
        "no_bid": no_bid,
        "no_ask": no_ask,
        "no_mid": no_mid,
        "no_spread": no_spread,
    }


# ============================================================
# PICK FILTER
# ============================================================

def choose_pick(market):
    prices = get_prices(market)
    volume = get_volume(market)

    yes_probability = prices["yes_mid"]
    no_probability = prices["no_mid"]

    if yes_probability is None or no_probability is None:
        return None

    if yes_probability >= no_probability:
        side = "BET YES"
        favorite_probability = yes_probability
        entry_price = prices["yes_ask"]
        spread = prices["yes_spread"]
    else:
        side = "BET NO"
        favorite_probability = no_probability
        entry_price = prices["no_ask"]
        spread = prices["no_spread"]

    if favorite_probability < MIN_FAVORITE_PROBABILITY:
        return None

    if volume < MIN_VOLUME:
        return None

    if spread > MAX_SPREAD_CENTS:
        return None

    # This is a market-quality filter, not a guaranteed prediction model.
    # PLAYABLE means a stronger favorite with a tighter quote.
    if favorite_probability >= 80 and spread <= 4:
        tier = "PLAYABLE"
        color = 0x22C55E
    else:
        tier = "WATCH"
        color = 0xF59E0B

    return {
        "side": side,
        "tier": tier,
        "color": color,
        "market_probability": favorite_probability,
        "entry_price": entry_price,
        "spread": spread,
        "volume": volume,
        "prices": prices,
    }


def get_live_favorite(market):
    prices = get_prices(market)

    yes_probability = prices["yes_mid"]
    no_probability = prices["no_mid"]

    if yes_probability is None or no_probability is None:
        return None

    if yes_probability >= no_probability:
        return {
            "side": "BUY YES",
            "probability": yes_probability,
            "entry_price": prices["yes_ask"],
            "spread": prices["yes_spread"],
            "prices": prices,
        }

    return {
        "side": "BUY NO",
        "probability": no_probability,
        "entry_price": prices["no_ask"],
        "spread": prices["no_spread"],
        "prices": prices,
    }


# ============================================================
# DISCORD
# ============================================================

def post_discord(payload):
    if not DISCORD_WEBHOOK_URL:
        logger.warning("DISCORD_WEBHOOK_URL is missing.")
        return False

    response = requests.post(
        DISCORD_WEBHOOK_URL,
        json=payload,
        timeout=20,
    )
    response.raise_for_status()

    return True


def build_embed(market, pick):
    prices = pick["prices"]
    ticker = get_market_ticker(market)
    sport = get_sport_name(market)
    market_title = get_market_title(market)
    close_time = get_close_time(market)
    bet_type = get_bet_type(market)
    kalshi_url = get_kalshi_market_url(market)

    side_text = (
        "BUY YES"
        if pick["side"] == "BET YES"
        else "BUY NO"
    )

    tier_text = (
        "✅ PLAYABLE"
        if pick["tier"] == "PLAYABLE"
        else "👀 WATCH"
    )

    safety_text = (
        "No break-even exit is guaranteed. If this contract moves "
        "against you, do not chase. Only reduce or exit if an "
        "opposite-side bid is available and it fits your own "
        "pre-set loss limit."
    )

    return {
        "username": "Sports Radar",
        "embeds": [{
            "title": f"{sport} | {tier_text}",
            "url": kalshi_url,
            "description": (
                f"**{bet_type}**\n\n"
                f"🎯 **EXACT KALSHI CONTRACT**\n"
                f"**{market_title}**\n\n"
                f"✅ **WHAT TO BUY ON KALSHI**\n"
                f"**{side_text}**"
            ),
            "color": pick["color"],
            "fields": [
                {
                    "name": "📌 KALSHI TICKER",
                    "value": f"`{ticker}`",
                    "inline": False,
                },
                {
                    "name": "🎯 MARKET-IMPLIED CHANCE",
                    "value": f"**{pick['market_probability']}%**",
                    "inline": True,
                },
                {
                    "name": "💵 LIVE ENTRY PRICE",
                    "value": f"**{cents_to_text(pick['entry_price'])}**",
                    "inline": True,
                },
                {
                    "name": "💧 LIVE MARKET QUALITY",
                    "value": (
                        f"Volume: **{pick['volume']:,}**\n"
                        f"Spread: **{pick['spread']}¢**\n"
                        f"Status: **PASSED**"
                    ),
                    "inline": True,
                },
                {
                    "name": "💵 LIVE KALSHI PRICES",
                    "value": (
                        f"YES: {cents_to_text(prices['yes_bid'])} bid / "
                        f"{cents_to_text(prices['yes_ask'])} ask\n"
                        f"NO: {cents_to_text(prices['no_bid'])} bid / "
                        f"{cents_to_text(prices['no_ask'])} ask"
                    ),
                    "inline": False,
                },
                {
                    "name": "⏰ MARKET CLOSE",
                    "value": close_time,
                    "inline": True,
                },
                {
                    "name": "🔗 OPEN ON KALSHI",
                    "value": f"[Tap to open the matching market]({kalshi_url})",
                    "inline": False,
                },
                {
                    "name": "⚠️ SAFETY / EXIT PLAN",
                    "value": safety_text,
                    "inline": False,
                },
            ],
            "footer": {
                "text": (
                    "Alert-only • Confirm contract wording, lineup, "
                    "injuries, and market rules before buying."
                ),
            },
            "timestamp": now_iso(),
        }],
    }


def build_live_update_embed(market, tracked, live):
    ticker = get_market_ticker(market)
    sport = get_sport_name(market)
    market_title = get_market_title(market)
    kalshi_url = get_kalshi_market_url(market)

    old_probability = safe_int(
        tracked.get("last_probability"),
        live["probability"],
    )
    new_probability = live["probability"]
    move = new_probability - old_probability

    if move > 0:
        movement_text = f"📈 +{move}¢ stronger"
        color = 0x22C55E
    elif move < 0:
        movement_text = f"📉 {move}¢ weaker"
        color = 0xEF4444
    else:
        movement_text = "➖ No material change"
        color = 0xF59E0B

    safety_text = (
        "Live market update only. A cash-out or break-even result "
        "cannot be guaranteed because the opposite-side bid and "
        "available liquidity can change at any time."
    )

    prices = live["prices"]

    return {
        "username": "Sports Radar",
        "embeds": [{
            "title": f"{sport} | 🔴 LIVE KALSHI UPDATE",
            "url": kalshi_url,
            "description": (
                f"**{market_title}**\n\n"
                f"🎯 **CURRENT KALSHI ACTION:** {live['side']}\n"
                f"📊 **MARKET MOVE:** {movement_text}"
            ),
            "color": color,
            "fields": [
                {
                    "name": "📌 KALSHI TICKER",
                    "value": f"`{ticker}`",
                    "inline": False,
                },
                {
                    "name": "📈 ORIGINAL CHANCE",
                    "value": f"**{old_probability}%**",
                    "inline": True,
                },
                {
                    "name": "🔴 LIVE CHANCE",
                    "value": f"**{new_probability}%**",
                    "inline": True,
                },
                {
                    "name": "💵 LIVE ENTRY PRICE",
                    "value": f"**{cents_to_text(live['entry_price'])}**",
                    "inline": True,
                },
                {
                    "name": "💧 LIVE QUALITY",
                    "value": (
                        f"Volume: **{get_volume(market):,}**\n"
                        f"Spread: **{live['spread']}¢**"
                    ),
                    "inline": True,
                },
                {
                    "name": "💵 LIVE KALSHI PRICES",
                    "value": (
                        f"YES: {cents_to_text(prices['yes_bid'])} bid / "
                        f"{cents_to_text(prices['yes_ask'])} ask\n"
                        f"NO: {cents_to_text(prices['no_bid'])} bid / "
                        f"{cents_to_text(prices['no_ask'])} ask"
                    ),
                    "inline": False,
                },
                {
                    "name": "⏰ MARKET CLOSE",
                    "value": get_close_time(market),
                    "inline": True,
                },
                {
                    "name": "🔗 OPEN ON KALSHI",
                    "value": f"[Tap to open the matching market]({kalshi_url})",
                    "inline": False,
                },
                {
                    "name": "⚠️ SAFETY",
                    "value": safety_text,
                    "inline": False,
                },
            ],
            "footer": {
                "text": "Live price update • Do not chase a moving market",
            },
            "timestamp": now_iso(),
        }],
    }


def send_startup_test():
    payload = {
        "username": "Sports Radar",
        "embeds": [{
            "title": "✅ SPORTS RADAR ONLINE",
            "description": (
                "Live Kalshi sports scanning is active.\n"
                "Mode: Alert-only; no orders are placed."
            ),
            "color": 0x5865F2,
            "timestamp": now_iso(),
        }],
    }

    try:
        post_discord(payload)
        logger.info("Discord startup test sent.")
    except Exception:
        logger.exception("Discord startup test failed.")


# ============================================================
# PICK LOG
# ============================================================

def log_pick(market, pick):
    file_exists = PICK_LOG_FILE.exists()

    row = {
        "alerted_at_utc": now_iso(),
        "ticker": get_market_ticker(market),
        "series_ticker": get_series_ticker(market),
        "sport": get_sport_name(market),
        "bet_type": get_bet_type(market),
        "market_title": get_market_title(market),
        "side": pick["side"],
        "tier": pick["tier"],
        "market_probability": pick["market_probability"],
        "entry_price_cents": pick["entry_price"],
        "spread_cents": pick["spread"],
        "volume": pick["volume"],
        "close_time": get_close_time(market),
    }

    with PICK_LOG_FILE.open(
        "a",
        newline="",
        encoding="utf-8",
    ) as file:
        writer = csv.DictWriter(
            file,
            fieldnames=row.keys(),
        )

        if not file_exists:
            writer.writeheader()

        writer.writerow(row)


# ============================================================
# LIVE MARKET MONITOR
# ============================================================

def monitor_live_markets(state):
    tracked_markets = state.get(
        "live_tracked_markets",
        {},
    )
    now = time.time()

    for ticker, tracked in list(tracked_markets.items()):
        started_at = safe_int(
            tracked.get("tracking_started"),
            0,
        )

        if now - started_at > LIVE_TRACK_HOURS * 3600:
            tracked_markets.pop(ticker, None)
            logger.info("Stopped tracking expired market %s.", ticker)
            continue

        last_checked = safe_int(
            tracked.get("last_checked"),
            0,
        )

        if now - last_checked < LIVE_GAME_CHECK_SECONDS:
            continue

        try:
            market = get_live_market(ticker)
            status = str(market.get("status", "")).lower()

            if status != "open":
                tracked_markets.pop(ticker, None)
                logger.info("Stopped tracking closed market %s.", ticker)
                continue

            live = get_live_favorite(market)

            if not live:
                continue

            old_probability = safe_int(
                tracked.get("last_probability"),
                live["probability"],
            )

            price_change = abs(
                live["probability"] - old_probability
            )

            side_changed = (
                tracked.get("last_side") is not None
                and tracked.get("last_side") != live["side"]
            )

            tracked["last_checked"] = int(now)

            if (
                price_change >= LIVE_PRICE_MOVE_CENTS
                or side_changed
            ):
                post_discord(
                    build_live_update_embed(
                        market,
                        tracked,
                        live,
                    )
                )

                tracked["last_probability"] = live["probability"]
                tracked["last_side"] = live["side"]
                tracked["last_live_update"] = now_iso()

                logger.info(
                    "Live update: %s moved %s¢.",
                    ticker,
                    price_change,
                )

        except Exception:
            logger.exception(
                "Live tracking failed for %s.",
                ticker,
            )

    state["live_tracked_markets"] = tracked_markets
    save_state(state)


# ============================================================
# MARKET SCAN
# ============================================================

def should_alert(state, ticker):
    last_alert = safe_int(
        state["last_alert_by_ticker"].get(ticker),
        0,
    )

    return (
        time.time() - last_alert
        >= ALERT_COOLDOWN_SECONDS
    )


def scan_markets(state):
    markets = fetch_open_markets()
    candidates = []

    for market in markets:
        if not looks_like_sports_market(market):
            continue

        try:
            pick = choose_pick(market)
        except Exception:
            logger.exception(
                "Could not evaluate %s.",
                get_market_ticker(market),
            )
            continue

        if pick:
            candidates.append((market, pick))

    candidates.sort(
        key=lambda item: (
            item[1]["tier"] == "PLAYABLE",
            item[1]["market_probability"],
            item[1]["volume"],
        ),
        reverse=True,
    )

    alerts_sent = 0

    for market, pick in candidates:
        if alerts_sent >= MAX_ALERTS_PER_SCAN:
            break

        ticker = get_market_ticker(market)

        if not should_alert(state, ticker):
            continue

        try:
            post_discord(build_embed(market, pick))
            log_pick(market, pick)

            state["last_alert_by_ticker"][ticker] = int(time.time())

            state["live_tracked_markets"][ticker] = {
                "tracking_started": int(time.time()),
                "last_checked": 0,
                "last_probability": pick["market_probability"],
                "last_side": (
                    "BUY YES"
                    if pick["side"] == "BET YES"
                    else "BUY NO"
                ),
                "market_title": get_market_title(market),
            }

            save_state(state)

            alerts_sent += 1

            logger.info(
                "Alert sent: %s | %s | %s",
                ticker,
                pick["side"],
                pick["tier"],
            )

        except Exception:
            logger.exception(
                "Could not send alert for %s.",
                ticker,
            )

    state["last_scan_at"] = now_iso()
    state["status"] = "running"
    save_state(state)

    logger.info(
        "Scan complete: %s candidate(s), %s alert(s).",
        len(candidates),
        alerts_sent,
    )


# ============================================================
# RENDER HEALTH SERVER
# ============================================================

@app.get("/")
def home():
    return jsonify({
        "service": "Sports Radar",
        "mode": "alert-only",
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


def stop_handler(signum, frame):
    global RUNNING
    RUNNING = False
    logger.info("Shutdown signal received.")


# ============================================================
# MAIN
# ============================================================

def main():
    global RUNNING

    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)

    state = load_state()
    state["status"] = "starting"
    save_state(state)

    Thread(
        target=run_web_server,
        daemon=True,
    ).start()

    send_startup_test()

    last_scan_time = 0

    while RUNNING:
        now = time.time()

        try:
            if now - last_scan_time >= CHECK_EVERY_SECONDS:
                scan_markets(state)
                last_scan_time = now

            monitor_live_markets(state)

        except Exception:
            logger.exception("Sports Radar cycle failed.")

        for _ in range(LIVE_GAME_CHECK_SECONDS):
            if not RUNNING:
                break
            time.sleep(1)

    state["status"] = "stopped"
    save_state(state)

    logger.info("Sports Radar stopped.")


if __name__ == "__main__":
    main()