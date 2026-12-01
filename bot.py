#!/usr/bin/env python3
"""
Forex Factory -> Telegram Automated Arabic News Bot (100% Free Stack)
- Fetches live calendar results (Actual / Forecast / Previous) from Forex Factory
- Computes exact numeric comparisons in Python BEFORE calling Gemini API
  (prevents direction contradictions like saying "above expectations" when actual < forecast)
- Generates balanced, professional Arabic financial analysis in Telegram HTML format
- Supports continuous polling loop (--loop-minutes / --interval) to cut delivery delay
"""

import argparse
import html as html_lib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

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

# Default: High and Medium impact news
TARGET_IMPACTS = {
    x.strip().lower()
    for x in os.getenv("TARGET_IMPACTS", "High,Medium").split(",")
    if x.strip()
}

# Default: Empty = ALL currencies
TARGET_CURRENCIES = {
    x.strip().upper()
    for x in os.getenv("TARGET_CURRENCIES", "").split(",")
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

KNOWN_INDICATORS_AR = {
    "cb consumer confidence": "مؤشر ثقة المستهلك (CB)",
    "non-farm employment change": "التغير في الوظائف غير الزراعية (NFP)",
    "adp non-farm employment change": "التغير في وظائف القطاع الخاص (ADP)",
    "unemployment rate": "معدل البطالة",
    "unemployment claims": "طلبات إعانة البطالة الأسبوعية",
    "average hourly earnings m/m": "متوسط الأجور في الساعة (شهرياً)",
    "cpi m/m": "مؤشر أسعار المستهلكين (CPI) - شهرياً",
    "cpi y/y": "مؤشر أسعار المستهلكين (CPI) - سنوياً",
    "cpi flash estimate y/y": "مؤشر أسعار المستهلكين (CPI) الأولي (سنوياً)",
    "core cpi flash estimate y/y": "مؤشر أسعار المستهلكين الأساسي (Core CPI) الأولي (سنوياً)",
    "core cpi m/m": "مؤشر أسعار المستهلكين الأساسي (Core CPI) - شهرياً",
    "core cpi y/y": "مؤشر أسعار المستهلكين الأساسي (Core CPI) - سنوياً",
    "ppi m/m": "مؤشر أسعار المنتجين (PPI) - شهرياً",
    "core ppi m/m": "مؤشر أسعار المنتجين الأساسي (Core PPI) - شهرياً",
    "core pce price index m/m": "مؤشر نفقات الاستهلاك الشخصي الأساسي (Core PCE) - شهرياً",
    "gdp q/q": "الناتج المحلي الإجمالي (GDP) - ربع سنوي",
    "gdp m/m": "الناتج المحلي الإجمالي (GDP) - شهرياً",
    "ism manufacturing pmi": "مؤشر مديري المشتريات الصناعي (ISM)",
    "ism services pmi": "مؤشر مديري المشتريات الخدمي (ISM)",
    "retail sales m/m": "مبيعات التجزئة (شهرياً)",
    "core retail sales m/m": "مبيعات التجزئة الأساسية (شهرياً)",
    "jolts job openings": "فرص العمل (JOLTS)",
    "prelim uom consumer sentiment": "مؤشر ثقة المستهلك من جامعة ميشيغان (UoM)",
    "crude oil inventories": "مخزونات النفط الخام الأمريكية",
    "federal funds rate": "قرار سعر الفائدة الفيدرالي",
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
    trimmed = sorted(sent_ids)[-500:]
    STATE_FILE.write_text(
        json.dumps({"sent_ids": trimmed}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def fetch_calendar_html(url: str = FOREX_FACTORY_URL) -> str:
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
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
    if not actual_cell:
        return "neutral"
    span = actual_cell.find("span")
    classes = " ".join(
        (span.get("class", []) if span else []) + actual_cell.get("class", [])
    ).lower()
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


def parse_numeric_value(raw: str) -> float | None:
    """Convert strings like '3.7%', '-1.6%', '92K', '1.52B', '7.49M' to float."""
    if not raw or raw.strip() in {"—", "-", ""}:
        return None
    s = raw.strip().replace(",", "").replace("%", "")
    mult = 1.0
    if s.endswith(("K", "k")):
        mult, s = 1e3, s[:-1]
    elif s.endswith(("M", "m")):
        mult, s = 1e6, s[:-1]
    elif s.endswith(("B", "b")):
        mult, s = 1e9, s[:-1]
    elif s.endswith(("T", "t")):
        mult, s = 1e12, s[:-1]
    match = re.search(r"-?\d+(?:\.\d+)?", s)
    if not match:
        return None
    try:
        return float(match.group(0)) * mult
    except ValueError:
        return None


def analyze_numeric_relation(event: dict[str, str]) -> dict[str, str]:
    """Deterministically compute Actual vs Forecast and Actual vs Previous."""
    a = parse_numeric_value(event["actual"])
    f = parse_numeric_value(event["forecast"])
    p = parse_numeric_value(event["previous"])

    vs_forecast_code = "unknown"
    vs_forecast_ar = "لا يوجد تقدير رقمي متاح للمقارنة"
    if a is not None and f is not None:
        if a > f:
            vs_forecast_code = "above"
            vs_forecast_ar = f"أعلى من التقدير ({event['actual']} > {event['forecast']}) — استخدم: أعلى من التوقعات / متجاوزة التوقعات"
        elif a < f:
            vs_forecast_code = "below"
            vs_forecast_ar = f"أقل من التقدير ({event['actual']} < {event['forecast']}) — استخدم: دون التوقعات / أقل من التوقعات (وممنوع قول متجاوزة التوقعات)"
        else:
            vs_forecast_code = "equal"
            vs_forecast_ar = f"مطابقة للتقدير ({event['actual']} = {event['forecast']}) — استخدم: مطابقة للتوقعات"

    vs_previous_code = "unknown"
    vs_previous_ar = "لا توجد قراءة سابقة متاحة للمقارنة"
    if a is not None and p is not None:
        if a > p:
            vs_previous_code = "above"
            vs_previous_ar = f"أعلى من القراءة السابقة ({event['actual']} > {event['previous']})"
        elif a < p:
            vs_previous_code = "below"
            vs_previous_ar = f"أقل من القراءة السابقة ({event['actual']} < {event['previous']})"
        else:
            vs_previous_code = "equal"
            vs_previous_ar = f"مستقرة عند نفس القراءة السابقة ({event['actual']} = {event['previous']})"

    return {
        "vs_forecast_code": vs_forecast_code,
        "vs_forecast_ar": vs_forecast_ar,
        "vs_previous_code": vs_previous_code,
        "vs_previous_ar": vs_previous_ar,
    }


def has_direction_contradiction(text: str, vs_forecast_code: str) -> bool:
    """Catch LLM hallucinations that contradict the real numeric comparison."""
    above_phrases = ("متجاوزة التوقعات", "متجاوزاً التوقعات", "أعلى من التوقعات", "أعلى من التقديرات", "فاقت التوقعات")
    below_phrases = ("دون التوقعات", "أقل من التوقعات", "أقل من التقديرات", "دون التقديرات")

    if vs_forecast_code == "below" and any(p in text for p in above_phrases):
        return True
    if vs_forecast_code == "above" and any(p in text for p in below_phrases):
        return True
    return False


def build_fallback_message(event: dict[str, str]) -> str:
    cur = event["currency"]
    meta = CURRENCY_META.get(
        cur, {"country": cur, "flag": "🌐", "name": f"لعملة {cur}", "gold_inverse": False}
    )
    ar_title = KNOWN_INDICATORS_AR.get(event["title"].strip().lower(), event["title"])
    rel = analyze_numeric_relation(event)
    sentiment = event["sentiment"]

    if rel["vs_forecast_code"] == "above":
        comp_phrase = "أعلى من التوقعات"
    elif rel["vs_forecast_code"] == "below":
        comp_phrase = "دون التوقعات"
    elif rel["vs_forecast_code"] == "equal":
        comp_phrase = "مطابقة للتوقعات"
    else:
        comp_phrase = "وفق البيانات الصادرة"

    if sentiment == "positive":
        result_line = f"إيجابي مبدئياً {meta['name']} {meta['flag']}"
        if meta["gold_inverse"]:
            result_line = f"إيجابي مبدئياً {meta['name']} 💵 وسلبي للذهب 🥇"
        market_read = (
            f"قد تدعم هذه القراءة تحركات {cur} على المدى القصير، "
            + (
                "وتزيد الضغوط على الذهب، مع بقاء الاتجاه مرتبطاً بتوقعات الفائدة وتصريحات الفيدرالي."
                if meta["gold_inverse"]
                else "مع بقاء الاتجاه مرتبطاً بتوقعات أسعار الفائدة وتصريحات مسؤولي البنك المركزي."
            )
        )
    elif sentiment == "negative":
        result_line = f"سلبي مبدئياً {meta['name']} {meta['flag']}"
        if meta["gold_inverse"]:
            result_line = f"سلبي مبدئياً {meta['name']} 💵 وإيجابي للذهب 🥇"
        market_read = (
            f"قد يحد هذا الأداء من جاذبية {cur} ويدعم الضغوط البيعية عليه، "
            + (
                "ما قد يمنح الذهب دعماً إضافياً، مع متابعة توقعات أسعار الفائدة وتصريحات الفيدرالي."
                if meta["gold_inverse"]
                else "مع بقاء اتجاه العملة مرتبطاً بتوقعات أسعار الفائدة وتصريحات مسؤولي البنك المركزي."
            )
        )
    else:
        result_line = f"محايد {meta['name']} {meta['flag']}"
        if meta["gold_inverse"]:
            result_line = f"محايد {meta['name']} 💵 ومحايد للذهب 🥇"
        market_read = (
            f"يُتوقع أن يكون التأثير محدوداً ومتوازناً على {cur} مع استمرار متابعة البيانات المقبلة."
        )

    summary = (
        f"جاءت القراءة الفعلية لمؤشر {ar_title} {comp_phrase}، مسجلة {event['actual']} "
        f"مقارنة بـ {event['forecast']} متوقعة و{event['previous']} في القراءة السابقة."
    )

    gold_tag = " #الذهب" if meta["gold_inverse"] else ""
    return (
        f"📊 {meta['country']} - {meta['flag']}\n\n"
        f"💵 {html_lib.escape(ar_title)}\n\n"
        f"▪️ السابق: {html_lib.escape(event['previous'])}\n"
        f"▪️ التقدير: {html_lib.escape(event['forecast'])}\n"
        f"▫️ الفعلي: {html_lib.escape(event['actual'])}\n\n"
        f"⬅️ النتيجة: {result_line}\n\n"
        f"🔹 <b>شرح مختصر:</b> {html_lib.escape(summary)}\n\n"
        f"🎯 <b>قراءة السوق:</b> {html_lib.escape(market_read)}\n\n"
        f"#تداول #اسهم #سوق_الاسهم #تاسي #tasi #سوق_العملات #forex #{cur}{gold_tag}"
    )


def format_with_gemini(event: dict[str, str]) -> str:
    if not GEMINI_API_KEY or genai is None:
        return build_fallback_message(event)

    cur = event["currency"]
    meta = CURRENCY_META.get(
        cur, {"country": cur, "flag": "🌐", "name": f"لعملة {cur}", "gold_inverse": False}
    )
    rel = analyze_numeric_relation(event)
    sentiment_hint = {
        "positive": "إيجابي للعملة (أفضل من المتوقع حسب تصنيف Forex Factory)",
        "negative": "سلبي للعملة (أسوأ من المتوقع حسب تصنيف Forex Factory)",
        "neutral": "محايد أو مطابق للتوقعات",
    }.get(event["sentiment"], "محايد")

    if meta["gold_inverse"]:
        result_guide = f"إيجابي مبدئياً/إيجابي بقوة/سلبي مبدئياً/سلبي بقوة/محايد {meta['name']} 💵 وسلبي/وإيجابي للذهب 🥇"
    else:
        result_guide = f"إيجابي مبدئياً/إيجابي بقوة/سلبي مبدئياً/سلبي بقوة/محايد {meta['name']} {meta['flag']} (ولا تذكر الذهب)"

    gold_tag = " #الذهب" if meta["gold_inverse"] else ""

    prompt = f"""أنت محلل اقتصادي ومترجم مالي محترف متخصص في أسواق الفوركس والأسهم والسلع (بأسلوب منصات التحليل المالي العربية مثل Investing وبلومبرغ الشرق).
صُغ الخبر الاقتصادي التالي باللغة العربية الاحترافية المتزنة بنفس القالب والإيموجيز بالضبط، دون إضافة أي مقدمات أو نص خارج القالب.

حقائق رقمية محسوبة مسبقاً (التزم بها حرفياً ولا تعكسها أبداً):
- المقارنة بالتقدير: {rel['vs_forecast_ar']}
- المقارنة بالقراءة السابقة: {rel['vs_previous_ar']}
- اتجاه التأثير على العملة وفق Forex Factory: {sentiment_hint}

قواعد إلزامية للترجمة والتحليل:
1. يُمنع الترجمة الحرفية للاختصارات؛ استخدم المصطلح المالي المتداول فقط مع الاختصار بين قوسين:
   - CB Consumer Confidence -> مؤشر ثقة المستهلك (CB)
   - CPI Flash Estimate y/y -> مؤشر أسعار المستهلكين (CPI) الأولي (سنوياً)
   - Non-Farm Employment Change -> التغير في الوظائف غير الزراعية (NFP)
   - ADP Non-Farm Employment Change -> التغير في وظائف القطاع الخاص (ADP)
   - ISM Manufacturing/Services PMI -> مؤشر مديري المشتريات الصناعي/الخدمي (ISM)
   - GDP -> الناتج المحلي الإجمالي (GDP) | JOLTS -> فرص العمل (JOLTS) | UoM -> جامعة ميشيغان (UoM)
   - m/m -> (شهرياً) | q/q -> (ربع سنوي) | y/y -> (سنوياً)
2. لا تكرر اسم المؤشر بالإنجليزية بالكامل بجانب الاسم العربي.
3. التزم بنبرة تحليلية متزنة غير جازمة في "قراءة السوق" (استخدم عبارات مثل "قد يقلل / قد يدعم / مع بقاء اتجاه العملة مرتبطاً بتوقعات أسعار الفائدة وتصريحات مسؤولي البنك المركزي") ولا تخترع أسباباً غير موجودة مثل "التعثر الاقتصادي".
4. استخدم وسم <b>...</b> فقط للعنوانين <b>شرح مختصر:</b> و <b>قراءة السوق:</b>، ولا تستخدم نجوم ** إطلاقاً.

بيانات الخبر:
- الدولة: {meta['country']} {meta['flag']}
- العملة: {cur}
- اسم المؤشر: {event['title']}
- السابق: {event['previous']}
- التقدير: {event['forecast']}
- الفعلي: {event['actual']}

القالب المطلوب حرفياً:
📊 {meta['country']} - {meta['flag']}

💵 [اسم المؤشر بالترجمة المالية الاحترافية]

▪️ السابق: {event['previous']}
▪️ التقدير: {event['forecast']}
▫️ الفعلي: {event['actual']}

⬅️ النتيجة: [{result_guide}]

🔹 <b>شرح مختصر:</b> [جملة دقيقة تذكر بوضوح الأرقام الفعلية مقابل التقدير والسابق وفق الحقائق الرقمية أعلاه وتوضح الدلالة الاقتصادية]

🎯 <b>قراءة السوق:</b> [جملتان متزنتان حول التأثير المحتمل على العملة والسياسة النقدية مع الإشارة إلى ارتباط الاتجاه بتوقعات الفائدة وتصريحات البنك المركزي]

#تداول #اسهم #سوق_الاسهم #تاسي #tasi #سوق_العملات #forex #{cur}{gold_tag}
"""

    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
        )
        text = (response.text or "").strip()
        # Strip accidental markdown bold if model outputs **
        text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
        if text and "📊" in text and "⬅️" in text:
            if has_direction_contradiction(text, rel["vs_forecast_code"]):
                print(
                    "[WARN] Detected direction contradiction in Gemini output; using safe deterministic fallback.",
                    file=sys.stderr,
                )
                return build_fallback_message(event)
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
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=20,
    )
    if not resp.ok:
        raise RuntimeError(f"Telegram API error ({resp.status_code}): {resp.text}")
    payload = resp.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram API error: {payload}")


def check_once(sent_ids: set[str]) -> int:
    html_text = fetch_calendar_html()
    events = parse_calendar_events(html_text)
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

    return newly_sent


def run(test_mode: bool = False, loop_minutes: float = 0.0, interval_sec: int = 45) -> int:
    if test_mode:
        sample_event = {
            "id": "test-eur-cpi-flash",
            "date": "Test",
            "currency": "EUR",
            "impact": "high",
            "title": "CPI Flash Estimate y/y",
            "actual": "3.7%",
            "forecast": "3.8%",
            "previous": "4.0%",
            "sentiment": "negative",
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
    total_sent = 0
    deadline = time.monotonic() + max(0.0, loop_minutes * 60.0)
    iteration = 0

    while True:
        iteration += 1
        try:
            sent_now = check_once(sent_ids)
            if sent_now > 0:
                save_sent_ids(sent_ids)
                total_sent += sent_now
        except Exception as exc:
            print(f"[WARN] Check #{iteration} failed: {exc}", file=sys.stderr)

        remaining = deadline - time.monotonic()
        if loop_minutes <= 0 or remaining <= 5:
            break
        sleep_time = min(interval_sec, remaining)
        print(f"[WAIT] Sleeping {int(sleep_time)}s before next check...")
        time.sleep(sleep_time)

    print(f"[DONE] Total sent this run: {total_sent}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Forex Factory to Telegram Bot")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Send a single sample message to verify formatting and Telegram setup.",
    )
    parser.add_argument(
        "--loop-minutes",
        type=float,
        default=0.0,
        help="Continuously poll for N minutes (e.g. 4.5) to reduce news latency.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=45,
        help="Seconds between checks when --loop-minutes > 0 (default: 45).",
    )
    args = parser.parse_args()
    sys.exit(
        run(
            test_mode=args.test,
            loop_minutes=args.loop_minutes,
            interval_sec=args.interval,
        )
    )
