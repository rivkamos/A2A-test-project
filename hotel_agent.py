# =========================
# CONFIG
# =========================
"""
סוכן המלונות (Remote Agent).

סוכן פשוט בכוונה: מקבל בקשה, מחזיר תוצר, בלי שאלות.
הוא כאן כדי להראות Discovery: הסוכן המתכנן מוצא אותו לפי ה-skill שבכרטיס,
ולא כי מישהו כתב בקוד "תפנה למלונות".

הרצה:  python hotel_agent.py
כרטיס: http://127.0.0.1:9102/.well-known/agent-card.json
"""
import asyncio
import hashlib
import os
import random
from datetime import date

import uvicorn
from dotenv import load_dotenv
from starlette.applications import Starlette

from a2a.helpers import get_data_parts, new_data_part, new_task_from_user_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill

load_dotenv()

HOST: str = "127.0.0.1"
PORT: int = int(os.getenv("HOTEL_AGENT_PORT", "9102"))
AGENT_URL: str = f"http://{HOST}:{PORT}"
LATENCY: float = float(os.getenv("SIMULATED_LATENCY", "0.6"))

NAMES: list[str] = ["Grand", "Boutique", "Central", "Old Town", "Garden", "Riverside", "Plaza", "Urban Loft"]
KINDS: list[str] = ["Hotel", "Suites", "Inn", "Residence"]
AREA_BY_CITY: dict[str, list[str]] = {
    "FCO": ["Trastevere", "Monti", "Termini"], "ATH": ["Plaka", "Koukaki", "Syntagma"],
    "CDG": ["Le Marais", "Montmartre", "Saint-Germain"], "LHR": ["Soho", "Camden", "Kensington"],
    "BCN": ["Gothic Quarter", "Eixample", "Gràcia"], "JFK": ["Midtown", "Brooklyn", "Lower East Side"],
}


# =========================
# PREFERENCES
# =========================
# העדפות שהסוכן יודע לסנן לפיהן. המפתח באנגלית הוא החוזה מול סוכנים אחרים,
# והתווית בעברית היא מה שמוצג ללקוח. הרשימה מתפרסמת גם בכרטיס, בתיאור ה-skill.
PREFERENCES: dict[str, str] = {
    "kosher": "אוכל כשר בהשגחה",
    "near_synagogue": "בית כנסת במרחק הליכה",
    "shabbat_friendly": "מותאם לשבת (מפתח מכני, מעלית שבת)",
    "breakfast": "כולל ארוחת בוקר",
    "pool": "בריכה",
    "family": "חדרי משפחה",
    "parking": "חניה",
    "center": "במרכז העיר",
}


# =========================
# HELPERS
# =========================
def make_hotel(rng: random.Random, city: str, index: int, areas: list[str], nights: int) -> dict:
    per_night = rng.randint(70, 260)
    # בחלק מהמלונות יש התאמה מלאה לשומרי כשרות ושבת, כמו במלונות כשרים אמיתיים באירופה
    kosher_hotel = index in (1, 4)
    amenities = {
        "kosher": kosher_hotel,
        "near_synagogue": kosher_hotel or rng.random() < 0.25,
        "shabbat_friendly": kosher_hotel and rng.random() < 0.8,
        "breakfast": kosher_hotel or rng.random() < 0.5,
        "pool": rng.random() < 0.3,
        "family": rng.random() < 0.5,
        "parking": rng.random() < 0.4,
        "center": rng.random() < 0.5,
    }
    if kosher_hotel:
        per_night += 40  # מלון כשר בדרך כלל יקר יותר
    return {
        "hotel_id": f"H-{city}-{index}",
        "name": f"{rng.choice(NAMES)} {rng.choice(KINDS)}",
        "area": rng.choice(areas),
        "stars": rng.choice([3, 4, 4, 5]) if not kosher_hotel else rng.choice([4, 5]),
        "rating": round(rng.uniform(7.6, 9.6), 1),
        "per_night": per_night,
        "nights": nights,
        "total": per_night * nights,
        "amenities": [key for key, has in amenities.items() if has],
    }


