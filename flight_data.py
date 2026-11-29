# =========================
# CONFIG
# =========================
"""
מקור הנתונים של סוכן הטיסות.

שני מצבים, לפי FLIGHT_PROVIDER בקובץ .env:
  mock    - נתונים מדומים אבל ריאליסטיים (ברירת מחדל, עובד בלי אינטרנט ובלי מפתח)
  serpapi - נתוני אמת מ-Google Flights דרך SerpApi (דורש SERPAPI_API_KEY, יש מסלול חינמי)

שימי לב: סוכן הטיסות לא יודע מאיזה מקור הגיעו הנתונים.
זה בדיוק העיקרון של "הסוכן השני הוא קופסה שחורה".
"""
import hashlib
import os
import random
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta

import httpx

FLIGHT_PROVIDER: str = os.getenv("FLIGHT_PROVIDER", "mock").lower()
SERPAPI_KEY: str = os.getenv("SERPAPI_API_KEY", "")
SERPAPI_URL: str = "https://serpapi.com/search.json"


# =========================
# MODELS
# =========================
@dataclass
class Leg:
    """כיוון אחד של הטיסה (הלוך או חזור)."""

    date: str
    depart_time: str
    arrive_time: str
    duration_min: int
    stops: int
    via: list[str] = field(default_factory=list)
    layover_min: int = 0


@dataclass
class Offer:
    """הצעת טיסה אחת, כמו שהסוכן מחזיר אותה ב-Artifact."""

    offer_id: str
    airline: str
    airline_code: str
    origin: str
    destination: str
    price: int
    currency: str
    outbound: Leg
    inbound: Leg | None
    low_cost: bool
    source: str

    @property
    def stops(self) -> int:
        return max(self.outbound.stops, self.inbound.stops if self.inbound else 0)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["stops"] = self.stops
        return data


# =========================
# CATALOG (mock)
# =========================
# יעד -> (מחיר בסיס לטיסה ישירה הלוך ושוב בדולר, משך טיסה ישירה בדקות, חברות ישירות, ערי ביניים)
ROUTES: dict[str, tuple[int, int, list[str], list[str]]] = {
    "ATH": (230, 120, ["LY", "6H", "A3", "IZ"], ["LCA", "SKG"]),
    "LCA": (160, 60, ["LY", "6H", "IZ", "CY"], ["ATH"]),
    "FCO": (320, 220, ["LY", "AZ", "W6", "IZ"], ["ATH", "IST", "VIE"]),
    "MXP": (300, 230, ["LY", "W6", "6H"], ["ATH", "IST", "ZRH"]),
    "CDG": (420, 300, ["LY", "AF", "6H"], ["IST", "ATH", "MUC", "VIE"]),
    "LHR": (470, 330, ["LY", "BA", "U2"], ["IST", "ATH", "FRA"]),
    "BCN": (380, 280, ["LY", "VY", "IZ"], ["IST", "ATH", "FCO"]),
    "MAD": (400, 300, ["LY", "UX", "IZ"], ["IST", "ATH", "FCO"]),
    "BER": (330, 240, ["LY", "W6", "6H"], ["VIE", "IST", "WAW"]),
    "PRG": (300, 210, ["LY", "6H", "IZ"], ["VIE", "IST", "WAW"]),
    "BUD": (260, 180, ["LY", "W6", "6H"], ["VIE", "IST", "ATH"]),
    "VIE": (310, 200, ["LY", "OS", "6H"], ["IST", "ATH"]),
    "AMS": (430, 290, ["LY", "KL"], ["IST", "FRA", "VIE"]),
    "LIS": (480, 360, ["LY", "TP"], ["IST", "MAD", "FCO"]),
    "TBS": (290, 170, ["LY", "6H", "A9"], ["IST", "ATH"]),
    "DXB": (420, 210, ["LY", "FZ", "EK"], ["AMM", "IST"]),
    "JFK": (980, 690, ["LY", "UA", "DL"], ["IST", "ATH", "LHR", "FRA", "MAD"]),
    "BKK": (900, 660, ["LY"], ["DXB", "IST", "AUH"]),
}

