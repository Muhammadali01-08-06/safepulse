"""SafePulse (PulseShield) UI backend - FastAPI.
Har endpoint UI ki ek screen ko data deta hai. Data abhi memory mein hai;
Firestore sync ke liye neeche save_alert() mein hook diya hua hai."""
import copy
import json
import os
import time
import math
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI(title="SafePulse Backend")
app.add_middleware(CORSMiddleware, allow_origins=["*"],
                   allow_methods=["*"], allow_headers=["*"])

COUNTDOWN_SECONDS = 15
NEARBY_RADIUS_KM = 5  # is se kareeb rishtedar "nearby" mane jayenge

# Medical aur police ke liye numbers/webhooks (env se). Set na hon to simulate hota hai.
POLICE_PHONE = os.getenv("POLICE_PHONE")
MEDICAL_PHONE = os.getenv("MEDICAL_PHONE")
POLICE_WEBHOOK = os.getenv("POLICE_WEBHOOK_URL")
MEDICAL_WEBHOOK = os.getenv("MEDICAL_WEBHOOK_URL")
# Live tracking link ka base. Doosre log tab dekh sakein jab ye public URL ho (ngrok/deploy).
TRACK_BASE_URL = os.getenv("TRACK_BASE_URL", "").rstrip("/")  # khali ho to request ka host use hota hai
CURRENT_BASE = "http://127.0.0.1:8000"

# Kis emergency par kaun notify hoga
ROUTING = {
    "accident": ["relatives", "medics", "police"],
    "earthquake": ["relatives", "medics"],
    "sos": ["relatives", "medics", "police"],
    "snatch": ["relatives", "police"],
    "power_off": ["relatives", "police"],
}

# ---------------- In-memory data (UI ke sample data ke mutabiq) ----------------
STATE = {
    "user": {"name": "Ali Khan"},
    "location": {"lat": 33.7215, "lng": 73.0433,
                 "label": "Sector F-7/2, Islamabad", "accuracy_m": 4},
    "battery_pct": 84,
    "offline_sms_ready": True,
    "sensors": {"accident": True, "earthquake": True,
                "voice_shake": True, "anti_snatch": True},
    "medical_id": {"blood_type": "O+", "allergies": "Penicillin",
                   "notes": "Mild asthma; carries rescue inhaler. "
                            "Notify spouse first if unresponsive."},
    "contacts": [
        {"id": 1, "name": "Amina Tariq", "phone": "+923005148290",
         "channel": "SMS + WhatsApp", "priority": 1, "relation": "Spouse", "lat": 33.7230, "lng": 73.0450},
        {"id": 2, "name": "Bilal Ahmed", "phone": "+923218492014",
         "channel": "SMS Fallback", "priority": 2, "relation": "Brother", "lat": 33.6844, "lng": 73.0479},
        {"id": 3, "name": "Dr. Nadia Khan", "phone": "+923339104421",
         "channel": "WhatsApp", "priority": 3, "relation": "Doctor"},
    ],
    "shield": {"snatch_jerk": True, "bluetooth_alert": True,
               "fake_poweroff": True, "last_gasp": True},
    "settings": {"sensitivity": "Balanced", "theme": "System",
                 "quake_radius_km": 150},
    "responders": {
        "police": {"name": "Police Station (15)", "detail": "Kohsar PS",
                   "distance_km": 0.8},
        "ambulance": {"name": "Rescue 1122 Ambulance", "eta_min": 4},
    },
}
ALERTS: dict[str, dict] = {}
DEFAULT_STATE = copy.deepcopy(STATE)

EMERGENCY_TITLES = {
    "accident": "Impact Detected - Accident",
    "earthquake": "Earthquake Detected",
    "snatch": "Phone Snatch Detected",
    "sos": "Manual SOS",
    "power_off": "Power-Off Attempt",
}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


# ---------------- Persistent storage (Vercel ke liye zaroori) ----------------
# Vercel par har request alag instance par ja sakti hai, isliye memory mein rakha data gum ho jata hai.
# Upstash Redis ke env vars set hon to poori state wahan save/load hoti hai. Na hon to sirf memory (local).
STORE_URL = os.getenv("UPSTASH_REDIS_REST_URL") or os.getenv("KV_REST_API_URL")
STORE_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN") or os.getenv("KV_REST_API_TOKEN")
STORE_KEY = "safepulse:state"


async def redis_cmd(cmd):
    async with httpx.AsyncClient(timeout=5) as c:
        r = await c.post(STORE_URL, headers={"Authorization": f"Bearer {STORE_TOKEN}"}, json=cmd)
        r.raise_for_status()
        return r.json().get("result")


def snapshot():
    return json.dumps({"state": STATE, "alerts": ALERTS}, sort_keys=True)


