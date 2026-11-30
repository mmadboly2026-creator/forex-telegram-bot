#!/usr/bin/env python3
"""
Forex Factory -> Telegram Automated Arabic News Bot (100% Free Stack)
- Fetches live calendar results (Actual / Forecast / Previous) from Forex Factory
- Generates Arabic technical summary & market reading via Gemini API (free tier)
  with an automatic built-in Arabic fallback if Gemini API is unavailable
- Posts formatted messages to a Telegram channel and tracks sent events
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

# Optional imports (available in production / GitHub Actions)
try:
    from curl_cffi import requests as cf_requests
except ImportError:
    cf_requests = None

try:
    from google import genai
except ImportError:
    genai = None


# =========================
# Configuration (via Env Vars)
# =========================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

# Comma-separated impact levels to track: High, Medium, Low
TARGET_IMPACTS = {
    x.strip().lower()
    for x in os.getenv("TARGET_IMPACTS", "High").split(",")
    if x.strip()
}

# Comma-separated currencies to track (leave empty to track all)
TARGET_CURRENCIES = {
    x.strip().upper()
    for x in os.getenv("TARGET_CURRENCIES", "USD,EUR,GBP,JPY,CAD,AUD,CHF,NZD").split(",")
    if x.strip()
}

FOREX_FACTORY_URL = "https://www.forexfactory.com/calendar?day=today"
STATE_FILE = Path(__file__).parent / "sent_events.json"

CURRENCY_META = {
    "USD": {"country": "أمريكا", "flag": "🇺🇸", "name": "للدولار الأمريكي", "gold_inverse": True},
    "EUR": {"country": "منطقة اليورو", "flag": "🇪🇺", "name": "لليورو", "gold_inverse": False},
    "GBP": {"country": "بريطانيا", "flag": "🇬🇧", "name": "للجنيه الإسترليني", "gold_inverse": False},
    "JPY": {"country": "اليابان", "flag": "🇯🇵", "name": "للين الياباني", "gold_inverse": False},
    "CAD": {"country": "كندا", "flag": "🇨🇦", "name": "للدولار الكندي", "gold_inverse": False},
    "AUD": {"country": "أستراليا", "flag": "🇦🇺", "name": "للدولار الأسترالي", "gold_inverse": False},
    "NZD": {"country": "نيوزيلندا", "flag": "🇳🇿", "name": "للدولار النيوزيلندي", "gold_inverse": False},
    "CHF": {"country": "سويسرا", "flag": "🇨🇭", "name": "للفرنك السويسري", "gold_inverse": False},
    "CNY": {"country": "الصين", "flag": "🇨🇳", "name": "لليوان الصيني", "gold_inverse": False},
}


def load_sent_ids() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return set(data.get("sent_ids", []))
    except (json.JSONDecodeError, OSError):
        return set()


def save_sent_ids(sent_ids: set[str]) -> None:
    # Keep last 500 IDs to avoid unbounded file growth
    trimmed = sorted(sent_ids)[-500:]
    STATE_FILE.write_text(
        json.dumps({"sent_ids": trimmed}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def fetch_calendar_html(url: str = FOREX_FACTORY_URL) -> str:
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if cf_requests is not None:
        resp = cf_requests.get(url, impersonate="chrome", headers=headers, timeout=30)
        resp.raise_for_status()
        return resp.text

    resp = requests.get(
        url,
        headers={
            **headers,
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.text


def _extract_impact(row: Any) -> str:
    impact_cell = row.select_one("td.calendar__impact")
    if not impact_cell:
        return "low"
    span = impact_cell.find("span")
    if not span:
        return "low"
    classes = " ".join(span.get("class", [])).lower()
    title = (span.get("title") or "").lower()
    combined = f"{classes} {title}"
    if "high" in combined or "red" in combined:
        return "high"
    if "medium" in combined or "ora" in combined:
        return "medium"
    if "low" in combined or "yel" in combined:
        return "low"
    return "non-economic"


def _extract_sentiment(actual_cell: Any) -> str:
    """Detect Forex Factory's built-in green (better) / red (worse) color tag."""
    if not actual_cell:
        return "neutral"
    span = actual_cell.find("span")
    classes = " ".join((span.get("class", []) if span else []) + actual_cell.get("class", [])).lower()
    if "better" in classes:
        return "positive"
    if "worse" in classes:
        return "negative"
    return "neutral"


