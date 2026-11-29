# =========================
# CONFIG
# =========================
"""
סוכן הטיסות (Remote Agent).

הוא לא מדבר עם הלקוח אף פעם. הוא מקבל משימות מסוכן אחר דרך A2A,
ומחליט בעצמו מתי לשאול שאלה (TASK_STATE_INPUT_REQUIRED), מתי להציע הצעה נגדית
ומתי להחזיר תוצר (Artifact).

הרצה:  python flight_agent.py
כרטיס: http://127.0.0.1:9101/.well-known/agent-card.json
"""
import asyncio
import os
from datetime import date

import uvicorn
from dotenv import load_dotenv
from starlette.applications import Starlette

load_dotenv()

import flight_data  # noqa: E402  (נטען אחרי load_dotenv כדי שיקרא את FLIGHT_PROVIDER)
from a2a.helpers import get_data_parts, new_data_part, new_task_from_user_message, new_text_part  # noqa: E402
from a2a.server.agent_execution import AgentExecutor, RequestContext  # noqa: E402
from a2a.server.events import EventQueue  # noqa: E402
from a2a.server.request_handlers import DefaultRequestHandler  # noqa: E402
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes  # noqa: E402
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater  # noqa: E402
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill  # noqa: E402

HOST: str = "127.0.0.1"
PORT: int = int(os.getenv("FLIGHT_AGENT_PORT", "9101"))
AGENT_URL: str = f"http://{HOST}:{PORT}"
LATENCY: float = float(os.getenv("SIMULATED_LATENCY", "0.6"))  # כדי שבכיתה יראו את ה-streaming
FLEX_RANGE: int = 3
MAX_RESULTS: int = 5


# =========================
# HELPERS
# =========================
def fmt_date(day: str) -> str:
    return f"{day[8:10]}/{day[5:7]}"


def stops_text(stops: int) -> str:
    return {0: "ישירה", 1: "עצירה אחת"}.get(stops, f"{stops} עצירות")


def wait_text(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} דקות"
    head = "שעה" if hours == 1 else f"{hours} שעות"
    return f"{head} ו-{rest} דקות" if rest else head


def allowed(offers: list[flight_data.Offer], request: dict) -> list[flight_data.Offer]:
    """מסנן לפי העדפת העצירות שכבר ידועה."""
    if request.get("allow_layovers") is False:
        return [o for o in offers if o.stops == 0]
    return offers


def in_budget(offers: list[flight_data.Offer], request: dict) -> list[flight_data.Offer]:
    budget = request.get("max_price")
    if not budget:
        return offers
    return [o for o in offers if o.price <= budget]


