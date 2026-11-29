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
# HELPERS
# =========================
def find_hotels(city: str, check_in: str, check_out: str, max_per_night: float | None) -> list[dict]:
    seed = int(hashlib.md5(f"{city}{check_in}".encode()).hexdigest()[:10], 16)
    rng = random.Random(seed)
    nights = max(1, (date.fromisoformat(check_out) - date.fromisoformat(check_in)).days) if check_out else 3
    areas = AREA_BY_CITY.get(city, ["City Center", "Old Town", "Near the station"])
    hotels = []
    for i in range(6):
        per_night = rng.randint(70, 260)
        hotels.append(
            {
                "hotel_id": f"H-{city}-{i}",
                "name": f"{rng.choice(NAMES)} {rng.choice(KINDS)}",
                "area": rng.choice(areas),
                "stars": rng.choice([3, 3, 4, 4, 5]),
                "rating": round(rng.uniform(7.6, 9.6), 1),
                "per_night": per_night,
                "nights": nights,
                "total": per_night * nights,
                "breakfast": rng.random() < 0.5,
            }
        )
    if max_per_night:
        hotels = [h for h in hotels if h["per_night"] <= max_per_night]
    return sorted(hotels, key=lambda h: -h["rating"])[:3]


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

        await updater.start_work(updater.new_agent_message([new_text_part(f"מחפש מלונות ב-{city}...")]))
        await asyncio.sleep(LATENCY)
        hotels = find_hotels(city, request.get("check_in"), request.get("check_out"), request.get("max_per_night"))

        await updater.add_artifact(
            parts=[new_text_part(f"מצאתי {len(hotels)} מלונות מומלצים"), new_data_part({"hotels": hotels, "city": city})],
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
    description="מקבל עיר (קוד IATA) ותאריכים, ומחזיר שלושה מלונות מומלצים. קלט: DataPart עם city, check_in, check_out, max_per_night.",
    tags=["hotels", "travel", "accommodation"],
    examples=['{"city": "FCO", "check_in": "2027-01-15", "check_out": "2027-01-20"}'],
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