@app.middleware("http")
async def persist_and_base(request, call_next):
    global CURRENT_BASE
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    if host:
        CURRENT_BASE = f"{proto}://{host}"
    if not (STORE_URL and STORE_TOKEN) or not request.url.path.startswith("/api"):
        return await call_next(request)
    before = None
    try:
        raw = await redis_cmd(["GET", STORE_KEY])
        if raw:
            data = json.loads(raw)
            STATE.clear(); STATE.update(data["state"])
            ALERTS.clear(); ALERTS.update(data["alerts"])
        before = snapshot()
    except Exception as e:
        print("Store load failed:", e)
    response = await call_next(request)
    if before is not None:  # load fail hua ho to purana data overwrite na ho
        try:
            after = snapshot()
            if after != before:
                await redis_cmd(["SET", STORE_KEY, after])
        except Exception as e:
            print("Store save failed:", e)
    return response


# ---------------- Alert engine ----------------
def save_alert(alert):
    """Yahan Firestore sync laga sakte hain:
    firestore.client().collection('alerts').document(alert['alertId']).set(alert)"""
    ALERTS[alert["alertId"]] = alert


def add_event(alert, text):
    alert["timeline"].append({"time": datetime.now().strftime("%H:%M:%S"),
                              "text": text})


def km(lat1, lng1, lat2, lng2):
    """Do GPS points ke darmiyan doori (haversine)."""
    r = 6371
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def maps_link(alert):
    loc = alert["location"]
    return f"https://maps.google.com/?q={loc['lat']},{loc['lng']}"


def tracking_link(alert):
    return f"{TRACK_BASE_URL or CURRENT_BASE}/track/{alert['alertId']}"


def sms(to, body):
    sid, token, frm = (os.getenv("TWILIO_SID"), os.getenv("TWILIO_TOKEN"),
                       os.getenv("TWILIO_FROM"))
    if not (sid and token and frm):
        return "simulated"
    try:
        from twilio.rest import Client
        Client(sid, token).messages.create(to=to, from_=frm, body=body)
        return "sent"
    except Exception as e:
        print("SMS failed:", to, e)
        return "failed"


def post_webhook(url, payload):
    try:
        httpx.post(url, json=payload, timeout=6).raise_for_status()
        return "sent"
    except Exception as e:
        print("Webhook failed:", url, e)
        return "failed"


def notify_relatives(alert):
    """API 1: rishtedaron ko location. Jo kareeb hain unhein pehle aur alag message."""
    loc = alert["location"]
    rows = []
    for c in STATE["contacts"]:
        d = None
        if c.get("lat") is not None and c.get("lng") is not None:
            d = km(loc["lat"], loc["lng"], c["lat"], c["lng"])
        rows.append((c, d))
    rows.sort(key=lambda r: (r[1] is None, r[1] or 0, r[0]["priority"]))
    out = []
    for c, d in rows:
        nearby = d is not None and d <= NEARBY_RADIUS_KM
        body = (f"EMERGENCY: {alert['userName']} needs help "
                f"({alert['emergencyType']}). Battery: {alert['batteryPct']}%. "
                f"Location: {maps_link(alert)} Live: {tracking_link(alert)}")
        if nearby:
            body += f" -- Aap sirf {d:.1f} km door hain, jaldi pohanchein."
        out.append({"name": c["name"], "relation": c.get("relation"),
                    "distance_km": round(d, 1) if d is not None else None,
                    "nearby": nearby, "status": sms(c["phone"], body)})
    return {"count": len(out), "nearby": sum(r["nearby"] for r in out), "contacts": out}


def notify_medics(alert):
    """API 2: medical/ambulance ko location + medical details."""
    m = STATE["medical_id"]
    payload = {"alertId": alert["alertId"], "type": alert["emergencyType"],
               "patient": alert["userName"], "bloodType": m["blood_type"],
               "allergies": m["allergies"], "notes": m["notes"],
               "location": alert["location"], "mapsLink": maps_link(alert),
               "trackLink": tracking_link(alert)}
    body = (f"MEDICAL EMERGENCY: {alert['userName']} ({alert['emergencyType']}). "
            f"Blood: {m['blood_type']}. Allergies: {m['allergies']}. "
            f"Notes: {m['notes']} Location: {maps_link(alert)} Live: {tracking_link(alert)}")
    res = {"sms": sms(MEDICAL_PHONE, body) if MEDICAL_PHONE else "simulated",
           "webhook": post_webhook(MEDICAL_WEBHOOK, payload) if MEDICAL_WEBHOOK else "simulated"}
    return res


