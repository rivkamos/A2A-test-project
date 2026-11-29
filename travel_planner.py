# =========================
# CONFIG
# =========================
"""
סוכן מתכנן הנסיעות (Client Agent) + שרת הקליינט.

זה הסוכן היחיד שמדבר עם הלקוח. הוא:
  1. מוצא את הסוכנים האחרים לפי הכרטיסים שלהם (Agent Discovery)
  2. מבין מה הלקוח רוצה (LLM, או מצב בלי מפתח עם כללים פשוטים)
  3. שולח משימות לסוכן הטיסות ולסוכן המלונות ב-A2A
  4. כשסוכן הטיסות שואל שאלה (INPUT_REQUIRED) הוא מחליט: לענות בעצמו לפי ההעדפות, או לשאול את הלקוח
  5. מדווח לדפדפן על כל הודעת A2A, כדי שנראה בכיתה מה עובר על החוט

הרצה:  python travel_planner.py   ואז לפתוח http://127.0.0.1:8000
"""
import asyncio
import json
import os
import re
import uuid
from datetime import date, timedelta
from pathlib import Path

import httpx
import uvicorn
from dotenv import load_dotenv
from google.protobuf.json_format import MessageToDict
from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.helpers import get_data_parts, get_text_parts, new_data_part, new_message, new_text_part
from a2a.types import AgentCard, CancelTaskRequest, Role, SendMessageRequest, TaskState

load_dotenv()

HOST: str = "127.0.0.1"
PORT: int = int(os.getenv("PLANNER_PORT", "8000"))
MODEL_NAME: str = os.getenv("OPENAI_MODEL", "gpt-6-luna")
USE_LLM: bool = bool(os.getenv("OPENAI_API_KEY")) and os.getenv("PLANNER_MODE", "llm") != "rules"
MAX_AUTO_ROUNDS: int = 6
WEB_DIR: Path = Path(__file__).parent / "web"

# Discovery בשיטת Direct config: רק כתובות. מה כל סוכן יודע לעשות לומדים מהכרטיס שלו.
AGENT_URLS: list[str] = [
    url.strip()
    for url in os.getenv("AGENT_URLS", "http://127.0.0.1:9101,http://127.0.0.1:9102").split(",")
    if url.strip()
]

# הידע של המתכנן: איך לקוחות קוראים ליעדים
CITIES: dict[str, tuple[str, list[str]]] = {
    "FCO": ("רומא", ["רומא", "רומה", "rome"]),
    "ATH": ("אתונה", ["אתונה", "athens", "יוון"]),
    "LCA": ("לרנקה", ["לרנקה", "קפריסין", "larnaca"]),
    "MXP": ("מילאנו", ["מילאנו", "milan"]),
    "CDG": ("פריז", ["פריז", "paris"]),
    "LHR": ("לונדון", ["לונדון", "london"]),
    "BCN": ("ברצלונה", ["ברצלונה", "barcelona"]),
    "MAD": ("מדריד", ["מדריד", "madrid"]),
    "BER": ("ברלין", ["ברלין", "berlin"]),
    "PRG": ("פראג", ["פראג", "prague"]),
    "BUD": ("בודפשט", ["בודפשט", "budapest"]),
    "VIE": ("וינה", ["וינה", "vienna"]),
    "AMS": ("אמסטרדם", ["אמסטרדם", "amsterdam"]),
    "LIS": ("ליסבון", ["ליסבון", "lisbon", "פורטוגל"]),
    "TBS": ("טביליסי", ["טביליסי", "גאורגיה", "tbilisi"]),
    "DXB": ("דובאי", ["דובאי", "dubai"]),
    "JFK": ("ניו יורק", ["ניו יורק", "ניויורק", "new york", "nyc"]),
    "BKK": ("בנגקוק", ["בנגקוק", "תאילנד", "bangkok"]),
}
# העדפות מלון: המפתח הוא החוזה מול סוכן המלונות, והמילים הן איך לקוחות מבטאים אותן
HOTEL_PREFS: dict[str, list[str]] = {
    "kosher": ["כשר", "הכשר", "כשרות", "ליהודים", "kosher"],
    "near_synagogue": ["בית כנסת", "בית הכנסת", "ליהודים", "קהילה יהודית", "synagogue"],
    "shabbat_friendly": ["שבת", "שומרי שבת", "מעלית שבת", "מפתח מכני"],
    "breakfast": ["ארוחת בוקר", "breakfast"],
    "pool": ["בריכה", "pool"],
    "family": ["משפחה", "ילדים", "family"],
    "parking": ["חניה", "חנייה", "parking"],
    "center": ["מרכז", "במרכז", "center"],
}
MONTHS: list[str] = ["ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני", "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"]


