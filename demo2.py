from __future__ import annotations  # fixes 'type object is not subscriptable' on Python 3.8

import json
import math
import os
import random
import sqlite3
import threading
import time
import traceback
import ssl
import urllib.request
import webbrowser
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

# ============================================================================
# 1. ZERO-DEPENDENCY SQLITE, TELEMETRY & OPTIONAL GLB ASSET FETCHER
# ============================================================================
DB_PATH = os.getenv("ASTRO_DB", "astra_spatial.db")
MODEL_FILE = os.getenv("ASTRO_MODEL", "astronaut.glb")
DB_LOCK = threading.Lock()

LAST: dict[str, dict] = {}
PPG: dict[str, dict] = {}
OVERRIDES: dict[str, dict] = {}

# --- gradual physiology: the *true* state eases toward the scenario target instead of jumping.
#     This is what makes early warning possible (there is a drift to detect). 0 = old instant jumps.
RAMP_TAU_S = float(os.getenv("ASTRO_RAMP_TAU", "30"))
TRUE_STATE: dict[str, list] = {}

SCENARIOS = ("Nominal", "Solar Storm", "Suit Leak", "Thermal Spike")

# ============================================================================
# 0b. AI CO-PILOT - crew HEALTH MONITOR (pure Python, zero dependencies)
#     * detects health problems from live vitals (hypoxia, suit leak, heat stress,
#       radiation, tachycardia/bradycardia, hypothermia, dose limit, sensor faults)
#     * gives feedback + recommended actions for every crew member
#     * predicts drift toward alert limits (early warning)
#     * raises an ERROR and writes an INCIDENT REPORT when something goes wrong
# ============================================================================
CAREER_LIMIT_MSV = 600.0
INCIDENT_LOG = os.getenv("ASTRO_INCIDENT_LOG", "astra_incidents.jsonl")

LEVEL_RANK = {"watch": 1, "warning": 2, "critical": 3}
RANK_NAME = {0: "ok", 1: "watch", 2: "warning", 3: "critical"}
SEVERITY_RANK = {v: k for k, v in RANK_NAME.items()}

LABELS = {
    "hr": ("Heart rate", "BPM"),
    "spo2": ("Blood oxygen (SpO2)", "%"),
    "temp": ("Skin temperature", "C"),
    "psi": ("Suit pressure", "PSI"),
    "neutron": ("Neutron dose rate", "uSv/h"),
}
# vital: (nominal value, alert limit) - used to predict how close a trend is to an alert
RISK_MODEL = {
    "hr": (64.0, 115.0),
    "spo2": (98.6, 92.0),
    "temp": (36.6, 37.8),
    "psi": (4.30, 3.5),
    "neutron": (6.2, 25.0),
}
PRIOR_STD = {"hr": 6.0, "spo2": 1.0, "temp": 0.25, "psi": 0.08, "neutron": 2.5}
PLAUSIBLE = {  # outside this range the reading is a sensor fault, not a patient problem
    "hr": (20.0, 240.0),
    "spo2": (50.0, 100.5),
    "temp": (30.0, 45.0),
    "psi": (-0.5, 6.0),
    "neutron": (0.0, 5000.0),
}
PRIORITY = [
    "low_pressure", "hypoxia", "radiation", "hyperthermia", "hypothermia",
    "bradycardia", "tachycardia", "dose", "signal", "sensor", "telemetry",
]
STATE_OF = {
    "low_pressure": "Suit Leak / Hypoxia", "hypoxia": "Suit Leak / Hypoxia",
    "radiation": "Radiation Exposure", "dose": "Radiation Dose Limit",
    "hyperthermia": "Heat Stress", "hypothermia": "Hypothermia",
    "tachycardia": "Cardiac Stress", "bradycardia": "Bradycardia",
    "signal": "PPG Signal Lost", "sensor": "Sensor Fault", "telemetry": "Telemetry Lost",
}
EXPECTED = {  # vitals that normally move together for a given condition
    "Suit Leak / Hypoxia": {"psi", "spo2", "hr"},
    "Heat Stress": {"temp", "hr"},
    "Radiation Exposure": {"neutron", "hr"},
}
PLAYBOOK = {
    "Suit Leak / Hypoxia": (
        "Falling suit pressure with dropping blood oxygen and compensatory tachycardia points to a "
        "pressure-garment breach or a PLSS oxygen supply fault.",
        [
            "Press 'O2 Pressure Purge' to raise suit O2 and restore pressure",
            "Locate and seal the breach (gloves, wrist rings, helmet seal, hose connections)",
            "Abort EVA and return to the airlock if pressure does not recover within 60 s",
        ],
    ),
    "Radiation Exposure": (
        "A sudden rise in neutron dose rate is consistent with a solar particle event or a shielding failure.",
        [
            "Press 'Deploy Shielding' and move to the storm shelter",
            "Terminate EVA and return to the airlock",
            "Log the accumulated dose and notify the flight surgeon",
        ],
    ),
    "Heat Stress": (
        "Rising skin temperature with an elevated heart rate is consistent with a cooling-garment (LCVG) "
        "shortfall or overexertion.",
        [
            "Press 'Max LCVG Cooling'",
            "Stop strenuous work and rest until temperature falls below 37.5 C",
            "Hydrate and abort EVA if temperature keeps rising",
        ],
    ),
    "Cardiac Stress": (
        "Sustained high heart rate without another cause suggests overexertion, anxiety or early cardiac strain.",
        ["Stop activity and rest", "Check cooling and O2 settings", "Ask flight surgeon to review the ECG/PPG trace"],
    ),
    "Bradycardia": (
        "Abnormally slow heart rate can indicate a cardiac rhythm problem or sensor error.",
        ["Verify with a second sensor", "Contact the flight surgeon", "Stop activity and monitor"],
    ),
    "Hypothermia": (
        "Low skin temperature indicates the cooling garment is over-cooling or insulation has failed.",
        ["Reduce LCVG cooling", "Check suit insulation", "Return to the airlock if it keeps falling"],
    ),
    "Radiation Dose Limit": (
        "The astronaut's cumulative dose is close to or beyond the career limit.",
        ["Restrict further EVA time", "Notify the flight surgeon / mission control"],
    ),
    "PPG Signal Lost": (
        "The pulse sensor has no usable signal, so heart rate and SpO2 shown are NOT real measurements.",
        ["Re-seat the ring/finger sensor", "Use a backup sensor or voice check-in"],
    ),
    "Sensor Fault": (
        "One or more readings are physically implausible, which indicates a failed or disconnected sensor.",
        ["Cross-check with redundant sensors", "Do a voice check-in with the crew member"],
    ),
    "Telemetry Lost": (
        "No data is arriving from the suit. The crew member's health is unknown.",
        ["Contact the crew member by voice", "Check the suit comms / sensor link"],
    ),
}