def notify_police(alert):
    """API 3: police ko location (medical details nahi)."""
    payload = {"alertId": alert["alertId"], "type": alert["emergencyType"],
               "trigger": alert["triggerSource"], "victim": alert["userName"],
               "location": alert["location"], "mapsLink": maps_link(alert),
               "trackLink": tracking_link(alert), "time": alert["createdAt"]}
    body = (f"POLICE ALERT: {alert['emergencyType']} - {alert['userName']}. "
            f"Location: {maps_link(alert)} Live: {tracking_link(alert)}")
    return {"sms": sms(POLICE_PHONE, body) if POLICE_PHONE else "simulated",
            "webhook": post_webhook(POLICE_WEBHOOK, payload) if POLICE_WEBHOOK else "simulated"}


def dispatch_all(alert):
    routes = ROUTING.get(alert["emergencyType"], ["relatives", "medics", "police"])
    alert["responderType"] = [r for r in ("police", "ambulance")
                              if (r == "police" and "police" in routes)
                              or (r == "ambulance" and "medics" in routes)]
    d = {}
    if "relatives" in routes:
        d["relatives"] = notify_relatives(alert)
        add_event(alert, f"Relatives notified ({d['relatives']['count']}, "
                         f"{d['relatives']['nearby']} nearby)")
    if "medics" in routes:
        d["medics"] = notify_medics(alert)
        add_event(alert, "Medical team alerted with Medical ID")
    if "police" in routes:
        d["police"] = notify_police(alert)
        add_event(alert, "Police alerted with live location")
    alert["dispatch"] = d


def refresh(alert):
    """Countdown khatam hote hi alert dispatch ho jata hai."""
    if alert["status"] == "countdown":
        elapsed = time.time() - alert["_start"]
        if elapsed >= COUNTDOWN_SECONDS:
            alert["status"] = "active"
            add_event(alert, "Alert Sent")
            dispatch_all(alert)
            add_event(alert, f"Responder En Route - ETA "
                             f"{STATE['responders']['ambulance']['eta_min']} min")
    return alert


def public(alert):
    refresh(alert)
    remaining = 0
    if alert["status"] == "countdown":
        remaining = max(0, round(COUNTDOWN_SECONDS - (time.time() - alert["_start"])))
    out = {k: v for k, v in alert.items() if not k.startswith("_")}
    out["remainingSeconds"] = remaining
    out["title"] = EMERGENCY_TITLES.get(alert["emergencyType"], "Emergency")
    out["dispatchPreview"] = {
        "police": {**STATE["responders"]["police"],
                   "status": "Dispatched" if alert["status"] == "active" else "Pending"},
        "ambulance": {**STATE["responders"]["ambulance"],
                      "status": "Sending SMS" if alert["status"] == "active" else "Pending"},
        "contacts": {"names": [c["name"].split()[0] for c in STATE["contacts"]],
                     "count": len(STATE["contacts"]),
                     "status": "Sent" if alert["status"] == "active" else "Pending"},
    }
    return out


def create_alert(emergency_type, trigger_source, immediate=False):
    aid = "alt_" + uuid.uuid4().hex[:6]
    alert = {
        "alertId": aid,
        "userName": STATE["user"]["name"],
        "bloodType": STATE["medical_id"]["blood_type"],
        "emergencyType": emergency_type,
        "triggerSource": trigger_source,
        "status": "countdown",
        "location": {"lat": STATE["location"]["lat"], "lng": STATE["location"]["lng"]},
        "batteryPct": STATE["battery_pct"],
        "contactsNotified": [c["phone"] for c in STATE["contacts"]],
        "responderType": ["police", "ambulance"],
        "createdAt": now_iso(),
        "timeline": [],
        "trail": [{"lat": STATE["location"]["lat"], "lng": STATE["location"]["lng"],
                   "t": now_iso()}],
        "_start": time.time() - (COUNTDOWN_SECONDS if immediate else 0),
    }
    add_event(alert, "Alert triggered")
    save_alert(alert)
    return alert


# ---------------- Schemas ----------------
class TriggerIn(BaseModel):
    emergencyType: str = "sos"
    triggerSource: str = "manual_sos"


class ContactIn(BaseModel):
    name: str
    phone: str
    channel: str = "SMS"
    priority: int = 99
    relation: str = "Family"
    lat: Optional[float] = None
    lng: Optional[float] = None


class MedicalIn(BaseModel):
    blood_type: Optional[str] = None
    allergies: Optional[str] = None
    notes: Optional[str] = None


class LocationIn(BaseModel):
    lat: Optional[float] = None
    lng: Optional[float] = None
    label: Optional[str] = None
    accuracy_m: Optional[int] = None
    battery_pct: Optional[int] = None


@app.get("/", include_in_schema=False)
def root():
    """Seedha base link kholne par home screen par bhej do."""
    return RedirectResponse("/ui/home_protection_dashboard/code.html")


