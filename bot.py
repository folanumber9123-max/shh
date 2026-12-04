import html
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import httpx
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

BOT_TOKEN = os.environ["BOT_TOKEN"]
FOOTBALL_API_KEY = os.getenv("FOOTBALL_API_KEY", "")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # keeps the token out of logs
log = logging.getLogger("sportsbot")

BBC = "https://feeds.bbci.co.uk/sport"
FEEDS = {
    "news": ("🏆 Top Sports News", f"{BBC}/rss.xml"),
    "football": ("⚽ Football", f"{BBC}/football/rss.xml"),
    "basketball": ("🏀 Basketball", f"{BBC}/basketball/rss.xml"),
    "tennis": ("🎾 Tennis", f"{BBC}/tennis/rss.xml"),
    "cricket": ("🏏 Cricket", f"{BBC}/cricket/rss.xml"),
    "f1": ("🏎 Formula 1", f"{BBC}/formula1/rss.xml"),
}
LEAGUES = {
    "PL": "Premier League",
    "PD": "La Liga",
    "SA": "Serie A",
    "BL1": "Bundesliga",
    "FL1": "Ligue 1",
    "CL": "Champions League",
}
TRANSFER_WORDS = ("transfer", "transfers", "sign", "signs", "signed", "signing", "loan", "deal", "bid", "contract")
VIEWS = {"scores": "📊 Scores", "results": "✅ Results", "fixtures": "📅 Fixtures", "table": "🥇 Standings"}

cache = {}


async def fetch(url, headers=None, ttl=120):
    """Download a URL, reusing a recent copy to respect rate limits."""
    hit = cache.get(url)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
    cache[url] = (time.time(), response.content)
    return response.content


def parse_feed(data):
    items = []
    for item in ET.fromstring(data).iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if title and link:
            items.append((title, link))
    return items


async def news_text(key, words=None, heading=None):
    title, url = FEEDS[key]
    heading = heading or title
    try:
        items = parse_feed(await fetch(url))
    except Exception as error:
        log.warning("News error: %s", error)
        return "News is unavailable right now. Please try again shortly."
    if words:
        pattern = re.compile(r"\b(" + "|".join(map(re.escape, words)) + r")\b", re.IGNORECASE)
        items = [i for i in items if pattern.search(i[0])]
    if not items:
        return f"No matching stories right now for {html.escape(heading)}."
    lines = [f"<b>{html.escape(heading)}</b>", ""]
    for headline, link in items[:7]:
        lines.append(f'• <a href="{html.escape(link)}">{html.escape(headline)}</a>')
    lines += ["", "Source: BBC Sport"]
    return "\n".join(lines)


def match_line(match):
    home = match["homeTeam"].get("shortName") or match["homeTeam"].get("name") or "TBC"
    away = match["awayTeam"].get("shortName") or match["awayTeam"].get("name") or "TBC"
    when = datetime.fromisoformat(match["utcDate"].replace("Z", "+00:00"))
    score = match["score"]["fullTime"]
    status = match["status"]
    if status in ("IN_PLAY", "PAUSED", "FINISHED") and score["home"] is not None:
        mark = "FT" if status == "FINISHED" else "In play"
        return f"{home} {score['home']}-{score['away']} {away} ({mark})"
    note = "" if status in ("SCHEDULED", "TIMED") else f" ({status.title()})"
    return f"{when:%d %b %H:%M} UTC: {home} v {away}{note}"


async def football_text(view, code):
    if not FOOTBALL_API_KEY:
        return "Scores are not set up yet."
    today = datetime.now(timezone.utc).date()
    base = f"https://api.football-data.org/v4/competitions/{code}"
    if view == "table":
        url = f"{base}/standings"
    else:
        start, end = {
            "scores": (today, today + timedelta(days=1)),
            "results": (today - timedelta(days=7), today + timedelta(days=1)),
            "fixtures": (today, today + timedelta(days=14)),
        }[view]
        url = f"{base}/matches?dateFrom={start}&dateTo={end}"
    try:
        data = httpx.Response(200, content=await fetch(url, {"X-Auth-Token": FOOTBALL_API_KEY})).json()
        if view == "table":
            tables = [s for s in data["standings"] if s["type"] == "TOTAL"]
            rows = [
                f"{r['position']}. {r['team'].get('shortName') or r['team']['name']}: "
                f"{r['points']} pts ({r['playedGames']} played)"
                for r in tables[0]["table"][:36]
            ] if tables else []
        else:
            matches = data["matches"]
            if view == "scores":
                matches = [m for m in matches if m["utcDate"].startswith(str(today))]
            elif view == "results":
                matches = [m for m in matches if m["status"] == "FINISHED"][::-1]
            else:
                matches = [m for m in matches if m["status"] in ("SCHEDULED", "TIMED")]
            rows = [match_line(m) for m in matches[:15]]
    except Exception as error:
        log.warning("Football data error: %s", error)
        return "Football data is unavailable right now. Please try again in a minute."
    body = "\n".join(html.escape(r) for r in rows) or "Nothing to show for this period."
    note = "\n\nScores may be delayed." if view == "scores" else ""
    return f"<b>{VIEWS[view]}: {LEAGUES[code]}</b>\n\n{body}{note}\n\nData: football-data.org"


