import json
import logging
import os
import signal
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread

import requests
from flask import Flask, jsonify
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


app = Flask(__name__)


DISCORD_WEBHOOK_URL = os.getenv(
    "DISCORD_WEBHOOK_URL",
    "",
).strip()

KALSHI_API_BASE_URL = os.getenv(
    "KALSHI_API_BASE_URL",
    "https://external-api.kalshi.com/"
    "trade-api/v2",
).rstrip("/")

CHECK_EVERY_SECONDS = int(
    os.getenv(
        "CHECK_EVERY_SECONDS",
        "300",
    )
)

MIN_WIN_PROBABILITY = float(
    os.getenv(
        "MIN_WIN_PROBABILITY",
        "70",
    )
)

MIN_VOLUME = float(
    os.getenv(
        "MIN_VOLUME",
        "100",
    )
)

MAX_SPREAD_CENTS = float(
    os.getenv(
        "MAX_SPREAD_CENTS",
        "8",
    )
)

MAX_ALERTS_PER_SCAN = int(
    os.getenv(
        "MAX_ALERTS_PER_SCAN",
        "5",
    )
)

ALERT_COOLDOWN_SECONDS = int(
    os.getenv(
        "ALERT_COOLDOWN_SECONDS",
        "3600",
    )
)

STATE_FILE = Path(
    os.getenv(
        "STATE_FILE",
        "sports_bot_state.json",
    )
)

RUNNING = True


SPORT_WORDS = [
    "nfl",
    "nba",
    "mlb",
    "nhl",
    "wnba",
    "ncaaf",
    "ncaab",
    "football",
    "basketball",
    "baseball",
    "hockey",
    "soccer",
    "tennis",
    "golf",
    "ufc",
    "mma",
    "boxing",
    "sports",
]


logging.basicConfig(
    level=logging.INFO,
    format=(
        "%(asctime)s UTC | "
        "%(levelname)s | "
        "%(message)s"
    ),
)

logger = logging.getLogger(
    "sports-radar"
)


@app.route("/")
def home():

    return jsonify(
        {
            "status": "running",
            "service": "Sports Favorite Radar",
            "mode": "alert-only",
            "minimum_implied_probability": (
                MIN_WIN_PROBABILITY
            ),
            "minimum_volume": MIN_VOLUME,
        }
    )


@app.route("/health")
def health():

    return jsonify(
        {
            "status": "healthy",
            "service": "Sports Favorite Radar",
        }
    )


def run_web_server():

    port = int(
        os.getenv(
            "PORT",
            "10000",
        )
    )

    logger.info(
        "Health server listening on port %s.",
        port,
    )

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False,
    )


def build_session():

    retry = Retry(
        total=4,
        connect=4,
        read=4,
        status=4,
        backoff_factor=1,
        status_forcelist=(
            408,
            429,
            500,
            502,
            503,
            504,
        ),
        allowed_methods=frozenset(
            [
                "GET",
                "POST",
            ]
        ),
        raise_on_status=False,
    )

    session = requests.Session()

    session.mount(
        "https://",
        HTTPAdapter(
            max_retries=retry
        ),
    )

    session.headers.update(
        {
            "Accept": "application/json",
            "User-Agent": (
                "Sports-Favorite-Radar/1.3"
            ),
        }
    )

    return session


SESSION = build_session()


def utc_now():

    return datetime.now(
        timezone.utc
    )


def default_state():

    return {
        "status": "running",
        "last_scan_at": None,
        "last_error": None,
        "test_message_sent": False,
        "sent_alerts": {},
    }


def load_state():

    if not STATE_FILE.exists():
        return default_state()

    try:

        saved = json.loads(
            STATE_FILE.read_text(
                encoding="utf-8"
            )
        )

        state = default_state()
        state.update(saved)

        return state

    except Exception as error:

        logger.warning(
            "State file could not be loaded: %s",
            error,
        )

        return default_state()


def save_state(state):

    try:

        STATE_FILE.write_text(
            json.dumps(
                state,
                indent=2,
            ),
            encoding="utf-8",
        )

    except OSError as error:

        logger.error(
            "State save failed: %s",
            error,
        )


def cents(value):

    if value is None:
        return None

    try:

        number = float(value)

    except (
        TypeError,
        ValueError,
    ):

        return None

    if 0 <= number <= 1:
        number *= 100

    return number


def cents_text(value):

    if value is None:
        return "N/A"

    return f"{value:.0f}c"