# ---------------- 1. Home Protection Dashboard ----------------
@app.get("/api/dashboard")
def dashboard():
    s = STATE["sensors"]
    return {
        "location": STATE["location"],
        "batteryPct": STATE["battery_pct"],
        "offlineSmsReady": STATE["offline_sms_ready"],
        "sensors": s,
        "sensorsArmed": f"{sum(s.values())} / {len(s)} Armed",
    }


@app.put("/api/location")
def update_location(loc: LocationIn):
    """Browser/phone ka live GPS yahan aata hai. Chalte alerts ke trail mein bhi judta hai."""
    STATE["location"].update({k: v for k, v in
                              loc.model_dump(exclude={"battery_pct"}).items()
                              if v is not None})
    STATE["location"]["updatedAt"] = now_iso()
    if loc.battery_pct is not None:
        STATE["battery_pct"] = loc.battery_pct
    if loc.lat is not None and loc.lng is not None:
        for a in ALERTS.values():
            if a["status"] in ("countdown", "active"):
                a["trail"].append({"lat": loc.lat, "lng": loc.lng, "t": now_iso()})
                del a["trail"][:-300]
    return STATE["location"]


@app.put("/api/sensors/{name}")
def toggle_sensor(name: str, enabled: bool):
    if name not in STATE["sensors"]:
        raise HTTPException(404, "Unknown sensor")
    STATE["sensors"][name] = enabled
    return STATE["sensors"]


# ---------------- 2. SOS + 15s countdown ----------------
@app.post("/api/sos/trigger")
def trigger(body: TriggerIn):
    return public(create_alert(body.emergencyType, body.triggerSource))


@app.get("/api/alerts/{alert_id}")
def get_alert(alert_id: str):
    if alert_id not in ALERTS:
        raise HTTPException(404, "Alert not found")
    return public(ALERTS[alert_id])


@app.post("/api/alerts/{alert_id}/cancel")
def cancel(alert_id: str):
    a = ALERTS.get(alert_id)
    if not a:
        raise HTTPException(404, "Alert not found")
    refresh(a)
    if a["status"] != "countdown":
        raise HTTPException(409, "Countdown khatam ho chuka, alert ja chuka hai")
    a["status"] = "cancelled"
    add_event(a, "Cancelled by user (I am safe)")
    return public(a)


# ---------------- 3. Live Tracking + Responder Map ----------------
@app.get("/api/alerts/{alert_id}/tracking")
def tracking(alert_id: str):
    a = ALERTS.get(alert_id)
    if not a:
        raise HTTPException(404, "Alert not found")
    p = public(a)
    return {
        "status": p["status"],
        "location": STATE["location"],
        "timeline": p["timeline"],
        "responders": STATE["responders"],
        "bloodType": a["bloodType"],
        "batteryPct": STATE["battery_pct"],
        "accuracy_m": STATE["location"]["accuracy_m"],
    }


@app.post("/api/alerts/{alert_id}/safe")
def mark_safe(alert_id: str):
    a = ALERTS.get(alert_id)
    if not a:
        raise HTTPException(404, "Alert not found")
    a["status"] = "resolved"
    add_event(a, "User marked safe")
    return public(a)


@app.get("/api/responder/alerts")
def responder_alerts(type: Optional[str] = None):
    """Responder dashboard: ?type=police ya ?type=ambulance se filter."""
    return [public(a) for a in ALERTS.values()
            if refresh(a)["status"] == "active"
            and (type is None or type in a.get("responderType", []))]


# ---------------- 4. Contacts + Medical ID ----------------
@app.get("/api/contacts")
def get_contacts():
    return sorted(STATE["contacts"], key=lambda c: c["priority"])


@app.post("/api/contacts", status_code=201)
def add_contact(c: ContactIn):
    item = {"id": max([x["id"] for x in STATE["contacts"]] + [0]) + 1, **c.model_dump()}
    STATE["contacts"].append(item)
    return item


@app.put("/api/contacts/{cid}/location")
def contact_location(cid: int, loc: LocationIn):
    """Rishtedar ka phone apni location yahan bheje, to 'nearby' ka hisab lagta hai."""
    for c in STATE["contacts"]:
        if c["id"] == cid:
            if loc.lat is None or loc.lng is None:
                raise HTTPException(400, "lat aur lng dono chahiye")
            c["lat"], c["lng"] = loc.lat, loc.lng
            return c
    raise HTTPException(404, "Contact not found")


@app.delete("/api/contacts/{cid}")
def delete_contact(cid: int):
    STATE["contacts"] = [c for c in STATE["contacts"] if c["id"] != cid]
    return {"deleted": cid}


@app.get("/api/medical-id")
def get_medical():
    return STATE["medical_id"]


@app.put("/api/medical-id")
def update_medical(m: MedicalIn):
    STATE["medical_id"].update({k: v for k, v in m.model_dump().items() if v is not None})
    return STATE["medical_id"]