def _say(msg: str):
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode("ascii"), flush=True)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _median3(xs):
    ys = sorted(xs[-3:])
    return ys[len(ys) // 2]


def _slope(points):
    n = len(points)
    if n < 2:
        return 0.0
    mt = sum(t for t, _ in points) / n
    my = sum(y for _, y in points) / n
    den = sum((t - mt) ** 2 for t, _ in points)
    return 0.0 if den < 1e-9 else sum((t - mt) * (y - my) for t, y in points) / den


def _finding(code, vital, level, title, detail, action, value=None):
    return {
        "code": code, "vital": vital, "level": level, "title": title,
        "detail": detail, "action": action, "value": value,
    }


def invalid_channels(v: dict) -> list:
    bad = []
    for k, (lo, hi) in PLAUSIBLE.items():
        x = v.get(k)
        if (
            not isinstance(x, (int, float)) or isinstance(x, bool)
            or math.isnan(x) or math.isinf(x) or not (lo <= x <= hi)
        ):
            bad.append(k)
    return bad


def assess(c: dict, skip=()) -> list:
    """Clinical rules: turns one (smoothed) set of vitals into a list of findings."""
    f = []
    hr, spo2, temp, psi, neu = c["hr"], c["spo2"], c["temp"], c["psi"], c["neutron"]
    cum = c.get("cumulative_msv", 0.0) or 0.0

    if "spo2" not in skip:
        if spo2 < 88:
            f.append(_finding("hypoxia", "spo2", "critical", "Severe hypoxia", f"SpO2 {spo2:.1f}% (normal 95-100%)",
                              "Raise suit O2 now (O2 Pressure Purge) and prepare to abort EVA", spo2))
        elif spo2 < 92:
            f.append(_finding("hypoxia", "spo2", "warning", "Hypoxia", f"SpO2 {spo2:.1f}% (normal 95-100%)",
                              "Increase suit O2 flow and reduce exertion", spo2))
        elif spo2 < 95:
            f.append(_finding("hypoxia", "spo2", "watch", "Low blood oxygen", f"SpO2 {spo2:.1f}%",
                              "Monitor closely and check the suit O2 supply", spo2))

    if psi < 3.0:
        f.append(_finding("low_pressure", "psi", "critical", "Suit pressure critically low",
                          f"{psi:.2f} PSI (nominal 4.30)", "Run O2 Pressure Purge, find the breach, return to airlock", psi))
    elif psi < 3.5:
        f.append(_finding("low_pressure", "psi", "warning", "Suit pressure dropping",
                          f"{psi:.2f} PSI (nominal 4.30)", "Run O2 Pressure Purge and inspect seals", psi))
    elif psi < 4.0:
        f.append(_finding("low_pressure", "psi", "watch", "Suit pressure below nominal",
                          f"{psi:.2f} PSI (nominal 4.30)", "Inspect seals and monitor", psi))

    if "hr" not in skip:
        if hr > 140:
            f.append(_finding("tachycardia", "hr", "critical", "Severe tachycardia", f"{hr:.0f} BPM (resting ~64)",
                              "Stop all activity; check cooling, O2 and pressure", hr))
        elif hr > 115:
            f.append(_finding("tachycardia", "hr", "warning", "Tachycardia", f"{hr:.0f} BPM (resting ~64)",
                              "Reduce workload and check cooling/O2", hr))
        elif hr > 100:
            f.append(_finding("tachycardia", "hr", "watch", "Elevated heart rate", f"{hr:.0f} BPM (resting ~64)",
                              "Ease off and monitor", hr))
        elif hr < 40:
            f.append(_finding("bradycardia", "hr", "critical", "Severe bradycardia", f"{hr:.0f} BPM",
                              "Contact the flight surgeon immediately", hr))
        elif hr < 50:
            f.append(_finding("bradycardia", "hr", "warning", "Bradycardia", f"{hr:.0f} BPM",
                              "Verify with a second sensor and notify the flight surgeon", hr))

    if temp >= 38.5:
        f.append(_finding("hyperthermia", "temp", "critical", "Severe hyperthermia", f"Skin {temp:.1f} C (normal ~36.6)",
                          "Max LCVG cooling now and abort EVA", temp))
    elif temp > 37.8:
        f.append(_finding("hyperthermia", "temp", "warning", "Hyperthermia", f"Skin {temp:.1f} C (normal ~36.6)",
                          "Max LCVG cooling and rest", temp))
    elif temp > 37.5:
        f.append(_finding("hyperthermia", "temp", "watch", "Rising skin temperature", f"Skin {temp:.1f} C",
                          "Increase cooling and monitor", temp))
    elif temp <= 35.0:
        f.append(_finding("hypothermia", "temp", "critical", "Severe hypothermia", f"Skin {temp:.1f} C",
                          "Reduce cooling and return to the airlock", temp))
    elif temp < 35.5:
        f.append(_finding("hypothermia", "temp", "warning", "Hypothermia", f"Skin {temp:.1f} C",
                          "Reduce LCVG cooling", temp))
    elif temp < 36.0:
        f.append(_finding("hypothermia", "temp", "watch", "Low skin temperature", f"Skin {temp:.1f} C",
                          "Check cooling settings", temp))

    if neu >= 100:
        f.append(_finding("radiation", "neutron", "critical", "Severe radiation exposure",
                          f"{neu:.1f} uSv/h (normal ~6)", "Deploy shielding and shelter immediately", neu))
    elif neu >= 25:
        f.append(_finding("radiation", "neutron", "warning", "High radiation exposure",
                          f"{neu:.1f} uSv/h (normal ~6)", "Deploy shielding and prepare to shelter", neu))
    elif neu >= 15:
        f.append(_finding("radiation", "neutron", "watch", "Elevated radiation",
                          f"{neu:.1f} uSv/h (normal ~6)", "Monitor space-weather alerts", neu))

    pct = cum / CAREER_LIMIT_MSV * 100.0
    if pct >= 100:
        f.append(_finding("dose", "dose", "critical", "Career dose limit reached",
                          f"{cum:.1f} of {CAREER_LIMIT_MSV:.0f} mSv", "No further EVA; notify flight surgeon", cum))
    elif pct >= 85:
        f.append(_finding("dose", "dose", "warning", "Approaching career dose limit",
                          f"{cum:.1f} of {CAREER_LIMIT_MSV:.0f} mSv ({pct:.0f}%)", "Limit further EVA time", cum))
    elif pct >= 70:
        f.append(_finding("dose", "dose", "watch", "Career dose rising",
                          f"{cum:.1f} of {CAREER_LIMIT_MSV:.0f} mSv ({pct:.0f}%)", "Plan remaining EVA carefully", cum))
    return f


def render_report(inc: dict) -> str:
    bar = "=" * 64
    L = [bar, "ASTRA // CREW HEALTH INCIDENT REPORT", bar]
    L.append(f"Report ID     : {inc['id']}")
    L.append(f"Crew member   : {inc['name']} ({inc['astronaut_id']})")
    L.append(f"Status        : {inc['status']}")
    L.append(f"Severity      : {inc['severity'].upper()} (peak: {inc['peak_severity'].upper()})")
    L.append(f"Condition     : {inc['state']}")
    L.append(f"Opened        : {inc['opened_at']}")
    L.append(f"Closed        : {inc['closed_at'] or '-'}   (duration {inc['duration_s']} s)")
    L += ["", "SUMMARY", f"  {inc['headline']}", "", "FINDINGS"]
    for f in inc["findings"]:
        L.append(f"  [{f['level'].upper():8}] {f['title']}: {f['detail']}")
        L.append(f"             -> {f['action']}")
    L += ["", f"{'VITALS':24}{'AT DETECTION':>14}{'LATEST':>12}"]
    for k, (label, unit) in LABELS.items():
        if k in inc["snapshot"]:
            L.append(f"  {label + ' (' + unit + ')':22}{inc['detected'].get(k, '-'):>14}{inc['snapshot'][k]:>12}")
    if "cumulative_msv" in inc["snapshot"]:
        L.append(f"  {'Career dose (mSv)':22}{inc['detected'].get('cumulative_msv', '-'):>14}"
                 f"{inc['snapshot']['cumulative_msv']:>12}")
    if inc["extremes"]:
        L += ["", "WORST VALUES DURING INCIDENT"]
        for k, v in inc["extremes"].items():
            L.append(f"  {LABELS[k][0]:22}: {v} {LABELS[k][1]}")
    if inc["trend"]:
        L += ["", f"TRENDS (at worst point, predicted {AstraAI.HORIZON_S} s ahead)"]
        for k, t in inc["trend"].items():
            L.append(f"  {LABELS[k][0]:22}: {t['slope_per_min']:+.2f} {LABELS[k][1]}/min -> {t['predicted']}")
    L += ["", "PROBABLE CAUSE", f"  {inc['probable_cause']}", "", "RECOMMENDED ACTIONS"]
    for i, a in enumerate(inc["recommended_actions"], 1):
        L.append(f"  {i}. {a}")
    L += ["", "TIMELINE"]
    for e in inc["timeline"]:
        L.append(f"  {e['t']}  {e['event']}")
    L.append(bar)
    return "\n".join(L)


class _Track:
    def __init__(self):
        self.valid = deque(maxlen=60)  # (ts, vitals) of plausible samples
        self.last_push = 0.0
        self.name = None
        self.baseline = {k: m[0] for k, m in RISK_MODEL.items()}
        self.bad_signal = 0
        self.stale = False
        self.last_error = None
        self.incident = None
        self.last_incident = None
        self.ok_streak = 0
        self.result = {"status": "loading"}


class AstraAI:
    HORIZON_S = 30       # how far ahead the early-warning looks
    WARMUP_N = 10        # samples before trend/risk is trusted
    WINDOW_N = 30        # samples used for trend regression
    STALE_S = 5.0        # no data for this long = telemetry lost
    RESOLVE_AFTER_S = 8  # seconds of healthy data before an incident is closed
    DAMP = 0.6           # extrapolation damping (physiology eases in, it does not run away linearly)

    def __init__(self, app_ramp_tau: float = 30.0, log_path: str | None = None):
        self.app_ramp_tau = app_ramp_tau
        self.log_path = log_path or INCIDENT_LOG
        self._lock = threading.RLock()
        self._tracks: dict[str, _Track] = {}
        self._reports: deque = deque(maxlen=200)
        self._counter = 0
        self._started = False
        self._warned: dict[str, float] = {}

    # ---------------------------------------------------------------- public API
    def start(self):
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._watchdog, daemon=True).start()

    def push(self, aid: str, vitals: dict):
        now = time.time()
        with self._lock:
            tr = self._tracks.get(aid)
            if tr is None:
                tr = self._tracks[aid] = _Track()
            tr.last_push, tr.stale, tr.last_error = now, False, None
            if vitals.get("name"):
                tr.name = vitals["name"]
            try:
                res = self._analyse(aid, tr, vitals, now)
                self._update_incident(aid, tr, res, now)
                res["health"]["incident_id"] = tr.incident["id"] if tr.incident else None
                tr.result = res
            except Exception as e:  # noqa: BLE001
                tr.result = {"status": "error", "reason": f"AI analysis failed: {type(e).__name__}: {e}"}
                self._warn_once(f"analyse-{aid}", f"[ASTRA][ERROR] AI analysis failed for {aid}: {e!r}")

    def reset(self, aid: str):
        """Clear old samples and close an open incident immediately (Normal / fix pressed)."""
        with self._lock:
            tr = self._tracks.get(aid)
            if tr is None:
                return
            inc = tr.incident
            now = time.time()
            tr.valid.clear()
            tr.ok_streak = 0
            tr.bad_signal = 0
            tr.stale = False
            tr.result = {"status": "loading"}
            tr.incident = None
            if inc is not None:
                inc["status"] = "RESOLVED"
                inc["closed_at"] = _iso(now)
                inc["severity"] = "ok"
                inc["duration_s"] = int(now - inc.get("_opened_ts", now))
                inc["timeline"].append({"t": _iso(now), "event": "Vitals back in normal range - incident resolved"})
                self._log(inc, "resolved")

    def note_error(self, aid: str, message: str):
        """Called by the simulator when a step fails, so the report can say why telemetry stopped."""
        with self._lock:
            tr = self._tracks.get(aid)
            if tr is not None:
                tr.last_error = message

    def get(self, aid: str) -> dict:
        with self._lock:
            tr = self._tracks.get(aid)
            return dict(tr.result) if tr else {"status": "loading"}

    def info(self) -> dict:
        with self._lock:
            open_n = sum(1 for t in self._tracks.values() if t.incident)
            return {
                "status": "ok", "engine": "ASTRA health AI (clinical rules + trend prediction + anomaly check)",
                "horizon_s": self.HORIZON_S, "crew_tracked": len(self._tracks),
                "open_incidents": open_n, "total_incidents": self._counter, "log_file": self.log_path,
            }

    def crew(self) -> list:
        with self._lock:
            out = []
            for aid, tr in self._tracks.items():
                h = (tr.result or {}).get("health")
                if not h:
                    continue
                out.append({
                    "id": aid, "name": tr.name or aid, "severity": h["severity"],
                    "rank": SEVERITY_RANK[h["severity"]], "score": h["score"], "state": h["state"],
                    "headline": h["headline"], "incident_id": h.get("incident_id"),
                })
            return out

    def reports(self, limit: int = 50) -> list:
        with self._lock:
            items = list(self._reports)[-limit:][::-1]
            return json.loads(json.dumps([self._public(i) for i in items]))

    def latest_report(self, aid: str):
        with self._lock:
            tr = self._tracks.get(aid)
            inc = tr.last_incident if tr else None
            if inc is None:
                return None
            pub = json.loads(json.dumps(self._public(inc)))
        pub["text"] = render_report(pub)
        return pub

    # ------------------------------------------------------------------ analysis
    @staticmethod
    def _public(inc: dict) -> dict:
        return {k: v for k, v in inc.items() if not k.startswith("_")}

    def _warn_once(self, key: str, msg: str, every: float = 15.0):
        now = time.time()
        if now - self._warned.get(key, 0.0) >= every:
            self._warned[key] = now
            _say(msg)

    @staticmethod
    def _smooth(tr: _Track) -> dict:
        vals = [s for _, s in list(tr.valid)[-3:]]
        cur = {k: _median3([s[k] for s in vals]) for k in RISK_MODEL}
        cur["cumulative_msv"] = vals[-1]["cumulative_msv"]
        return cur

    def _analyse(self, aid, tr, v, now):
        extra = []
        bad = invalid_channels(v)
        if bad:
            labels = ", ".join(LABELS[k][0] for k in bad)
            extra.append(_finding(
                "sensor", "sensor", "warning", "Sensor fault",
                f"{labels}: reading missing or physically implausible",
                "Cross-check with redundant sensors; treat these values as unreliable"))
        else:
            sample = {k: float(v[k]) for k in RISK_MODEL}
            sample["cumulative_msv"] = float(v.get("cumulative_msv") or 0.0)
            tr.valid.append((now, sample))

        # PPG quality: analyze_ppg() falls back to fake 'healthy' numbers when it finds no pulse
        tr.bad_signal = 0 if v.get("signal_ok", True) else tr.bad_signal + 1
        skip = set()
        if tr.bad_signal >= 3:
            skip |= {"hr", "spo2"}
            extra.append(_finding(
                "signal", "hr", "warning", "PPG signal lost",
                f"no pulse detected for {tr.bad_signal} s - heart rate and SpO2 are not real measurements",
                "Re-seat the ring/finger sensor or use a backup sensor"))

        n = len(tr.valid)
        if n == 0:
            return self._build(aid, tr, extra, None, {}, 0.0, [], 0)

        cur = self._smooth(tr)
        findings = assess(cur, skip) + extra

        # trend + early-warning risk
        trend, risk = {}, 0.0
        if n >= self.WARMUP_N:
            series = list(tr.valid)[-self.WINDOW_N:]
            for k, (nom, lim) in RISK_MODEL.items():
                if k in skip:
                    continue
                ys = [s[k] for _, s in series]
                sm = [_median3(ys[max(0, i - 2): i + 1]) for i in range(len(ys))]
                slope = _slope([(t, y) for (t, _), y in zip(series, sm)])
                lo, hi = PLAUSIBLE[k]
                pred = min(hi, max(lo, cur[k] + slope * self.HORIZON_S * self.DAMP))
                frac = (pred - nom) / (lim - nom)  # 1.0 == predicted to be at the alert limit
                rv = min(1.0, max(0.0, (frac - 0.25) / 0.75))
                trend[k] = {"slope_per_min": round(slope * 60, 2), "predicted": round(pred, 2), "risk": round(rv, 2)}
                risk = max(risk, rv)

        # anomaly vs. this astronaut's own baseline
        anomalies = [
            k for k in RISK_MODEL
            if k not in skip and abs(cur[k] - tr.baseline[k]) / PRIOR_STD[k] >= 4.0
        ]
        if not findings and not anomalies:  # learn what 'normal' looks like for this person
            for k in RISK_MODEL:
                tr.baseline[k] += 0.02 * (cur[k] - tr.baseline[k])

        return self._build(aid, tr, findings, cur, trend, risk, anomalies, n)

    def _build(self, aid, tr, findings, cur, trend, risk, anomalies, n):
        findings = sorted(findings, key=lambda f: (-LEVEL_RANK[f["level"]], PRIORITY.index(f["code"])))
        rank = LEVEL_RANK[findings[0]["level"]] if findings else 0
        primary = findings[0] if findings else None
        state = STATE_OF[primary["code"]] if primary else "Nominal"

        if rank >= 2:
            risk = 1.0
        elif rank == 1:
            risk = max(risk, 0.45)

        if primary:
            expected = EXPECTED.get(state, set())
            corr = sum(1 for f in findings[1:] if f["vital"] in expected and f["vital"] != primary["vital"])
            conf = min(0.99, 0.55 + 0.12 * rank + 0.08 * corr)
        else:
            conf = max(0.5, 0.99 - 0.5 * risk)
        level = "warn" if risk >= 0.6 else ("watch" if (risk >= 0.3 or anomalies) else "ok")

        tv = max(trend, key=lambda k: trend[k]["risk"]) if trend else None
        if primary:
            headline = f"{primary['title']} - {primary['detail']}"
        elif tv and trend[tv]["risk"] >= 0.3:
            headline = f"{LABELS[tv][0]} drifting toward its alert limit"
        else:
            headline = "All vitals normal" if cur else "Waiting for telemetry"

        # ---- feedback for the astronaut / flight surgeon
        fb = [f"{f['title']}: {f['detail']}. Action: {f['action']}." for f in findings]
        for k in sorted(trend, key=lambda k: -trend[k]["risk"]):
            t = trend[k]
            if t["risk"] >= 0.3 and not any(f["vital"] == k for f in findings):
                label, unit = LABELS[k]
                way = "rising" if t["slope_per_min"] > 0 else "falling"
                fb.append(f"{label} is {way} ({t['slope_per_min']:+.1f} {unit}/min); predicted {t['predicted']} {unit} "
                          f"in {self.HORIZON_S} s.")
        if anomalies and not findings:
            fb.append("Unusual reading compared with this crew member's baseline: "
                      + ", ".join(LABELS[k][0] for k in anomalies) + ".")
        if cur and rank == 0:
            fb.insert(0, f"All monitored vitals are within the normal range (HR {cur['hr']:.0f} BPM, "
                         f"SpO2 {cur['spo2']:.1f}%, skin {cur['temp']:.1f} C, suit {cur['psi']:.2f} PSI).")
            pct = cur["cumulative_msv"] / CAREER_LIMIT_MSV * 100
            fb.append(f"Career radiation dose: {cur['cumulative_msv']:.1f} of {CAREER_LIMIT_MSV:.0f} mSv ({pct:.0f}%).")

        # ---- recommended actions
        actions = []
        if rank >= 2 and state in PLAYBOOK:
            actions += PLAYBOOK[state][1]
        for f in findings:
            if f["action"] not in actions:
                actions.append(f["action"])
        if not actions:
            actions = ["Continue nominal EVA operations"]
        actions = actions[:5]

        # ---- health score 0-100
        pens = sorted((6 if f["level"] == "watch" else 20 if f["level"] == "warning" else 40 for f in findings),
                      reverse=True)
        pen = (pens[0] + 0.5 * sum(pens[1:])) if pens else 0.0
        score = int(max(0, min(100, round(100 - pen - 10 * risk))))

        health = {
            "severity": RANK_NAME[rank], "score": score, "state": state, "headline": headline,
            "feedback": fb, "actions": actions, "findings": findings, "error": rank >= 2,
            "name": tr.name or aid, "incident_id": None,
        }
        return {
            "status": "ok" if n >= self.WARMUP_N else "warming_up",
            "have": n, "need": self.WARMUP_N,
            "state": state, "confidence": round(conf, 2), "risk": round(risk, 2),
            "horizon_s": self.HORIZON_S, "anomaly": bool(anomalies), "anomaly_vitals": anomalies,
            "level": level, "trend": trend,
            "vitals": {k: round(x, 2) for k, x in cur.items()} if cur else {},
            "health": health,
        }

    # ----------------------------------------------------------------- incidents
    def _update_incident(self, aid, tr, res, now):
        h = res["health"]
        rank = SEVERITY_RANK[h["severity"]]
        inc = tr.incident
        if rank >= 2:
            tr.ok_streak = 0
            if inc is None:
                inc = self._open_incident(aid, tr, res, now)
                tr.incident = tr.last_incident = inc
                self._reports.append(inc)
                _say(f"[ASTRA][ERROR] {inc['name']}: {inc['headline']}  (report {inc['id']})")
                self._log(inc, "opened")
            else:
                self._refresh_incident(inc, res, rank, now)
        elif inc is not None:
            tr.ok_streak += 1
            inc["duration_s"] = int(now - inc["_opened_ts"])
            if tr.ok_streak >= self.RESOLVE_AFTER_S:
                inc["status"] = "RESOLVED"
                inc["closed_at"] = _iso(now)
                inc["severity"] = "ok"
                inc["timeline"].append({"t": _iso(now), "event": "Vitals back in normal range - incident resolved"})
                _say(f"[ASTRA][INFO] {inc['name']}: incident {inc['id']} resolved after {inc['duration_s']} s")
                self._log(inc, "resolved")
                tr.incident = None

    def _open_incident(self, aid, tr, res, now):
        h = res["health"]
        self._counter += 1
        state = h["state"]
        cause = PLAYBOOK.get(state, ("Cause could not be determined automatically.", []))[0]
        inc = {
            "id": f"INC-{time.strftime('%Y%m%d', time.localtime(now))}-{self._counter:04d}",
            "astronaut_id": aid, "name": tr.name or aid, "status": "OPEN",
            "severity": h["severity"], "peak_severity": h["severity"], "state": state,
            "headline": h["headline"], "opened_at": _iso(now), "closed_at": None, "duration_s": 0,
            "findings": list(h["findings"]), "snapshot": dict(res["vitals"]),
            "detected": dict(res["vitals"]), "extremes": {},
            "trend": dict(res["trend"]), "probable_cause": cause,
            "recommended_actions": list(h["actions"]),
            "timeline": [{"t": _iso(now), "event": f"Incident opened ({h['severity']}): {h['headline']}"}],
            "_peak_rank": SEVERITY_RANK[h["severity"]], "_opened_ts": now,
        }
        self._track_extremes(inc, res["vitals"])
        return inc

    @staticmethod
    def _track_extremes(inc, vit):
        for k, fn in (("hr", max), ("temp", max), ("neutron", max), ("spo2", min), ("psi", min)):
            x = vit.get(k)
            if x is not None:
                inc["extremes"][k] = x if k not in inc["extremes"] else fn(inc["extremes"][k], x)

    def _refresh_incident(self, inc, res, rank, now):
        h = res["health"]
        inc["duration_s"] = int(now - inc["_opened_ts"])
        inc["severity"] = h["severity"]
        inc["snapshot"] = dict(res["vitals"])
        self._track_extremes(inc, res["vitals"])
        if rank >= inc["_peak_rank"]:  # the report describes the WORST moment, not the recovery
            inc["headline"], inc["findings"] = h["headline"], list(h["findings"])
            inc["recommended_actions"] = list(h["actions"])
            if res["trend"]:
                inc["trend"] = dict(res["trend"])
            if h["state"] != inc["state"]:
                inc["state"] = h["state"]
                inc["probable_cause"] = PLAYBOOK.get(h["state"], (inc["probable_cause"], []))[0]
                inc["timeline"].append({"t": _iso(now), "event": f"Condition changed to {h['state']}: {h['headline']}"})
        if rank > inc["_peak_rank"]:
            inc["_peak_rank"], inc["peak_severity"] = rank, h["severity"]
            inc["timeline"].append({"t": _iso(now), "event": f"ESCALATED to {h['severity'].upper()}: {h['headline']}"})
            _say(f"[ASTRA][ERROR] {inc['name']}: escalated to {h['severity'].upper()} - {h['headline']} "
                 f"(report {inc['id']})")
            self._log(inc, "escalated")
        del inc["timeline"][:-50]

    def _log(self, inc, event):
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"event": event, "report": self._public(inc)}, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001
            self._warn_once("log", f"[ASTRA][WARN] could not write incident log {self.log_path}: {e!r}")

    # ------------------------------------------------------------------ watchdog
    def _watchdog(self):
        while True:
            time.sleep(1.0)
            try:
                now = time.time()
                with self._lock:
                    for aid, tr in self._tracks.items():
                        if tr.last_push and now - tr.last_push > self.STALE_S:
                            tr.stale = True
                            res = self._stale_result(aid, tr, now)
                            self._update_incident(aid, tr, res, now)
                            res["health"]["incident_id"] = tr.incident["id"] if tr.incident else None
                            tr.result = res
            except Exception as e:  # noqa: BLE001
                self._warn_once("watchdog", f"[ASTRA][ERROR] AI watchdog error: {e!r}")

    def _stale_result(self, aid, tr, now):
        detail = f"no telemetry for {now - tr.last_push:.0f} s"
        if tr.last_error:
            detail += f" (last simulator error: {tr.last_error})"
        fnd = [_finding("telemetry", "telemetry", "critical", "Telemetry lost", detail,
                        "Contact the crew member by voice and check the suit comms link")]
        cur = self._smooth(tr) if tr.valid else None
        return self._build(aid, tr, fnd, cur, {}, 1.0, [], len(tr.valid))


AI = None
AI_ERR = "disabled (ASTRO_AI=0)"
if os.getenv("ASTRO_AI", "1") != "0":
    try:
        AI = AstraAI(app_ramp_tau=RAMP_TAU_S)
    except Exception as _e:  # noqa: BLE001
        AI_ERR = f"AI health monitor failed to start: {_e}"

# Public domain / CC-BY official NASA & Khronos high-detail spacesuit GLB mirrors
GLB_SOURCES = [
    "https://raw.githubusercontent.com/google/model-viewer/master/packages/shared-assets/models/Astronaut.glb",
    "https://modelviewer.dev/shared-assets/models/Astronaut.glb",
]