def parse_calendar_events(html: str) -> list[dict[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    events: list[dict[str, str]] = []
    current_date = ""

    for row in soup.select("tr.calendar__row"):
        date_cell = row.select_one("td.calendar__date")
        if date_cell and date_cell.get_text(strip=True):
            current_date = date_cell.get_text(" ", strip=True)

        event_id = row.get("data-event-id", "").strip()
        currency_cell = row.select_one("td.calendar__currency")
        title_cell = row.select_one("td.calendar__event")
        actual_cell = row.select_one("td.calendar__actual")
        forecast_cell = row.select_one("td.calendar__forecast")
        previous_cell = row.select_one("td.calendar__previous")

        if not (currency_cell and title_cell and actual_cell):
            continue

        currency = currency_cell.get_text(strip=True).upper()
        title = title_cell.get_text(" ", strip=True)
        actual = actual_cell.get_text(strip=True)
        forecast = forecast_cell.get_text(strip=True) if forecast_cell else ""
        previous = previous_cell.get_text(strip=True) if previous_cell else ""
        impact = _extract_impact(row)
        sentiment = _extract_sentiment(actual_cell)

        # Only process events that have an actual result published
        if not actual or not currency or not title:
            continue

        uid = event_id or f"{current_date}|{currency}|{title}|{actual}"
        events.append(
            {
                "id": uid,
                "date": current_date,
                "currency": currency,
                "impact": impact,
                "title": title,
                "actual": actual,
                "forecast": forecast or "—",
                "previous": previous or "—",
                "sentiment": sentiment,
            }
        )

    return events


def _parse_number(val: str) -> float | None:
    cleaned = re.sub(r"[^0-9.\-]", "", val or "")
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def build_fallback_message(event: dict[str, str]) -> str:
    """Clean Arabic formatter matching the exact user template without external AI."""
    cur = event["currency"]
    meta = CURRENCY_META.get(
        cur, {"country": cur, "flag": "🌐", "name": f"لعملة {cur}", "gold_inverse": False}
    )
    sentiment = event["sentiment"]

    if sentiment == "positive":
        result_line = f"إيجابي {meta['name']} 💵"
        if meta["gold_inverse"]:
            result_line += " وسلبي للذهب 🥇"
        summary = (
            f"سجل مؤشر {event['title']} قراءة فعلية عند {event['actual']} مقارنة بالتقديرات البالغة "
            f"{event['forecast']} والقراءة السابقة {event['previous']}، ما يعكس أداءً أفضل من المتوقع."
        )
        market_read = (
            f"قد تدعم هذه القراءة تحركات العملة ({cur}) خلال التداولات، "
            + ("مع احتمالية زيادة الضغوط على الذهب ومتابعة توقعات السياسة النقدية الأمريكية." if meta["gold_inverse"] else "مع متابعة ردة فعل السوق وتوقعات السياسة النقدية.")
        )
    elif sentiment == "negative":
        result_line = f"سلبي {meta['name']} 💵"
        if meta["gold_inverse"]:
            result_line += " وإيجابي للذهب 🥇"
        summary = (
            f"جاءت قراءة {event['title']} عند {event['actual']} دون التقديرات البالغة "
            f"{event['forecast']} ومقابل القراءة السابقة {event['previous']}، ما يشير إلى تباطؤ نسبي."
        )
        market_read = (
            f"قد تضغط هذه القراءة على العملة ({cur}) على المدى القصير، "
            + ("ما قد يمنح الذهب دعمًا إضافيًا مع تقييم السوق لتوقعات الفائدة الأمريكية." if meta["gold_inverse"] else "مع ترقب تفاعل الأسواق مع البيانات الاقتصادية المقبلة.")
        )
    else:
        result_line = f"محايد {meta['name']} 💵"
        if meta["gold_inverse"]:
            result_line += " ومحايد للذهب 🥇"
        summary = (
            f"صدرت قراءة {event['title']} عند {event['actual']} مقابل التقديرات البالغة "
            f"{event['forecast']} والقراءة السابقة {event['previous']}."
        )
        market_read = (
            f"يُتوقع أن يكون التأثير محدودًا ومتوازنًا على {cur} مع استمرار متابعة السوق للبيانات القادمة."
        )

    gold_tag = " #الذهب" if meta["gold_inverse"] else ""
    return (
        f"📊 {meta['country']} - {meta['flag']}\n"
        f"💵 {event['title']}\n"
        f"▪️ السابق: {event['previous']}\n"
        f"▪️ التقدير: {event['forecast']}\n"
        f"▫️ الحالي: {event['actual']}\n\n"
        f"⬅️ النتيجة: {result_line}\n\n"
        f"🔹 شرح مختصر: {summary}\n"
        f"🎯 قراءة السوق: {market_read}\n\n"
        f"#تداول #اسهم #سوق_الاسهم #تاسي #tasi #سوق_العملات #forex #{cur}{gold_tag}"
    )


def format_with_gemini(event: dict[str, str]) -> str:
    if not GEMINI_API_KEY or genai is None:
        return build_fallback_message(event)

    cur = event["currency"]
    meta = CURRENCY_META.get(
        cur, {"country": cur, "flag": "🌐", "name": f"لعملة {cur}", "gold_inverse": False}
    )
    sentiment_hint = {
        "positive": "إيجابي للعملة (أفضل من المتوقع حسب تصنيف Forex Factory)",
        "negative": "سلبي للعملة (أسوأ من المتوقع حسب تصنيف Forex Factory)",
        "neutral": "محايد أو مطابق للتوقعات",
    }.get(event["sentiment"], "محايد")

    prompt = f"""أنت محلل اقتصادي محترف لقناة تداول عربية على تليجرام.
صُغ الخبر الاقتصادي التالي باللغة العربية الفصحى السلسة بنفس القالب والإيموجيز بالضبط، دون إضافة أي مقدمات أو نص خارج القالب:

بيانات الخبر:
- الدولة: {meta['country']} {meta['flag']}
- العملة: {cur}
- اسم المؤشر بالإنجليزية: {event['title']}
- السابق: {event['previous']}
- التقدير: {event['forecast']}
- الحالي (الفعلي): {event['actual']}
- اتجاه التأثير وفق Forex Factory: {sentiment_hint}

القالب المطلوب حرفياً:
📊 {meta['country']} - {meta['flag']}
💵 [ترجمة عربية دقيقة لاسم المؤشر مع الاختصار إن وجد]
▪️ السابق: {event['previous']}
▪️ التقدير: {event['forecast']}
▫️ الحالي: {event['actual']}

⬅️ النتيجة: [حدد بدقة: إيجابي/إيجابي بقوة/سلبي/سلبي بقوة/محايد {meta['name']} 💵 {"واذكر التأثير العكسي على الذهب 🥇" if meta['gold_inverse'] else ""}]

🔹 شرح مختصر: [جملة إلى جملتين تقارن القراءة الحالية بالتقدير والسابق وتوضح معناها الاقتصادي بدقة]
🎯 قراءة السوق: [جملة واحدة مركزة حول التأثير المحتمل على العملة{" والذهب" if meta['gold_inverse'] else ""} وتوقعات السياسة النقدية]

#تداول #اسهم #سوق_الاسهم #تاسي #tasi #سوق_العملات #forex #{cur}{" #الذهب" if meta['gold_inverse'] else ""}
"""

    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
        )
        text = (response.text or "").strip()
        if text and "📊" in text and "⬅️" in text:
            return text
    except Exception as exc:
        print(f"[WARN] Gemini formatting failed, using fallback: {exc}", file=sys.stderr)

    return build_fallback_message(event)


def send_telegram_message(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHANNEL_ID:
        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHANNEL_ID environment variables."
        )
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(
        url,
        json={
            "chat_id": TELEGRAM_CHANNEL_ID,
            "text": text,
            "disable_web_page_preview": True,
        },
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram API error: {payload}")


def run(test_mode: bool = False) -> int:
    if test_mode:
        sample_event = {
            "id": "test-cb-consumer-confidence",
            "date": "Test",
            "currency": "USD",
            "impact": "high",
            "title": "CB Consumer Confidence",
            "actual": "103.3",
            "forecast": "92.4",
            "previous": "91.7",
            "sentiment": "positive",
        }
        msg = format_with_gemini(sample_event)
        print("=== TEST MESSAGE PREVIEW ===")
        print(msg)
        if TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID:
            send_telegram_message(msg)
            print("[OK] Test message sent to Telegram.")
        else:
            print("[INFO] Telegram secrets not set; skipped live send.")
        return 0

    sent_ids = load_sent_ids()
    html = fetch_calendar_html()
    events = parse_calendar_events(html)
    print(f"[INFO] Found {len(events)} released events today.")

    newly_sent = 0
    for event in events:
        if event["id"] in sent_ids:
            continue
        if TARGET_IMPACTS and event["impact"] not in TARGET_IMPACTS:
            continue
        if TARGET_CURRENCIES and event["currency"] not in TARGET_CURRENCIES:
            continue

        message = format_with_gemini(event)
        send_telegram_message(message)
        sent_ids.add(event["id"])
        newly_sent += 1
        print(f"[SENT] {event['currency']} - {event['title']} ({event['actual']})")

    if newly_sent > 0:
        save_sent_ids(sent_ids)
    print(f"[DONE] Sent {newly_sent} new event(s).")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Forex Factory to Telegram Bot")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Send a single sample message to verify formatting and Telegram setup.",
    )
    args = parser.parse_args()
    sys.exit(run(test_mode=args.test))