# =========================
# PROMPTS
# =========================
NLU_PROMPT: str = """
תפקידך: רכיב הבנת שפה של סוכן נסיעות. את לא עונה ללקוח, רק מחלצת כוונה ושדות.
היום: {today}. העיר שממנה יוצאים תמיד TLV.
מצב השיחה הנוכחי (JSON): {state}
שאלה פתוחה שממתינה לתשובת הלקוח: {pending}

החזירי JSON בלבד, בלי טקסט נוסף, במבנה:
{{
  "intent": "search" | "update" | "answer" | "select" | "hotel" | "reset" | "other",
  "destination": קוד IATA של היעד או null (אפשריים: {cities}),
  "depart_date": "YYYY-MM-DD" או null,
  "return_date": "YYYY-MM-DD" או null,
  "passengers": מספר או null,
  "max_price": תקציב כולל לטיסות בדולרים או null,
  "allow_layovers": true/false/null,
  "flex": true/false/null (האם הלקוח גמיש בתאריכים),
  "answer": "yes" | "no" | null (תשובה לשאלה הפתוחה),
  "select_index": מספר ההצעה שהלקוח בחר (מתחיל מ-1) או null,
  "hotel_preferences": רשימה של העדפות למלון מתוך: {hotel_prefs}. רשימה ריקה אם לא הוזכרו,
  "reply": משפט קצר ללקוח רק אם intent הוא other
}}
כללים: שדה שהלקוח לא הזכיר = null. "update" = שינוי פרט בחיפוש קיים (למשל תקציב).
כל בקשה שקשורה למלון, לינה או העדפות למלון (למשל "מלון כשר", "רציתי מלונות שמתאימים לשומרי שבת") = intent "hotel".
הודעת הלקוח: {text}
"""


# =========================
# HELPERS
# =========================
def short(value: str) -> str:
    return value[:8] if value else "-"


def state_name(state: int) -> str:
    return TaskState.Name(state)


def city_name(code: str | None) -> str:
    return CITIES.get(code or "", (code or "?", []))[0]


def fmt_date(day: str | None) -> str:
    return f"{day[8:10]}/{day[5:7]}" if day else "?"


def next_date(month: int, day: int) -> date:
    today = date.today()
    candidate = date(today.year, month, min(day, 28) if month == 2 else min(day, 30 if month in (4, 6, 9, 11) else 31))
    return candidate if candidate > today else candidate.replace(year=today.year + 1)