def number_value(value, default=0.0):

    try:

        return float(value)

    except (
        TypeError,
        ValueError,
    ):

        return default


def is_sports_market(market):

    searchable_text = " ".join(
        str(
            market.get(key, "")
        )
        for key in (
            "ticker",
            "title",
            "subtitle",
            "event_ticker",
        )
    ).lower()

    return any(
        word in searchable_text
        for word in SPORT_WORDS
    )


def get_sport_name(market):

    searchable_text = " ".join(
        str(
            market.get(key, "")
        )
        for key in (
            "ticker",
            "title",
            "subtitle",
            "event_ticker",
        )
    ).lower()

    if "ncaaf" in searchable_text:
        return "College Football"

    if "ncaab" in searchable_text:
        return "College Basketball"

    if "wnba" in searchable_text:
        return "WNBA"

    if "nfl" in searchable_text:
        return "NFL"

    if "nba" in searchable_text:
        return "NBA"

    if "mlb" in searchable_text:
        return "MLB"

    if "nhl" in searchable_text:
        return "NHL"

    if "soccer" in searchable_text:
        return "Soccer"

    if "tennis" in searchable_text:
        return "Tennis"

    if "golf" in searchable_text:
        return "Golf"

    if "ufc" in searchable_text:
        return "UFC"

    if "mma" in searchable_text:
        return "MMA"

    if "boxing" in searchable_text:
        return "Boxing"

    if "football" in searchable_text:
        return "Football"

    if "basketball" in searchable_text:
        return "Basketball"

    if "baseball" in searchable_text:
        return "Baseball"

    if "hockey" in searchable_text:
        return "Hockey"

    return "Sports"


def get_sport_emoji(sport):

    sport_emojis = {
        "NFL": "🏈",
        "College Football": "🏈",
        "NBA": "🏀",
        "WNBA": "🏀",
        "College Basketball": "🏀",
        "MLB": "⚾",
        "NHL": "🏒",
        "Soccer": "⚽",
        "Tennis": "🎾",
        "Golf": "⛳",
        "UFC": "🥊",
        "MMA": "🥊",
        "Boxing": "🥊",
        "Football": "🏈",
        "Basketball": "🏀",
        "Baseball": "⚾",
        "Hockey": "🏒",
    }

    return sport_emojis.get(
        sport,
        "🏆",
    )