# ---------------- 5. Anti-Snatch Shield ----------------
@app.get("/api/shield")
def get_shield():
    return STATE["shield"]


@app.put("/api/shield/{feature}")
def set_shield(feature: str, enabled: bool):
    if feature not in STATE["shield"]:
        raise HTTPException(404, "Unknown feature")
    STATE["shield"][feature] = enabled
    return STATE["shield"]


@app.post("/api/shield/last-gasp")
def last_gasp():
    """Phone shutdown/3% battery par app ye call karti hai."""
    return public(create_alert("power_off", "last_gasp_ping", immediate=True))


# ---------------- 6. Earthquake Center + Settings ----------------
SAMPLE_QUAKES = [
    {"mag": 4.6, "place": "Hindu Kush Region", "distance": "118 km N",
     "depth_km": 140, "ago": "2h ago"},
    {"mag": 3.4, "place": "Swat Valley, KP", "distance": "94 km NW",
     "depth_km": 32, "ago": "9h ago"},
]


@app.get("/api/earthquakes")
async def earthquakes():
    radius = STATE["settings"]["quake_radius_km"]
    loc = STATE["location"]
    url = ("https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson"
           f"&latitude={loc['lat']}&longitude={loc['lng']}"
           f"&maxradiuskm={radius}&orderby=time&limit=10")
    try:
        async with httpx.AsyncClient(timeout=6) as c:
            feats = (await c.get(url)).json()["features"]
        quakes = []
        for f in feats:
            p, g = f["properties"], f["geometry"]["coordinates"]
            hrs = (time.time() * 1000 - p["time"]) / 3.6e6
            quakes.append({"mag": p["mag"], "place": p["place"],
                           "depth_km": round(g[2]), "ago": f"{hrs:.0f}h ago"})
        return {"source": "USGS live", "radius_km": radius, "quakes": quakes}
    except Exception:
        return {"source": "sample (USGS reachable nahi)", "radius_km": radius,
                "quakes": SAMPLE_QUAKES}


@app.get("/api/settings")
def get_settings():
    return STATE["settings"]


@app.put("/api/settings")
def update_settings(sensitivity: Optional[str] = None, theme: Optional[str] = None):
    if sensitivity:
        if sensitivity not in ("Low", "Balanced", "High"):
            raise HTTPException(400, "sensitivity: Low / Balanced / High")
        STATE["settings"]["sensitivity"] = sensitivity
    if theme:
        if theme not in ("Light", "Dark", "System"):
            raise HTTPException(400, "theme: Light / Dark / System")
        STATE["settings"]["theme"] = theme
    return STATE["settings"]


# ---------------- Hackathon Demo Mode ----------------
@app.post("/api/demo/{kind}")
def demo(kind: str):
    kinds = {"accident": ("accident", "demo_accident_impact"),
             "earthquake": ("earthquake", "demo_quake_m6_2"),
             "snatch": ("snatch", "demo_snatch_jerk")}
    if kind not in kinds:
        raise HTTPException(404, "kind: accident / earthquake / snatch")
    return public(create_alert(*kinds[kind]))