def ensure_glb_asset():
    """Downloads the high-detail photorealistic NASA Astronaut.glb locally if not already present."""
    if os.path.isfile(MODEL_FILE) and os.path.getsize(MODEL_FILE) > 100_000:
        return
    contexts = [None, ssl._create_unverified_context()]
    for url in GLB_SOURCES:
        for ctx in contexts:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "ASTRA-EVA-OS/1.0"})
                with urllib.request.urlopen(req, timeout=12, context=ctx) as resp:
                    data = resp.read()
                if len(data) > 100_000:
                    with open(MODEL_FILE, "wb") as f:
                        f.write(data)
                    print(f"[ASTRA] Cached high-detail 3D spacesuit asset -> {MODEL_FILE} ({len(data)//1024} KB)")
                    return
            except Exception:
                continue


@contextmanager
def db():
    with DB_LOCK:
        con = sqlite3.connect(DB_PATH, check_same_thread=False)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        finally:
            con.close()


def init_db():
    with db() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS astronauts (
                id TEXT PRIMARY KEY,
                name TEXT,
                scenario TEXT DEFAULT 'Nominal',
                cumulative_msv REAL DEFAULT 142.5
            );
            """
        )
        if con.execute("SELECT COUNT(*) FROM astronauts").fetchone()[0] == 0:
            con.executemany(
                "INSERT INTO astronauts (id, name, scenario, cumulative_msv) VALUES (?, ?, ?, ?)",
                [
                    ("amira", "Cdr. Amira Hassan", "Nominal", 184.2),
                    ("lukas", "FE. Lukas Berg", "Nominal", 112.8),
                    ("yuki", "MS. Yuki Tanaka", "Nominal", 96.4),
                ],
            )


def get_overrides(aid: str) -> dict:
    return OVERRIDES.setdefault(
        aid, {"o2_boost": False, "cool_max": False, "shield_shelter": False}
    )


def analyze_ppg(red: list[float], ir: list[float], fs: int = 100):
    n = len(ir)
    win_s, win_f = max(3, int(fs * 0.6)), max(2, int(fs * 0.08))
    half_s, half_f = win_s // 2, win_f // 2

    detrended = [
        ir[i] - sum(ir[max(0, i - half_s) : min(n, i + half_s + 1)]) / (min(n, i + half_s + 1) - max(0, i - half_s))
        for i in range(n)
    ]
    filtered = [
        round(
            sum(detrended[max(0, i - half_f) : min(n, i + half_f + 1)])
            / (min(n, i + half_f + 1) - max(0, i - half_f)),
            2,
        )
        for i in range(n)
    ]

    mean_f = sum(filtered) / n
    std_f = math.sqrt(sum((x - mean_f) ** 2 for x in filtered) / n)
    if std_f < 1e-6:
        return 64.0, 98.6, filtered, False  # no usable pulse: values are placeholders

    min_dist = int(fs * 0.32)
    thresh = 0.45 * std_f
    peaks = []
    for i in range(1, n - 1):
        if filtered[i] > thresh and filtered[i] >= filtered[i - 1] and filtered[i] > filtered[i + 1]:
            if not peaks or (i - peaks[-1]) >= min_dist:
                peaks.append(i)

    if len(peaks) < 2:
        return 64.0, 98.6, filtered, False  # no usable pulse: values are placeholders

    rr_ms = [(peaks[i + 1] - peaks[i]) / fs * 1000.0 for i in range(len(peaks) - 1)]
    hr = max(42.0, min(205.0, 60000.0 / (sum(rr_ms) / len(rr_ms))))

    dc_r, dc_i = max(1.0, sum(red) / n), max(1.0, sum(ir) / n)
    ac_r = math.sqrt(sum((x - dc_r) ** 2 for x in red) / n)
    ac_i = math.sqrt(sum((x - dc_i) ** 2 for x in ir) / n)
    r_val = (ac_r / dc_r) / max(1e-6, (ac_i / dc_i))
    spo2 = max(72.0, min(99.8, 110.0 - 25.0 * r_val))
    return hr, spo2, filtered, True


def ease_state(aid: str, target):
    """First-order lag toward the scenario target (radiation reacts ~5x faster than physiology)."""
    cur = TRUE_STATE.get(aid)
    if cur is None or RAMP_TAU_S <= 0:
        cur = list(target)
    else:
        a = 1.0 - math.exp(-1.0 / RAMP_TAU_S)
        a_n = 1.0 - math.exp(-1.0 / max(1.0, RAMP_TAU_S / 5.0))
        cur = [c + (t - c) * (a_n if i == 4 else a) for i, (c, t) in enumerate(zip(cur, target))]
    TRUE_STATE[aid] = cur
    return tuple(cur)


def step_simulation(aid: str, scenario: str):
    ov = get_overrides(aid)
    targets = {
        "Nominal": (64.0, 98.6, 36.6, 4.30, 6.2),
        "Solar Storm": (134.0, 96.2, 37.3, 4.30, 148.0),
        "Suit Leak": (154.0, 86.0, 36.8, 2.75, 12.0),
        "Thermal Spike": (142.0, 96.5, 38.6, 4.30, 8.5),
    }
    hr_t, spo2_t, temp_t, psi_t, neut_t = targets.get(scenario, targets["Nominal"])

    if ov.get("shield_shelter"):
        neut_t, hr_t = 5.4, min(hr_t, 76.0)
    if ov.get("o2_boost"):
        spo2_t, psi_t, hr_t = 99.1, 4.30, min(hr_t, 78.0)
    if ov.get("cool_max"):
        temp_t, hr_t = 36.5, min(hr_t, 76.0)

    hr_t, spo2_t, temp_t, psi_t, neut_t = ease_state(aid, (hr_t, spo2_t, temp_t, psi_t, neut_t))

    hr_now = hr_t + random.gauss(0, 1.0)
    spo2_now = max(72.0, min(99.8, spo2_t + random.gauss(0, 0.16)))
    temp_now = temp_t + random.gauss(0, 0.04)
    psi_now = psi_t + random.gauss(0, 0.01)
    neut_now = max(0.5, neut_t + random.gauss(0, neut_t * 0.03))

    fs, n = 100, 260
    freq = hr_now / 60.0
    r_ratio = max(0.4, (110.0 - spo2_now) / 25.0)
    ir, red = [], []
    for i in range(n):
        t = i / fs
        pulse = math.sin(2 * math.pi * freq * t) + 0.35 * math.sin(4 * math.pi * freq * t - 0.6)
        ir.append(10000.0 + 180.0 * pulse + random.gauss(0, 5.5))
        red.append(10000.0 + (180.0 * r_ratio) * pulse + random.gauss(0, 5.5))

    hr_est, spo2_est, filtered, sig_ok = analyze_ppg(red, ir, fs)

    with db() as con:
        row = con.execute("SELECT name, cumulative_msv FROM astronauts WHERE id=?", (aid,)).fetchone()
        cum_msv = float(row["cumulative_msv"] if row else 142.5) + (neut_now / 1000.0) * (15.0 / 3600.0)
        con.execute("UPDATE astronauts SET cumulative_msv=? WHERE id=?", (cum_msv, aid))
        crew_name = row["name"] if row else aid

    LAST[aid] = {
        "name": crew_name,
        "signal_ok": bool(sig_ok),
        "scenario": scenario,
        "hr": round(hr_est, 1),
        "spo2": round(spo2_est, 1),
        "temp": round(temp_now, 1),
        "psi": round(psi_now, 2),
        "neutron": round(neut_now, 1),
        "cumulative_msv": round(cum_msv, 2),
    }
    PPG[aid] = filtered
    if AI is not None:
        try:
            AI.push(aid, LAST[aid])
        except Exception:  # noqa: BLE001  the AI must never be able to stall the simulation
            pass


def worker():
    time.sleep(0.2)
    last_err: dict = {}
    while True:
        try:
            with db() as con:
                crew = [dict(r) for r in con.execute("SELECT id, scenario FROM astronauts")]
        except Exception as e:  # noqa: BLE001
            print(f"[ASTRA][ERROR] database read failed: {e!r}", flush=True)
            time.sleep(2.0)
            continue
        for m in crew:
            try:
                step_simulation(m["id"], m["scenario"])
            except Exception as e:  # noqa: BLE001  one bad step must not kill the telemetry thread
                msg = f"{type(e).__name__}: {e}"
                if AI is not None:
                    AI.note_error(m["id"], msg)
                key = (m["id"], type(e).__name__)
                if time.time() - last_err.get(key, 0.0) > 10:
                    last_err[key] = time.time()
                    print(f"[ASTRA][ERROR] simulation step failed for {m['id']}: {msg}", flush=True)
                    traceback.print_exc()
        time.sleep(1.0)


# ============================================================================
# 2. HTTP SERVER
# ============================================================================
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, data, status=200):
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        ln = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}

    def _guard(self, fn):
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except ValueError as e:  # bad JSON body etc.
            try:
                self._json({"error": f"bad request: {e}"}, 400)
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            print(f"[ASTRA][ERROR] HTTP {self.command} {self.path}: {e!r}", flush=True)
            traceback.print_exc()
            try:
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)
            except Exception:  # noqa: BLE001
                pass

    def do_GET(self):
        self._guard(self._get)

    def do_PUT(self):
        self._guard(self._put)

    def _get(self):
        path = urlparse(self.path).path
        if path == "/":
            raw = HTML_UI.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if path == "/api/health":
            return self._json({"status": "ok", "app": "ASTRA Orbital EVA OS", "ai": AI is not None})

        if path == "/models/astronaut.glb":
            if os.path.isfile(MODEL_FILE) and os.path.getsize(MODEL_FILE) > 100_000:
                with open(MODEL_FILE, "rb") as f:
                    raw = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "model/gltf-binary")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            return self._json({"error": "No local astronaut.glb found"}, 404)

        if path.startswith("/api/state/"):
            aid = path.split("/")[-1]
            ai = AI.get(aid) if AI is not None else {"status": "unavailable", "reason": AI_ERR}
            return self._json({"vitals": LAST.get(aid), "ppg": PPG.get(aid, []), "ai": ai})

        if path == "/api/ai/crew":
            return self._json({"crew": AI.crew() if AI is not None else []})

        if path == "/api/ai/reports":
            return self._json({"reports": AI.reports() if AI is not None else []})

        if path.startswith("/api/ai/report/"):
            rep = AI.latest_report(path.split("/")[-1]) if AI is not None else None
            return self._json({"report": rep})

        if path == "/api/ai/status":
            return self._json(AI.info() if AI is not None else {"status": "unavailable", "reason": AI_ERR})

        self._json({"error": "not found"}, 404)

    def _put(self):
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["api", "crew"] and parts[3] == "scenario":
            aid = parts[2]
            sc = self._body().get("scenario", "Nominal")
            if sc not in SCENARIOS:
                return self._json({"error": f"unknown scenario {sc!r}", "allowed": list(SCENARIOS)}, 400)
            with db() as con:
                con.execute("UPDATE astronauts SET scenario=? WHERE id=?", (sc, aid))
                row = con.execute("SELECT scenario FROM astronauts WHERE id=?", (aid,)).fetchone()
            if aid in LAST:
                LAST[aid]["scenario"] = sc
            if sc == "Nominal":
                OVERRIDES[aid] = {"o2_boost": False, "cool_max": False, "shield_shelter": False}
                TRUE_STATE.pop(aid, None)
                if AI is not None:
                    AI.reset(aid)
            return self._json({"ok": True, "scenario": sc})

        if len(parts) == 4 and parts[:2] == ["api", "crew"] and parts[3] == "overrides":
            aid = parts[2]
            body = self._body()
            ov = get_overrides(aid)
            for k in ("o2_boost", "cool_max", "shield_shelter"):
                if k in body:
                    ov[k] = bool(body[k])
            with db() as con:
                row = con.execute("SELECT scenario FROM astronauts WHERE id=?", (aid,)).fetchone()
                sc = row["scenario"] if row else "Nominal"
                resolved = (
                    (sc == "Solar Storm" and ov.get("shield_shelter"))
                    or (sc == "Suit Leak" and ov.get("o2_boost"))
                    or (sc == "Thermal Spike" and ov.get("cool_max"))
                )
                if resolved:
                    con.execute("UPDATE astronauts SET scenario='Nominal' WHERE id=?", (aid,))
                    OVERRIDES[aid] = {"o2_boost": False, "cool_max": False, "shield_shelter": False}
                    TRUE_STATE.pop(aid, None)
                    if aid in LAST:
                        LAST[aid]["scenario"] = "Nominal"
                    if AI is not None:
                        AI.reset(aid)
            return self._json({"ok": True, "resolved": resolved})

        self._json({"error": "not found"}, 404)


# ============================================================================
# 3. PHOTOREALISTIC PBR ASTRONAUT + PRESERVED ASTRA // ORBITAL EVA OS UI
# ============================================================================
HTML_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="description" content="ASTRA Orbital EVA OS - 3D astronaut digital twin with live telemetry and AI health monitor.">
<meta name="theme-color" content="#02040A">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Ctext y='.9em' font-size='90'%3E%F0%9F%9A%80%3C/text%3E%3C/svg%3E">
<title>ASTRA // ORBITAL EVA OS</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@500;700&family=Space+Grotesk:wght@400;500;600;700&display=swap" rel="stylesheet">
<script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/loaders/GLTFLoader.js"></script>
<script src="https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/environments/RoomEnvironment.js"></script>
<style>
  :root {
    --bg-deep: #02040A;
    --glass: rgba(10, 16, 30, 0.65);
    --glass-strong: rgba(10, 16, 30, 0.85);
    --stroke: rgba(148, 163, 184, 0.18);
    --text-main: #F1F5F9;
    --text-dim: #94A3B8;
    --mint: #2DD4BF;
    --amber: #FBBF24;
    --coral: #FB7185;
  }

  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
    font-family: 'Space Grotesk', -apple-system, sans-serif;
  }

  body {
    background: radial-gradient(circle at 50% 45%, #070D1D 0%, var(--bg-deep) 85%);
    color: var(--text-main);
    width: 100vw;
    height: 100vh;
    overflow: hidden;
    position: relative;
  }

  #stage3d {
    position: fixed;
    inset: 0;
    width: 100%;
    height: 100%;
    display: block;
    cursor: grab;
    z-index: 1;
  }
  #stage3d:active { cursor: grabbing; }

  .top-bar {
    position: fixed;
    top: 20px;
    left: 24px;
    right: 24px;
    z-index: 10;
    display: flex;
    justify-content: space-between;
    align-items: center;
    pointer-events: none;
  }

  .capsule {
    pointer-events: auto;
    background: var(--glass);
    backdrop-filter: blur(18px);
    -webkit-backdrop-filter: blur(18px);
    border: 1px solid var(--stroke);
    border-radius: 99px;
    padding: 8px 18px;
    display: flex;
    align-items: center;
    gap: 12px;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.6);
  }

  .status-dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: var(--mint);
    box-shadow: 0 0 12px var(--mint);
    transition: all 0.25s;
  }
  .status-dot.warn { background: var(--amber); box-shadow: 0 0 14px var(--amber); }
  .status-dot.crit { background: var(--coral); box-shadow: 0 0 16px var(--coral); }

  .brand-name { font-weight: 700; font-size: 14px; letter-spacing: 0.04em; }
  .brand-sub { font-size: 12px; color: var(--text-dim); }

  .crew-select {
    background: transparent;
    border: none;
    color: var(--text-main);
    font-weight: 600;
    font-size: 13px;
    cursor: pointer;
    outline: none;
  }
  .crew-select option { background: #090E1A; color: #F1F5F9; }

  .mono {
    font-family: 'JetBrains Mono', monospace;
    font-size: 12px;
    color: var(--mint);
  }

  .hud-wing {
    position: fixed;
    top: 50%;
    transform: translateY(-50%);
    z-index: 10;
    display: flex;
    flex-direction: column;
    gap: 14px;
    pointer-events: none;
  }
  .hud-wing.left { left: 28px; }
  .hud-wing.right { right: 28px; align-items: flex-end; }

  .hud-node {
    pointer-events: auto;
    background: var(--glass);
    backdrop-filter: blur(18px);
    -webkit-backdrop-filter: blur(18px);
    border: 1px solid var(--stroke);
    border-radius: 18px;
    padding: 14px 18px;
    width: 215px;
    transition: all 0.25s ease;
    box-shadow: 0 10px 28px rgba(0, 0, 0, 0.5);
  }
  .hud-node.alert {
    border-color: rgba(251, 113, 133, 0.75);
    background: rgba(66, 18, 32, 0.76);
    box-shadow: 0 0 28px rgba(251, 113, 133, 0.3);
  }
  .node-kicker {
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--text-dim);
    display: flex;
    justify-content: space-between;
  }
  .node-value {
    font-family: 'JetBrains Mono', monospace;
    font-size: 24px;
    font-weight: 700;
    margin-top: 4px;
    color: var(--text-main);
  }
  .hud-node.alert .node-value { color: var(--coral); }
  .node-foot { font-size: 11px; color: var(--text-dim); margin-top: 3px; }

  .ring-orb {
    pointer-events: auto;
    background: var(--glass);
    backdrop-filter: blur(18px);
    border: 1px solid var(--stroke);
    border-radius: 18px;
    padding: 12px;
    width: 215px;
    text-align: center;
    transition: all 0.25s;
  }
  .ring-orb.vibe {
    border-color: var(--coral);
    animation: orbShake 0.14s infinite;
  }
  @keyframes orbShake {
    0%, 100% { transform: translate(0, 0); }
    25% { transform: translate(-2px, 1px); }
    75% { transform: translate(2px, -1px); }
  }
  #ringMini { width: 140px; height: 82px; display: block; margin: 0 auto; }

  .dock-wrap {
    position: fixed;
    bottom: 22px;
    left: 50%;
    transform: translateX(-50%);
    z-index: 20;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 10px;
    width: max-content;
    max-width: 95vw;
  }

  .ai-toast {
    background: var(--glass-strong);
    backdrop-filter: blur(20px);
    border: 1px solid rgba(45, 212, 191, 0.35);
    border-radius: 99px;
    padding: 8px 20px;
    font-size: 13px;
    font-weight: 500;
    color: var(--text-main);
    display: flex;
    align-items: center;
    gap: 10px;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.65);
    transition: all 0.25s;
  }
  .ai-toast.warn { border-color: var(--amber); background: rgba(54, 38, 12, 0.9); }
  .ai-toast.crit { border-color: var(--coral); background: rgba(68, 16, 29, 0.92); }
  .toast-badge {
    font-family: 'JetBrains Mono', monospace;
    font-size: 10.5px;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 99px;
    background: rgba(45, 212, 191, 0.16);
    color: var(--mint);
  }
  .ai-toast.warn .toast-badge { background: rgba(251, 191, 36, 0.2); color: var(--amber); }
  .ai-toast.crit .toast-badge { background: rgba(251, 113, 133, 0.22); color: var(--coral); }

  .dock {
    background: var(--glass-strong);
    backdrop-filter: blur(22px);
    -webkit-backdrop-filter: blur(22px);
    border: 1px solid var(--stroke);
    border-radius: 22px;
    padding: 8px 10px;
    display: flex;
    align-items: center;
    gap: 8px;
    box-shadow: 0 18px 45px rgba(0, 0, 0, 0.75);
    flex-wrap: wrap;
    justify-content: center;
  }

  .dock-group { display: flex; align-items: center; gap: 5px; }
  .dock-label {
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--text-dim);
    padding: 0 8px;
  }
  .dock-divider { width: 1px; height: 26px; background: var(--stroke); margin: 0 4px; }

  .pill-btn {
    border: 1px solid transparent;
    background: rgba(255, 255, 255, 0.05);
    color: var(--text-dim);
    padding: 8px 13px;
    border-radius: 13px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.18s ease;
  }
  .pill-btn:hover { color: var(--text-main); background: rgba(255, 255, 255, 0.11); }
  .pill-btn.active {
    background: rgba(251, 113, 133, 0.2);
    border-color: rgba(251, 113, 133, 0.55);
    color: #FFE4E6;
  }
  .pill-btn.nom.active {
    background: rgba(45, 212, 191, 0.18);
    border-color: rgba(45, 212, 191, 0.5);
    color: var(--mint);
  }

  .fix-btn {
    border: 1px solid var(--stroke);
    background: rgba(255, 255, 255, 0.03);
    color: var(--text-dim);
    padding: 8px 14px;
    border-radius: 13px;
    font-size: 12px;
    font-weight: 600;
    opacity: 0.42;
    cursor: not-allowed;
    transition: all 0.2s ease;
  }
  .fix-btn.ready {
    opacity: 1;
    cursor: pointer;
    background: linear-gradient(135deg, rgba(45, 212, 191, 0.24), rgba(56, 189, 248, 0.24));
    border-color: var(--mint);
    color: #FFFFFF;
    box-shadow: 0 0 20px rgba(45, 212, 191, 0.35);
    animation: pulseMint 1.3s infinite;
  }
  .fix-btn.ready:hover {
    background: var(--mint);
    color: #062825;
    transform: translateY(-1px);
  }
  @keyframes pulseMint {
    50% { box-shadow: 0 0 28px rgba(45, 212, 191, 0.6); }
  }
  /* AI co-pilot panel */
  .ai-bar { height: 4px; border-radius: 3px; background: rgba(148, 163, 184, 0.18); margin-top: 7px; overflow: hidden; }
  .ai-bar-fill { height: 100%; width: 0%; background: var(--mint); transition: width 0.4s ease, background 0.4s ease; }
  .hud-node.ai-watch { border-color: var(--amber); }
  .hud-node.ai-warn { border-color: var(--coral); }

  /* Crew health AI */
  .hud-node.health-watch { border-color: var(--amber); }
  .hud-node.health-warn { border-color: var(--amber); background: rgba(54, 38, 12, 0.80); }
  .hud-node.health-crit {
    border-color: rgba(251, 113, 133, 0.75);
    background: rgba(66, 18, 32, 0.78);
    box-shadow: 0 0 28px rgba(251, 113, 133, 0.3);
  }
  .hud-node.health-warn .node-value { color: var(--amber); }
  .hud-node.health-crit .node-value { color: var(--coral); }
  .health-action { color: var(--text-main); opacity: 0.85; }
  .rpt-btn {
    margin-top: 8px; width: 100%; padding: 7px 10px; border-radius: 11px; cursor: pointer;
    border: 1px solid var(--coral); background: rgba(251, 113, 133, 0.18);
    color: #FFE4E6; font-size: 11.5px; font-weight: 700; letter-spacing: 0.03em;
  }
  .rpt-btn:hover { background: var(--coral); color: #2A0A12; }

  .err-banner {
    position: fixed; top: 78px; left: 50%; transform: translateX(-50%); z-index: 15;
    display: none; align-items: center; gap: 12px; max-width: min(900px, 92vw);
    padding: 9px 12px 9px 18px; border-radius: 99px; font-size: 13px; font-weight: 600;
    backdrop-filter: blur(18px); -webkit-backdrop-filter: blur(18px);
    box-shadow: 0 12px 34px rgba(0, 0, 0, 0.7);
  }
  .err-banner.show { display: flex; }
  .err-banner.crit { background: rgba(68, 16, 29, 0.94); border: 1px solid var(--coral); color: #FFE4E6; animation: errPulse 1.2s infinite; }
  .err-banner.warn { background: rgba(54, 38, 12, 0.94); border: 1px solid var(--amber); color: #FEF3C7; }
  @keyframes errPulse { 50% { box-shadow: 0 0 34px rgba(251, 113, 133, 0.55); } }
  .err-banner button {
    border: 1px solid currentColor; background: transparent; color: inherit; border-radius: 99px;
    padding: 5px 13px; font-size: 11.5px; font-weight: 700; cursor: pointer; white-space: nowrap;
  }
  .err-banner button:hover { background: rgba(255, 255, 255, 0.14); }

  .modal {
    position: fixed; inset: 0; z-index: 40; display: none; align-items: center; justify-content: center;
    background: rgba(2, 4, 10, 0.72); backdrop-filter: blur(6px);
  }
  .modal.show { display: flex; }
  .modal-card {
    width: min(720px, 94vw); max-height: 86vh; display: flex; flex-direction: column;
    background: var(--glass-strong); border: 1px solid var(--stroke); border-radius: 20px;
    box-shadow: 0 24px 70px rgba(0, 0, 0, 0.85); overflow: hidden;
  }
  .modal-head {
    display: flex; justify-content: space-between; align-items: center; padding: 14px 18px;
    border-bottom: 1px solid var(--stroke); font-weight: 700; font-size: 14px;
  }
  .modal-head button, .modal-foot button {
    border: 1px solid var(--stroke); background: rgba(255, 255, 255, 0.06); color: var(--text-main);
    border-radius: 11px; padding: 7px 14px; font-size: 12px; font-weight: 600; cursor: pointer;
  }
  .modal-head button:hover, .modal-foot button:hover { background: rgba(255, 255, 255, 0.14); }
  #rptBody {
    margin: 0; padding: 16px 18px; overflow: auto; font-family: 'JetBrains Mono', monospace;
    font-size: 12px; line-height: 1.55; color: var(--text-main); white-space: pre-wrap;
  }
  .modal-foot { display: flex; gap: 8px; justify-content: flex-end; padding: 12px 18px; border-top: 1px solid var(--stroke); }

  /* Polish: focus, hover, scrollbars */
  *:focus-visible { outline: 2px solid var(--mint); outline-offset: 2px; }
  ::selection { background: rgba(45, 212, 191, 0.35); color: #fff; }
  ::-webkit-scrollbar { width: 8px; height: 8px; }
  ::-webkit-scrollbar-track { background: rgba(2, 4, 10, 0.4); }
  ::-webkit-scrollbar-thumb { background: rgba(148, 163, 184, 0.25); border-radius: 4px; }
  ::-webkit-scrollbar-thumb:hover { background: rgba(148, 163, 184, 0.45); }

  .hud-node, .ring-orb, .capsule { transition: transform 0.2s ease, box-shadow 0.2s ease, border-color 0.2s ease; }
  .hud-node:hover, .ring-orb:hover { transform: translateY(-2px); box-shadow: 0 14px 34px rgba(0, 0, 0, 0.6); }
  .pill-btn, .fix-btn { transition: transform 0.15s ease, background 0.15s ease, box-shadow 0.15s ease; }
  .pill-btn:active, .fix-btn:active { transform: translateY(1px); }
  .capsule:hover { border-color: rgba(45, 212, 191, 0.35); }

  /* subtle animated background */
  body::before {
    content: ''; position: fixed; inset: 0; z-index: 0; pointer-events: none;
    background: radial-gradient(circle at 20% 30%, rgba(45, 212, 191, 0.05), transparent 40%),
                radial-gradient(circle at 80% 70%, rgba(56, 189, 248, 0.04), transparent 45%);
    animation: bgDrift 18s ease-in-out infinite alternate;
  }
  @keyframes bgDrift { from { transform: translate(0,0); } to { transform: translate(-30px, 20px); } }
  #stage3d { z-index: 1; }

  @media (max-width: 900px) {
    .hud-wing { position: static; transform: none; flex-direction: row; flex-wrap: wrap; justify-content: center; padding: 12px; }
    .hud-node, .ring-orb { width: 160px; }
    .dock { padding: 6px 8px; }
    .pill-btn { padding: 6px 10px; font-size: 11px; }
  }

  /* ==========================================================================
     REFINEMENT LAYER - app shell, type scale, refined cards
     ========================================================================== */
  :root {
    --bg-deep: #04070D;
    --panel-top: rgba(15, 22, 38, 0.78);
    --panel-bottom: rgba(7, 11, 20, 0.84);
    --stroke: rgba(148, 163, 184, 0.16);
    --stroke-strong: rgba(148, 163, 184, 0.30);
    --text-main: #E8EDF5;
    --text-dim: #8C9BB0;
    --text-mute: #607085;
    --radius: 14px;
  }

  body { background: #04070D; }

  /* faint engineering grid, faded at the edges */
  body::before {
    content: ''; position: fixed; inset: 0; z-index: 0; pointer-events: none; animation: none;
    background-image:
      linear-gradient(rgba(148, 163, 184, 0.05) 1px, transparent 1px),
      linear-gradient(90deg, rgba(148, 163, 184, 0.05) 1px, transparent 1px);
    background-size: 64px 64px;
    -webkit-mask-image: radial-gradient(circle at 50% 50%, #000 30%, transparent 80%);
    mask-image: radial-gradient(circle at 50% 50%, #000 30%, transparent 80%);
  }
  /* vignette above the 3D scene, below the HUD */
  body::after {
    content: ''; position: fixed; inset: 0; z-index: 2; pointer-events: none;
    background: radial-gradient(circle at 50% 52%, transparent 42%, rgba(2, 4, 10, 0.62) 100%);
  }

  /* ---------------------------------------------------------------- header */
  .top-bar {
    top: 0; left: 0; right: 0; height: 68px; padding: 0 30px;
    border-bottom: 1px solid var(--stroke);
    background: linear-gradient(180deg, rgba(6, 10, 18, 0.94), rgba(6, 10, 18, 0.60));
    backdrop-filter: blur(18px); -webkit-backdrop-filter: blur(18px);
    gap: 26px;
  }
  .brand { display: flex; align-items: center; gap: 12px; min-width: 0; }
  .brand-mark { width: 30px; height: 30px; flex: 0 0 auto; color: var(--mint); }
  .brand-text { min-width: 0; }
  .brand-title {
    font-size: 14.5px; font-weight: 700; line-height: 1.15;
    letter-spacing: 0.14em; text-transform: uppercase; white-space: nowrap;
  }
  .brand-title span {
    margin-left: 8px; font-size: 12.5px; font-weight: 500; letter-spacing: 0.03em;
    text-transform: none; color: var(--text-dim);
  }
  .brand-sub {
    margin-top: 3px; font-size: 11px; letter-spacing: 0.03em; color: var(--text-mute);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }

  .header-meta {
    display: flex; align-items: center; gap: 9px; padding: 7px 15px;
    border: 1px solid var(--stroke); border-radius: 99px; background: rgba(148, 163, 184, 0.05);
  }
  .meta-label { font-size: 10.5px; font-weight: 600; letter-spacing: 0.1em; text-transform: uppercase; color: var(--text-dim); }
  .status-dot { width: 7px; height: 7px; box-shadow: 0 0 10px var(--mint); }

  .header-right { display: flex; align-items: center; gap: 24px; }
  .field { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
  .field-label { font-size: 9px; font-weight: 600; letter-spacing: 0.13em; text-transform: uppercase; color: var(--text-mute); }
  .crew-select { padding: 0; font-size: 13px; font-weight: 600; }
  .header-right .mono { font-size: 13px; color: var(--text-main); font-variant-numeric: tabular-nums; }

  /* --------------------------------------------------------------- HUD cards */
  .hud-wing.left { left: 30px; }
  .hud-wing.right { right: 30px; }

  .hud-node, .ring-orb {
    width: 232px; padding: 16px 18px; border-radius: var(--radius); border-color: var(--stroke);
    background: linear-gradient(180deg, var(--panel-top), var(--panel-bottom));
    box-shadow: 0 1px 0 rgba(255, 255, 255, 0.035) inset, 0 10px 26px rgba(0, 0, 0, 0.38);
  }
  .ring-orb { padding: 14px; }
  .hud-node:hover, .ring-orb:hover {
    transform: translateY(-1px); border-color: var(--stroke-strong);
    box-shadow: 0 1px 0 rgba(255, 255, 255, 0.05) inset, 0 14px 32px rgba(0, 0, 0, 0.5);
  }
  .node-kicker {
    font-size: 9.5px; font-weight: 600; letter-spacing: 0.13em; color: var(--text-mute);
    padding-bottom: 7px; border-bottom: 1px solid rgba(148, 163, 184, 0.10);
  }
  .node-value {
    margin-top: 8px; font-size: 23px; font-weight: 600; letter-spacing: -0.01em;
    font-variant-numeric: tabular-nums;
  }
  .unit {
    margin-left: 5px; font-family: 'Space Grotesk', sans-serif; font-size: 11px;
    font-weight: 500; letter-spacing: 0.04em; color: var(--text-dim);
  }
  .node-foot { font-size: 11px; line-height: 1.45; color: var(--text-dim); margin-top: 5px; }

  .hud-node.alert {
    border-color: rgba(251, 113, 133, 0.50);
    background: linear-gradient(180deg, rgba(52, 16, 28, 0.86), rgba(24, 8, 14, 0.92));
    box-shadow: 0 0 0 1px rgba(251, 113, 133, 0.14) inset;
  }

  /* ---------------------------------------------------------------- dock bar */
  .dock-wrap {
    left: 0; right: 0; bottom: 0; transform: none; width: 100%; max-width: none;
    gap: 0; padding: 0;
  }
  .dock {
    width: 100%; border-radius: 0; border: 0; border-top: 1px solid var(--stroke);
    background: linear-gradient(180deg, rgba(6, 10, 18, 0.76), rgba(4, 7, 13, 0.96));
    padding: 12px 30px 14px; gap: 26px; justify-content: center;
    box-shadow: 0 -10px 30px rgba(0, 0, 0, 0.45);
  }
  .dock-group { flex-direction: column; align-items: flex-start; gap: 7px; }
  .dock-label {
    padding: 0; font-size: 9.5px; font-weight: 600; letter-spacing: 0.14em; color: var(--text-dim);
  }
  .dock-divider { height: 34px; margin: 16px 2px 0; background: var(--stroke); }

  .seg {
    display: flex; gap: 3px; padding: 4px;
    border: 1px solid var(--stroke); border-radius: 12px; background: rgba(148, 163, 184, 0.05);
  }
  .seg .pill-btn, .seg .fix-btn { padding: 7px 12px; border-radius: 8px; font-size: 12px; font-weight: 500; }
  .pill-btn { background: transparent; }
  .pill-btn:hover { background: rgba(255, 255, 255, 0.08); }
  .pill-btn.active { background: rgba(251, 113, 133, 0.16); border-color: rgba(251, 113, 133, 0.42); color: #FFD9DE; }
  .pill-btn.nom.active { background: rgba(45, 212, 191, 0.14); border-color: rgba(45, 212, 191, 0.42); color: #8AEEE0; }
  .fix-btn.ready {
    background: rgba(45, 212, 191, 0.14); border: 1px solid rgba(45, 212, 191, 0.55); color: #C8FFF6;
    box-shadow: 0 0 0 1px rgba(45, 212, 191, 0.12); animation: softGlow 2.6s ease-in-out infinite;
  }
  .fix-btn.ready:hover { background: rgba(45, 212, 191, 0.28); color: #FFFFFF; }
  @keyframes softGlow { 50% { box-shadow: 0 0 18px rgba(45, 212, 191, 0.28); } }

  .ai-toast {
    margin-bottom: 10px; padding: 7px 16px; border-radius: 8px; font-size: 12px;
    border-color: rgba(148, 163, 184, 0.20); background: rgba(8, 13, 22, 0.92);
  }
  .toast-badge { padding: 3px 7px; border-radius: 5px; font-size: 9.5px; letter-spacing: 0.12em; }

  /* ------------------------------------------------------------ viewport marks */
  .viewport-frame { position: fixed; inset: 0; z-index: 3; pointer-events: none; }
  .viewport-frame .corner { position: absolute; width: 16px; height: 16px; border: 1px solid rgba(148, 163, 184, 0.34); }
  .corner.tl { top: 82px; left: 12px; border-right: 0; border-bottom: 0; }
  .corner.tr { top: 82px; right: 12px; border-left: 0; border-bottom: 0; }
  .corner.bl { bottom: 96px; left: 12px; border-right: 0; border-top: 0; }
  .corner.br { bottom: 96px; right: 12px; border-left: 0; border-top: 0; }
  .viewport-caption {
    position: fixed; bottom: 92px; left: 34px; z-index: 4; pointer-events: none;
    font-size: 9px; font-weight: 600; letter-spacing: 0.2em; text-transform: uppercase; color: var(--text-mute);
  }
  .viewport-caption.right { left: auto; right: 34px; }

  .err-banner { top: 82px; border-radius: 8px; }

  /* ---------------------------------------------------------------- modal */
  .modal-card { border-radius: var(--radius); width: min(760px, 94vw); }
  .modal-head { font-size: 13px; letter-spacing: 0.02em; }
  #rptBody { font-size: 11.5px; line-height: 1.65; }

  @media (max-width: 900px) {
    .top-bar { height: auto; padding: 10px 16px; gap: 10px; flex-wrap: wrap; }
    .header-meta, .brand-sub { display: none; }
    .header-right { gap: 16px; }
    .hud-wing {
      position: fixed; left: 0; right: 0; transform: none; flex-direction: row;
      gap: 8px; overflow-x: auto; padding: 8px 14px; pointer-events: auto;
    }
    .hud-wing.left { top: auto; bottom: 86px; }
    .hud-wing.right { top: 74px; bottom: auto; align-items: stretch; }
    .hud-node, .ring-orb { width: 164px; flex: 0 0 auto; }
    .node-value { font-size: 20px; }
    .viewport-frame, .viewport-caption { display: none; }
    .dock { justify-content: flex-start; flex-wrap: nowrap; overflow-x: auto; padding: 10px 14px; gap: 14px; }
    .dock-divider { display: none; }
    .seg .pill-btn, .seg .fix-btn { white-space: nowrap; }
    .ai-toast { display: none; }
    .err-banner { top: auto; bottom: 170px; }
  }
</style>
</head>
<body>

  <canvas id="stage3d"></canvas>

  <div class="viewport-frame" aria-hidden="true">
    <span class="corner tl"></span><span class="corner tr"></span>
    <span class="corner bl"></span><span class="corner br"></span>
  </div>
  <div class="viewport-caption" aria-hidden="true">Live feed &middot; xEMU digital twin</div>
  <div class="viewport-caption right" aria-hidden="true">WebGL &middot; PBR render</div>

  <header class="top-bar">
    <div class="brand">
      <svg class="brand-mark" viewBox="0 0 32 32" aria-hidden="true">
        <circle cx="16" cy="16" r="13" fill="none" stroke="currentColor" stroke-width="1.3" opacity="0.35"/>
        <ellipse cx="16" cy="16" rx="13" ry="5" fill="none" stroke="currentColor" stroke-width="1.3" transform="rotate(-28 16 16)" opacity="0.75"/>
        <circle cx="16" cy="16" r="3.2" fill="currentColor"/>
      </svg>
      <div class="brand-text">
        <div class="brand-title">ASTRA<span>Orbital EVA OS</span></div>
        <div id="modelTag" class="brand-sub">xEMU digital twin &middot; live telemetry</div>
      </div>
    </div>

    <div class="header-meta">
      <span id="statusDot" class="status-dot"></span>
      <span class="meta-label">Telemetry linked</span>
    </div>

    <div class="header-right">
      <div class="field">
        <span class="field-label">Crew</span>
        <select id="crewSelect" class="crew-select" onchange="switchCrew(this.value)">
          <option value="amira">Cdr. Amira Hassan</option>
          <option value="lukas">FE. Lukas Berg</option>
          <option value="yuki">MS. Yuki Tanaka</option>
        </select>
      </div>
      <div class="field">
        <span class="field-label">Mission elapsed</span>
        <span id="clock" class="mono">MET 04:22:00</span>
      </div>
    </div>
  </header>

  <div id="errBanner" class="err-banner">
    <span>&#9888;</span>
    <span id="errText"></span>
    <button onclick="openReport(document.getElementById('errBanner').dataset.aid)">View report</button>
  </div>

  <aside class="hud-wing left">
    <div id="node-neut" class="hud-node">
      <div class="node-kicker"><span>CANS Neutron</span><span>RBE 15x</span></div>
      <div id="valNeut" class="node-value">6.2 µSv/h</div>
      <div id="valCum" class="node-foot">Career: 184.2 / 600 mSv</div>
    </div>

    <div id="node-hr" class="hud-node">
      <div class="node-kicker"><span>Heart Rate</span><span>PPG</span></div>
      <div id="valHr" class="node-value">64 BPM</div>
      <canvas id="ppgWave" height="28" style="width:100%; margin-top:4px"></canvas>
    </div>

    <div id="node-ai" class="hud-node">
      <div class="node-kicker"><span>AI Co-pilot</span><span id="aiTag">LOADING</span></div>
      <div id="valAi" class="node-value">—</div>
      <div id="valAiFoot" class="node-foot">Loading models…</div>
      <div class="ai-bar"><div id="aiBarFill" class="ai-bar-fill"></div></div>
    </div>
  </aside>

  <aside class="hud-wing right">
    <div id="node-o2" class="hud-node">
      <div class="node-kicker"><span>Suit O2 & Pressure</span><span>PLSS</span></div>
      <div id="valO2Psi" class="node-value">98.6% · 4.30</div>
      <div id="valTemp" class="node-foot">Skin Temp: 36.6 °C</div>
    </div>

    <div id="node-health" class="hud-node">
      <div class="node-kicker"><span>Crew Health AI</span><span id="healthTag">...</span></div>
      <div id="valHealth" class="node-value">-- / 100</div>
      <div id="healthFeedback" class="node-foot">Waiting for telemetry...</div>
      <div id="healthAction" class="node-foot health-action"></div>
      <div class="ai-bar"><div id="healthBar" class="ai-bar-fill"></div></div>
      <button id="reportBtn" class="rpt-btn" style="display:none" onclick="openReport()">VIEW INCIDENT REPORT</button>
    </div>

    <div id="ringOrb" class="ring-orb">
      <div class="node-kicker" style="justify-content:center"><span>ASTRA-RING HAPTIC</span></div>
      <canvas id="ringMini" width="140" height="82"></canvas>
      <div id="ringLabel" class="node-foot" style="color:var(--mint); font-weight:600">Standby · Nominal</div>
    </div>
  </aside>

  <div class="dock-wrap">
    <div id="aiToast" class="ai-toast">
      <span id="toastBadge" class="toast-badge">NORMAL</span>
      <span id="toastMsg">All suit life-support and neutron sensors balanced.</span>
    </div>

    <div class="dock">
      <div class="dock-group">
        <span class="dock-label">Simulation</span>
        <div class="seg">
          <button id="sc-Nominal" class="pill-btn nom active" onclick="setScenario('Nominal')">Nominal</button>
          <button id="sc-Solar Storm" class="pill-btn" onclick="setScenario('Solar Storm')">Solar Storm</button>
          <button id="sc-Suit Leak" class="pill-btn" onclick="setScenario('Suit Leak')">Suit Leak</button>
          <button id="sc-Thermal Spike" class="pill-btn" onclick="setScenario('Thermal Spike')">Thermal Spike</button>
        </div>
      </div>

      <div class="dock-divider"></div>

      <div class="dock-group">
        <span class="dock-label">Countermeasures</span>
        <div class="seg">
          <button id="fix-shield_shelter" class="fix-btn" onclick="resolveWith('shield_shelter')">Deploy Shielding</button>
          <button id="fix-o2_boost" class="fix-btn" onclick="resolveWith('o2_boost')">O2 Pressure Purge</button>
          <button id="fix-cool_max" class="fix-btn" onclick="resolveWith('cool_max')">Max LCVG Cooling</button>
        </div>
      </div>

      <div class="dock-divider"></div>

      <div class="dock-group">
        <span class="dock-label">Camera</span>
        <div class="seg">
          <button class="pill-btn" onclick="focusView('FULL')">Suit</button>
          <button class="pill-btn" onclick="focusView('HELMET')">Helmet</button>
          <button class="pill-btn" onclick="focusView('CHEST')">Chest</button>
          <button class="pill-btn" onclick="focusView('RING')">Ring</button>
        </div>
      </div>
    </div>
  </div>

<div id="reportModal" class="modal" onclick="if (event.target === this) closeReport()">
    <div class="modal-card">
      <div class="modal-head"><span id="rptTitle">Incident report</span><button onclick="closeReport()">Close</button></div>
      <pre id="rptBody"></pre>
      <div class="modal-foot">
        <button onclick="copyReport()">Copy</button>
        <button onclick="downloadReport()">Download .txt</button>
      </div>
    </div>
  </div>

<script>
  window.addEventListener('error', () => {
    const t = document.getElementById('modelTag');
    if (t && typeof THREE === 'undefined') t.textContent = '3D engine could not load (no internet / CDN blocked) - HUD still running';
  });
  let currentAid = 'amira';
  let ppgData = [];
  let isAlert = false;

  async function setScenario(sc) {
    await fetch(`/api/crew/${currentAid}/scenario`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scenario: sc })
    });
    poll();
  }

  async function resolveWith(key) {
    const btn = document.getElementById(`fix-${key}`);
    if (!btn.classList.contains('ready')) return;
    await fetch(`/api/crew/${currentAid}/overrides`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ [key]: true })
    });
    poll();
  }

  function updateAI(ai) {
    const node = document.getElementById('node-ai');
    const tag = document.getElementById('aiTag');
    const val = document.getElementById('valAi');
    const foot = document.getElementById('valAiFoot');
    const bar = document.getElementById('aiBarFill');
    node.classList.remove('ai-warn', 'ai-watch');
    bar.style.width = '0%';
    bar.style.background = 'var(--mint)';
    if (!ai || ai.status === 'loading') {
      tag.textContent = 'LOADING'; val.textContent = '—'; foot.textContent = 'Loading models…'; return;
    }
    if (ai.status === 'warming_up') {
      tag.textContent = 'WARM-UP'; val.textContent = '—';
      foot.textContent = `Collecting data ${ai.have || 0}/${ai.need || 10} s`; return;
    }
    if (ai.status !== 'ok') {
      tag.textContent = 'OFFLINE'; val.textContent = 'AI offline';
      foot.textContent = ai.reason || 'AI unavailable'; return;
    }
    tag.textContent = 'LIVE';
    val.textContent = `${ai.state} ${Math.round(ai.confidence * 100)}%`;
    const pct = Math.round(ai.risk * 100);
    foot.textContent = `Alert risk, next ${ai.horizon_s} s: ${pct}%` + (ai.anomaly ? ' · anomaly' : '');
    bar.style.width = pct + '%';
    if (ai.level === 'warn') { node.classList.add('ai-warn'); bar.style.background = 'var(--coral)'; }
    else if (ai.level === 'watch') { node.classList.add('ai-watch'); bar.style.background = 'var(--amber)'; }
  }

  const CREW_NAMES = {};
  let reportFor = null;
  let reportText = '';

  function updateHealth(ai) {
    const node = document.getElementById('node-health');
    const tag = document.getElementById('healthTag');
    const val = document.getElementById('valHealth');
    const fb = document.getElementById('healthFeedback');
    const act = document.getElementById('healthAction');
    const bar = document.getElementById('healthBar');
    const btn = document.getElementById('reportBtn');
    node.classList.remove('health-watch', 'health-warn', 'health-crit');
    const h = ai && ai.health;
    if (!h) {
      tag.textContent = (ai && (ai.status === 'unavailable' || ai.status === 'error')) ? 'OFFLINE' : '...';
      val.textContent = '--';
      fb.textContent = (ai && ai.reason) ? ai.reason : 'Waiting for telemetry...';
      act.textContent = '';
      bar.style.width = '0%';
      btn.style.display = 'none';
      return;
    }
    const names = { ok: 'HEALTHY', watch: 'WATCH', warning: 'WARNING', critical: 'CRITICAL' };
    const cols = { ok: 'var(--mint)', watch: 'var(--amber)', warning: 'var(--amber)', critical: 'var(--coral)' };
    tag.textContent = names[h.severity] || h.severity;
    val.innerHTML = `${h.score}<span class="unit">/ 100</span>`;
    fb.textContent = h.headline;
    act.textContent = h.severity === 'ok' ? '' : ('Next: ' + ((h.actions && h.actions[0]) || 'check crew status'));
    node.title = (h.feedback || []).join(' | ');
    bar.style.width = h.score + '%';
    bar.style.background = cols[h.severity] || 'var(--mint)';
    if (h.severity === 'watch') node.classList.add('health-watch');
    if (h.severity === 'warning') node.classList.add('health-warn');
    if (h.severity === 'critical') node.classList.add('health-crit');
    btn.style.display = h.incident_id ? 'block' : 'none';
  }

  function showBanner(c) {
    const b = document.getElementById('errBanner');
    if (!c) { b.className = 'err-banner'; return; }
    b.className = 'err-banner show ' + (c.severity === 'critical' ? 'crit' : 'warn');
    b.dataset.aid = c.id;
    document.getElementById('errText').textContent =
      `${c.severity === 'critical' ? 'HEALTH ERROR' : 'HEALTH WARNING'} - ${c.name}: ${c.headline}`;
  }

  async function updateCrew() {
    try {
      const res = await fetch('/api/ai/crew');
      if (!res.ok) return;
      const d = await res.json();
      const sel = document.getElementById('crewSelect');
      let worst = null;
      (d.crew || []).forEach(c => {
        const opt = Array.from(sel.options).find(o => o.value === c.id);
        if (opt) {
          if (!(c.id in CREW_NAMES)) CREW_NAMES[c.id] = opt.textContent;
          const flag = c.rank >= 2 ? '  \u25B2' : c.rank === 1 ? '  \u25CB' : '';
          opt.textContent = CREW_NAMES[c.id] + flag;
        }
        if (c.rank >= 2 && (!worst || c.rank > worst.rank)) worst = c;
      });
      showBanner(worst);
    } catch (e) {}
  }

  async function openReport(aid) {
    aid = aid || currentAid;
    reportFor = aid;
    const body = document.getElementById('rptBody');
    const title = document.getElementById('rptTitle');
    document.getElementById('reportModal').classList.add('show');
    body.textContent = 'Loading report...';
    try {
      const res = await fetch(`/api/ai/report/${aid}`);
      const d = await res.json();
      if (d.report) {
        reportText = d.report.text;
        title.textContent = `Incident ${d.report.id} - ${d.report.status}`;
        body.textContent = reportText;
      } else {
        reportText = '';
        title.textContent = 'Incident report';
        body.textContent = 'No incident recorded for this crew member.';
      }
    } catch (e) {
      body.textContent = 'Could not load report: ' + e;
    }
  }
  function closeReport() { document.getElementById('reportModal').classList.remove('show'); }
  async function copyReport() {
    try { await navigator.clipboard.writeText(reportText); } catch (e) {}
  }
  function downloadReport() {
    if (!reportText) return;
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([reportText], { type: 'text/plain' }));
    a.download = `astra_incident_${reportFor || 'report'}.txt`;
    a.click();
    URL.revokeObjectURL(a.href);
  }

  function updateHUD(v, ai) {
    if (!v) return;
    const sc = v.scenario || 'Nominal';

    document.querySelectorAll('.pill-btn').forEach(b => b.classList.remove('active'));
    const activePill = document.getElementById(`sc-${sc}`);
    if (activePill) activePill.classList.add('active');

    const fixMap = {
      'Solar Storm': 'shield_shelter',
      'Suit Leak': 'o2_boost',
      'Thermal Spike': 'cool_max'
    };
    const requiredFix = fixMap[sc] || null;
    ['shield_shelter', 'o2_boost', 'cool_max'].forEach(k => {
      document.getElementById(`fix-${k}`).classList.toggle('ready', k === requiredFix);
    });

    const radAlert = v.neutron >= 25;
    const o2Alert = v.spo2 < 92 || v.psi < 3.5;
    const tempAlert = v.temp > 37.8;
    const hrAlert = v.hr > 115;

    const unit = (u) => `<span class="unit">${u}</span>`;
    document.getElementById('valNeut').innerHTML = `${v.neutron.toFixed(1)}${unit('µSv/h')}`;
    document.getElementById('valCum').textContent = `Career dose ${v.cumulative_msv.toFixed(1)} / 600 mSv`;
    document.getElementById('valHr').innerHTML = `${Math.round(v.hr)}${unit('BPM')}`;
    document.getElementById('valO2Psi').innerHTML = `${v.spo2.toFixed(1)}${unit('%')}<span class="unit" style="margin:0 4px">·</span>${v.psi.toFixed(2)}${unit('PSI')}`;
    document.getElementById('valTemp').textContent = `Skin temp ${v.temp.toFixed(1)} °C`;

    document.getElementById('node-neut').classList.toggle('alert', radAlert);
    document.getElementById('node-hr').classList.toggle('alert', hrAlert);
    document.getElementById('node-o2').classList.toggle('alert', o2Alert || tempAlert);

    const toast = document.getElementById('aiToast');
    const badge = document.getElementById('toastBadge');
    const msg = document.getElementById('toastMsg');
    const dot = document.getElementById('statusDot');

    let state = 'NORMAL';
    if (radAlert) {
      state = 'CRITICAL';
      msg.textContent = `Solar Storm (${v.neutron.toFixed(1)} µSv/h) — Click "Deploy Shielding" to auto-resolve.`;
    } else if (o2Alert) {
      state = 'CRITICAL';
      msg.textContent = `Suit Leak (${v.psi.toFixed(2)} PSI) — Click "O2 Pressure Purge" to auto-resolve.`;
    } else if (tempAlert || hrAlert) {
      state = 'WARNING';
      msg.textContent = `Thermal Spike (${v.temp.toFixed(1)} °C) — Click "Max LCVG Cooling" to auto-resolve.`;
    } else {
      msg.textContent = 'All suit life-support and neutron sensors balanced.';
    }

    // AI health monitor: catches problems the simple alarms miss (bradycardia, hypothermia, dose, sensor/telemetry faults)
    let aiHealth = false;
    if (state === 'NORMAL' && ai && ai.health && (ai.health.severity === 'warning' || ai.health.severity === 'critical')) {
      aiHealth = true;
      state = ai.health.severity === 'critical' ? 'CRITICAL' : 'WARNING';
      msg.textContent = `${ai.health.headline} - ${(ai.health.actions && ai.health.actions[0]) || 'check crew status'}.`;
    }

    // AI early warning: only speaks up while the rule-based alarms are still quiet
    let predictive = false;
    if (state === 'NORMAL' && ai && ai.status === 'ok' && ai.level === 'warn') {
      state = 'WARNING';
      predictive = true;
      const what = ai.state === 'Nominal' ? 'vitals drifting toward alert limits' : `${ai.state} pattern detected`;
      msg.textContent = `AI early warning: ${Math.round(ai.risk * 100)}% risk of an alert within ${ai.horizon_s} s — ${what}.`;
    }

    isAlert = state !== 'NORMAL';
    toast.className = 'ai-toast' + (state === 'CRITICAL' ? ' crit' : (state === 'WARNING' ? ' warn' : ''));
    dot.className = 'status-dot' + (state === 'CRITICAL' ? ' crit' : (state === 'WARNING' ? ' warn' : ''));
    badge.textContent = predictive ? 'PREDICTIVE' : (aiHealth ? 'AI HEALTH' : state);

    const orb = document.getElementById('ringOrb');
    const rLbl = document.getElementById('ringLabel');
    orb.classList.toggle('vibe', isAlert);
    rLbl.textContent = isAlert ? 'Haptic Alert Active' : 'Standby · Nominal';
    rLbl.style.color = state === 'CRITICAL' ? '#FB7185' : (state === 'WARNING' ? '#FBBF24' : '#2DD4BF');

    try {  // 3D objects may not exist yet (or at all, if the 3D engine failed to load) - never break the HUD for it
      const hex = state === 'CRITICAL' ? 0xFB7185 : (state === 'WARNING' ? 0xFBBF24 : 0x2DD4BF);
      suitRingMat.color.setHex(hex);
      ringWaveMat.color.setHex(hex);
      innerRingMat.color.setHex(hex);
      ringLight.color.setHex(hex);
      hullBeaconMat.color.setHex(isAlert ? 0xFB7185 : 0x2DD4BF);
      wristDialMat.color.setHex(hex);
    } catch (e) {}
  }

  async function poll() {
    try {
      const res = await fetch(`/api/state/${currentAid}`);
      if (!res.ok) return;
      const d = await res.json();
      if (d.ppg) ppgData = d.ppg;
      try { updateAI(d.ai); } catch (e) { console.error(e); }
      try { updateHealth(d.ai); } catch (e) { console.error(e); }
      try { if (d.vitals) updateHUD(d.vitals, d.ai); } catch (e) { console.error(e); }
      updateCrew();
    } catch (e) {
      document.getElementById('toastMsg').textContent = 'Connection to ASTRA server lost - retrying...';
    }
  }

  function switchCrew(aid) {
    currentAid = aid;
    poll();
  }

  let metSec = 15720;
  setInterval(() => {
    metSec++;
    const h = String(Math.floor(metSec / 3600)).padStart(2, '0');
    const m = String(Math.floor((metSec % 3600) / 60)).padStart(2, '0');
    const s = String(metSec % 60).padStart(2, '0');
    document.getElementById('clock').textContent = `MET ${h}:${m}:${s}`;
    poll();
  }, 1000);

  // =========================================================================
  // THREE.JS PHOTOREALISTIC PBR RENDERER + PMREM STUDIO ENVIRONMENT
  // =========================================================================
  const canvas = document.getElementById('stage3d');
  const scene = new THREE.Scene();
  scene.fog = new THREE.FogExp2(0x02040A, 0.011);

  const camera = new THREE.PerspectiveCamera(35, window.innerWidth / window.innerHeight, 0.1, 200);
  camera.position.set(0.32, 0.10, 7.3);

  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, powerPreference: 'high-performance' });
  renderer.setSize(window.innerWidth, window.innerHeight);
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  renderer.outputEncoding = THREE.sRGBEncoding;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.15;
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;

  // Generate Realistic PBR Environment Map for Helmet Visor & Metallic Reflections
  const pmremGenerator = new THREE.PMREMGenerator(renderer);
  const envTex = pmremGenerator.fromScene(new THREE.RoomEnvironment(), 0.04).texture;
  scene.environment = envTex;

  // Cinematic 3-Point Orbital Lighting with Soft Shadows
  scene.add(new THREE.HemisphereLight(0xF8FAFC, 0x1E293B, 0.72));

  const sunLight = new THREE.DirectionalLight(0xFFFDF8, 1.55);
  sunLight.position.set(4.5, 6.5, 5.2);
  sunLight.castShadow = true;
  sunLight.shadow.mapSize.width = 2048;
  sunLight.shadow.mapSize.height = 2048;
  sunLight.shadow.bias = -0.0005;
  scene.add(sunLight);

  const rimLight = new THREE.DirectionalLight(0x7DD3FC, 0.65);
  rimLight.position.set(-4.5, 2.5, -3.5);
  scene.add(rimLight);

  const fillLight = new THREE.DirectionalLight(0xCBD5E1, 0.42);
  fillLight.position.set(-2.5, -1.5, 4.0);
  scene.add(fillLight);

  // -------------------------------------------------------------------------
  // A. PRESERVED SPACE BACKDROP (STARFIELD, BLUE PLANET, ORBITING SPACESHIP)
  // -------------------------------------------------------------------------
  const starCount = 2000;
  const starPos = new Float32Array(starCount * 3);
  const starColors = new Float32Array(starCount * 3);
  const starPalette = [new THREE.Color(0xFFFFFF), new THREE.Color(0xBAE6FD), new THREE.Color(0xFDE68A), new THREE.Color(0xC7D2FE)];
  for (let i = 0; i < starCount; i++) {
    starPos[i * 3] = (Math.random() - 0.5) * 100;
    starPos[i * 3 + 1] = (Math.random() - 0.5) * 70;
    starPos[i * 3 + 2] = -Math.random() * 95 + 10;
    const c = starPalette[i % starPalette.length];
    starColors[i * 3] = c.r; starColors[i * 3 + 1] = c.g; starColors[i * 3 + 2] = c.b;
  }
  const starGeo = new THREE.BufferGeometry();
  starGeo.setAttribute('position', new THREE.BufferAttribute(starPos, 3));
  starGeo.setAttribute('color', new THREE.BufferAttribute(starColors, 3));
  scene.add(new THREE.Points(starGeo, new THREE.PointsMaterial({ size: 0.14, vertexColors: true, transparent: true, opacity: 0.92 })));

  const planetGroup = new THREE.Group();
  planetGroup.position.set(-12.0, -5.5, -27.0);
  scene.add(planetGroup);
  const planetMesh = new THREE.Mesh(
    new THREE.SphereGeometry(7.5, 48, 48),
    new THREE.MeshStandardMaterial({ color: 0x16233F, roughness: 0.92, metalness: 0.05, envMapIntensity: 0.12 })
  );
  planetGroup.add(planetMesh);
  planetGroup.add(new THREE.Mesh(
    new THREE.SphereGeometry(7.78, 48, 48),
    new THREE.MeshBasicMaterial({ color: 0x38BDF8, transparent: true, opacity: 0.09, side: THREE.BackSide })
  ));

  const spaceshipGroup = new THREE.Group();
  spaceshipGroup.position.set(7.4, 2.3, -21.0);
  spaceshipGroup.rotation.set(0.18, -0.52, -0.14);
  spaceshipGroup.scale.setScalar(0.72);
  scene.add(spaceshipGroup);

  const hullMetal = new THREE.MeshStandardMaterial({ color: 0x94A3B8, roughness: 0.3, metalness: 0.85, envMapIntensity: 0.6 });
  const goldFoil = new THREE.MeshStandardMaterial({ color: 0xD97706, roughness: 0.25, metalness: 0.92, envMapIntensity: 0.7 });
  const solarMat = new THREE.MeshStandardMaterial({ color: 0x0F294A, emissive: 0x071933, roughness: 0.22, metalness: 0.85 });
  const thrusterGlowMat = new THREE.MeshBasicMaterial({ color: 0x38BDF8, transparent: true, opacity: 0.85 });
  const hullBeaconMat = new THREE.MeshBasicMaterial({ color: 0x2DD4BF });

  const mainHull = new THREE.Mesh(new THREE.CylinderGeometry(0.85, 0.95, 5.4, 32), hullMetal);
  mainHull.rotation.z = Math.PI / 2;
  spaceshipGroup.add(mainHull);

  const forwardModule = new THREE.Mesh(new THREE.CylinderGeometry(0.55, 0.85, 1.6, 32), goldFoil);
  forwardModule.rotation.z = Math.PI / 2;
  forwardModule.position.x = -3.3;
  spaceshipGroup.add(forwardModule);

  const centrifugeRing = new THREE.Group();
  centrifugeRing.position.x = 0.4;
  spaceshipGroup.add(centrifugeRing);
  const ringTorus = new THREE.Mesh(new THREE.TorusGeometry(2.15, 0.16, 16, 48), hullMetal);
  ringTorus.rotation.y = Math.PI / 2;
  centrifugeRing.add(ringTorus);

  [-1, 1].forEach(dir => {
    const wing = new THREE.Mesh(new THREE.BoxGeometry(1.4, 0.04, 4.6), solarMat);
    wing.position.set(1.6, 0, dir * 3.2);
    spaceshipGroup.add(wing);
  });

  const thrusterPlume = new THREE.Mesh(new THREE.ConeGeometry(0.62, 3.4, 24, 1, true), thrusterGlowMat);
  thrusterPlume.rotation.z = -Math.PI / 2;
  thrusterPlume.position.x = 5.1;
  spaceshipGroup.add(thrusterPlume);

  const hullBeacon = new THREE.Mesh(new THREE.SphereGeometry(0.09, 12, 12), hullBeaconMat);
  hullBeacon.position.set(-3.9, 0.65, 0);
  spaceshipGroup.add(hullBeacon);

  // -------------------------------------------------------------------------
  // B. HIGH-RESOLUTION PBR FABRIC NORMAL, ROUGHNESS & AO TEXTURE GENERATORS
  // -------------------------------------------------------------------------
  function createPBRFabricMaps() {
    const size = 1024;
    const diffC = document.createElement('canvas');
    const bumpC = document.createElement('canvas');
    const roughC = document.createElement('canvas');
    diffC.width = bumpC.width = roughC.width = size;
    diffC.height = bumpC.height = roughC.height = size;

    const dCtx = diffC.getContext('2d');
    const bCtx = bumpC.getContext('2d');
    const rCtx = roughC.getContext('2d');

    // Off-white woven ortho-fabric base with subtle weathering & AO
    dCtx.fillStyle = '#E2E4E8';
    dCtx.fillRect(0, 0, size, size);
    bCtx.fillStyle = '#808080';
    bCtx.fillRect(0, 0, size, size);
    rCtx.fillStyle = '#C8C8C8';
    rCtx.fillRect(0, 0, size, size);

    // Micro ripstop weave
    for (let i = 0; i < size; i += 4) {
      dCtx.fillStyle = i % 8 === 0 ? 'rgba(90, 98, 110, 0.09)' : 'rgba(255, 255, 255, 0.14)';
      dCtx.fillRect(0, i, size, 1.5);
      dCtx.fillRect(i, 0, 1.5, size);

      bCtx.fillStyle = i % 8 === 0 ? '#6A6A6A' : '#969696';
      bCtx.fillRect(0, i, size, 1.5);
      bCtx.fillRect(i, 0, 1.5, size);
    }

    // Deep organic pressure-suit creases & folds (matching IMAGE 2)
    for (let i = 0; i < 160; i++) {
      const y = (i / 160) * size;
      const freq = 0.012 + (i % 5) * 0.003;
      const phase = i * 2.37;
      const amp = 14 + (i % 7) * 3.5;

      // Ambient Occlusion valley shadow in diffuse
      const dg = dCtx.createLinearGradient(0, y - 9, 0, y + 9);
      dg.addColorStop(0, 'rgba(226,228,232,0)');
      dg.addColorStop(0.42, 'rgba(72, 78, 88, 0.44)');
      dg.addColorStop(0.58, 'rgba(252, 253, 255, 0.55)');
      dg.addColorStop(1, 'rgba(226,228,232,0)');
      dCtx.fillStyle = dg;

      // Height ridge in bump map
      const bg = bCtx.createLinearGradient(0, y - 9, 0, y + 9);
      bg.addColorStop(0, 'rgba(128,128,128,0)');
      bg.addColorStop(0.42, 'rgba(28, 28, 28, 0.78)');
      bg.addColorStop(0.58, 'rgba(235, 235, 235, 0.85)');
      bg.addColorStop(1, 'rgba(128,128,128,0)');
      bCtx.fillStyle = bg;

      [dCtx, bCtx].forEach(ctx => {
        ctx.beginPath();
        ctx.moveTo(0, y);
        ctx.bezierCurveTo(
          size * 0.33, y + Math.sin(phase) * amp,
          size * 0.66, y - Math.cos(phase * freq * 60) * amp,
          size, y
        );
        ctx.lineTo(size, y + 14);
        ctx.lineTo(0, y + 14);
        ctx.closePath();
        ctx.fill();
      });
    }

    // Stitched vertical & horizontal seam lines
    dCtx.strokeStyle = 'rgba(65, 72, 82, 0.45)';
    dCtx.setLineDash([6, 4]);
    dCtx.lineWidth = 2;
    [256, 512, 768].forEach(pos => {
      dCtx.beginPath(); dCtx.moveTo(pos, 0); dCtx.lineTo(pos, size); dCtx.stroke();
    });

    const map = new THREE.CanvasTexture(diffC);
    const bumpMap = new THREE.CanvasTexture(bumpC);
    const roughnessMap = new THREE.CanvasTexture(roughC);
    [map, bumpMap, roughnessMap].forEach(t => {
      t.wrapS = t.wrapT = THREE.RepeatWrapping;
      t.repeat.set(2, 2);
    });
    return { map, bumpMap, roughnessMap };
  }

  function createQuiltedPadMaps(cols, rows) {
    const c = document.createElement('canvas');
    const b = document.createElement('canvas');
    c.width = b.width = 512;
    c.height = b.height = 512;
    const ctx = c.getContext('2d');
    const btx = b.getContext('2d');

    ctx.fillStyle = '#B8BEC7'; ctx.fillRect(0, 0, 512, 512);
    btx.fillStyle = '#303030'; btx.fillRect(0, 0, 512, 512);

    const cw = 512 / cols, ch = 512 / rows;
    for (let r = 0; r < rows; r++) {
      for (let col = 0; col < cols; col++) {
        const cx = col * cw + cw * 0.5, cy = r * ch + ch * 0.5;
        const rad = Math.max(cw, ch) * 0.68;

        const g = ctx.createRadialGradient(cx, cy, 2, cx, cy, rad);
        g.addColorStop(0, '#F1F4F8');
        g.addColorStop(0.75, '#D4D9E0');
        g.addColorStop(1, '#7A828E');
        ctx.fillStyle = g;
        ctx.fillRect(col * cw + 2, r * ch + 2, cw - 4, ch - 4);

        const bg = btx.createRadialGradient(cx, cy, 2, cx, cy, rad);
        bg.addColorStop(0, '#FFFFFF');
        bg.addColorStop(0.78, '#B0B0B0');
        bg.addColorStop(1, '#181818');
        btx.fillStyle = bg;
        btx.fillRect(col * cw + 2, r * ch + 2, cw - 4, ch - 4);
      }
    }
    return { map: new THREE.CanvasTexture(c), bumpMap: new THREE.CanvasTexture(b) };
  }

  const fabricPBR = createPBRFabricMaps();
  const waistPadPBR = createQuiltedPadMaps(22, 1);
  const shinPadPBR = createQuiltedPadMaps(3, 9);

  // Sculpted Vertex Displacement Helper (converts smooth geometry into realistic creased fabric)
  function sculptOrganicFolds(geo, amp = 0.014, freqY = 26.0, freqX = 9.0) {
    const pos = geo.attributes.position;
    const norm = geo.attributes.normal;
    for (let i = 0; i < pos.count; i++) {
      const x = pos.getX(i), y = pos.getY(i), z = pos.getZ(i);
      const fold =
        Math.sin(y * freqY + Math.sin(x * freqX) * 2.2) * amp +
        Math.cos(y * (freqY * 1.9) + z * 11.0) * (amp * 0.45);
      pos.setXYZ(
        i,
        x + norm.getX(i) * fold,
        y + norm.getY(i) * fold,
        z + norm.getZ(i) * fold
      );
    }
    geo.computeVertexNormals();
    return geo;
  }

  const evaClothMat = new THREE.MeshStandardMaterial({
    map: fabricPBR.map,
    bumpMap: fabricPBR.bumpMap,
    bumpScale: 0.055,
    roughnessMap: fabricPBR.roughnessMap,
    roughness: 0.84,
    metalness: 0.04,
    envMapIntensity: 0.35
  });

  const hardShellMat = new THREE.MeshStandardMaterial({
    color: 0xDCE0E6,
    roughness: 0.38,
    metalness: 0.22,
    envMapIntensity: 0.55
  });

  const brushedMetalMat = new THREE.MeshStandardMaterial({
    color: 0x717A87,
    roughness: 0.32,
    metalness: 0.85,
    envMapIntensity: 0.75
  });

  const waistCummerbundMat = new THREE.MeshStandardMaterial({
    map: waistPadPBR.map,
    bumpMap: waistPadPBR.bumpMap,
    bumpScale: 0.05,
    roughness: 0.78,
    metalness: 0.05,
    envMapIntensity: 0.35
  });

  const shinArmorMat = new THREE.MeshStandardMaterial({
    map: shinPadPBR.map,
    bumpMap: shinPadPBR.bumpMap,
    bumpScale: 0.05,
    roughness: 0.72,
    metalness: 0.08,
    envMapIntensity: 0.4
  });

  const wristDialMat = new THREE.MeshBasicMaterial({ color: 0x2DD4BF });
  const suitRingMat = new THREE.MeshBasicMaterial({ color: 0x2DD4BF });
  const ringWaveMat = new THREE.MeshBasicMaterial({ color: 0x2DD4BF, transparent: true, opacity: 0.8, side: THREE.DoubleSide });

  // -------------------------------------------------------------------------
  // C. BUILD PHOTOREALISTIC IMAGE-2 SPACESUIT (AND AUTO-LOAD GLB IF PRESENT)
  // -------------------------------------------------------------------------
  const suit = new THREE.Group();
  scene.add(suit);
  let ringWaveMesh = null, leftArm = null, rightArm = null;

  function buildImage2PhotorealisticAstronaut() {
    // 1. REALISTIC SPHERICAL HELMET + CROWN FIN + SIDE COMM PODS + DOUBLE COLLAR + GOLD SUN VISOR
    const helmet = new THREE.Group();
    helmet.position.set(0, 1.43, 0.02);
    suit.add(helmet);

    // Outer Composite Helmet Shell
    const shell = new THREE.Mesh(
      new THREE.SphereGeometry(0.415, 64, 64, -Math.PI * 0.64, Math.PI * 1.28, 0, Math.PI * 0.90),
      hardShellMat
    );
    shell.rotation.y = Math.PI;
    shell.castShadow = true;
    helmet.add(shell);

    // Top Center Fin & Crown Vent (distinctive detail from IMAGE 2)
    const crownFin = new THREE.Mesh(new THREE.BoxGeometry(0.018, 0.055, 0.22), brushedMetalMat);
    crownFin.position.set(0, 0.41, 0.02);
    helmet.add(crownFin);
    const crownCap = new THREE.Mesh(new THREE.CylinderGeometry(0.032, 0.022, 0.03, 16), brushedMetalMat);
    crownCap.position.set(0, 0.415, 0.13);
    helmet.add(crownCap);

    // Side Metallic Comm & Ear Hinges (IMAGE 2)
    [-1, 1].forEach(side => {
      const earPod = new THREE.Mesh(new THREE.CylinderGeometry(0.078, 0.086, 0.055, 24), brushedMetalMat);
      earPod.rotation.z = Math.PI / 2;
      earPod.position.set(side * 0.41, 0.01, -0.02);
      helmet.add(earPod);

      const bolt = new THREE.Mesh(new THREE.CylinderGeometry(0.024, 0.024, 0.07, 16), hardShellMat);
      bolt.rotation.z = Math.PI / 2;
      bolt.position.set(side * 0.425, 0.02, -0.02);
      helmet.add(bolt);
    });

    // Thick Sculpted Visor Rim Gasket & Double Neck Bearing Collar (IMAGE 2)
    const rimGasket = new THREE.Mesh(new THREE.TorusGeometry(0.335, 0.034, 24, 64), hardShellMat);
    rimGasket.position.set(0, 0.01, 0.145);
    helmet.add(rimGasket);

    const upperCollar = new THREE.Mesh(new THREE.TorusGeometry(0.32, 0.042, 24, 64), hardShellMat);
    upperCollar.rotation.x = Math.PI / 2;
    upperCollar.position.set(0, -0.29, -0.01);
    helmet.add(upperCollar);

    const lowerCollar = new THREE.Mesh(new THREE.TorusGeometry(0.345, 0.046, 24, 64), brushedMetalMat);
    lowerCollar.rotation.x = Math.PI / 2;
    lowerCollar.position.set(0, -0.36, -0.01);
    helmet.add(lowerCollar);

    // Realistic Human Astronaut Head & Comm Cap Inside Helmet (IMAGE 2)
    const headGroup = new THREE.Group();
    headGroup.position.set(0, -0.02, 0.04);
    helmet.add(headGroup);

    const cranium = new THREE.Mesh(
      new THREE.SphereGeometry(0.195, 48, 48),
      new THREE.MeshStandardMaterial({ color: 0x8D5B46, roughness: 0.58, metalness: 0.02 })
    );
    cranium.scale.set(0.84, 1.06, 0.94);
    headGroup.add(cranium);

    // Nose & Brow Ridge for realistic facial silhouette through visor
    const nose = new THREE.Mesh(
      new THREE.ConeGeometry(0.026, 0.065, 16),
      new THREE.MeshStandardMaterial({ color: 0x85533E, roughness: 0.58 })
    );
    nose.rotation.x = 0.35;
    nose.position.set(0, -0.015, 0.185);
    headGroup.add(nose);

    const snoopyCap = new THREE.Mesh(
      new THREE.SphereGeometry(0.204, 48, 32, 0, Math.PI * 2, 0, Math.PI * 0.55),
      new THREE.MeshStandardMaterial({ color: 0x262B34, roughness: 0.85 })
    );
    headGroup.add(snoopyCap);

    // Half-Lowered Translucent Gold Sun-Shield Visor (signature detail in IMAGE 2)
    const goldShield = new THREE.Mesh(
      new THREE.SphereGeometry(0.352, 48, 32, -Math.PI * 0.35, Math.PI * 0.70, 0.24, 0.34),
      new THREE.MeshPhysicalMaterial({
        color: 0xD97706,
        emissive: 0x451A03,
        emissiveIntensity: 0.22,
        metalness: 0.92,
        roughness: 0.12,
        transparent: true,
        opacity: 0.86,
        envMapIntensity: 1.2
      })
    );
    goldShield.rotation.set(0.08, Math.PI * 0.5, 0);
    goldShield.position.set(0, 0.02, 0.09);
    helmet.add(goldShield);

    // Outer Clear/Smoked Polycarbonate Pressure Bubble with Environment Reflections
    const bubble = new THREE.Mesh(
      new THREE.SphereGeometry(0.345, 48, 48),
      new THREE.MeshPhysicalMaterial({
        color: 0xCBD5E1,
        metalness: 0.1,
        roughness: 0.05,
        transparent: true,
        opacity: 0.34,
        clearcoat: 1.0,
        clearcoatRoughness: 0.04,
        envMapIntensity: 1.35
      })
    );
    bubble.position.set(0, 0.01, 0.085);
    helmet.add(bubble);

    // 2. ANATOMICALLY SCULPTED UPPER TORSO + CHEST TELEMETRY MODULE + SINGLE CURVED HOSE
    const torsoPts = [
      new THREE.Vector2(0.33, -0.34),
      new THREE.Vector2(0.36, -0.18),
      new THREE.Vector2(0.38,  0.00),
      new THREE.Vector2(0.41,  0.18),
      new THREE.Vector2(0.42,  0.30),
      new THREE.Vector2(0.35,  0.36)
    ];
    const torsoGeo = sculptOrganicFolds(new THREE.LatheGeometry(torsoPts, 64), 0.012, 28.0, 10.0);
    const torso = new THREE.Mesh(torsoGeo, evaClothMat);
    torso.scale.set(1.16, 1.0, 0.82);
    torso.position.set(0, 0.76, 0);
    torso.castShadow = true;
    suit.add(torso);

    // Chest Control & Telemetry Box (matching IMAGE 2's gray housing, blue/amber panels & dials)
    const chestBox = new THREE.Group();
    chestBox.position.set(-0.02, 0.82, 0.33);
    suit.add(chestBox);

    const housing = new THREE.Mesh(new THREE.BoxGeometry(0.34, 0.24, 0.11), hardShellMat);
    housing.castShadow = true;
    chestBox.add(housing);

    // Left vertical array of 4 rotary switches
    for (let k = 0; k < 4; k++) {
      const dial = new THREE.Mesh(new THREE.CylinderGeometry(0.016, 0.018, 0.025, 16), brushedMetalMat);
      dial.rotation.x = Math.PI / 2;
      dial.position.set(-0.11, 0.06 - k * 0.042, 0.06);
      chestBox.add(dial);
    }

    // Blue & Amber Instrument Readout Panels (IMAGE 2)
    const blueGauge = new THREE.Mesh(
      new THREE.BoxGeometry(0.14, 0.075, 0.012),
      new THREE.MeshStandardMaterial({ color: 0x3B82F6, roughness: 0.35, metalness: 0.2 })
    );
    blueGauge.position.set(-0.01, -0.04, 0.056);
    chestBox.add(blueGauge);

    const amberStrip = new THREE.Mesh(
      new THREE.BoxGeometry(0.065, 0.045, 0.012),
      new THREE.MeshStandardMaterial({ color: 0xD97706, roughness: 0.35, metalness: 0.3 })
    );
    amberStrip.position.set(0.02, 0.035, 0.056);
    chestBox.add(amberStrip);

    // Curved Life-Support Hose looping from Chest Box into Lower Torso Port (IMAGE 2)
    const chestHoseCurve = new THREE.CatmullRomCurve3([
      new THREE.Vector3(0.09, 0.71, 0.36),
      new THREE.Vector3(0.14, 0.59, 0.39),
      new THREE.Vector3(0.08, 0.54, 0.37),
      new THREE.Vector3(0.03, 0.56, 0.34)
    ]);
    const chestHose = new THREE.Mesh(new THREE.TubeGeometry(chestHoseCurve, 32, 0.016, 14, false), evaClothMat);
    suit.add(chestHose);

    // Sculpted PLSS Life-Support Backpack
    const plss = new THREE.Mesh(new THREE.BoxGeometry(0.68, 0.96, 0.30), hardShellMat);
    plss.position.set(0, 0.72, -0.34);
    plss.castShadow = true;
    suit.add(plss);

    // 3. SCULPTED SHOULDER PAULDRONS WITH RAISED DOME ARMOR PADS (SIGNATURE FEATURE IN IMAGE 2)
    [-1, 1].forEach(side => {
      const pauldron = new THREE.Group();
      pauldron.position.set(side * 0.50, 0.98, -0.01);
      pauldron.rotation.set(0.04, 0, side * -0.46);
      suit.add(pauldron);

      const capGeo = sculptOrganicFolds(
        new THREE.SphereGeometry(0.245, 40, 28, 0, Math.PI * 2, 0, Math.PI * 0.56),
        0.008, 22.0, 8.0
      );
      const cap = new THREE.Mesh(capGeo, evaClothMat);
      cap.scale.set(1.16, 0.74, 1.16);
      cap.castShadow = true;
      pauldron.add(cap);

      // Raised Molded Dome Nodes on Shoulder Armor (exact match to IMAGE 2)
      const domeCoords = [
        [0, 0.16, 0],
        [-0.09, 0.13, 0.08], [0.09, 0.13, 0.08],
        [-0.09, 0.13, -0.08], [0.09, 0.13, -0.08],
        [0, 0.12, 0.13], [0, 0.12, -0.13]
      ];
      domeCoords.forEach(([dx, dy, dz]) => {
        const node = new THREE.Mesh(new THREE.SphereGeometry(0.038, 20, 14, 0, Math.PI * 2, 0, Math.PI * 0.55), hardShellMat);
        node.position.set(dx, dy, dz);
        pauldron.add(node);
      });
    });

    // 4. VERTICAL-RIBBED QUILTED WAIST CUMMERBUND & PELVIS HARNESS STRAPS (IMAGE 2)
    const waistGeo = new THREE.CylinderGeometry(0.365, 0.385, 0.30, 56, 8);
    const waist = new THREE.Mesh(waistGeo, waistCummerbundMat);
    waist.scale.set(1.15, 1.0, 0.83);
    waist.position.set(0, 0.28, 0);
    suit.add(waist);

    // Belt Clasp & Buckle Detail (IMAGE 2)
    const beltStrap = new THREE.Mesh(new THREE.TorusGeometry(0.36, 0.018, 12, 48), hardShellMat);
    beltStrap.rotation.x = Math.PI / 2;
    beltStrap.scale.set(1.06, 0.82, 1.0);
    beltStrap.position.set(0, 0.42, 0.01);
    suit.add(beltStrap);

    // Sculpted Pelvis & Thighs with Natural Fabric Creases
    const pelvisGeo = sculptOrganicFolds(new THREE.CylinderGeometry(0.385, 0.36, 0.38, 48, 16), 0.015, 24.0, 9.0);
    const pelvis = new THREE.Mesh(pelvisGeo, evaClothMat);
    pelvis.scale.set(1.14, 1.0, 0.83);
    pelvis.position.set(0, -0.06, 0);
    suit.add(pelvis);

    // Hip & Crotch Suspension Harness Straps (distinctive detail from IMAGE 2)
    [-1, 1].forEach(side => {
      const strapCurve = new THREE.CatmullRomCurve3([
        new THREE.Vector3(side * 0.24, 0.22, 0.31),
        new THREE.Vector3(side * 0.43, 0.02, 0.14),
        new THREE.Vector3(side * 0.38, -0.22, 0.18),
        new THREE.Vector3(side * 0.12, -0.34, 0.22),
        new THREE.Vector3(0.0, -0.36, 0.21)
      ]);
      const strap = new THREE.Mesh(new THREE.TubeGeometry(strapCurve, 36, 0.022, 10, false), hardShellMat);
      suit.add(strap);
    });

    // 5. ANATOMICALLY PROPORTIONED ARMS, GREEN WRIST DIAL, ORANGE HAND MODULE & ASTRA-RING
    [-1, 1].forEach(side => {
      const arm = new THREE.Group();
      arm.position.set(side * 0.54, 0.86, -0.01);
      arm.rotation.set(-0.10, 0, side * 0.44);
      suit.add(arm);
      if (side === -1) rightArm = arm;
      if (side === 1) leftArm = arm;

      const upperGeo = sculptOrganicFolds(new THREE.CylinderGeometry(0.145, 0.126, 0.44, 36, 18), 0.012, 32.0, 8.0);
      const upper = new THREE.Mesh(upperGeo, evaClothMat);
      upper.position.y = -0.22;
      upper.castShadow = true;
      arm.add(upper);

      const fore = new THREE.Group();
      fore.position.set(0, -0.45, 0);
      fore.rotation.set(-0.26, 0, side * -0.10);
      arm.add(fore);

      const foreGeo = sculptOrganicFolds(new THREE.CylinderGeometry(0.126, 0.098, 0.42, 36, 18), 0.011, 34.0, 8.0);
      const forearm = new THREE.Mesh(foreGeo, evaClothMat);
      forearm.position.y = -0.21;
      forearm.castShadow = true;
      fore.add(forearm);

      // Wrist Disconnect Cuff
      const cuff = new THREE.Mesh(new THREE.TorusGeometry(0.098, 0.018, 16, 32), hardShellMat);
      cuff.rotation.x = Math.PI / 2;
      cuff.position.y = -0.42;
      fore.add(cuff);

      // Left Wrist Green Biometric Watch/Dial (from IMAGE 2)
      if (side === 1) {
        const dialHousing = new THREE.Mesh(new THREE.CylinderGeometry(0.044, 0.048, 0.032, 24), hardShellMat);
        dialHousing.rotation.z = Math.PI / 2;
        dialHousing.position.set(0.105, -0.38, 0.02);
        fore.add(dialHousing);

        const dialFace = new THREE.Mesh(new THREE.CircleGeometry(0.034, 24), wristDialMat);
        dialFace.rotation.y = Math.PI / 2;
        dialFace.position.set(0.122, -0.38, 0.02);
        fore.add(dialFace);
      }

      // Sculpted EVA Gloves with Articulated Fingers
      const hand = new THREE.Group();
      hand.position.set(0, -0.49, 0.01);
      fore.add(hand);

      const palm = new THREE.Mesh(new THREE.BoxGeometry(0.118, 0.122, 0.068), hardShellMat);
      hand.add(palm);

      // Left Glove Copper/Orange Back-of-Hand Sensor Pad (from IMAGE 2)
      if (side === 1) {
        const copperPad = new THREE.Mesh(
          new THREE.BoxGeometry(0.022, 0.065, 0.055),
          new THREE.MeshStandardMaterial({ color: 0xC2410C, roughness: 0.3, metalness: 0.75 })
        );
        copperPad.position.set(0.062, -0.01, 0.0);
        hand.add(copperPad);
      }

      // Thumb + 4 Anatomically Curved Fingers
      const thumb = new THREE.Mesh(new THREE.CylinderGeometry(0.015, 0.018, 0.072, 14), hardShellMat);
      thumb.position.set(-side * 0.062, -0.035, 0.028);
      thumb.rotation.set(0.35, 0, -side * 0.45);
      hand.add(thumb);

      [{ x: -0.042, len: 0.088 }, { x: -0.014, len: 0.098 }, { x: 0.014, len: 0.092 }, { x: 0.041, len: 0.076 }].forEach(f => {
        const finger = new THREE.Mesh(new THREE.CylinderGeometry(0.013, 0.016, f.len, 14), hardShellMat);
        finger.position.set(side * f.x, -0.058 - f.len / 2, 0.014);
        finger.rotation.x = 0.28;
        hand.add(finger);
      });

      // Right Index Finger Glowing ASTRA-Ring + Expanding Radial Pulse Wave
      if (side === -1) {
        const rMesh = new THREE.Mesh(new THREE.TorusGeometry(0.022, 0.006, 16, 28), suitRingMat);
        rMesh.position.set(0.042, -0.092, 0.020);
        rMesh.rotation.x = Math.PI / 2 + 0.28;
        hand.add(rMesh);

        ringWaveMesh = new THREE.Mesh(new THREE.RingGeometry(0.035, 0.052, 32), ringWaveMat);
        ringWaveMesh.position.copy(rMesh.position);
        hand.add(ringWaveMesh);
      }
    });

    // 6. HEAVY LEGS + GRID-QUILTED SHIN ARMOR PADS + SCULPTED EVA BOOTS (IMAGE 2)
    [-1, 1].forEach(side => {
      const leg = new THREE.Group();
      leg.position.set(side * 0.205, -0.24, 0);
      suit.add(leg);

      const thighGeo = sculptOrganicFolds(new THREE.CylinderGeometry(0.195, 0.172, 0.68, 40, 22), 0.016, 28.0, 9.0);
      const thigh = new THREE.Mesh(thighGeo, evaClothMat);
      thigh.position.y = -0.34;
      thigh.castShadow = true;
      leg.add(thigh);

      const calfGeo = sculptOrganicFolds(new THREE.CylinderGeometry(0.172, 0.152, 0.74, 40, 22), 0.014, 30.0, 9.0);
      const calf = new THREE.Mesh(calfGeo, evaClothMat);
      calf.position.y = -1.02;
      calf.castShadow = true;
      leg.add(calf);

      // Grid-Quilted Rectangular Shin Guard (signature armor from IMAGE 2)
      const shinPad = new THREE.Mesh(new THREE.BoxGeometry(0.215, 0.62, 0.065), shinArmorMat);
      shinPad.position.set(0, -1.04, 0.145);
      shinPad.castShadow = true;
      leg.add(shinPad);

      // Heavy Contoured Lunar/EVA Boots with Ribbed Toe Cap & Sole (IMAGE 2)
      const bootUpper = new THREE.Mesh(new THREE.CylinderGeometry(0.145, 0.165, 0.24, 28), hardShellMat);
      bootUpper.position.set(0, -1.50, 0.02);
      leg.add(bootUpper);

      const toeCap = new THREE.Mesh(new THREE.SphereGeometry(0.165, 28, 20, 0, Math.PI * 2, 0, Math.PI * 0.52), hardShellMat);
      toeCap.scale.set(0.95, 0.85, 1.48);
      toeCap.position.set(0, -1.61, 0.09);
      leg.add(toeCap);

      const sole = new THREE.Mesh(new THREE.BoxGeometry(0.245, 0.046, 0.44), brushedMetalMat);
      sole.position.set(0, -1.63, 0.08);
      leg.add(sole);
    });
  }

  // Attempt to load cached official GLB model first; fallback to sculpted PBR suit
  const gltfLoader = new THREE.GLTFLoader();
  gltfLoader.load(
    '/models/astronaut.glb',
    (gltf) => {
      const model = gltf.scene;
      model.traverse((node) => {
        if (node.isMesh) {
          node.castShadow = true;
          node.receiveShadow = true;
          if (node.material) {
            node.material.envMapIntensity = 1.1;
            node.material.needsUpdate = true;
          }
        }
      });
      const box = new THREE.Box3().setFromObject(model);
      const size = box.getSize(new THREE.Vector3());
      const center = box.getCenter(new THREE.Vector3());
      const scale = 3.35 / Math.max(size.x, size.y, size.z);
      model.scale.setScalar(scale);
      model.position.sub(center.multiplyScalar(scale));
      suit.add(model);

      // Attach live ASTRA-Ring beacon on right hand
      const rMesh = new THREE.Mesh(new THREE.TorusGeometry(0.03, 0.008, 16, 32), suitRingMat);
      rMesh.position.set(-0.76, -0.06, 0.14);
      suit.add(rMesh);
      ringWaveMesh = new THREE.Mesh(new THREE.RingGeometry(0.045, 0.068, 32), ringWaveMat);
      ringWaveMesh.position.copy(rMesh.position);
      suit.add(ringWaveMesh);

      document.getElementById('modelTag').textContent = 'Photorealistic NASA PBR GLB Asset Active';
    },
    undefined,
    () => {
      buildImage2PhotorealisticAstronaut();
    }
  );

  // -------------------------------------------------------------------------
  // D. MINI 3D RING ORB
  // -------------------------------------------------------------------------
  const ringMini = document.getElementById('ringMini');
  const rScene = new THREE.Scene();
  const rCam = new THREE.PerspectiveCamera(38, ringMini.width / ringMini.height, 0.1, 20);
  rCam.position.set(0, 1.05, 2.5);
  rCam.lookAt(0, 0, 0);

  const rRenderer = new THREE.WebGLRenderer({ canvas: ringMini, antialias: true, alpha: true });
  rRenderer.setSize(ringMini.width, ringMini.height);

  rScene.add(new THREE.AmbientLight(0xffffff, 1.2));
  const rDir = new THREE.DirectionalLight(0xffffff, 1.7);
  rDir.position.set(3, 4, 4);
  rScene.add(rDir);
  const ringLight = new THREE.PointLight(0x2DD4BF, 2.2, 8);
  ringLight.position.set(-2, -1, 2);
  rScene.add(ringLight);

  const ringModel = new THREE.Group();
  rScene.add(ringModel);

  const pts = [
    new THREE.Vector2(0.56, -0.22), new THREE.Vector2(0.70, -0.22),
    new THREE.Vector2(0.74, -0.17), new THREE.Vector2(0.74, 0.17),
    new THREE.Vector2(0.70, 0.22),  new THREE.Vector2(0.56, 0.22),
    new THREE.Vector2(0.54, 0.18),  new THREE.Vector2(0.54, -0.18),
    new THREE.Vector2(0.56, -0.22)
  ];
  ringModel.add(new THREE.Mesh(new THREE.LatheGeometry(pts, 64), new THREE.MeshStandardMaterial({ color: 0x334155, metalness: 0.9, roughness: 0.2 })));

  const innerRingMat = new THREE.MeshBasicMaterial({ color: 0x2DD4BF });
  const innerRing = new THREE.Mesh(new THREE.TorusGeometry(0.545, 0.015, 12, 64), innerRingMat);
  innerRing.rotation.x = Math.PI / 2;
  ringModel.add(innerRing);

  // Orbit & Camera Views
  let targetRotY = -0.24, targetCam = new THREE.Vector3(0.32, 0.10, 7.3), targetLook = new THREE.Vector3(0, 0.02, 0);
  let dragging = false, px = 0, py = 0;

  canvas.addEventListener('mousedown', e => { dragging = true; px = e.clientX; py = e.clientY; });
  window.addEventListener('mouseup', () => dragging = false);
  window.addEventListener('mousemove', e => {
    if (!dragging) return;
    targetRotY += (e.clientX - px) * 0.012;
    targetCam.y = Math.max(-1.2, Math.min(1.8, targetCam.y + (e.clientY - py) * 0.008));
    px = e.clientX; py = e.clientY;
  });
  canvas.addEventListener('wheel', e => {
    e.preventDefault();
    targetCam.z = Math.max(1.25, Math.min(8.2, targetCam.z + e.deltaY * 0.003));
  }, { passive: false });

  window.addEventListener('resize', () => {
    renderer.setSize(window.innerWidth, window.innerHeight);
    camera.aspect = window.innerWidth / window.innerHeight;
    camera.updateProjectionMatrix();
  });

  function focusView(v) {
    if (v === 'FULL') { targetRotY = -0.24; targetCam.set(0.32, 0.10, 7.3); targetLook.set(0, 0.02, 0); }
    else if (v === 'HELMET') { targetRotY = -0.22; targetCam.set(0.32, 1.45, 1.42); targetLook.set(0, 1.42, 0.05); }
    else if (v === 'CHEST') { targetRotY = -0.22; targetCam.set(0.28, 0.72, 1.55); targetLook.set(0, 0.68, 0.22); }
    else if (v === 'RING') { targetRotY = -0.35; targetCam.set(-1.12, 0.05, 1.35); targetLook.set(-0.74, -0.05, 0.12); }
  }

  let anim = 0;
  function loop() {
    anim += 0.03;

    const posArr = starGeo.attributes.position.array;
    for (let i = 0; i < starCount; i++) {
      posArr[i * 3 + 2] += 0.045;
      if (posArr[i * 3 + 2] > 12) {
        posArr[i * 3 + 2] = -85;
        posArr[i * 3] = (Math.random() - 0.5) * 100;
        posArr[i * 3 + 1] = (Math.random() - 0.5) * 70;
      }
    }
    starGeo.attributes.position.needsUpdate = true;

    planetMesh.rotation.y += 0.0008;
    centrifugeRing.rotation.x += 0.015;
    spaceshipGroup.position.x = 7.4 + Math.sin(anim * 0.18) * 1.1;
    spaceshipGroup.position.y = 2.3 + Math.cos(anim * 0.25) * 0.28;
    thrusterGlowMat.opacity = 0.65 + Math.sin(anim * 6.0) * 0.25;
    hullBeacon.visible = Math.sin(anim * 2.5) > 0;

    suit.rotation.y += (targetRotY - suit.rotation.y) * 0.08;
    suit.position.y = Math.sin(anim * 1.0) * 0.032;
    suit.rotation.z = Math.sin(anim * 0.7) * 0.015;
    if (rightArm) rightArm.rotation.x = -0.10 + Math.sin(anim * 1.3) * 0.02;

    camera.position.lerp(targetCam, 0.08);
    camera.lookAt(targetLook);

    if (ringWaveMesh) {
      const s = 1 + ((anim * 1.8) % 1.8);
      ringWaveMesh.scale.set(s, s, 1);
      ringWaveMat.opacity = Math.max(0, (isAlert ? 0.85 : 0.35) * (1 - ((anim * 1.8) % 1.8) / 1.8));
    }

    ringModel.rotation.y += 0.024;
    ringModel.rotation.x = 0.42 + Math.sin(anim) * 0.1;
    if (isAlert) {
      ringModel.position.set((Math.random() - 0.5) * 0.07, (Math.random() - 0.5) * 0.07, 0);
    } else {
      ringModel.position.set(0, 0, 0);
    }

    renderer.render(scene, camera);
    rRenderer.render(rScene, rCam);
    drawWave();
    requestAnimationFrame(loop);
  }

  function drawWave() {
    const c = document.getElementById('ppgWave');
    const ctx = c.getContext('2d');
    const w = c.width = c.offsetWidth || 180;
    const h = c.height;
    ctx.clearRect(0, 0, w, h);
    if (ppgData.length < 10) return;

    const slice = ppgData.slice(-160);
    const minV = Math.min(...slice), maxV = Math.max(...slice);
    const span = Math.max(1e-3, maxV - minV);

    ctx.strokeStyle = isAlert ? '#FB7185' : '#2DD4BF';
    ctx.lineWidth = 2;
    ctx.beginPath();
    slice.forEach((val, idx) => {
      const x = (idx / (slice.length - 1)) * w;
      const y = h * 0.84 - ((val - minV) / span) * (h * 0.68);
      if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.stroke();
  }

  poll();
  loop();
</script>
</body>
</html>
"""