def clean(value):
    """ב-DataPart כל מספר חוזר כ-float. מחזירים מספרים שלמים ל-int."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


WORD_NUMBERS: dict[str, int] = {
    "יומיים": 2, "שלושה": 3, "שלוש": 3, "ארבעה": 4, "ארבע": 4, "חמישה": 5, "חמש": 5,
    "שישה": 6, "שש": 6, "שבעה": 7, "שבע": 7, "שמונה": 8, "תשעה": 9, "עשרה": 10, "עשר": 10,
}


def rules_understand(text: str, pending: dict | None) -> dict:
    """מצב בלי מפתח: כללים פשוטים. מספיק להדגמה, ומראה למה LLM עדיף."""
    t = text.strip().lower()
    out: dict = {"intent": "other"}

    for code, (_, aliases) in CITIES.items():
        if any(alias in t for alias in aliases):
            out["destination"] = code
            out["intent"] = "search"

    dates = re.findall(r"(?<![\d$])(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?", t)
    found: list[date] = []
    for d, m, _ in dates:
        if 1 <= int(m) <= 12 and 1 <= int(d) <= 31:
            found.append(next_date(int(m), int(d)))
    if not found:
        for i, month in enumerate(MONTHS):
            if month in t:
                day = 25 if "סוף" in t else 5 if "תחילת" in t else 15
                found.append(next_date(i + 1, day))
    if found:
        out["depart_date"] = found[0].isoformat()
        if len(found) > 1:
            out["return_date"] = found[1].isoformat()
    nights = re.search(r"(\d{1,2}|" + "|".join(WORD_NUMBERS) + r")\s*(ימים|לילות)", t)
    if nights:
        raw = nights.group(1)
        nights_count = int(raw) if raw.isdigit() else WORD_NUMBERS[raw]
    elif "יומיים" in t:
        nights_count = 2
    elif "שבועיים" in t:
        nights_count = 14
    elif "שבוע" in t:
        nights_count = 7
    else:
        nights_count = None
    if nights_count and found:
        out["return_date"] = (found[0] + timedelta(days=nights_count)).isoformat()

    money = re.search(r"(\d{2,5})\s*(\$|דולר|usd)|\$\s*(\d{2,5})|(?:עד|תקציב(?: של)?|ב-?)\s*(\d{3,5})(?![./\d])", t)
    if money:
        out["max_price"] = int(next(g for g in money.groups() if g and g.isdigit()))
        if out["intent"] == "other":
            out["intent"] = "update"

    pax = re.search(r"(\d)\s*(נוסעים|אנשים|מבוגרים|כרטיסים)", t)
    if pax:
        out["passengers"] = int(pax.group(1))
    elif "לשניים" in t or "זוג" in t:
        out["passengers"] = 2

    if re.search(r"רק ישיר|בלי עציר|ישירה בלבד|ללא עציר", t):
        out["allow_layovers"] = False
    elif re.search(r"עציר\S* (זה )?(בסדר|מקובל|אפשרי)|לא אכפת|עם עציר|מוכנ\S* ל?עציר", t):
        out["allow_layovers"] = True
    if re.search(r"לא גמיש|תאריכים קבועים", t):
        out["flex"] = False
    elif "גמיש" in t:
        out["flex"] = True

    if re.match(r"^(כן|בסדר|מאשר|מאשרת|יאללה|סגור|אוקיי|ok|yes|בטח|מעולה)", t):
        out["answer"] = "yes"
    elif re.match(r"^(לא|ממש לא|עדיף שלא|no)\b", t):
        out["answer"] = "no"
    if out.get("answer") and pending and out["intent"] in ("other", "update"):
        out["intent"] = "answer"

    pick = re.search(r"(אפשרות|הצעה|טיסה|מספר)\s*(מספר\s*)?(\d)", t)
    if pick and re.search(r"הזמ|בוחר|רוצה|אפשרות|הצעה", t):
        out["intent"] = "select"
        out["select_index"] = int(pick.group(3))
    prefs = [key for key, words in HOTEL_PREFS.items() if any(w in t for w in words)]
    if prefs:
        out["hotel_preferences"] = prefs
    if "מלון" in t or "לינה" in t or (prefs and out["intent"] == "other"):
        out["intent"] = "hotel"
    if "מחדש" in t or "איפוס" in t:
        out["intent"] = "reset"
    if out["intent"] == "other" and any(k in out for k in ("allow_layovers", "flex", "passengers", "depart_date")):
        out["intent"] = "update"
    return out


async def llm_understand(text: str, session: "Session") -> dict:
    from openai import AsyncOpenAI

    prompt = NLU_PROMPT.format(
        today=date.today().isoformat(),
        state=json.dumps(session.trip, ensure_ascii=False),
        pending=json.dumps(session.pending_question or None, ensure_ascii=False),
        cities=", ".join(f"{c}={n}" for c, (n, _) in CITIES.items()),
        hotel_prefs=", ".join(f"{k} ({', '.join(words[:2])})" for k, words in HOTEL_PREFS.items()),
        text=text,
    )
    response = await AsyncOpenAI().responses.create(model=MODEL_NAME, input=prompt)
    raw = response.output_text.strip().strip("`")
    raw = raw[raw.find("{") : raw.rfind("}") + 1]
    return json.loads(raw)


# =========================
# A2A LAYER
# =========================
class Directory:
    """הסוכנים שמצאנו. בוחרים סוכן לפי skill, לא לפי שם או כתובת."""

    def __init__(self) -> None:
        self.cards: list[AgentCard] = []

    async def discover(self) -> list[AgentCard]:
        cards = []
        async with httpx.AsyncClient(timeout=5) as http:
            for url in AGENT_URLS:
                try:
                    cards.append(await A2ACardResolver(httpx_client=http, base_url=url).get_agent_card())
                except Exception as error:  # noqa: BLE001
                    print(f"[planner] agent at {url} not reachable: {error}")
        self.cards = cards
        return cards

    def find(self, skill_id: str) -> AgentCard | None:
        for card in self.cards:
            if any(skill.id == skill_id for skill in card.skills):
                return card
        return None


DIRECTORY = Directory()


# =========================
# SESSION (שיחה אחת עם לקוח)
# =========================
class Session:
    def __init__(self, sid: str) -> None:
        self.sid = sid
        self.queues: list[asyncio.Queue] = []
        self.history: list[dict] = []
        self.lock = asyncio.Lock()
        self.reset()

    def reset(self) -> None:
        # contextId אחד לכל השיחה: כל המשימות של הלקוח הזה מקובצות יחד
        self.context_id: str = str(uuid.uuid4())
        self.trip: dict = {
            "origin": "TLV",
            "destination": None,
            "depart_date": None,
            "return_date": None,
            "passengers": 1,
            "max_price": None,
        }
        # העדפות שהלקוח כבר אמר. מהן המתכנן יודע לענות לבד לסוכן הטיסות.
        self.prefs: dict = {"allow_layovers": None, "flex": None, "auto_stretch_pct": 0}
        self.flight_task: dict | None = None  # {id, state, question}
        self.pending_question: dict | None = None  # שאלה של סוכן הטיסות שממתינה ללקוח
        self.offers: list[dict] = []
        self.booking_offer: dict | None = None
        self.hotel_prefs: list[str] = []

    # ---------- אירועים לדפדפן ----------
    async def emit(self, kind: str, **payload) -> None:
        event = {"type": kind, **payload}
        self.history.append(event)
        for queue in self.queues:
            await queue.put(event)

    async def say(self, text: str, chips: list[dict] | None = None, by: str = "planner") -> None:
        await self.emit("chat", role=by, text=text, chips=chips or [])

    async def decide(self, text: str, auto: bool) -> None:
        """החלטה של המתכנן, כדי שהסטודנטיות יראו את שיקול הדעת."""
        await self.emit("decision", text=text, auto=auto)

    async def snapshot(self) -> None:
        await self.emit(
            "state",
            trip=self.trip,
            prefs=self.prefs,
            context_id=self.context_id,
            flight_task=self.flight_task,
            pending=self.pending_question,
        )

    # ---------- שליחת הודעת A2A עם תיעוד ----------
    async def send_a2a(self, card: AgentCard, parts: list, task_id: str | None = None):
        message = new_message(parts, context_id=self.context_id, task_id=task_id, role=Role.ROLE_USER)
        request = SendMessageRequest(message=message)
        await self.emit(
            "a2a",
            direction="out",
            agent=card.name,
            method="SendStreamingMessage",
            task_id=task_id,
            context_id=self.context_id,
            summary=" | ".join(get_text_parts(parts)) or "DataPart",
            raw={"jsonrpc": "2.0", "method": "SendStreamingMessage", "params": MessageToDict(request)},
        )
        client = await create_client(agent=card, client_config=ClientConfig(streaming=True))
        try:
            async for chunk in client.send_message(request):
                kind = chunk.WhichOneof("payload")
                raw = MessageToDict(chunk)
                info: dict = {"kind": kind}
                if kind == "task":
                    info.update(task_id=chunk.task.id, state=state_name(chunk.task.status.state))
                elif kind == "status_update":
                    status = chunk.status_update.status
                    info.update(
                        task_id=chunk.status_update.task_id,
                        state=state_name(status.state),
                        text=" ".join(get_text_parts(status.message.parts)) if status.HasField("message") else "",
                        data=clean(next(iter(get_data_parts(status.message.parts)), None)) if status.HasField("message") else None,
                    )
                elif kind == "artifact_update":
                    artifact = chunk.artifact_update.artifact
                    info.update(
                        task_id=chunk.artifact_update.task_id,
                        artifact=artifact.name,
                        text=" ".join(get_text_parts(artifact.parts)),
                        data=clean(next(iter(get_data_parts(artifact.parts)), None)),
                    )
                await self.emit(
                    "a2a",
                    direction="in",
                    agent=card.name,
                    method=kind,
                    task_id=info.get("task_id"),
                    state=info.get("state"),
                    summary=info.get("text") or info.get("artifact") or info.get("state") or kind,
                    raw=raw,
                )
                yield info
        finally:
            await client.close()


    async def cancel_a2a(self, card: AgentCard, task_id: str) -> str:
        """CancelTask: הלקוח שינה כיוון, אז לא משאירים משימה תלויה אצל הסוכן השני."""
        request = CancelTaskRequest(id=task_id)
        await self.emit(
            "a2a",
            direction="out",
            agent=card.name,
            method="CancelTask",
            task_id=task_id,
            context_id=self.context_id,
            summary="ביטול המשימה הקודמת",
            raw={"jsonrpc": "2.0", "method": "CancelTask", "params": MessageToDict(request)},
        )
        client = await create_client(agent=card, client_config=ClientConfig(streaming=False))
        try:
            task = await client.cancel_task(request)
            state = state_name(task.status.state)
            await self.emit("a2a", direction="in", agent=card.name, method="task", task_id=task_id, state=state, summary=state, raw=MessageToDict(task))
            return state
        finally:
            await client.close()


SESSIONS: dict[str, Session] = {}


def get_session(sid: str) -> Session:
    if sid not in SESSIONS:
        SESSIONS[sid] = Session(sid)
    return SESSIONS[sid]


# =========================
# PLANNER LOGIC
# =========================
class Planner:
    """המוח של סוכן המתכנן: מה עושים עם כל הודעה של הלקוח ועם כל תשובה של סוכן אחר."""

    def __init__(self, session: Session) -> None:
        self.s = session

    # ---------- הודעה מהלקוח ----------
    async def on_customer(self, text: str, patch: dict | None) -> None:
        s = self.s
        if text:
            await s.say(text, by="customer")
        if patch is not None:
            nlu = patch
        else:
            try:
                nlu = await llm_understand(text, s) if USE_LLM else rules_understand(text, s.pending_question)
            except Exception as error:  # noqa: BLE001
                print(f"[planner] LLM failed, using rules: {error}")
                nlu = rules_understand(text, s.pending_question)
        await s.emit("nlu", mode="llm" if (USE_LLM and patch is None) else ("ui" if patch is not None else "rules"), result=nlu)

        intent = nlu.get("intent", "other")
        if intent == "reset":
            s.reset()
            await s.snapshot()
            await s.emit("offers", offers=[], note="")
            await s.say("התחלנו מחדש. לאן טסים?")
            return

        budget_before = s.trip.get("max_price")
        trip_before = dict(s.trip)
        self.apply(nlu)
        await s.snapshot()

        if intent == "prefs":  # שינוי העדפה מהממשק, בלי חיפוש חדש
            if nlu.get("auto_stretch_pct") is not None:
                await s.decide(f"מעכשיו מותר לי לאשר לבד חריגה של עד {s.prefs['auto_stretch_pct']}% מהתקציב.", auto=True)
            if not s.pending_question:
                return

        if intent == "hotel":
            new_prefs = [p for p in nlu.get("hotel_preferences") or [] if p in HOTEL_PREFS]
            # העדפות מצטברות: "מלון כשר" ואחר כך "עם בריכה" = כשר ועם בריכה
            s.hotel_prefs = list(dict.fromkeys(s.hotel_prefs + new_prefs))
            await self.hotels()
            return
        if intent == "select" and nlu.get("select_index"):
            await self.book(int(nlu["select_index"]))
            return

        # הלקוח שינה יעד או תאריך באמצע שאלה פתוחה: מבטלים את המשימה הישנה ומתחילים חדשה
        new_route = any(s.trip[k] != trip_before[k] for k in ("destination", "depart_date", "return_date"))
        if s.pending_question and new_route and s.flight_task:
            card = DIRECTORY.find("search_flights")
            await s.decide("הלקוח שינה את המסלול באמצע משא ומתן. מבטלת את ה-Task הפתוח (CancelTask) ופותחת חדש.", auto=True)
            s.flight_task["state"] = await s.cancel_a2a(card, s.flight_task["id"])
            s.pending_question = None

        # יש שאלה פתוחה של סוכן הטיסות? התשובה של הלקוח חוזרת לאותו Task
        if s.pending_question:
            answer = self.answer_from_customer(nlu, budget_before)
            if answer is not None:
                await self.continue_flight_task(answer)
                return

        if intent == "prefs":
            return
        if intent in ("search", "update", "answer") and s.trip["destination"] and s.trip["depart_date"]:
            changed_budget = s.trip.get("max_price") != budget_before and budget_before is not None
            if changed_budget:
                await s.decide(
                    f"הלקוח עדכן תקציב ל-{s.trip['max_price']}$. המשימה הקודמת כבר נסגרה, אז פותחים Task חדש באותו contextId.",
                    auto=True,
                )
            await self.new_search()
            return

        if intent in ("search", "update"):
            missing = [label for key, label in (("destination", "לאן"), ("depart_date", "מתי")) if not s.trip[key]]
            await s.say(f"רשמתי. רק תגידי לי {' ו'.join(missing)}?" if missing else "רשמתי.")
            return
        await s.say(nlu.get("reply") or "אני כאן לטיסות 🙂 ספרי לי לאן, מתי ומה התקציב. למשל: \"רומא 21/1 עד 26/1 עד 300$\"")

    def apply(self, nlu: dict) -> None:
        s = self.s
        for key in ("destination", "depart_date", "return_date", "passengers", "max_price"):
            if nlu.get(key) not in (None, ""):
                s.trip[key] = int(nlu[key]) if key in ("passengers", "max_price") else nlu[key]
        for key in ("allow_layovers", "flex"):
            if nlu.get(key) is not None:
                s.prefs[key] = nlu[key]
        for key in nlu.get("clear", []):
            s.prefs[key] = None
        if nlu.get("auto_stretch_pct") is not None:
            s.prefs["auto_stretch_pct"] = int(nlu["auto_stretch_pct"])

    def answer_from_customer(self, nlu: dict, budget_before: int | None) -> dict | None:
        """מתרגם את תשובת הלקוח ל-DataPart שסוכן הטיסות מבין."""
        s = self.s
        question = s.pending_question["question"]
        yes, no = nlu.get("answer") == "yes", nlu.get("answer") == "no"
        answer: dict = {}
        if s.trip.get("max_price") != budget_before:
            answer["max_price"] = s.trip["max_price"]

        if question == "allow_layovers":
            value = nlu.get("allow_layovers")
            value = True if (value is None and yes) else False if (value is None and no) else value
            if value is not None:
                answer["allow_layovers"] = value
                s.prefs["allow_layovers"] = value
        elif question == "flex_days":
            value = nlu.get("flex")
            value = True if (value is None and yes) else False if (value is None and no) else value
            if value is not None:
                answer["flex_days"] = s.pending_question.get("suggested_flex_days", 3) if value else 0
                s.prefs["flex"] = value
        elif question == "raise_budget":
            if yes and "max_price" not in answer:
                answer["max_price"] = int(s.pending_question["suggested_max_price"])
                s.trip["max_price"] = answer["max_price"]
            elif no and "max_price" not in answer:
                answer["decline"] = True
        elif question == "confirm_price":
            if yes:
                answer["confirm"] = True
            elif no:
                answer["decline"] = True
        elif question == "missing_fields":
            answer.update({k: s.trip[k] for k in ("destination", "depart_date") if s.trip.get(k)})
        return answer or None

    # ---------- עבודה מול סוכן הטיסות ----------
    def flight_request(self) -> dict:
        """
        כמו במשא ומתן אמיתי: שולחים רק את האילוצים הקשיחים.
        גמישות (עצירות מקובלות, תאריכים גמישים) לא חושפים מראש, אלא רק אם סוכן הטיסות שואל.
        """
        s = self.s
        return {
            "type": "flight_search",
            **s.trip,
            "allow_layovers": False if s.prefs["allow_layovers"] is False else None,
            "flex_days": None,
        }

    async def agent_for(self, skill: str) -> AgentCard | None:
        card = DIRECTORY.find(skill)
        if card is None:
            await DIRECTORY.discover()
            card = DIRECTORY.find(skill)
        if card is None:
            await self.s.say(f"לא מצאתי סוכן עם skill בשם {skill}. האם הסוכנים רצים? (python run_all.py)")
        else:
            await self.s.decide(f"בחרתי ב-{card.name} כי בכרטיס שלו יש skill בשם {skill}.", auto=True)
        return card

    async def new_search(self) -> None:
        s = self.s
        card = await self.agent_for("search_flights")
        if not card:
            return
        trip = s.trip
        route = f"{city_name(trip['destination'])} ב-{fmt_date(trip['depart_date'])}"
        if trip.get("return_date"):
            route += f" עד {fmt_date(trip['return_date'])}"
        await s.say(f"מעולה, שולחת לסוכן הטיסות: {route}, {trip['passengers']} נוסעים, תקציב {trip['max_price'] or 'פתוח'}$.")
        s.pending_question = None
        request = self.flight_request()
        await self.run_flight_task(card, [new_text_part(f"חיפוש טיסה ל-{trip['destination']}"), new_data_part(request)], None)

    async def continue_flight_task(self, answer: dict) -> None:
        s = self.s
        card = DIRECTORY.find("search_flights")
        task = s.flight_task
        s.pending_question = None
        await s.decide(f"מעבירה את תשובת הלקוח לאותו Task ({short(task['id'])}), כדי שסוכן הטיסות ימשיך מאיפה שעצר.", auto=False)
        await self.run_flight_task(card, [new_text_part("תשובת הלקוח"), new_data_part({"type": "answer", **answer})], task["id"])

    async def run_flight_task(self, card: AgentCard, parts: list, task_id: str | None, rounds: int = 0) -> None:
        """שולח הודעה, קורא את הזרם, ומחליט מה לעשות כשהמשימה עוצרת."""
        s = self.s
        final: dict = {}
        async for info in s.send_a2a(card, parts, task_id):
            if info.get("task_id"):
                s.flight_task = {"id": info["task_id"], "state": info.get("state") or (s.flight_task or {}).get("state")}
            if info["kind"] == "status_update":
                s.flight_task["state"] = info["state"]
                if info["state"] == "TASK_STATE_WORKING" and info.get("text"):
                    await s.emit("progress", agent=card.name, text=info["text"])
                final = info
            elif info["kind"] == "artifact_update":
                await self.on_artifact(info)
            await s.snapshot()

        state = final.get("state")
        if state == "TASK_STATE_INPUT_REQUIRED":
            await self.on_question(card, final, rounds)
        elif state in ("TASK_STATE_REJECTED", "TASK_STATE_FAILED"):
            await s.say(f"סוכן הטיסות לא הצליח: {final.get('text')}")
        elif state == "TASK_STATE_CANCELED":
            await s.say(final.get("text") or "ההזמנה בוטלה.")
            s.booking_offer = None

    async def on_question(self, card: AgentCard, info: dict, rounds: int) -> None:
        """הלב של ההדגמה: הסוכן השני שאל שאלה. עונים לבד או שואלים את הלקוח?"""
        s = self.s
        question = info.get("data") or {}
        kind = question.get("question")
        task_id = s.flight_task["id"]
        auto: dict | None = None
        why = ""

        if kind == "allow_layovers" and s.prefs["allow_layovers"] is not None:
            auto = {"allow_layovers": s.prefs["allow_layovers"]}
            why = "הלקוח כבר אמר " + ("שעצירה זה בסדר" if s.prefs["allow_layovers"] else "שרק ישירות")
        elif kind == "flex_days" and s.prefs["flex"] is not None:
            auto = {"flex_days": question.get("suggested_flex_days", 3) if s.prefs["flex"] else 0}
            why = "הלקוח כבר אמר " + ("שהוא גמיש בתאריכים" if s.prefs["flex"] else "שהתאריכים קבועים")
        elif kind == "raise_budget":
            budget = question.get("current_max_price") or 0
            limit = budget * (1 + s.prefs["auto_stretch_pct"] / 100)
            if budget and question.get("suggested_max_price", 10**9) <= limit:
                auto = {"max_price": int(question["suggested_max_price"])}
                s.trip["max_price"] = auto["max_price"]
                why = f"החריגה בתוך {s.prefs['auto_stretch_pct']}% שהלקוח הרשה לי לאשר לבד"
        elif kind == "confirm_price":
            budget = s.trip.get("max_price")
            if budget and question.get("final_price", 10**9) <= budget:
                auto = {"confirm": True}
                why = f"המחיר הסופי {question['final_price']}$ עדיין בתוך התקציב"

        if auto and rounds < MAX_AUTO_ROUNDS:
            await s.decide(f"סוכן הטיסות שאל ({kind}). עניתי לבד בלי להטריד את הלקוח: {why}.", auto=True)
            await self.run_flight_task(card, [new_text_part(why), new_data_part({"type": "answer", **auto})], task_id, rounds + 1)
            return

        # אין לי מספיק מידע: עוצרים ושואלים את הלקוח. ה-Task אצל סוכן הטיסות מחכה.
        s.pending_question = question
        await s.decide(f"סוכן הטיסות שאל ({kind}) ואין לי מספיק מידע כדי להחליט לבד. שואלת את הלקוח.", auto=False)
        await s.snapshot()
        await s.say(f"סוכן הטיסות שואל: {info.get('text')}", chips=self.chips_for(question))

    def chips_for(self, question: dict) -> list[dict]:
        kind = question.get("question")
        if kind == "allow_layovers":
            return [
                {"label": "כן, עצירה זה בסדר", "patch": {"intent": "answer", "answer": "yes", "allow_layovers": True}},
                {"label": "רק ישירות", "patch": {"intent": "answer", "answer": "no", "allow_layovers": False}},
            ]
        if kind == "flex_days":
            return [
                {"label": "כן, אני גמישה", "patch": {"intent": "answer", "answer": "yes", "flex": True}},
                {"label": "התאריכים קבועים", "patch": {"intent": "answer", "answer": "no", "flex": False}},
            ]
        if kind == "raise_budget":
            price = int(question.get("suggested_max_price", 0))
            return [
                {"label": f"כן, עד {price}$", "patch": {"intent": "answer", "answer": "yes"}},
                {"label": "לא, תוותר", "patch": {"intent": "answer", "answer": "no"}},
            ]
        if kind == "confirm_price":
            return [
                {"label": f"מאשרת {question.get('final_price')}$", "patch": {"intent": "answer", "answer": "yes"}},
                {"label": "בטלי", "patch": {"intent": "answer", "answer": "no"}},
            ]
        return []

    async def on_artifact(self, info: dict) -> None:
        s = self.s
        data = info.get("data") or {}
        if info.get("artifact") == "flight_offers":
            s.offers = data.get("offers", [])
            await s.emit("offers", offers=s.offers, note=info.get("text"), provider=data.get("provider"))
            if s.offers:
                best = s.offers[0]
                await s.say(
                    f"{info.get('text')} הכי משתלמת: {best['airline']} ב-{best['price']}$. בחרי הצעה מהרשימה, או עדכני תקציב והעדפות בכל רגע.",
                    chips=[{"label": "גם מלון?", "patch": {"intent": "hotel"}}],
                )
            else:
                await s.say(info.get("text") or "לא נמצאו טיסות.")
        elif info.get("artifact") == "booking_confirmation":
            await s.emit("booking", booking=data)
            await s.say(f"✅ {info.get('text')}", chips=[{"label": "למצוא מלון ביעד", "patch": {"intent": "hotel"}}])

    async def book(self, index: int) -> None:
        s = self.s
        if not s.offers or not 1 <= index <= len(s.offers):
            await s.say("אין לי הצעה כזו ברשימה. בחרי מספר מהרשימה שמוצגת.")
            return
        card = await self.agent_for("book_flight")
        if not card:
            return
        offer = s.offers[index - 1]
        s.booking_offer = offer
        s.pending_question = None
        await s.say(f"מזמינה את {offer['airline']} ב-{offer['price']}$...")
        await self.run_flight_task(
            card,
            [new_text_part(f"הזמנת {offer['offer_id']}"), new_data_part({"type": "flight_booking", "offer": offer})],
            None,
        )

    # ---------- סוכן המלונות ----------
    async def hotels(self) -> None:
        s = self.s
        trip = s.trip
        if not trip["destination"]:
            await s.say("קודם נבחר יעד, ואז אמצא מלון.")
            return
        card = await self.agent_for("search_hotels")
        if not card:
            return
        request = {
            "city": trip["destination"],
            "check_in": trip["depart_date"],
            "check_out": trip["return_date"],
            "preferences": s.hotel_prefs,
        }
        if s.hotel_prefs:
            names = ", ".join(f"{HOTEL_PREFS[p][0]} ({p})" for p in s.hotel_prefs)
            await s.decide(f"מעבירה לסוכן המלונות את ההעדפות של הלקוח: {names}.", auto=True)
        async for info in s.send_a2a(card, [new_text_part("חיפוש מלון"), new_data_part(request)]):
            if info["kind"] == "artifact_update":
                data = info.get("data") or {}
                hotels = data.get("hotels", [])
                await s.emit("hotels", hotels=hotels, city=city_name(trip["destination"]), labels=data.get("labels", {}), wanted=data.get("preferences", []))
                await s.say(f"סוכן המלונות: {info.get('text')}.")


# =========================
# WEB (הקליינט)
# =========================
async def index(_: Request) -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


async def api_agents(_: Request) -> JSONResponse:
    cards = await DIRECTORY.discover()
    return JSONResponse([MessageToDict(card) for card in cards])


async def api_events(request: Request) -> EventSourceResponse:
    session = get_session(request.query_params["sid"])
    queue: asyncio.Queue = asyncio.Queue()
    session.queues.append(queue)

    async def stream():
        try:
            cards = await DIRECTORY.discover()
            yield {
                "data": json.dumps(
                    {
                        "type": "hello",
                        "llm": USE_LLM,
                        "model": MODEL_NAME if USE_LLM else None,
                        "cards": [MessageToDict(c) for c in cards],
                        "history": session.history,
                    },
                    ensure_ascii=False,
                )
            }
            await session.snapshot()
            while True:
                event = await queue.get()
                yield {"data": json.dumps(event, ensure_ascii=False)}
        finally:
            session.queues.remove(queue)

    return EventSourceResponse(stream(), ping=15)


async def api_message(request: Request) -> JSONResponse:
    body = await request.json()
    session = get_session(body["sid"])

    async def work() -> None:
        async with session.lock:  # הודעות של אותו לקוח מטופלות לפי הסדר
            try:
                await Planner(session).on_customer(body.get("text", "").strip(), body.get("patch"))
            except Exception as error:  # noqa: BLE001
                await session.say(f"⚠️ תקלה: {error}")
                raise

    asyncio.create_task(work())
    return JSONResponse({"ok": True})


app = Starlette(
    routes=[
        Route("/", index),
        Route("/api/agents", api_agents),
        Route("/api/events", api_events),
        Route("/api/message", api_message, methods=["POST"]),
        Mount("/static", StaticFiles(directory=WEB_DIR), name="static"),
    ]
)


# =========================
# MAIN
# =========================
def main() -> None:
    print(f"🧭 Travel Planner on http://{HOST}:{PORT}  (NLU: {'LLM ' + MODEL_NAME if USE_LLM else 'rules, no API key'})")
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
