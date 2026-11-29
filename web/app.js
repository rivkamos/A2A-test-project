// הקליינט: מציג את השיחה, את מצב הנסיעה, ואת כל מה שעובר בין הסוכנים.
// כל הלוגיקה של הסוכנים יושבת בשרת. כאן רק מציגים אירועים שמגיעים ב-SSE.

const $ = (id) => document.getElementById(id);
let sid = localStorage.getItem("skypact-sid") || newSid();
let state = { trip: {}, prefs: {} };
let lifecycle = [];
let lastTaskId = null;

const CITY = {
  FCO: "רומא", ATH: "אתונה", LCA: "לרנקה", MXP: "מילאנו", CDG: "פריז", LHR: "לונדון", BCN: "ברצלונה",
  MAD: "מדריד", BER: "ברלין", PRG: "פראג", BUD: "בודפשט", VIE: "וינה", AMS: "אמסטרדם", LIS: "ליסבון",
  TBS: "טביליסי", DXB: "דובאי", JFK: "ניו יורק", BKK: "בנגקוק",
};
const AIRLINE_COLORS = ["#6b4fd8", "#2a3358", "#1f9d6b", "#c27c0e", "#c6414d", "#3a7bd5", "#8e44ad", "#16a085"];
const EXPLAIN = {
  TASK_STATE_SUBMITTED: "המשימה נפתחה וקיבלה taskId.",
  TASK_STATE_WORKING: "הסוכן עובד. עדכוני סטטוס מגיעים בזרם (SSE).",
  TASK_STATE_INPUT_REQUIRED: "הסוכן עצר ומחכה לתשובה. ה-Task לא נסגר: התשובה תישלח עם אותו taskId.",
  TASK_STATE_COMPLETED: "מצב סופי: המשימה נסגרה, והתוצר שמור עליה כ-Artifact.",
  TASK_STATE_CANCELED: "מצב סופי: המשימה בוטלה (CancelTask).",
  TASK_STATE_REJECTED: "מצב סופי: הסוכן סירב לבקשה.",
  TASK_STATE_FAILED: "מצב סופי: המשימה נכשלה.",
};

function newSid() {
  const id = crypto.randomUUID ? crypto.randomUUID() : String(Date.now());
  localStorage.setItem("skypact-sid", id);
  return id;
}
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const shortId = (id) => (id ? id.slice(0, 8) : "-");
const stateShort = (s) => (s || "").replace("TASK_STATE_", "");
const fmtDate = (d) => (d ? `${d.slice(8, 10)}/${d.slice(5, 7)}` : "?");
const hm = (m) => {
  const h = Math.floor(m / 60), mm = m % 60;
  if (!h) return `${mm} ד'`;
  return mm ? `${h} ש' ${mm} ד'` : `${h} ש'`;
};

// ---------- שליחה לשרת ----------
async function send(text, patch = null) {
  $("emptyChat")?.remove();
  await fetch("/api/message", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sid, text, patch }),
  });
}

$("composer").addEventListener("submit", (e) => {
  e.preventDefault();
  const text = $("input").value.trim();
  if (!text) return;
  $("input").value = "";
  send(text);
});
document.querySelectorAll(".scenario").forEach((b) => b.addEventListener("click", () => send(b.dataset.text)));
$("resetBtn").addEventListener("click", () => {
  sid = newSid();
  location.reload();
});
$("onlyA2A").addEventListener("change", (e) => $("log").classList.toggle("only-a2a", e.target.checked));

// תקציב: שולחים רק כשמשחררים את הסליידר
$("budget").addEventListener("input", (e) => ($("budgetValue").textContent = `${e.target.value}$`));
$("budget").addEventListener("change", (e) => {
  const v = Number(e.target.value);
  send(`מעדכנת תקציב ל-${v}$`, { intent: "update", max_price: v });
  $("budget").parentElement.classList.add("flash");
  setTimeout(() => $("budget").parentElement.classList.remove("flash"), 800);
});