def main():
    ensure_glb_asset()
    init_db()
    threading.Thread(target=worker, daemon=True).start()
    if AI is not None:
        AI.start()  # own thread; imports sklearn there so the UI never waits for it
    _port_raw = os.getenv("PORT", "").strip()
    try:
        port = int(_port_raw) if _port_raw else 8050
    except ValueError:
        port = 8050
    if port <= 0 or port > 65535:
        port = 8050
    # Cloud hosts (Render, Railway, Fly) must listen on all interfaces.
    # On your own machine the app stays on loopback only.
    host = os.getenv("HOST", "").strip()
    if not host:
        cloud = any(os.getenv(k) for k in ("RENDER", "RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID",
                                           "RAILWAY_SERVICE_ID", "FLY_APP_NAME", "DYNO"))
        host = "0.0.0.0" if cloud else "127.0.0.1"
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:
        print(f"[ASTRA][ERROR] cannot start server on {host}:{port}: {e}. "
              f"Close the other copy of the app or run with PORT=8051", flush=True)
        raise SystemExit(1)
    print("[ASTRA] AI health monitor: " + ("ACTIVE" if AI is not None else f"OFF ({AI_ERR})"), flush=True)
    url = f"http://{host}:{port}"
    print(f"ASTRA Orbital EVA OS running at {url}", flush=True)
    if host in ("127.0.0.1", "localhost"):
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()