AIRLINES: dict[str, tuple[str, bool]] = {
    "LY": ("El Al", False), "6H": ("Israir", False), "IZ": ("Arkia", False),
    "A3": ("Aegean", False), "CY": ("Cyprus Airways", False), "AZ": ("ITA Airways", False),
    "W6": ("Wizz Air", True), "AF": ("Air France", False), "BA": ("British Airways", False),
    "U2": ("easyJet", True), "VY": ("Vueling", True), "UX": ("Air Europa", False),
    "OS": ("Austrian", False), "KL": ("KLM", False), "TP": ("TAP Portugal", False),
    "A9": ("Georgian Airways", False), "FZ": ("flydubai", True), "EK": ("Emirates", False),
    "UA": ("United", False), "DL": ("Delta", False), "TK": ("Turkish Airlines", False),
    "LH": ("Lufthansa", False), "FR": ("Ryanair", True), "PC": ("Pegasus", True),
    "RJ": ("Royal Jordanian", False), "EY": ("Etihad", False), "LO": ("LOT", False),
    "LX": ("SWISS", False),
}

# עיר ביניים -> חברות שטסות דרכה
HUB_AIRLINES: dict[str, list[str]] = {
    "IST": ["TK", "PC"], "ATH": ["A3", "FR"], "VIE": ["OS", "W6"], "FCO": ["AZ", "FR"],
    "MUC": ["LH"], "FRA": ["LH"], "ZRH": ["LX"], "WAW": ["LO"], "LCA": ["CY"],
    "SKG": ["A3"], "LHR": ["BA"], "MAD": ["UX"], "AMM": ["RJ"], "DXB": ["FZ", "EK"],
    "AUH": ["EY"],
}


def _rng(*parts: object) -> random.Random:
    """אותו חיפוש תמיד מחזיר אותן תוצאות, כדי שההדגמה בכיתה תהיה צפויה."""
    seed = hashlib.md5("|".join(map(str, parts)).encode()).hexdigest()
    return random.Random(int(seed[:12], 16))