def main_menu():
    def button(label, data):
        return InlineKeyboardButton(label, callback_data=data)

    return InlineKeyboardMarkup([
        [button("🏆 Top News", "n:news"), button("🔄 Transfers", "transfers")],
        [button(VIEWS["scores"], "v:scores"), button(VIEWS["results"], "v:results")],
        [button(VIEWS["fixtures"], "v:fixtures"), button(VIEWS["table"], "v:table")],
        [button("⚽ Football", "n:football"), button("🏀 Basketball", "n:basketball")],
        [button("🎾 Tennis", "n:tennis"), button("🏏 Cricket", "n:cricket")],
        [button("🏎 Formula 1", "n:f1")],
    ])


def league_menu(view):
    buttons = [InlineKeyboardButton(name, callback_data=f"l:{view}:{code}") for code, name in LEAGUES.items()]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("⬅️ Menu", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


async def send(update, text, markup=None):
    await update.effective_message.reply_text(
        text, parse_mode="HTML", reply_markup=markup or main_menu(), disable_web_page_preview=True
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send(update, "🏆 <b>Welcome to Sports News Bot</b> 🔥\n\nSports news, football scores, results, "
                       "fixtures, standings and transfer stories.\n\nChoose an option:")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send(update, "/news /football /basketball /tennis /cricket /f1\n/transfers /breaking\n"
                       "/scores /results /fixtures /table\n/team Arsenal\n/privacy")


async def news_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = update.effective_message.text.split()[0][1:].split("@")[0].lower()
    if key == "breaking":
        await send(update, await news_text("news", heading="🔥 Latest Updates"))
    else:
        await send(update, await news_text(key))


async def transfers_text():
    return await news_text("football", TRANSFER_WORDS, "🔄 Transfer Stories")


async def transfers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send(update, await transfers_text())


async def team(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = " ".join(context.args).strip()[:40]
    if not name:
        await send(update, "Type a team name, for example: /team Arsenal")
        return
    await send(update, await news_text("football", (name.lower(),), f"📰 {name} News"))


async def football_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    view = update.effective_message.text.split()[0][1:].split("@")[0].lower()
    await send(update, "Choose a league:", league_menu(view))


async def privacy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send(update, "🔒 <b>Privacy</b>\n\nThis bot does not save your messages or personal data. "
                       "It only uses your request to send a reply.")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    if parts[0] == "n":
        await send(update, await news_text(parts[1]))
    elif parts[0] == "transfers":
        await send(update, await transfers_text())
    elif parts[0] == "v":
        await send(update, "Choose a league:", league_menu(parts[1]))
    elif parts[0] == "l":
        await send(update, await football_text(parts[1], parts[2]))
    else:
        await send(update, "Choose an option:")


async def set_commands(app):
    await app.bot.set_my_commands([BotCommand(c, d) for c, d in [
        ("start", "Open the menu"), ("news", "Top sports news"), ("breaking", "Latest updates"),
        ("scores", "Today's football scores"), ("results", "Recent results"),
        ("fixtures", "Upcoming fixtures"), ("table", "League standings"),
        ("transfers", "Transfer stories"), ("team", "News about a team"),
        ("help", "All commands"), ("privacy", "Privacy information"),
    ]])


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(set_commands).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler([*FEEDS, "breaking"], news_command))
    app.add_handler(CommandHandler("transfers", transfers))
    app.add_handler(CommandHandler("team", team))
    app.add_handler(CommandHandler(list(VIEWS), football_command))
    app.add_handler(CommandHandler("privacy", privacy))
    app.add_handler(CallbackQueryHandler(on_button))
    app.run_polling()


if __name__ == "__main__":
    main()