# ======================= EMBEDDED FRONTEND FILES =======================
APP_JS = r'''/* SafePulse - frontend <-> backend glue. Har page ye file load karta hai. */
(function () {
  const API = location.origin;
  const page = location.pathname;
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));

  async function api(path, method = 'GET', body) {
    const res = await fetch(API + path, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (!res.ok) throw new Error((await res.text()) || res.status);
    return res.json();
  }
  const getAlertId = () => sessionStorage.getItem('alertId');
  const setAlertId = (id) => sessionStorage.setItem('alertId', id);
  const go = (folder) => (location.href = '../' + folder + '/code.html');

  function replaceText(from, to) {
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (w.nextNode()) {
      if (w.currentNode.nodeValue.trim() === from)
        w.currentNode.nodeValue = w.currentNode.nodeValue.replace(from, to);
    }
  }

  // Alert shuru karke countdown page par jao
  async function startAlert(kind) {
    try {
      const a = kind
        ? await api('/api/demo/' + kind, 'POST')
        : await api('/api/sos/trigger', 'POST', { emergencyType: 'sos', triggerSource: 'manual_sos' });
      setAlertId(a.alertId);
      go('active_alert_15s_countdown');
    } catch (e) { alert('Backend se connect nahi hua: ' + e.message); }
  }

  // Toggles ko backend se sync karna (visual state ko pehle se bani script handle karti hai)
  function syncToggles(buttons, keys, getState, setState) {
    getState().then((st) => {
      buttons.forEach((b, i) => {
        const want = !!st[keys[i]];
        if ((b.getAttribute('aria-checked') === 'true') !== want) b.click();
      });
      buttons.forEach((b, i) =>
        b.addEventListener('click', () =>
          setTimeout(() => setState(keys[i], b.getAttribute('aria-checked') === 'true').catch(() => {}), 0)));
    }).catch(() => {});
  }

  // ---------- ASLI GPS + BATTERY (har page par) ----------
  if (navigator.geolocation) {
    let locNode = null;
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (w.nextNode()) if (w.currentNode.nodeValue.trim() === 'Sector F-7/2, Islamabad') locNode = w.currentNode;
    navigator.geolocation.watchPosition((p) => {
      const loc = { lat: p.coords.latitude, lng: p.coords.longitude,
                    accuracy_m: Math.round(p.coords.accuracy),
                    label: p.coords.latitude.toFixed(4) + ', ' + p.coords.longitude.toFixed(4) };
      api('/api/location', 'PUT', loc).catch(() => {});
      if (locNode) locNode.nodeValue = loc.label + ' (±' + loc.accuracy_m + ' m)';
    }, (err) => console.warn('GPS error:', err.message),
    { enableHighAccuracy: true, maximumAge: 5000 });
  }
  if (navigator.getBattery) navigator.getBattery().then((b) =>
    api('/api/location', 'PUT', { battery_pct: Math.round(b.level * 100) }).catch(() => {}));

  // ---------- HOME ----------
  if (page.includes('home_protection_dashboard')) {
    const sos = $('#sos-trigger-btn');
    if (sos) sos.addEventListener('click', (e) => { e.preventDefault(); startAlert(); });
    syncToggles($$('.sensor-toggle'), ['accident', 'earthquake', 'voice_shake', 'anti_snatch'],
      () => api('/api/dashboard').then((d) => d.sensors),
      (k, v) => api('/api/sensors/' + k + '?enabled=' + v, 'PUT'));
  }

  // ---------- COUNTDOWN ----------
  if (page.includes('active_alert_15s_countdown')) {
    const secs = $('#countdown-seconds'), ring = $('#countdown-ring'), badge = $('#event-badge-text');
    const cancelBtn = $('a[role="button"]');
    let id = getAlertId();
    const poll = async () => {
      try {
        if (!id) { const a = await api('/api/sos/trigger', 'POST', { emergencyType: 'accident', triggerSource: 'shake' }); id = a.alertId; setAlertId(id); }
        const a = await api('/api/alerts/' + id);
        if (badge) badge.textContent = a.title;
        if (a.status === 'countdown') {
          if (secs) secs.textContent = a.remainingSeconds + 's';
          if (ring) ring.style.strokeDashoffset = 502.65 * (1 - a.remainingSeconds / 15);
        } else if (a.status === 'active') {
          if (secs) secs.textContent = '0s';
          clearInterval(t); setTimeout(() => go('live_tracking_responder_map'), 1500);
        } else { clearInterval(t); go('home_protection_dashboard'); }
      } catch (e) { console.error(e); }
    };
    const t = setInterval(poll, 500); poll();
    if (cancelBtn) cancelBtn.addEventListener('click', async (e) => {
      e.preventDefault();
      try { await api('/api/alerts/' + id + '/cancel', 'POST'); } catch (err) {}
      go('home_protection_dashboard');
    });
  }

  // ---------- LIVE MAP ----------
  if (page.includes('live_tracking_responder_map')) {
    const id = getAlertId();
    const safeBtn = $('a[role="button"]');
    if (safeBtn) safeBtn.addEventListener('click', async (e) => {
      e.preventDefault();
      if (id) { try { await api('/api/alerts/' + id + '/safe', 'POST'); } catch (err) {} }
      go('home_protection_dashboard');
    });
    const mapSec = $('section[aria-label="Live Responder Vector Map"]');
    if (mapSec && id) {
      const f = document.createElement('iframe');
      f.src = '/track/' + id + '?embed=1';
      f.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;border:0;z-index:5';
      mapSec.appendChild(f);
      const share = document.createElement('button');
      share.textContent = 'Share live link';
      share.style.cssText = 'position:absolute;right:10px;bottom:10px;z-index:6;background:#2563eb;color:#fff;border:0;border-radius:8px;padding:8px 12px;font-size:13px';
      share.onclick = () => {
        const link = location.origin + '/track/' + id;
        (navigator.clipboard ? navigator.clipboard.writeText(link) : Promise.reject()).then(
          () => alert('Link copy ho gaya:\n' + link), () => prompt('Link copy karein:', link));
      };
      mapSec.appendChild(share);
    }
    if (id) api('/api/alerts/' + id + '/tracking').then((t) => {
      if (t.timeline[1]) replaceText('09:42:10', t.timeline[1].time);
      if (t.timeline[2]) replaceText('09:42:14', t.timeline[2].time);
      replaceText('84%', t.batteryPct + '%');
      replaceText('O+', t.bloodType);
    }).catch(() => {});
  }

  // ---------- CONTACTS + MEDICAL ID ----------
  if (page.includes('emergency_contacts_medical_id')) {
    const list = $('article').parentElement;
    const tpl = $('article').cloneNode(true);
    async function renderContacts() {
      const contacts = await api('/api/contacts');
      $$('article', list).forEach((a) => a.remove());
      contacts.forEach((c) => {
        const el = tpl.cloneNode(true);
        $('h3', el).textContent = c.name;
        $('.font-mono', el).textContent = c.phone;
        const spans = $$('.flex-col > span', el);
        spans[0].textContent = c.channel; spans[1].textContent = 'Priority ' + c.priority;
        $('.rounded-full', el).textContent = c.name.split(' ').map((w) => w[0]).slice(0, 2).join('').toUpperCase();
        el.style.cursor = 'pointer'; el.title = 'Delete karne ke liye click karein';
        el.addEventListener('click', async () => {
          if (confirm(c.name + ' ko delete karein?')) { await api('/api/contacts/' + c.id, 'DELETE'); renderContacts(); }
        });
        list.appendChild(el);
      });
    }
    renderContacts().catch(() => {});
    const addBtn = $$('button').find((b) => b.textContent.includes('Add Contact'));
    if (addBtn) addBtn.addEventListener('click', async () => {
      const name = prompt('Contact ka naam:'); if (!name) return;
      const phone = prompt('Phone (+92...):'); if (!phone) return;
      const n = $$('article', list).length + 1;
      await api('/api/contacts', 'POST', { name, phone, channel: 'SMS', priority: n });
      renderContacts();
    });
    // Medical ID: value par click karke edit
    api('/api/medical-id').then((m) => {
      const spans = $$('section[aria-label="Medical ID Summary"] span.font-headline, section[aria-label="Medical ID Summary"] span.font-title');
      const notes = $('section[aria-label="Medical ID Summary"] p');
      const fields = [[spans[0], 'blood_type', 'Blood Type'], [spans[1], 'allergies', 'Allergies'], [notes, 'notes', 'Emergency Notes']];
      fields.forEach(([el, key, label]) => {
        if (!el) return;
        el.textContent = m[key]; el.style.cursor = 'pointer'; el.title = 'Edit karne ke liye click karein';
        el.addEventListener('click', async () => {
          const v = prompt(label + ':', el.textContent.trim()); if (v === null) return;
          const r = await api('/api/medical-id', 'PUT', { [key]: v }); el.textContent = r[key];
        });
      });
    }).catch(() => {});
  }

  // ---------- SHIELD ----------
  if (page.includes('anti_snatch_power_off_shield')) {
    syncToggles($$('.shield-toggle'), ['snatch_jerk', 'bluetooth_alert', 'fake_poweroff', 'last_gasp'],
      () => api('/api/shield'),
      (k, v) => api('/api/shield/' + k + '?enabled=' + v, 'PUT'));
  }

  // ---------- SETTINGS + DEMO ----------
  if (page.includes('settings_earthquake_center')) {
    api('/api/settings').then((s) => {
      const b = $$('.sens-btn').find((x) => x.dataset.sens === s.sensitivity);
      if (b) b.click();
    }).catch(() => {});
    $$('.sens-btn').forEach((b) => b.addEventListener('click', () =>
      api('/api/settings?sensitivity=' + b.dataset.sens, 'PUT').catch(() => {})));
    $$('.theme-choice').forEach((b) => b.addEventListener('click', () =>
      api('/api/settings?theme=' + (b.dataset.themeChoice[0].toUpperCase() + b.dataset.themeChoice.slice(1)), 'PUT').catch(() => {})));
    const demos = { 'Simulate Accident Impact': 'accident', 'Simulate Earthquake': 'earthquake', 'Simulate Snatch Jerk': 'snatch' };
    $$('a[href*="active_alert"]').forEach((a) => {
      const key = Object.keys(demos).find((k) => a.parentElement.textContent.includes(k));
      if (key) a.addEventListener('click', (e) => { e.preventDefault(); startAlert(demos[key]); });
    });
  }
})();
'''