def _clock(minutes: int) -> str:
    minutes %= 24 * 60
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _make_leg(rng: random.Random, day: str, base_minutes: int, stops: int, via: list[str]) -> Leg:
    depart = rng.choice(range(5 * 60, 23 * 60, 25))
    layover = rng.choice([55, 80, 110, 150, 215, 290]) if stops else 0
    duration = base_minutes + (stops * (base_minutes // 3 + 40)) + layover * stops + rng.randint(-10, 20)
    return Leg(
        date=day,
        depart_time=_clock(depart),
        arrive_time=_clock(depart + duration),
        duration_min=duration,
        stops=stops,
        via=via,
        layover_min=layover,
    )


def _mock_day(origin: str, destination: str, day: str, return_date: str | None, passengers: int) -> list[Offer]:
    if destination not in ROUTES:
        return []
    base, minutes, direct_airlines, hubs = ROUTES[destination]
    # בלי השנה: אותו תרחיש בכיתה נותן אותן תוצאות גם בשנה הבאה
    rng = _rng(origin, destination, day[5:], return_date[5:] if return_date else None)

    weekday = date.fromisoformat("2027" + day[4:]).weekday() if day[5:] != "02-29" else 0
    day_factor = {3: 1.12, 4: 1.18, 6: 1.1}.get(weekday, 0.95)  # חמישי-שישי יקרים יותר
    trip_factor = 1.0 if return_date else 0.58  # כיוון אחד זול יותר

    offers: list[Offer] = []
    plans: list[tuple[str, int, list[str], float]] = []
    for code in rng.sample(direct_airlines, k=min(len(direct_airlines), rng.randint(2, 3))):
        plans.append((code, 0, [], rng.uniform(0.9, 1.2)))
    for hub in rng.sample(hubs, k=min(len(hubs), rng.randint(2, 3))):
        for code in HUB_AIRLINES.get(hub, ["TK"])[: rng.randint(1, 2)]:
            plans.append((code, 1, [hub], rng.uniform(0.66, 0.88)))
    if len(hubs) >= 2 and rng.random() < 0.6:
        two = rng.sample(hubs, k=2)
        plans.append((HUB_AIRLINES.get(two[0], ["PC"])[0], 2, two, rng.uniform(0.5, 0.62)))

    for i, (code, stops, via, factor) in enumerate(plans):
        name, low_cost = AIRLINES.get(code, (code, False))
        price = int(base * factor * day_factor * trip_factor * (0.88 if low_cost else 1.0))
        outbound = _make_leg(rng, day, minutes, stops, via)
        inbound = _make_leg(rng, return_date, minutes, stops, list(reversed(via))) if return_date else None
        offers.append(
            Offer(
                offer_id=f"{code}-{destination}-{day.replace('-', '')}-{i}",
                airline=name,
                airline_code=code,
                origin=origin,
                destination=destination,
                price=price * passengers,
                currency="USD",
                outbound=outbound,
                inbound=inbound,
                low_cost=low_cost,
                source="mock",
            )
        )
    return sorted(offers, key=lambda o: o.price)


# =========================
# SERPAPI (real data)
# =========================
def _serpapi_day(origin: str, destination: str, day: str, return_date: str | None, passengers: int) -> list[Offer]:
    """נתוני אמת מ-Google Flights. מסמכים: https://serpapi.com/google-flights-api"""
    params = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": destination,
        "outbound_date": day,
        "type": "1" if return_date else "2",
        "currency": "USD",
        "adults": passengers,
        "hl": "en",
        "api_key": SERPAPI_KEY,
    }
    if return_date:
        params["return_date"] = return_date
    response = httpx.get(SERPAPI_URL, params=params, timeout=40)
    response.raise_for_status()
    data = response.json()

    offers: list[Offer] = []
    for i, item in enumerate(data.get("best_flights", []) + data.get("other_flights", [])):
        segments = item.get("flights", [])
        if not segments or "price" not in item:
            continue
        first, last = segments[0], segments[-1]
        layovers = item.get("layovers", [])
        leg = Leg(
            date=day,
            depart_time=first["departure_airport"]["time"][-5:],
            arrive_time=last["arrival_airport"]["time"][-5:],
            duration_min=item.get("total_duration", 0),
            stops=len(segments) - 1,
            via=[lay.get("id", "") for lay in layovers],
            layover_min=max([lay.get("duration", 0) for lay in layovers], default=0),
        )
        code = (first.get("flight_number") or "XX").split()[0]
        offers.append(
            Offer(
                offer_id=f"serp-{day}-{i}",
                airline=first.get("airline", code),
                airline_code=code,
                origin=origin,
                destination=destination,
                price=int(item["price"]),
                currency="USD",
                outbound=leg,
                inbound=None,  # במצב הלוך-חזור SerpApi מחזיר את החזור בקריאה נפרדת, ויתרנו עליה בהדגמה
                low_cost=code in {"W6", "FR", "U2", "VY", "PC", "FZ"},
                source="google_flights",
            )
        )
    return sorted(offers, key=lambda o: o.price)


# =========================
# PUBLIC API
# =========================
def provider_name() -> str:
    if FLIGHT_PROVIDER == "serpapi" and SERPAPI_KEY:
        return "serpapi"
    return "mock"


def search(origin: str, destination: str, day: str, return_date: str | None, passengers: int = 1) -> list[Offer]:
    """מחפש טיסות לתאריך אחד. המחיר שמוחזר הוא לכל הנוסעים יחד."""
    if provider_name() == "serpapi":
        try:
            return _serpapi_day(origin, destination, day, return_date, passengers)
        except Exception as error:  # noqa: BLE001
            print(f"[flight_data] SerpApi failed, falling back to mock: {error}")
    return _mock_day(origin, destination, day, return_date, passengers)


def shift(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def baggage_fee(offer: dict) -> int:
    """בחברות לואו-קוסט המחיר הסופי בהזמנה כולל כבודה, ולכן הוא עולה."""
    if not offer.get("low_cost"):
        return 0
    legs = 2 if offer.get("inbound") else 1
    return 35 * legs


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")