def days_between(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def clean(value):
    """ב-DataPart כל מספר חוזר כ-float (‏250 הופך ל-250.0). מחזירים מספרים שלמים ל-int."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def missing_fields(request: dict) -> list[str]:
    return [name for name in ("destination", "depart_date") if not request.get(name)]


# =========================
# AGENT EXECUTOR
# =========================
class FlightExecutor(AgentExecutor):
    """
    כל משימה (Task) שומרת כאן את מצב המשא ומתן שלה.
    כשהסוכן השני עונה על שאלה, ההודעה מגיעה עם אותו taskId ואנחנו ממשיכים מאיפה שעצרנו.
    """

    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task or new_task_from_user_message(context.message)
        if not context.current_task:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)

        data = clean(next(iter(get_data_parts(context.message.parts)), None))
        session = self.sessions.get(task.id)

        # הודעה ראשונה במשימה: מחליטים איזו עבודה זו
        if session is None:
            if not isinstance(data, dict) or data.get("type") not in ("flight_search", "flight_booking"):
                await updater.reject(
                    updater.new_agent_message(
                        [new_text_part("אני מקבל רק DataPart מסוג flight_search או flight_booking. ראי את ה-skills בכרטיס שלי.")]
                    )
                )
                return
            session = {"kind": data["type"], "request": dict(data), "asked": []}
            self.sessions[task.id] = session
        # הודעת המשך: הסוכן השני ענה על השאלה ששאלנו
        elif isinstance(data, dict):
            answer = {k: v for k, v in data.items() if k != "type"}
            session["request"].update(answer)
            session["last_answer"] = answer
            # תקציב חדש פותח מחדש את המשא ומתן על המחיר
            if "max_price" in answer and "raise_budget" in session["asked"]:
                session["asked"].remove("raise_budget")

        if session["kind"] == "flight_booking":
            await self.book(session, updater)
        else:
            await self.search(session, updater)

    # ---------- חיפוש + משא ומתן ----------
    async def search(self, session: dict, updater: TaskUpdater) -> None:
        request: dict = session["request"]
        asked: list[str] = session["asked"]

        async def say(text: str) -> None:
            await updater.start_work(updater.new_agent_message([new_text_part(text)]))
            await asyncio.sleep(LATENCY)

        if request.get("decline"):
            await self.finish(updater, [], request, "בסדר, סגרתי את החיפוש בלי הזמנה.")
            return

        missing = missing_fields(request)
        if missing:
            await self.ask(updater, "missing_fields", "חסרים לי פרטים כדי לחפש: " + ", ".join(missing), {"fields": missing})
            return

        origin = request.get("origin") or "TLV"
        destination = request["destination"]
        day = request["depart_date"]
        back = request.get("return_date")
        pax = int(request.get("passengers") or 1)
        budget = request.get("max_price")
        flex = int(request.get("flex_days") or 0)

        await say(f"מחפש טיסות {origin} → {destination} ב-{fmt_date(day)} (מקור נתונים: {flight_data.provider_name()})")
        days = [flight_data.shift(day, d) for d in range(-flex, flex + 1)] if flex else [day]
        offers: list[flight_data.Offer] = []
        for current in days:
            # בתאריכים גמישים מזיזים גם את החזור, כדי שאורך החופשה יישאר זהה
            current_back = flight_data.shift(back, days_between(day, current)) if back else None
            offers += flight_data.search(origin, destination, current, current_back, pax)
        offers.sort(key=lambda o: o.price)
        if flex:
            await say(f"סרקתי {len(days)} תאריכים (±{flex} ימים) ומצאתי {len(offers)} הצעות")
        else:
            await say(f"מצאתי {len(offers)} הצעות, בודק מול תקציב {budget or 'פתוח'}$")

        if not offers:
            await self.finish(updater, [], request, f"אין לי טיסות ליעד {destination}.")
            return

        fit = in_budget(allowed(offers, request), request)
        direct_fit = [o for o in fit if o.stops == 0]

        # 1. יש מה להציע: מחזירים Artifact וסוגרים את המשימה
        if direct_fit or (request.get("allow_layovers") and fit):
            summary = ("מצאתי טיסה אחת בתקציב" if len(fit) == 1 else f"מצאתי {len(fit)} טיסות בתקציב") + (f", הנה {MAX_RESULTS} הזולות." if len(fit) > MAX_RESULTS else ".")
            await self.finish(updater, fit[:MAX_RESULTS], request, summary)
            return

        # 2. אין ישירה בתקציב, אבל יש עם עצירה, ועוד לא יודעים אם זה בסדר: שואלים
        with_stops = [o for o in in_budget(offers, request) if o.stops > 0]
        if request.get("allow_layovers") is None and with_stops and "allow_layovers" not in asked:
            best = with_stops[0]
            cheapest_direct = next((o for o in offers if o.stops == 0), None)
            text = (
                f"אין טיסה ישירה עד {budget}$"
                + (f" (הישירה הזולה ביותר: {cheapest_direct.price}$)" if cheapest_direct else "")
                + f". יש {best.airline} עם {stops_text(best.stops)} ב-{'/'.join(best.outbound.via)}"
                + f" ב-{best.price}$, המתנה של {wait_text(best.outbound.layover_min)}. עצירת ביניים מקובלת?"
            )
            await self.ask(
                updater,
                "allow_layovers",
                text,
                {"example_offer": best.to_dict(), "cheapest_direct_price": cheapest_direct.price if cheapest_direct else None},
            )
            return

        # 3. אולי תאריך קרוב זול יותר?
        if not flex and "flex_days" not in asked:
            await say(f"בודק אם יש משהו זול יותר ב-±{FLEX_RANGE} ימים...")
            nearby: list[flight_data.Offer] = []
            for d in range(-FLEX_RANGE, FLEX_RANGE + 1):
                if d:
                    current = flight_data.shift(day, d)
                    nearby += flight_data.search(origin, destination, current, flight_data.shift(back, d) if back else None, pax)
            nearby_fit = sorted(in_budget(allowed(nearby, request), request), key=lambda o: o.price)
            if nearby_fit:
                best = nearby_fit[0]
                text = f"בתאריך המבוקש אין בתקציב, אבל ב-{fmt_date(best.outbound.date)} יש {best.airline} ({stops_text(best.stops)}) ב-{best.price}$. אפשר להיות גמישים ב-±{FLEX_RANGE} ימים?"
                await self.ask(updater, "flex_days", text, {"suggested_flex_days": FLEX_RANGE, "example_offer": best.to_dict()})
                return

        # 4. הצעה נגדית: מה המחיר הכי קרוב שאפשר לקבל?
        candidates = sorted(allowed(offers, request), key=lambda o: o.price)
        if candidates and "raise_budget" not in asked:
            best = candidates[0]
            text = f"הכי זול שמצאתי הוא {best.airline} ({stops_text(best.stops)}) ב-{best.price}$, מעל התקציב של {budget}$. להעלות את התקציב ל-{best.price}$?"
            await self.ask(
                updater,
                "raise_budget",
                text,
                {"suggested_max_price": best.price, "current_max_price": budget, "example_offer": best.to_dict()},
            )
            return

        await self.finish(updater, [], request, "לא מצאתי טיסה שעומדת בכל התנאים. אפשר לנסות יעד או תאריכים אחרים.")

    # ---------- הזמנה ----------
    async def book(self, session: dict, updater: TaskUpdater) -> None:
        request: dict = session["request"]
        offer: dict = request["offer"]
        fee = flight_data.baggage_fee(offer)
        final_price = int(offer["price"]) + fee

        if request.get("decline"):
            await updater.cancel(updater.new_agent_message([new_text_part("ההזמנה בוטלה לבקשתכם.")]))
            return

        await updater.start_work(updater.new_agent_message([new_text_part(f"בודק זמינות ומחיר סופי מול {offer['airline']}...")]))
        await asyncio.sleep(LATENCY)

        # בלואו-קוסט המחיר משתנה ברגע ההזמנה. מבקשים אישור, ולא מחייבים לבד.
        if fee and not request.get("confirm") and "confirm_price" not in session["asked"]:
            text = f"המחיר הסופי ב-{offer['airline']} כולל כבודה של 20 ק\"ג: {final_price}$ (במקום {offer['price']}$). לאשר?"
            await self.ask(updater, "confirm_price", text, {"base_price": offer["price"], "fee": fee, "final_price": final_price})
            return

        await updater.start_work(updater.new_agent_message([new_text_part("מנפיק כרטיס...")]))
        await asyncio.sleep(LATENCY)
        pnr = "".join(c for c in updater.task_id.upper() if c.isalnum())[:6]
        booking = {"pnr": pnr, "status": "CONFIRMED", "final_price": final_price, "offer": offer}
        await updater.add_artifact(
            parts=[new_text_part(f"הוזמן! קוד הזמנה {pnr}, סה\"כ {final_price}$"), new_data_part(booking)],
            name="booking_confirmation",
        )
        await updater.complete()

    # ---------- עזרי פרוטוקול ----------
    async def ask(self, updater: TaskUpdater, question: str, text: str, extra: dict) -> None:
        """INPUT_REQUIRED: המשימה לא נסגרת, היא מחכה לתשובה באותו taskId."""
        session = self.sessions[updater.task_id]
        session["asked"].append(question)
        await updater.requires_input(
            updater.new_agent_message([new_text_part(text), new_data_part({"question": question, **extra})])
        )

    async def finish(self, updater: TaskUpdater, offers: list[flight_data.Offer], request: dict, text: str) -> None:
        """התוצר נשמר על המשימה כ-Artifact, ואז המשימה נסגרת."""
        payload = {
            "offers": [o.to_dict() for o in offers],
            "request": request,
            "provider": flight_data.provider_name(),
        }
        await updater.add_artifact(parts=[new_text_part(text), new_data_part(payload)], name="flight_offers")
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task:
            self.sessions.pop(task.id, None)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.cancel(updater.new_agent_message([new_text_part("המשימה בוטלה לבקשת הסוכן המתכנן.")]))


# =========================
# AGENT CARD
# =========================
SEARCH_SKILL = AgentSkill(
    id="search_flights",
    name="Search flights",
    description=(
        "מחפש טיסות לפי יעד, תאריכים ותקציב, ומנהל משא ומתן: "
        "שואל אם עצירת ביניים מקובלת, מציע תאריכים גמישים או מחיר נגדי. "
        "קלט: DataPart מסוג flight_search. פלט: Artifact בשם flight_offers."
    ),
    tags=["flights", "travel", "search", "negotiation"],
    examples=['{"type": "flight_search", "destination": "FCO", "depart_date": "2027-01-15", "max_price": 250}'],
)

BOOK_SKILL = AgentSkill(
    id="book_flight",
    name="Book flight",
    description="מזמין הצעת טיסה שנבחרה. אם המחיר הסופי השתנה (למשל כבודה) מבקש אישור לפני חיוב. פלט: Artifact בשם booking_confirmation.",
    tags=["flights", "booking"],
    examples=['{"type": "flight_booking", "offer": {...}}'],
)

CARD = AgentCard(
    name="Flight Agent",
    description="סוכן טיסות: מחפש, מתמקח ומזמין. רץ אצל 'חברת התעופה', ואף אחד לא רואה איך הוא עובד מבפנים.",
    version="1.0.0",
    default_input_modes=["application/json", "text/plain"],
    default_output_modes=["application/json", "text/plain"],
    capabilities=AgentCapabilities(streaming=True),
    supported_interfaces=[AgentInterface(protocol_binding="JSONRPC", url=AGENT_URL, protocol_version="1.0")],
    skills=[SEARCH_SKILL, BOOK_SKILL],
)


# =========================
# MAIN
# =========================
def main() -> None:
    handler = DefaultRequestHandler(
        agent_executor=FlightExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=CARD,
    )
    routes = create_agent_card_routes(CARD) + create_jsonrpc_routes(handler, "/")
    print(f"✈️  Flight Agent on {AGENT_URL}  (provider: {flight_data.provider_name()})")
    uvicorn.run(Starlette(routes=routes), host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