def find_hotels(city: str, check_in: str | None, check_out: str | None, max_per_night: float | None, wanted: list[str]) -> tuple[list[dict], bool]:
    """מחזיר עד 3 מלונות, ממוינים לפי ההעדפות שהם מקיימים ואז לפי דירוג."""
    seed = int(hashlib.md5(f"{city}{check_in}".encode()).hexdigest()[:10], 16)
    rng = random.Random(seed)
    nights = max(1, (date.fromisoformat(check_out) - date.fromisoformat(check_in)).days) if check_in and check_out else 3
    areas = AREA_BY_CITY.get(city, ["City Center", "Old Town", "Near the station"])
    hotels = [make_hotel(rng, city, i, areas, nights) for i in range(8)]
    if max_per_night:
        hotels = [h for h in hotels if h["per_night"] <= max_per_night]
    for hotel in hotels:
        hotel["matched"] = [w for w in wanted if w in hotel["amenities"]]
        hotel["missing"] = [w for w in wanted if w not in hotel["amenities"]]
    # העדפה שנאמרה קודם שווה יותר: "כשר" שנאמר ראשון חשוב יותר מ"בריכה" שנוסף אחר כך
    weight = {w: 2 ** (len(wanted) - i) for i, w in enumerate(wanted)}
    hotels.sort(key=lambda h: (-sum(weight[w] for w in h["matched"]), -h["rating"]))
    full_match = bool(hotels) and not hotels[0]["missing"]
    if full_match:
        hotels = [h for h in hotels if not h["missing"]]
    return hotels[:3], full_match


# =========================
# AGENT EXECUTOR
# =========================
class HotelExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task or new_task_from_user_message(context.message)
        if not context.current_task:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)

        request = next(iter(get_data_parts(context.message.parts)), {}) or {}
        city = request.get("city")
        if not city:
            await updater.reject(updater.new_agent_message([new_text_part("חסר שדה city")]))
            return

        wanted = [w for w in request.get("preferences") or [] if w in PREFERENCES]
        unknown = [w for w in request.get("preferences") or [] if w not in PREFERENCES]
        labels = ", ".join(PREFERENCES[w] for w in wanted)
        await updater.start_work(
            updater.new_agent_message([new_text_part(f"מחפש מלונות ב-{city}" + (f" לפי: {labels}" if wanted else "") + "...")])
        )
        await asyncio.sleep(LATENCY)
        hotels, full_match = find_hotels(city, request.get("check_in"), request.get("check_out"), request.get("max_per_night"), wanted)

        if not wanted:
            text = f"מצאתי {len(hotels)} מלונות מומלצים"
        elif full_match:
            text = f"מצאתי {len(hotels)} מלונות שעונים על כל ההעדפות ({labels})"
        else:
            text = f"אין מלון שעונה על כל ההעדפות ({labels}). אלה הכי קרובים"
        if unknown:
            text += f". אני לא יודע לסנן לפי: {', '.join(unknown)}"
        await updater.add_artifact(
            parts=[
                new_text_part(text),
                new_data_part({"hotels": hotels, "city": city, "preferences": wanted, "labels": PREFERENCES}),
            ],
            name="hotel_offers",
        )
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("הסוכן הזה לא תומך בביטול")


# =========================
# AGENT CARD
# =========================
SKILL = AgentSkill(
    id="search_hotels",
    name="Search hotels",
    description=(
        "מקבל עיר (קוד IATA), תאריכים והעדפות, ומחזיר עד שלושה מלונות שהכי מתאימים. "
        "קלט: DataPart עם city, check_in, check_out, max_per_night, preferences. "
        "preferences הוא רשימה מתוך: " + ", ".join(PREFERENCES)
    ),
    tags=["hotels", "travel", "accommodation", "kosher"],
    examples=['{"city": "FCO", "check_in": "2027-01-21", "check_out": "2027-01-26", "preferences": ["kosher", "near_synagogue"]}'],
)

CARD = AgentCard(
    name="Hotel Agent",
    description="סוכן מלונות: ממליץ על מקומות לינה ביעד.",
    version="1.0.0",
    default_input_modes=["application/json"],
    default_output_modes=["application/json", "text/plain"],
    capabilities=AgentCapabilities(streaming=True),
    supported_interfaces=[AgentInterface(protocol_binding="JSONRPC", url=AGENT_URL, protocol_version="1.0")],
    skills=[SKILL],
)


# =========================
# MAIN
# =========================
def main() -> None:
    handler = DefaultRequestHandler(agent_executor=HotelExecutor(), task_store=InMemoryTaskStore(), agent_card=CARD)
    routes = create_agent_card_routes(CARD) + create_jsonrpc_routes(handler, "/")
    print(f"🏨 Hotel Agent on {AGENT_URL}")
    uvicorn.run(Starlette(routes=routes), host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