// העדפות
document.querySelectorAll(".seg").forEach((seg) => {
  seg.addEventListener("click", (e) => {
    const btn = e.target.closest("button");
    if (!btn) return;
    const key = seg.dataset.pref;
    const raw = btn.dataset.v;
    if (key === "auto_stretch_pct") {
      send("", { intent: "prefs", auto_stretch_pct: Number(raw) });
      return;
    }
    const labels = {
      allow_layovers: { true: "עצירות ביניים מקובלות עליי", false: "רק טיסות ישירות", null: "" },
      flex: { true: "אני גמישה בתאריכים", false: "התאריכים קבועים", null: "" },
    };
    if (raw === "null") send("", { intent: "prefs", clear: [key] });
    else send(labels[key][raw], { intent: "prefs", [key]: raw === "true" });
  });
});

// ---------- קבלת אירועים ----------
function connect() {
  const es = new EventSource(`/api/events?sid=${encodeURIComponent(sid)}`);
  es.onmessage = (m) => handle(JSON.parse(m.data));
  es.onerror = () => {
    es.close();
    setTimeout(connect, 1500);
  };
}

function handle(ev, replay = false) {
  switch (ev.type) {
    case "hello":
      $("log").innerHTML = "";
      $("messages").querySelectorAll(":scope > :not(#emptyChat)").forEach((n) => n.remove());
      lifecycle = [];
      setMode(ev);
      renderCards(ev.cards);
      (ev.history || []).forEach((h) => handle(h, true));
      if ((ev.history || []).some((h) => h.type === "chat")) $("emptyChat")?.remove();
      break;
    case "chat": addChat(ev); break;
    case "decision": addDecision(ev); break;
    case "progress": addProgress(ev); break;
    case "a2a": addA2A(ev, replay); break;
    case "nlu": addNLU(ev); break;
    case "state": renderState(ev); break;
    case "offers": renderOffers(ev); break;
    case "booking": renderBooking(ev.booking); break;
    case "hotels": renderHotels(ev); break;
  }
}

function setMode(ev) {
  $("nluBadge").textContent = ev.llm ? `NLU: ${ev.model}` : "NLU: כללים (בלי מפתח)";
  const flight = ev.cards.find((c) => c.skills?.some((s) => s.id === "search_flights"));
  const hotel = ev.cards.find((c) => c.skills?.some((s) => s.id === "search_hotels"));
  $("node-flight").classList.toggle("offline", !flight);
  $("node-hotel").classList.toggle("offline", !hotel);
  $("flightSub").textContent = flight ? `Remote Agent · ${portOf(flight)}` : "לא נמצא. הוא רץ?";
  $("hotelSub").textContent = hotel ? `Remote Agent · ${portOf(hotel)}` : "לא נמצא. הוא רץ?";
}
const portOf = (card) => {
  const url = card.supportedInterfaces?.[0]?.url || "";
  return url.replace("http://127.0.0.1", "") || url;
};

function renderCards(cards) {
  $("cardCount").textContent = cards.length;
  $("cardList").innerHTML = cards
    .map(
      (c, i) => `<div class="card-item">
        <b>${esc(c.name)}</b> <span class="mono tiny">${esc(c.supportedInterfaces?.[0]?.url)}/.well-known/agent-card.json</span>
        <div class="tiny">${esc(c.description)}</div>
        <div class="skills">${(c.skills || []).map((s) => `<span class="skill" title="${esc(s.description)}">${esc(s.id)}</span>`).join("")}</div>
      </div>`
    )
    .join("");
  cards.forEach((c) =>
    addEntry({ cls: "card", dir: "GET", method: "agent-card.json", text: `${c.name}: ${(c.skills || []).map((s) => s.id).join(", ")}`, raw: c })
  );
}