TRACK_HTML = r'''<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SafePulse - Live Location</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
  html,body{margin:0;height:100%;font-family:system-ui,Arial,sans-serif}
  #bar{position:absolute;top:0;left:0;right:0;z-index:1000;background:#fff;padding:10px 14px;
       box-shadow:0 2px 8px rgba(0,0,0,.2);display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  #status{font-weight:700;padding:3px 10px;border-radius:12px;color:#fff;background:#6b7280}
  #status.active{background:#dc2626}#status.countdown{background:#d97706}
  #meta{font-size:13px;color:#374151;flex:1}
  button,a.btn{border:0;background:#2563eb;color:#fff;padding:7px 12px;border-radius:8px;font-size:13px;text-decoration:none;cursor:pointer}
  #map{position:absolute;inset:0}
  body.embed #bar{display:none}
  .pulse{width:18px;height:18px;border-radius:50%;background:#dc2626;border:3px solid #fff;
         box-shadow:0 0 0 0 rgba(220,38,38,.7);animation:p 1.6s infinite}
  @keyframes p{70%{box-shadow:0 0 0 18px rgba(220,38,38,0)}100%{box-shadow:0 0 0 0 rgba(220,38,38,0)}}
</style></head>
<body>
<div id="bar">
  <span id="status">Loading...</span>
  <span id="meta">Live location load ho rahi hai...</span>
  <button id="recenter">Recenter</button>
  <a class="btn" id="gmaps" target="_blank" rel="noopener">Open in Google Maps</a>
</div>
<div id="map"></div>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const qs = new URLSearchParams(location.search);
const id = qs.get('id') || location.pathname.split('/').pop();
if (qs.get('embed')) document.body.classList.add('embed');

const map = L.map('map').setView([30.37, 69.34], 5);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
  {maxZoom: 19, attribution: '&copy; OpenStreetMap'}).addTo(map);
const marker = L.marker([0, 0], {icon: L.divIcon({className: '', html: '<div class="pulse"></div>', iconSize: [18, 18]})});
const accCircle = L.circle([0, 0], {radius: 0, color: '#dc2626', weight: 1, fillOpacity: .08});
const trail = L.polyline([], {color: '#dc2626', weight: 4, opacity: .7}).addTo(map);
let follow = true, placed = false, lastUpdate = null;
map.on('dragstart', () => follow = false);
document.getElementById('recenter').onclick = () => { follow = true; map.setView(marker.getLatLng(), 17); };

async function tick() {
  try {
    const r = await fetch('/api/track/' + encodeURIComponent(id));
    if (!r.ok) throw new Error('Alert nahi mila');
    const d = await r.json();
    const ll = [d.location.lat, d.location.lng];
    marker.setLatLng(ll); accCircle.setLatLng(ll).setRadius(d.location.accuracy_m || 0);
    trail.setLatLngs(d.trail.map(p => [p.lat, p.lng]));
    if (!placed) { marker.addTo(map); accCircle.addTo(map); map.setView(ll, 17); placed = true; }
    else if (follow) map.panTo(ll);
    const st = document.getElementById('status');
    st.textContent = {countdown: 'ALERT STARTING', active: 'EMERGENCY ACTIVE'}[d.status] || 'ENDED';
    st.className = d.status;
    document.getElementById('meta').textContent =
      d.userName + ' | ' + d.emergencyType + ' | Battery ' + d.batteryPct + '% | +/-' + (d.location.accuracy_m || '?') + ' m';
    document.getElementById('gmaps').href = 'https://maps.google.com/?q=' + ll[0] + ',' + ll[1];
    lastUpdate = Date.now();
  } catch (e) {
    document.getElementById('meta').textContent = e.message;
  }
}
tick(); setInterval(tick, 3000);
</script></body></html>
'''