def market_prices(market):

    yes_bid = cents(
        market.get(
            "yes_bid_dollars",
            market.get("yes_bid"),
        )
    )

    no_bid = cents(
        market.get(
            "no_bid_dollars",
            market.get("no_bid"),
        )
    )

    yes_ask = cents(
        market.get(
            "yes_ask_dollars",
            None,
        )
    )

    no_ask = cents(
        market.get(
            "no_ask_dollars",
            None,
        )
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


def get_favorite_pick(market):

    prices = market_prices(market)

    yes_bid = prices["yes_bid"]
    yes_ask = prices["yes_ask"]
    no_bid = prices["no_bid"]
    no_ask = prices["no_ask"]

    volume = number_value(
        market.get(
            "volume",
            market.get(
                "volume_24h",
                0,
            ),
        )
    )

    if (
        yes_bid is None
        or yes_ask is None
        or no_bid is None
        or no_ask is None
    ):

        return None

    yes_probability = (
        yes_bid + yes_ask
    ) / 2

    no_probability = (
        no_bid + no_ask
    ) / 2

    yes_spread = yes_ask - yes_bid
    no_spread = no_ask - no_bid

    if volume < MIN_VOLUME:
        return None

    if (
        yes_probability >= MIN_WIN_PROBABILITY
        and yes_spread <= MAX_SPREAD_CENTS
    ):

        return {
            "signal": "BET YES",
            "side": "YES",
            "probability": yes_probability,
            "spread": yes_spread,
            "volume": volume,
            "prices": prices,
            "reason": (
                "YES is the market favorite "
                "and passed the volume and "
                "spread checks."
            ),
        }

    if (
        no_probability >= MIN_WIN_PROBABILITY
        and no_spread <= MAX_SPREAD_CENTS
    ):

        return {
            "signal": "BET NO",
            "side": "NO",
            "probability": no_probability,
            "spread": no_spread,
            "volume": volume,
            "prices": prices,
            "reason": (
                "NO is the market favorite "
                "and passed the volume and "
                "spread checks."
            ),
        }

    return None


def get_open_markets():

    response = SESSION.get(
        f"{KALSHI_API_BASE_URL}/markets",
        params={
            "status": "open",
            "limit": 1000,
        },
        timeout=(5, 30),
    )

    response.raise_for_status()

    body = response.json()

    markets = body.get(
        "markets",
        [],
    )

    if not isinstance(markets, list):
        raise ValueError(
            "Kalshi markets response was invalid."
        )

    return markets


def alert_key(market, pick):

    ticker = market.get(
        "ticker",
        "unknown-market",
    )

    probability = round(
        pick["probability"]
    )

    return (
        f"{ticker}:"
        f"{pick['side']}:"
        f"{probability}"
    )


def should_alert(state, key):

    sent_alerts = state.get(
        "sent_alerts",
        {},
    )

    previous_timestamp = sent_alerts.get(key)

    if previous_timestamp is None:
        return True

    return (
        time.time()
        - previous_timestamp
    ) >= ALERT_COOLDOWN_SECONDS


def clean_sent_alerts(state):

    cutoff = (
        time.time()
        - (ALERT_COOLDOWN_SECONDS * 2)
    )

    sent_alerts = state.get(
        "sent_alerts",
        {},
    )

    state["sent_alerts"] = {
        key: value
        for key, value in sent_alerts.items()
        if value >= cutoff
    }


def result_color(signal_name):

    if signal_name == "BET YES":
        return 0x2ECC71

    if signal_name == "BET NO":
        return 0xE74C3C

    return 0xF1C40F


def result_emoji(signal_name):

    if signal_name == "BET YES":
        return "🟢"

    if signal_name == "BET NO":
        return "🔴"

    return "⚪"


def market_title(market):

    title = str(
        market.get(
            "title",
            "",
        )
    ).strip()

    subtitle = str(
        market.get(
            "subtitle",
            "",
        )
    ).strip()

    if title and subtitle:
        return f"{title} — {subtitle}"

    if title:
        return title

    return str(
        market.get(
            "ticker",
            "Sports market",
        )
    )


def bet_instruction(pick):

    if pick["side"] == "YES":

        return (
            "BET **YES** on this market"
        )

    return (
        "BET **NO** on this market"
    )


def build_test_embed():

    return {
        "title": "✅ SPORTS BOT TEST",
        "description": (
            "🏆 **Sports Favorite Radar**\n\n"
            "Your Discord webhook connection "
            "is working.\n\n"
            "The bot is alert-only and does "
            "not place orders."
        ),
        "color": 0x2ECC71,
        "footer": {
            "text": (
                "Sports Favorite Radar | "
                "Discord Test"
            )
        },
        "timestamp": utc_now().isoformat(),
    }


def build_sports_embed(market, pick):

    prices = pick["prices"]

    close_time = market.get(
        "close_time",
        market.get(
            "expiration_time",
            "N/A",
        ),
    )

    ticker = market.get(
        "ticker",
        "N/A",
    )

    sport = get_sport_name(market)
    sport_emoji = get_sport_emoji(sport)
    game = market_title(market)

    probability = round(
        pick["probability"]
    )

    spread = pick["spread"]
    volume = pick["volume"]

    description = (
        f"{sport_emoji} **{sport} PICK RADAR**\n\n"
        f"🏟️ **GAME**\n"
        f"**{game}**\n\n"
        f"🎯 **WHAT TO BET**\n"
        f"{bet_instruction(pick)}\n\n"
        f"📊 **MARKET-IMPLIED WIN CHANCE**\n"
        f"**{probability}%**\n\n"
        f"💵 **LIVE KALSHI PRICES**\n"
        f"YES: **{cents_text(prices['yes_bid'])} bid / "
        f"{cents_text(prices['yes_ask'])} ask**\n"
        f"NO: **{cents_text(prices['no_bid'])} bid / "
        f"{cents_text(prices['no_ask'])} ask**\n\n"
        f"💧 **MARKET QUALITY**\n"
        f"Volume: **{volume:,.0f}**\n"
        f"Spread: **{spread:.1f}c**\n"
        f"Status: **PASSED**\n\n"
        f"🕒 **MARKET CLOSE**\n"
        f"**{close_time}**\n\n"
        f"🛡️ **SAFETY ALERT**\n"
        f"If this game or market starts moving "
        f"against your position, do not chase it. "
        f"Use a pre-set exit or cash-out plan "
        f"to limit loss or protect a near "
        f"break-even result.\n\n"
        f"🔍 **WHY IT ALERTED**\n"
        f"{pick['reason']}\n\n"
        f"🏷️ Market: `{ticker}`\n\n"
        f"⚠️ Market-implied probability is "
        f"not a guaranteed outcome."
    )

    return {
        "title": (
            f"{sport_emoji} "
            f"{sport} — "
            f"{pick['signal']}"
        ),
        "description": description,
        "color": result_color(
            pick["signal"]
        ),
        "footer": {
            "text": (
                "Sports Favorite Radar | "
                "Alert Only"
            )
        },
        "timestamp": utc_now().isoformat(),
    }


def send_discord(embed):

    if not DISCORD_WEBHOOK_URL:

        return (
            False,
            "DISCORD_WEBHOOK_URL is missing.",
        )

    payload = {
        "username": "Sports Radar",
        "embeds": [embed],
    }

    try:

        response = SESSION.post(
            DISCORD_WEBHOOK_URL,
            json=payload,
            timeout=(5, 30),
        )

        response.raise_for_status()

        return True, None

    except requests.RequestException as error:

        return False, str(error)


def send_startup_test(state):

    if state.get("test_message_sent"):
        return state

    success, error = send_discord(
        build_test_embed()
    )

    if success:

        state["test_message_sent"] = True
        state["last_error"] = None

        logger.info(
            "Discord startup test sent."
        )

    else:

        state["last_error"] = (
            f"Discord startup test failed: {error}"
        )

        logger.error(
            "%s",
            state["last_error"],
        )

    save_state(state)

    return state


def scan_once(state):

    markets = get_open_markets()

    sports_markets = [
        market
        for market in markets
        if is_sports_market(market)
    ]

    picks = []

    for market in sports_markets:

        pick = get_favorite_pick(market)

        if pick is None:
            continue

        picks.append(
            (
                market,
                pick,
            )
        )

    picks.sort(
        key=lambda item: (
            item[1]["probability"],
            item[1]["volume"],
        ),
        reverse=True,
    )

    clean_sent_alerts(state)

    alerts_sent = []

    for market, pick in picks:

        if len(alerts_sent) >= MAX_ALERTS_PER_SCAN:
            break

        key = alert_key(market, pick)

        if not should_alert(state, key):
            continue

        embed = build_sports_embed(
            market,
            pick,
        )

        success, error = send_discord(embed)

        if success:

            state["sent_alerts"][key] = time.time()

            alerts_sent.append(
                (
                    market.get(
                        "ticker",
                        "unknown",
                    ),
                    pick["signal"],
                    round(
                        pick["probability"]
                    ),
                )
            )

        else:

            logger.error(
                "Discord send failed for %s: %s",
                market.get(
                    "ticker",
                    "unknown",
                ),
                error,
            )

    state["last_scan_at"] = (
        utc_now().isoformat()
    )

    state["last_error"] = None
    state["status"] = "running"

    save_state(state)

    logger.info(
        "Sports scanned=%s | "
        "favorites=%s | sent=%s",
        len(sports_markets),
        len(picks),
        len(alerts_sent),
    )

    return state


def shutdown(signum, frame):

    global RUNNING

    RUNNING = False

    logger.info(
        "Shutdown signal received."
    )


def main():

    if not DISCORD_WEBHOOK_URL:

        raise SystemExit(
            "DISCORD_WEBHOOK_URL is missing."
        )

    signal.signal(
        signal.SIGINT,
        shutdown,
    )

    signal.signal(
        signal.SIGTERM,
        shutdown,
    )

    state = load_state()

    logger.info(
        "Sports Favorite Radar started."
    )

    logger.info(
        "Rule: %s%%+ implied chance, "
        "%s+ volume, %sc max spread.",
        MIN_WIN_PROBABILITY,
        MIN_VOLUME,
        MAX_SPREAD_CENTS,
    )

    Thread(
        target=run_web_server,
        daemon=True,
    ).start()

    state = send_startup_test(state)

    while RUNNING:

        try:

            state = scan_once(state)

        except Exception as error:

            state["last_error"] = str(error)
            state["status"] = "running"

            save_state(state)

            logger.exception(
                "Sports scan failed."
            )

        for _ in range(
            CHECK_EVERY_SECONDS
        ):

            if not RUNNING:
                break

            time.sleep(1)

    state["status"] = "stopped"

    save_state(state)

    logger.info(
        "Sports Favorite Radar stopped."
    )


if __name__ == "__main__":
    main()