// ---------- צ'אט ----------
function scrollChat() {
  const m = $("messages");
  m.scrollTop = m.scrollHeight;
}
function addChat(ev) {
  $("emptyChat")?.remove();
  if (ev.role === "customer" && !ev.text) return;
  const box = $("messages");
  // ברגע שיש הודעה חדשה, הכפתורים הקודמים כבר לא רלוונטיים
  box.querySelectorAll(".chip").forEach((c) => (c.disabled = true));
  const isQuestion = ev.role === "planner" && ev.text.startsWith("סוכן הטיסות שואל:");
  const el = document.createElement("div");
  el.className = `msg ${ev.role}${isQuestion ? " question" : ""}`;
  el.textContent = isQuestion ? ev.text.replace("סוכן הטיסות שואל: ", "") : ev.text;
  box.appendChild(el);
  if (ev.chips?.length) {
    const chips = document.createElement("div");
    chips.className = "chips";
    ev.chips.forEach((c) => {
      const b = document.createElement("button");
      b.className = "chip";
      b.textContent = c.label;
      b.onclick = () => send(c.label, c.patch);
      chips.appendChild(b);
    });
    box.appendChild(chips);
  }
  pulse("customer", ev.role === "customer" ? "out" : "in");
  scrollChat();
}
function addDecision(ev) {
  const el = document.createElement("div");
  el.className = `decision${ev.auto ? " auto" : ""}`;
  el.innerHTML = `<b>${ev.auto ? "🤖 החלטה עצמאית" : "🧠 החלטת המתכנן"}</b>${esc(ev.text)}`;
  $("messages").appendChild(el);
  scrollChat();
}
function addProgress(ev) {
  const el = document.createElement("div");
  el.className = "progress";
  el.textContent = `${ev.agent}: ${ev.text}`;
  $("messages").appendChild(el);
  scrollChat();
}