# ---------------- Live location sharing ----------------
@app.get("/api/track/{alert_id}")
def track(alert_id: str):
    """Public live link ke liye: sirf location, battery aur status (medical details nahi)."""
    a = ALERTS.get(alert_id)
    if not a:
        raise HTTPException(404, "Alert not found")
    refresh(a)
    live = a["status"] in ("countdown", "active")
    last = a["trail"][-1]
    loc = dict(STATE["location"]) if live else {"lat": last["lat"], "lng": last["lng"],
                                                "accuracy_m": STATE["location"].get("accuracy_m")}
    return {"alertId": a["alertId"], "userName": a["userName"],
            "emergencyType": a["emergencyType"], "status": a["status"],
            "batteryPct": STATE["battery_pct"], "location": loc,
            "trail": a["trail"], "mapsLink": maps_link(a)}


@app.get("/ui/app.js")
def app_js():
    """Frontend glue code (embedded, alag file ki zaroorat nahi)."""
    return Response(APP_JS, media_type="text/javascript")


@app.get("/track/{alert_id}")
def track_page(alert_id: str):
    """Rishtedar/police ye link kholein to live map dekhein."""
    return HTMLResponse(TRACK_HTML)


# ---------------- UI files serve karna (optional) ----------------
UI_PATH = "ui" if os.path.isdir("ui") else str(Path(__file__).parent / "ui")
if os.path.isdir(UI_PATH):
    app.mount("/ui", StaticFiles(directory=UI_PATH, html=True), name="ui")