// ---------- Inspector ----------
function highlight(obj) {
  return esc(JSON.stringify(obj, null, 2))
    .replace(/&quot;([^&]*?)&quot;(?=:)/g, '<span class="k">"$1"</span>')
    .replace(/: &quot;(.*?)&quot;/g, ': <span class="s">"$1"</span>')
    .replace(/: (-?\d+\.?\d*)/g, ': <span class="n">$1</span>');
}
function addEntry({ cls, dir, method, state: st, task, text, raw, explain }) {
  const el = document.createElement("div");
  el.className = `entry ${cls}`;
  el.innerHTML = `
    <div class="entry-head">
      <span class="dir ${cls}">${esc(dir)}</span>
      <span class="entry-sum"><span class="method">${esc(method)}</span>${task ? ` <span class="mono tiny">task ${shortId(task)}</span>` : ""}
        <span class="text">${esc(text)}</span></span>
      ${st ? `<span class="state-pill st-${stateShort(st)}">${stateShort(st)}</span>` : "<span></span>"}
    </div>
    ${explain ? `<div class="explain">${esc(explain)}</div>` : ""}
    <pre class="raw">${highlight(raw)}</pre>`;
  el.querySelector(".entry-head").onclick = () => el.classList.toggle("open");
  const log = $("log");
  log.appendChild(el);
  log.scrollTop = log.scrollHeight;
}
function addA2A(ev, replay) {
  const target = ev.agent.startsWith("Hotel") ? "hotel" : "flight";
  const out = ev.direction === "out";
  const explainable = !out && ev.method === "status_update" && ["TASK_STATE_INPUT_REQUIRED", "TASK_STATE_COMPLETED", "TASK_STATE_CANCELED"].includes(ev.state);
  addEntry({
    cls: out ? "out" : "in",
    dir: out ? `Planner → ${ev.agent.split(" ")[0]}` : `${ev.agent.split(" ")[0]} → Planner`,
    method: ev.method,
    state: ev.state,
    task: ev.task_id,
    text: ev.summary,
    raw: ev.raw,
    explain: explainable || (!out && ev.method === "task" && ev.state === "TASK_STATE_CANCELED") ? EXPLAIN[ev.state] : "",
  });
  if (!replay) pulse(target, out ? "out" : "in");
  if (target === "flight" && ev.state && ev.task_id) trackLifecycle(ev.task_id, ev.state);
}
function addNLU(ev) {
  const mode = { llm: "LLM", rules: "כללים", ui: "כפתור בממשק" }[ev.mode] || ev.mode;
  const fields = Object.entries(ev.result || {})
    .filter(([k, v]) => v !== null && v !== undefined && k !== "reply")
    .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`)
    .join(" · ");
  addEntry({ cls: "nlu", dir: "NLU", method: `הבנת הלקוח (${mode})`, text: fields, raw: ev.result });
}

// ---------- דיאגרמה ----------
function pulse(target, dir) {
  const wire = $(`wire-${target}`);
  const node = $(`node-${target === "customer" ? "planner" : target}`);
  if (!wire) return;
  const p = wire.querySelector(".pulse");
  p.className = "pulse";
  void p.offsetWidth; // restart animation
  p.classList.add(dir === "out" ? "go-out" : "go-in");
  node.classList.add("active");
  clearTimeout(node._t);
  node._t = setTimeout(() => node.classList.remove("active"), 700);
}
function trackLifecycle(taskId, st) {
  if (taskId !== lastTaskId) {
    lastTaskId = taskId;
    lifecycle = [];
  }
  if (lifecycle[lifecycle.length - 1] !== st) lifecycle.push(st);
  $("lifecycle").innerHTML =
    `<span class="lc-label">מחזור החיים של task ${shortId(taskId)}:</span>` +
    lifecycle.map((s) => `<span class="state-pill st-${stateShort(s)}">${stateShort(s)}</span>`).join('<span class="arrow">←</span>');
}

// ---------- מצב הנסיעה ----------
function renderState(ev) {
  state = ev;
  const t = ev.trip || {};
  $("tsDest").textContent = t.destination ? `${CITY[t.destination] || t.destination} (${t.destination})` : "-";
  $("tsDates").textContent = t.depart_date ? `${fmtDate(t.depart_date)}${t.return_date ? " – " + fmtDate(t.return_date) : " (כיוון אחד)"}` : "-";
  $("tsPax").textContent = t.passengers || 1;
  if (t.max_price) {
    $("budgetValue").textContent = `${t.max_price}$`;
    if (document.activeElement !== $("budget")) {
      if (t.max_price > Number($("budget").max)) $("budget").max = Math.ceil(t.max_price / 500) * 500;
      $("budget").value = t.max_price;
    }
  }
  const prefs = ev.prefs || {};
  document.querySelectorAll(".seg").forEach((seg) => {
    const v = String(prefs[seg.dataset.pref] ?? "null");
    seg.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.v === v));
  });
  $("ctxBadge").textContent = `contextId: ${shortId(ev.context_id)}`;
  const ft = ev.flight_task;
  $("flightState").className = `state-pill ${ft ? "st-" + stateShort(ft.state) : ""}`;
  $("flightState").textContent = ft ? stateShort(ft.state) : "אין משימה";
  $("flightTask").textContent = `taskId: ${shortId(ft?.id)}`;
  $("budgetNote").textContent = ev.pending
    ? "⏳ יש שאלה פתוחה: תקציב חדש יישלח לאותו Task (אותו taskId)"
    : ft
      ? "תקציב חדש = Task חדש באותו contextId"
      : "הזיזי ושחררי: התקציב החדש יישלח לסוכן הטיסות";
}

function legHtml(leg, label) {
  if (!leg) return "";
  const via = leg.stops ? ` · דרך ${leg.via.join(", ")} (המתנה ${hm(leg.layover_min)})` : "";
  return `<div class="leg">${label} ${fmtDate(leg.date)} · <span class="mono">${leg.depart_time} → ${leg.arrive_time}</span> · ${hm(leg.duration_min)}${via}</div>`;
}
function renderOffers(ev) {
  $("offersNote").textContent = ev.provider ? `מקור: ${ev.provider === "mock" ? "נתונים מדומים" : "Google Flights"}` : "";
  if (ev.provider) $("dataBadge").textContent = `נתונים: ${ev.provider}`;
  const offers = ev.offers || [];
  if (!offers.length) {
    $("offers").innerHTML = `<div class="placeholder">${esc(ev.note || "אין הצעות")}</div>`;
    return;
  }
  $("booking").innerHTML = "";
  $("offers").innerHTML = offers
    .map((o, i) => {
      const color = AIRLINE_COLORS[[...o.airline_code].reduce((a, c) => a + c.charCodeAt(0), 0) % AIRLINE_COLORS.length];
      const stops = o.stops === 0 ? `<span class="tag direct">ישירה</span>` : `<span class="tag stops">${o.stops === 1 ? "עצירה אחת" : o.stops + " עצירות"}</span>`;
      return `<div class="offer ${i === 0 ? "best" : ""}">
        <div class="al" style="background:${color}">${esc(o.airline_code)}</div>
        <div class="offer-main">
          <div class="offer-title">${i + 1}. ${esc(o.airline)} ${stops} ${o.low_cost ? '<span class="tag lcc">לואו-קוסט</span>' : ""} ${i === 0 ? '<span class="tag best">הכי זול</span>' : ""}</div>
          <div class="legs">${legHtml(o.outbound, "הלוך")}${legHtml(o.inbound, "חזור")}</div>
        </div>
        <div class="offer-side">
          <div class="price">${o.price}$</div>
          <button class="pick" data-i="${i + 1}">בחירה</button>
        </div>
      </div>`;
    })
    .join("");
  $("offers").querySelectorAll(".pick").forEach((b) =>
    b.addEventListener("click", () => send(`אני רוצה את אפשרות ${b.dataset.i}`, { intent: "select", select_index: Number(b.dataset.i) }))
  );
}
function renderBooking(b) {
  const o = b.offer;
  $("booking").innerHTML = `<div class="ticket">
    <div class="ticket-main">
      <div class="tiny" style="color:#a8b0d0">BOARDING PASS · ${esc(o.airline)}</div>
      <div class="t-route">${esc(o.origin)} ✈ ${esc(o.destination)}</div>
      <div>${fmtDate(o.outbound.date)} · ${o.outbound.depart_time}${o.inbound ? ` · חזור ${fmtDate(o.inbound.date)}` : ""}</div>
    </div>
    <div class="ticket-side"><div><div class="tiny" style="color:#e4def8">קוד הזמנה</div><div class="pnr">${esc(b.pnr)}</div><div>${b.final_price}$</div></div></div>
  </div>`;
  $("booking").scrollIntoView({ behavior: "smooth", block: "nearest" });
}
function renderHotels(ev) {
  const labels = ev.labels || {};
  const wanted = ev.wanted || [];
  const wantedText = wanted.length ? ` · לפי: ${wanted.map((w) => labels[w] || w).join(", ")}` : "";
  $("hotels").innerHTML = `<div class="results-head"><h3>🏨 מלונות ב${esc(ev.city)} (מ-Hotel Agent)</h3><span class="hint">${esc(wantedText)}</span></div>
    <div class="hotel-list">${ev.hotels
      .map((h) => {
        // קודם ההעדפות שהלקוח ביקש (מסומנות), אחר כך שאר המתקנים
        const tags = [
          ...(h.matched || []).map((a) => `<span class="tag direct">✓ ${esc(labels[a] || a)}</span>`),
          ...(h.missing || []).map((a) => `<span class="tag lcc">✗ ${esc(labels[a] || a)}</span>`),
          ...(h.amenities || []).filter((a) => !wanted.includes(a)).map((a) => `<span class="tag plain">${esc(labels[a] || a)}</span>`),
        ].join("");
        return `<div class="hotel"><div class="h-name">${esc(h.name)}</div>
        <div class="h-meta">${"★".repeat(h.stars)} · ${esc(h.area)} · ${h.rating}</div>
        <div class="h-tags">${tags}</div>
        <div class="h-price">${h.per_night}$ ללילה</div><div class="h-meta">${h.total}$ ל-${h.nights} לילות</div></div>`;
      })
      .join("")}</div>`;
  $("hotels").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

connect();
