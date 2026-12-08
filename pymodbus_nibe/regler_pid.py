import os, json, time
from dataclasses import dataclass, field
from typing import Optional, List
from datetime import datetime
from pymodbus.client import ModbusTcpClient
from pymodbus.constants import Endian
from pymodbus.payload import BinaryPayloadBuilder
import sys
import signal
import urllib.request

# Ensure we know stdout encoding and provide a safe degree symbol fallback
try:
    STDOUT_ENCODING = (sys.stdout.encoding or "").upper()
except Exception:
    STDOUT_ENCODING = ""
DEG = "°C" if ("UTF" in STDOUT_ENCODING) else "C"

# ----------------- Helpers -----------------
def env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name, str(int(default))).strip().lower()
    return v in ("1", "true", "yes", "on")


def clamp(v: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(v)))


def format_hz(value):
    return f"{value:.1f}" if isinstance(value, (int, float)) else "n/a"


def format_i(value):
    return f"{value:+.3f}" if isinstance(value, (int, float)) else "n/a"


# ----------------- ENV (neue Namen) -----------------
# CORE / REG
CORE_HOST               = os.getenv("CORE_HOST", "127.0.0.1")
CORE_PORT               = int(os.getenv("CORE_PORT", "502"))
CORE_MODBUS_UNIT_ID     = int(os.getenv("CORE_MODBUS_UNIT_ID", "1"))
CORE_LOOP_INTERVAL_SEC  = int(os.getenv("CORE_LOOP_INTERVAL_SEC", "30"))

REG_OUTDOOR             = int(os.getenv("REG_OUTDOOR", "1"))
REG_FLOW_IST            = int(os.getenv("REG_FLOW_IST", "1478"))
REG_FLOW_SOLL           = int(os.getenv("REG_FLOW_SOLL", "1017"))
REG_BUFFER_IST          = int(os.getenv("REG_BUFFER_IST", "39"))
REG_DEFROST_FLAG        = int(os.getenv("REG_DEFROST_FLAG", "1805"))
REG_FREQ_CAP            = int(os.getenv("REG_FREQ_CAP", "5298"))
REG_STATUS              = int(os.getenv("REG_STATUS", "1028"))
REG_COMPRESSOR_HZ       = int(os.getenv("REG_COMPRESSOR_HZ", "1803"))

CORE_MIN_CAP_HZ         = int(os.getenv("CORE_MIN_CAP_HZ", "25"))
CORE_MAX_CAP_HZ         = int(os.getenv("CORE_MAX_CAP_HZ", "85"))
CORE_STEP_UP_HZ         = int(os.getenv("CORE_STEP_UP_HZ", "2"))
CORE_STEP_DOWN_HZ       = int(os.getenv("CORE_STEP_DOWN_HZ", "2"))
CORE_STEP_UP_DHW_HZ     = int(os.getenv("CORE_STEP_UP_DHW_HZ", "10"))
CORE_STEP_DOWN_AFTER_DHW_HZ = int(os.getenv("CORE_STEP_DOWN_AFTER_DHW_HZ", "10"))
CORE_POST_DHW_WINDOW_SEC    = int(os.getenv("CORE_POST_DHW_WINDOW_SEC", "180"))
CORE_STARTUP_RAMP_SEC   = int(os.getenv("CORE_STARTUP_RAMP_SEC", "120"))
CORE_SETPOINT_OFFSET_C  = float(os.getenv("CORE_SETPOINT_OFFSET_C", "0.0"))
CORE_STEP_HYST_ERR_K    = float(os.getenv("CORE_STEP_HYST_ERR_K", "0.15"))
CORE_STEP_HYST_MAX_HZ   = int(os.getenv("CORE_STEP_HYST_MAX_HZ", "1"))

# PID
PID_KP = float(os.getenv("PID_KP", "3.0"))
PID_KI = float(os.getenv("PID_KI", "0.015"))
PID_KD = float(os.getenv("PID_KD", "0.3"))
PID_AW_TAU_SEC = float(os.getenv("PID_AW_TAU_SEC", "25"))
PID_AW_GAIN = PID_KI / PID_AW_TAU_SEC if PID_AW_TAU_SEC > 0 else 0.0
PID_AW_GAIN = float(os.getenv("PID_AW_GAIN", f"{PID_AW_GAIN:.6f}"))
PID_I_CLAMP = float(os.getenv("PID_I_CLAMP", f"{CORE_MAX_CAP_HZ:.1f}"))


@dataclass
class ControllerState:
    last_cap: Optional[int] = None
    defrost_prev: bool = False
    solar_lock_active: bool = False
    solar_lock_until: float = 0.0
    startup_ramp_left: int = 0
    was_off: bool = False
    startup_after_off_left: int = 0
    startup_after_off_ki_left: int = 0
    was_dhw: bool = False
    dhw_post_left: int = 0
    prev_comp_running: bool = False
    cap_reset_armed: bool = False
    defrost_boost_left: int = 0
    fail_count: int = 0
    failsafe_done: bool = False
    band_idx: Optional[int] = None
    last_hc_ping: float = 0.0


@dataclass
class ControlContext:
    t_out: float
    t_flow: float
    t_flow_set: float
    t_buf: float
    defrost: bool
    dhw_mode: bool
    heat_mode: bool
    off_mode: bool
    comp_hz: Optional[float]
    comp_running: bool
    mode_str: str
    band_idx: Optional[int] = None


@dataclass
class ControlDecision:
    desired_cap: int
    pid_raw: Optional[float] = None
    pid_cap: Optional[int] = None
    outdoor_cap: Optional[int] = None
    current_upper_cap: int = 0
    current_lower_cap: int = 0
    pid_delta: Optional[float] = None
    pid_delta_cap: Optional[float] = None
    kp_eff: float = PID_KP
    ki_eff: float = 0.0
    kd_eff: float = PID_KD
    p_contrib: Optional[float] = None
    i_contrib: Optional[float] = None
    d_contrib: Optional[float] = None
    err: Optional[float] = None
    reasons: List[str] = field(default_factory=list)
    reason: str = ""
    leak_tau: Optional[float] = None

# Logging
LOG_LEVEL       = os.getenv("LOG_LEVEL", "INFO").upper()
LOG_ENABLE_JSON = env_bool("LOG_ENABLE_JSON", True)
LOG_DIR         = os.getenv("LOG_DIR", "/app/log")
LOG_BASENAME    = os.getenv("LOG_BASENAME", "wpregler")
LOG_COMBINE_INFO_PID = env_bool("LOG_COMBINE_INFO_PID", True)

# Outdoor-Kappe
OUTDOORCAP_ENABLE  = env_bool("OUTDOORCAP_ENABLE", True)
OUTDOORCAP_USE_DHW = env_bool("OUTDOORCAP_USE_DHW", True)

# DEFROST Block
DEFROST_ENABLE                 = env_bool("DEFROST_ENABLE", True)
DEFROST_KP_BOOST_SEC           = int(os.getenv("DEFROST_KP_BOOST_SEC", "0"))
DEFROST_KP_SCALE               = float(os.getenv("DEFROST_KP_SCALE", "1.0"))
DEFROST_KI_RESET_ON_START      = env_bool("DEFROST_KI_RESET_ON_START", True)
DEFROST_KI_RESET_ON_END        = env_bool("DEFROST_KI_RESET_ON_END", True)
DEFROST_KI_RESET_SCALE         = float(os.getenv("DEFROST_KI_RESET_SCALE", "1.0"))

# BUF cascade (outer buffer regulator)
BUF_ENABLE               = env_bool("BUF_ENABLE", False)
BUF_TARGET_DELTA_K       = float(os.getenv("BUF_TARGET_DELTA_K", "2.0"))
BUF_KP                   = float(os.getenv("BUF_KP", "0.2"))
BUF_MAX_OFFSET_K         = float(os.getenv("BUF_MAX_OFFSET_K", "3.0"))
BUF_DEADBAND_K           = float(os.getenv("BUF_DEADBAND_K", "0.3"))

# SOLARLOCK Block
SOLARLOCK_ENABLE             = env_bool("SOLARLOCK_ENABLE", True)
SOLARLOCK_ENGAGE_DELTA_K     = float(os.getenv("SOLARLOCK_ENGAGE_DELTA_K", "5.0"))
SOLARLOCK_MIN_HOLD_SEC       = int(os.getenv("SOLARLOCK_MIN_HOLD_SEC", "900"))
SOLARLOCK_RELEASE_DELTA_K    = float(os.getenv("SOLARLOCK_RELEASE_DELTA_K", "2.0"))
SOLARLOCK_ACTIVE_IN_DHW      = env_bool("SOLARLOCK_ACTIVE_IN_DHW", False)

# SMO40 / OFF Block
SMO40_ENABLE                     = env_bool("SMO40_ENABLE", True)
SMO40_SUSPEND_WRITES_WHEN_OFF    = env_bool("SMO40_SUSPEND_WRITES_WHEN_OFF", True)
SMO40_STARTUP_AFTER_OFF_SEC      = int(os.getenv("SMO40_STARTUP_AFTER_OFF_SEC", "180"))
SMO40_KI_ZERO_AFTER_OFF_SEC      = int(os.getenv("SMO40_KI_ZERO_AFTER_OFF_SEC", "180"))
SMO40_KP_SCALE_DURING_STARTUP    = float(os.getenv("SMO40_KP_SCALE_DURING_STARTUP", "0.7"))

# FAILSAFE Block (2026-12-08)
# Bei Stopp des Containers (SIGTERM) und nach FAILSAFE_AFTER_FAILS fehlgeschlagenen
# Zyklen in Folge wird der Deckel auf FAILSAFE_CAP_HZ gesetzt, damit die NIBE nicht
# mit einem alten, niedrigen Deckel weiterlaeuft, waehrend niemand regelt.
FAILSAFE_ENABLE          = env_bool("FAILSAFE_ENABLE", True)
FAILSAFE_CAP_HZ          = int(os.getenv("FAILSAFE_CAP_HZ", str(CORE_MAX_CAP_HZ)))
FAILSAFE_AFTER_FAILS     = int(os.getenv("FAILSAFE_AFTER_FAILS", "10"))

# Optionaler Lebenszeichen-Ping (z.B. healthchecks.io). Leer = aus.
HC_PING_URL              = os.getenv("HC_PING_URL", "").strip()
HC_PING_INTERVAL_SEC     = int(os.getenv("HC_PING_INTERVAL_SEC", "300"))

# OUTDOOR-Filter fuer die Kappe (2026-12-08): Plausibilitaet + EMA + Band-Hysterese.
# Aus = altes Verhalten (rohes BT1, harte Bandgrenzen).
OUTDOOR_FILTER_ENABLE    = env_bool("OUTDOOR_FILTER_ENABLE", False)
OUTDOOR_EMA_SEC          = float(os.getenv("OUTDOOR_EMA_SEC", "1800"))
OUTDOOR_PLAUS_MIN_C      = float(os.getenv("OUTDOOR_PLAUS_MIN_C", "-40"))
OUTDOOR_PLAUS_MAX_C      = float(os.getenv("OUTDOOR_PLAUS_MAX_C", "50"))
OUTDOOR_MAX_JUMP_K       = float(os.getenv("OUTDOOR_MAX_JUMP_K", "5"))
OUTDOOR_MAX_REJECTS      = int(os.getenv("OUTDOOR_MAX_REJECTS", "20"))
OUTDOORCAP_HYST_K        = float(os.getenv("OUTDOORCAP_HYST_K", "0.3"))

# ----------------- Logging helpers -----------------
LEVELS = {"DEBUG":10, "INFO":20, "WARN":30, "WARNING":30, "ERROR":40}
def should_log(level:str) -> bool:
    return LEVELS.get(level, 20) >= LEVELS.get(LOG_LEVEL, 20)

def log(level, msg):
    if not should_log(level):
        return
    # Suppress separate INFO lines for base info and standalone PID when combining
    if level == "INFO" and LOG_COMBINE_INFO_PID and isinstance(msg, str):
        # Suppress the original base info (no PID suffix), but allow combined line that contains "PID:"
        if msg.startswith("Out=") and ("PID:" not in msg):
            return
        # Suppress standalone PID lines
        if msg.startswith("PID: "):
            return
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{level}] {ts} {msg}")

def _daily_log_path(ts: float | None = None) -> str:
    d = datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d")
    return os.path.join(LOG_DIR, f"{LOG_BASENAME}-{d}.jsonl")

def jlog(**kw):
    if not LOG_ENABLE_JSON:
        return
    try:
        ts = time.time()
        kw["ts"] = ts
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(_daily_log_path(ts), "a", encoding="utf-8") as f:
            f.write(json.dumps(kw, ensure_ascii=False) + "\n")
    except Exception:
        pass

# ----------------- Startup banner -----------------
log("DEBUG", f"PID upper-cap | Host={CORE_HOST}:{CORE_PORT} UNIT={CORE_MODBUS_UNIT_ID} dt={CORE_LOOP_INTERVAL_SEC}s")
log("DEBUG", f"Cap {CORE_MIN_CAP_HZ}..{CORE_MAX_CAP_HZ} Hz | EMA disabled | deadband removed")
log("DEBUG", f"Steps up/down={CORE_STEP_UP_HZ}/{CORE_STEP_DOWN_HZ} Hz | DHW up={CORE_STEP_UP_DHW_HZ} | startup_ramp={CORE_STARTUP_RAMP_SEC}s")
log("DEBUG", f"Post-DHW: window={CORE_POST_DHW_WINDOW_SEC}s step_down={CORE_STEP_DOWN_AFTER_DHW_HZ} Hz")
log("DEBUG", f"OutdoorCap: enable={OUTDOORCAP_ENABLE} use_dhw={OUTDOORCAP_USE_DHW}")
log("DEBUG", f"Defrost: enable={DEFROST_ENABLE} kp_boost={DEFROST_KP_BOOST_SEC}s x{DEFROST_KP_SCALE} ki_reset_start={DEFROST_KI_RESET_ON_START} ki_reset_end={DEFROST_KI_RESET_ON_END} ki_scale={DEFROST_KI_RESET_SCALE}")
log("DEBUG", f"BUF cascade: enable={BUF_ENABLE} target_delta={BUF_TARGET_DELTA_K}K kp={BUF_KP} max_offset={BUF_MAX_OFFSET_K}K deadband={BUF_DEADBAND_K}K")
log("DEBUG", f"SolarLock: enable={SOLARLOCK_ENABLE} engage_delta={SOLARLOCK_ENGAGE_DELTA_K}K min={SOLARLOCK_MIN_HOLD_SEC}s release_delta={SOLARLOCK_RELEASE_DELTA_K}K in_dhw={SOLARLOCK_ACTIVE_IN_DHW}")
log("DEBUG", f"SMO40: enable={SMO40_ENABLE} suspend_writes_off={SMO40_SUSPEND_WRITES_WHEN_OFF} startup={SMO40_STARTUP_AFTER_OFF_SEC}s ki_zero={SMO40_KI_ZERO_AFTER_OFF_SEC}s kp_scale={SMO40_KP_SCALE_DURING_STARTUP}")
log("DEBUG", f"JSON logs: {'ON' if LOG_ENABLE_JSON else 'OFF'} at {LOG_DIR} (basename '{LOG_BASENAME}-YYYY-MM-DD.jsonl')")
log("DEBUG", f"Setpoint offset: {CORE_SETPOINT_OFFSET_C:+.2f} K")
log("INFO", f"Failsafe: enable={FAILSAFE_ENABLE} cap={FAILSAFE_CAP_HZ} Hz after={FAILSAFE_AFTER_FAILS} Fehlzyklen | "
            f"HC-Ping: {'ON' if HC_PING_URL else 'OFF'} | OutdoorFilter: enable={OUTDOOR_FILTER_ENABLE} "
            f"ema={OUTDOOR_EMA_SEC:.0f}s jump={OUTDOOR_MAX_JUMP_K}K hyst={OUTDOORCAP_HYST_K}K")

# ----------------- Outdoor cap map -----------------
temp_freq_map = None
if OUTDOORCAP_ENABLE:
    try:
        with open("config.json","r") as f:
            temp_freq_map = json.load(f)
            log("DEBUG", "config.json geladen (Outdoor-Kappe aktiv).")
    except Exception as e:
        log("WARN", f"config.json nicht gefunden / lesbar - Outdoor-Kappe deaktiviert. ({e})")
        OUTDOORCAP_ENABLE = False

def _rule_caps(rule: dict, dhw: bool) -> tuple[int, int]:
    max_key = "dhw_freq" if (dhw and OUTDOORCAP_USE_DHW) else "max_freq"
    min_key = "dhw_min_freq" if (dhw and OUTDOORCAP_USE_DHW) else "min_freq"
    max_val = int(rule.get(max_key, rule.get("max_freq", CORE_MAX_CAP_HZ)))
    min_val = int(rule.get(min_key, rule.get("min_freq", CORE_MIN_CAP_HZ)))
    min_val = max(CORE_MIN_CAP_HZ, min_val)
    max_val = min(CORE_MAX_CAP_HZ, max_val)
    if max_val < min_val:
        max_val = min_val
    return (min_val, max_val)


def find_band(t_out_c: float) -> Optional[int]:
    """Index des ersten passenden Bands (gleiche Reihenfolge wie bisher)."""
    if not (OUTDOORCAP_ENABLE and temp_freq_map):
        return None
    for idx, rule in enumerate(temp_freq_map):
        if rule["min_temp"] <= t_out_c <= rule["max_temp"]:
            return idx
    return None


def select_band(t_out_c: float, prev_idx: Optional[int]) -> Optional[int]:
    """Band mit Hysterese: das bisherige Band bleibt, solange t_out hoechstens
    OUTDOORCAP_HYST_K ausserhalb seiner Grenzen liegt."""
    if prev_idx is not None and temp_freq_map and OUTDOORCAP_HYST_K > 0:
        rule = temp_freq_map[prev_idx]
        if (rule["min_temp"] - OUTDOORCAP_HYST_K) <= t_out_c <= (rule["max_temp"] + OUTDOORCAP_HYST_K):
            return prev_idx
    return find_band(t_out_c)


def lookup_outdoor_cap(t_out_c: float, dhw: bool, band_idx: Optional[int] = None) -> tuple[int, int]:
    default = (CORE_MIN_CAP_HZ, CORE_MAX_CAP_HZ)
    if not (OUTDOORCAP_ENABLE and temp_freq_map):
        return default
    idx = band_idx if band_idx is not None else find_band(t_out_c)
    if idx is None:
        return default
    return _rule_caps(temp_freq_map[idx], dhw)


class OutdoorFilter:
    """Plausibilitaetsfilter + EMA fuer BT1. Unplausible Werte (ausserhalb
    Messbereich oder Sprung > OUTDOOR_MAX_JUMP_K gegen den Filterwert) werden
    verworfen. Nach OUTDOOR_MAX_REJECTS Verwerfungen in Folge wird der Filter
    auf den Rohwert neu gesetzt (falls sich die Temperatur wirklich so geaendert hat)."""

    def __init__(self):
        self.value: Optional[float] = None
        self.rejects = 0

    def update(self, raw: float, dt: float) -> tuple[float, bool]:
        in_range = OUTDOOR_PLAUS_MIN_C <= raw <= OUTDOOR_PLAUS_MAX_C
        if self.value is None:
            if in_range:
                self.value = raw
                return self.value, True
            return raw, False
        jump_ok = abs(raw - self.value) <= OUTDOOR_MAX_JUMP_K
        if not (in_range and jump_ok):
            self.rejects += 1
            if in_range and self.rejects >= OUTDOOR_MAX_REJECTS:
                log("WARN", f"OutdoorFilter: {self.rejects} Verwerfungen in Folge -> Neustart auf {raw:.1f}")
                self.value = raw
                self.rejects = 0
                return self.value, True
            return self.value, False
        self.rejects = 0
        alpha = dt / (OUTDOOR_EMA_SEC + dt) if OUTDOOR_EMA_SEC > 0 else 1.0
        self.value += alpha * (raw - self.value)
        return self.value, True

# ----------------- Controller State -----------------
pid_prev_err = None
pid_i_state = 0.0
pid_setpoint = 0.0

def reset_pid_state(reason=None, *, reset_i: bool = True):
    """Reset PID internal state + shadow tracking."""
    global pid_prev_err, pid_i_state
    pid_prev_err = None
    if reset_i:
        pid_i_state = 0.0
    if reason:
        log("DEBUG", f"PID reset ({reason})")


def scale_pid_i(factor: float, reason: str | None = None) -> None:
    """Scale current I-state (for partial decay instead of full reset)."""
    global pid_i_state
    pid_i_state *= factor
    pid_i_state = max(-PID_I_CLAMP, min(PID_I_CLAMP, pid_i_state))
    if reason:
        log("DEBUG", f"I-state scaled by {factor:.3f} ({reason})")


def compute_buf_offset(t_buf: float, t_flow_set: float, *, defrost: bool, off_mode: bool,
                       dhw_mode: bool, solar_lock_active: bool) -> tuple[float, float | None, float | None]:
    if not BUF_ENABLE:
        return 0.0, None, None
    if defrost or off_mode or dhw_mode or solar_lock_active:
        return 0.0, None, None
    buf_target = t_flow_set - BUF_TARGET_DELTA_K
    buf_err = buf_target - t_buf
    if abs(buf_err) < BUF_DEADBAND_K:
        return 0.0, buf_target, buf_err
    if buf_err <= 0:
        return 0.0, buf_target, buf_err
    offset = min(BUF_MAX_OFFSET_K, BUF_KP * buf_err)
    return offset, buf_target, buf_err

def update_pid_integrator(err: float, ki_eff: float, aw_error: float):
    """Euler update for I-Part with anti-windup back-calculation."""
    global pid_i_state
    dt = float(CORE_LOOP_INTERVAL_SEC)
    i_prev = pid_i_state
    ki_term = (ki_eff * err) if ki_eff > 0 else 0.0
    aw_term = (PID_AW_GAIN * aw_error) if PID_AW_GAIN > 0 else 0.0
    delta_err = ki_term * dt
    delta_aw = aw_term * dt
    pid_i_state += (delta_err + delta_aw)
    pid_i_state = max(-PID_I_CLAMP, min(PID_I_CLAMP, pid_i_state))
    return i_prev, pid_i_state, delta_err, delta_aw


def build_context(t_out: float, t_flow: float, t_flow_set: float, t_buf: float,
                  defrost: bool, dhw_mode: bool, heat_mode: bool,
                  off_mode: bool, comp_hz: Optional[float], comp_running: bool,
                  mode_str: str) -> ControlContext:
    return ControlContext(
        t_out=t_out,
        t_flow=t_flow,
        t_flow_set=t_flow_set,
        t_buf=t_buf,
        defrost=defrost,
        dhw_mode=dhw_mode,
        heat_mode=heat_mode,
        off_mode=off_mode,
        comp_hz=comp_hz,
        comp_running=comp_running,
        mode_str=mode_str,
    )


def _add_reason(reasons: List[str], label: str) -> None:
    if not reasons or reasons[-1] != label:
        reasons.append(label)


def compute_control(context: ControlContext, state: ControllerState, pid_setpoint: float) -> ControlDecision:
    global pid_prev_err
    reasons: List[str] = []
    desired_cap = CORE_MIN_CAP_HZ
    pid_raw = None
    pid_cap = None
    pid_delta = None
    pid_delta_cap = None
    outdoor_min_cap, outdoor_max_cap = lookup_outdoor_cap(context.t_out, context.dhw_mode, context.band_idx)
    current_upper_cap = outdoor_max_cap
    current_lower_cap = outdoor_min_cap
    outdoor_cap = current_upper_cap
    kp_eff = PID_KP
    ki_eff = 0.0
    p_contrib = i_contrib = d_contrib = None
    err = None

    dhw_bypass = context.dhw_mode
    if dhw_bypass:
        min_cap, max_cap = lookup_outdoor_cap(context.t_out, True, context.band_idx)
        desired_cap = clamp(max_cap, CORE_MIN_CAP_HZ, CORE_MAX_CAP_HZ)
        current_upper_cap = max_cap
        current_lower_cap = max(CORE_MIN_CAP_HZ, min_cap)
        outdoor_cap = current_upper_cap
        _add_reason(reasons, "DHW_CAP")
    elif SOLARLOCK_ENABLE and state.solar_lock_active:
        desired_cap = CORE_MIN_CAP_HZ
        _add_reason(reasons, "SOLAR_LOCK")
    else:
        err = pid_setpoint - context.t_flow
        at_upper = (state.last_cap is not None) and (state.last_cap >= current_upper_cap - EPS)
        at_lower = (state.last_cap is not None) and (state.last_cap <= CORE_MIN_CAP_HZ + EPS)

        ki_eff = PID_KI
        if not context.comp_running:
            ki_eff = 0.0
        elif (at_upper and err > 0) or (at_lower and err < 0):
            ki_eff = 0.0
        if SMO40_ENABLE and state.startup_after_off_ki_left > 0:
            ki_eff = 0.0

        kp_eff = PID_KP
        if SMO40_ENABLE and state.startup_after_off_left > 0:
            kp_eff *= SMO40_KP_SCALE_DURING_STARTUP
        if DEFROST_KP_BOOST_SEC > 0 and state.defrost_boost_left > 0:
            kp_eff *= DEFROST_KP_SCALE

        dt = max(1e-6, float(CORE_LOOP_INTERVAL_SEC))
        p_contrib = kp_eff * err
        d_contrib = 0.0
        if pid_prev_err is not None:
            d_contrib = PID_KD * ((err - pid_prev_err) / dt)
        pid_prev_err = err
        i_contrib = pid_i_state

        pid_delta = p_contrib + i_contrib + d_contrib
        pid_raw = CORE_MIN_CAP_HZ + pid_delta
        pid_cap = clamp(pid_raw, CORE_MIN_CAP_HZ, CORE_MAX_CAP_HZ)
        pid_delta_cap = pid_cap - CORE_MIN_CAP_HZ

        desired_cap = min(pid_cap, current_upper_cap)
        desired_cap = max(desired_cap, current_lower_cap)
        _add_reason(reasons, "PID")

        if state.last_cap is not None and context.t_buf > (context.t_flow_set + 1.0) and desired_cap > state.last_cap:
            desired_cap = state.last_cap
            _add_reason(reasons, "BUF_GUARD")

    decision_reason = reasons[-1] if reasons else ""
    outdoor_cap_value = outdoor_cap if isinstance(outdoor_cap, (int, float)) else None
    return ControlDecision(
        desired_cap=int(desired_cap),
        pid_raw=pid_raw,
        pid_cap=pid_cap,
        outdoor_cap=outdoor_cap_value,
        current_upper_cap=current_upper_cap,
        current_lower_cap=current_lower_cap,
        pid_delta=pid_delta,
        pid_delta_cap=pid_delta_cap,
        kp_eff=kp_eff,
        ki_eff=ki_eff,
        kd_eff=PID_KD,
        p_contrib=p_contrib,
        i_contrib=i_contrib,
        d_contrib=d_contrib,
        err=err,
        reasons=reasons,
        reason=decision_reason,
    )


def apply_decision(decision: ControlDecision, context: ControlContext, state: ControllerState,
                   pid_setpoint: float, client=None, buf_offset: float | None = None,
                   buf_target: float | None = None, buf_err: float | None = None) -> None:
    desired_cap = decision.desired_cap
    target_cap = desired_cap
    if state.last_cap is not None:
        if target_cap > state.last_cap:
            step_up = CORE_STEP_UP_DHW_HZ if context.dhw_mode else CORE_STEP_UP_HZ
            target_cap = min(target_cap, state.last_cap + step_up)
        elif target_cap < state.last_cap:
            step_down = CORE_STEP_DOWN_HZ
            if state.dhw_post_left > 0 and (not context.dhw_mode):
                step_down = CORE_STEP_DOWN_AFTER_DHW_HZ
            target_cap = max(target_cap, state.last_cap - step_down)

    lower_bound = decision.current_lower_cap if decision.current_lower_cap else CORE_MIN_CAP_HZ
    target_cap = clamp(target_cap, lower_bound, CORE_MAX_CAP_HZ)

    hyst_hold = False
    if (state.last_cap is not None
            and CORE_STEP_HYST_ERR_K > 0
            and CORE_STEP_HYST_MAX_HZ > 0):
        err_for_hyst = decision.err if isinstance(decision.err, (int, float)) else (pid_setpoint - context.t_flow)
        if (abs(err_for_hyst) < CORE_STEP_HYST_ERR_K
                and abs(target_cap - state.last_cap) <= CORE_STEP_HYST_MAX_HZ):
            target_cap = state.last_cap
            hyst_hold = True

    aw_error = None
    i_prev = i_next = delta_i_err = delta_i_aw = None
    if isinstance(decision.pid_raw, (int, float)):
        aw_reference = target_cap if isinstance(target_cap, (int, float)) else desired_cap
        aw_error = aw_reference - decision.pid_raw
        err = decision.err if isinstance(decision.err, (int, float)) else (pid_setpoint - context.t_flow)
        i_prev, i_next, delta_i_err, delta_i_aw = update_pid_integrator(err, decision.ki_eff, aw_error)

    reason_history = ""
    if decision.reasons:
        seen = set()
        ordered = []
        for label in decision.reasons:
            if label not in seen:
                seen.add(label)
                ordered.append(label)
        reason_history = ",".join(ordered)

        jlog(phase="decision",
             err=(pid_setpoint - context.t_flow),
         pid_cap=decision.pid_cap,
         pid_delta=decision.pid_delta,
         pid_delta_cap=decision.pid_delta_cap,
         outdoor_cap=decision.outdoor_cap,
         lower_cap=decision.current_lower_cap,
             pid_raw=decision.pid_raw,
             aw_error=aw_error,
             pid_conf=desired_cap, target=target_cap, last=state.last_cap,
         ki_eff=decision.ki_eff,
         kp_eff=decision.kp_eff,
         kd_eff=decision.kd_eff,
         p=decision.p_contrib,
         i=decision.i_contrib,
         d=decision.d_contrib,
         buf_offset=buf_offset,
         buf_target=buf_target,
         buf_err=buf_err,
         i_prev=i_prev,
         i_next=i_next,
         di_err=delta_i_err,
         di_aw=delta_i_aw,
         dhw_post_left=state.dhw_post_left,
         solar=state.solar_lock_active,
         reason=decision.reason,
         reason_history=reason_history or None,
         hysteresis=hyst_hold)

    comp_display = context.comp_hz if context.comp_hz is not None else -1
    info_base = (
        f"Out={context.t_out:.1f}{DEG}"
        f" | MinHz={decision.current_lower_cap}"
        f" | MaxHz={decision.current_upper_cap}"
        f" | CompHz={comp_display}"
        f" | FlowIst={context.t_flow:.1f}{DEG}"
        f" | FlowSoll={context.t_flow_set:.1f}{DEG}"
    )
    final_reasons = reason_history or decision.reason or "PID"
    if hyst_hold:
        final_reasons = (f"{final_reasons},HYST" if final_reasons else "HYST")
    pid_suffix = f" | PID"
    if decision.p_contrib is not None:
        p_str = f"{decision.p_contrib:.3f}" if isinstance(decision.p_contrib, (int, float)) else "n/a"
        i_str = f"{decision.i_contrib:.3f}" if isinstance(decision.i_contrib, (int, float)) else "n/a"
        d_str = f"{decision.d_contrib:.3f}" if isinstance(decision.d_contrib, (int, float)) else "n/a"
        err_val = pid_setpoint - context.t_flow
        pid_suffix = (f" | PID: err={err_val:+.2f}K | Kp={decision.kp_eff:.3f} Ki={decision.ki_eff:.3f} "
                      f"Kd={decision.kd_eff:.3f} | P={p_str} I={i_str} D={d_str}")
    pid_suffix = (pid_suffix +
                  f" | pid_raw={format_hz(decision.pid_raw)} pid_cap={format_hz(decision.pid_cap)} "
                  f"desired={desired_cap} target={target_cap} last={state.last_cap} aw_error={format_hz(aw_error)} "
                  f"pid_delta={format_hz(decision.pid_delta)} pid_delta_cap={format_hz(decision.pid_delta_cap)}"
                  f" | reasons={final_reasons}")
    if buf_offset is not None and buf_target is not None and buf_err is not None:
        pid_suffix += (f" | buf_off={buf_offset:+.2f}K buf_err={buf_err:+.2f}K buf_tgt={buf_target:.2f}K")
    if i_prev is not None:
        pid_suffix += (f" | Iprev={format_i(i_prev)} Inext={format_i(i_next)} "
                       f"dI_err={format_i(delta_i_err)} dI_aw={format_i(delta_i_aw)}")
    info_line = info_base + pid_suffix
    log("INFO", info_line)

    do_write = True
    if SMO40_ENABLE and context.off_mode and SMO40_SUSPEND_WRITES_WHEN_OFF:
        do_write = False

    if do_write and target_cap != state.last_cap:
        log("DEBUG", f"Cap: {state.last_cap} -> {target_cap} Hz | reason={decision.reason}")
        try:
            if write_cap_raw(client, int(target_cap)):
                log("INFO", f"{REG_FREQ_CAP} <- {int(target_cap)} Hz")
                state.last_cap = int(target_cap)
            else:
                log("ERROR", f"write {REG_FREQ_CAP} failed")
        except Exception as e:
            log("ERROR", f"write exception: {e}")
    else:
        log("DEBUG", f"Keine Aenderung (Cap {state.last_cap} Hz) | reason={decision.reason}")


def write_cap_raw(client, hz: int) -> bool:
    """Schreibt den Deckel (gleiches Format wie apply_decision). True bei Erfolg."""
    b = BinaryPayloadBuilder(byteorder=Endian.BIG, wordorder=Endian.BIG)
    b.add_16bit_int(int(hz))
    w = client.write_registers(REG_FREQ_CAP, b.to_registers(), slave=CORE_MODBUS_UNIT_ID)
    return not w.isError()


def failsafe_release(reason: str, state: ControllerState) -> bool:
    """Deckel auf FAILSAFE_CAP_HZ setzen - mit eigener, frischer Verbindung."""
    if not FAILSAFE_ENABLE:
        return False
    fs_client = ModbusTcpClient(CORE_HOST, port=CORE_PORT, timeout=3)
    ok = False
    try:
        if fs_client.connect():
            ok = write_cap_raw(fs_client, FAILSAFE_CAP_HZ)
    except Exception as e:
        log("ERROR", f"FAILSAFE write exception: {e}")
    finally:
        try:
            fs_client.close()
        except Exception:
            pass
    if ok:
        state.last_cap = FAILSAFE_CAP_HZ
        log("WARN", f"FAILSAFE ({reason}): {REG_FREQ_CAP} <- {FAILSAFE_CAP_HZ} Hz")
    else:
        log("ERROR", f"FAILSAFE ({reason}): Schreiben von {FAILSAFE_CAP_HZ} Hz fehlgeschlagen")
    jlog(phase="failsafe", reason=reason, ok=ok, cap=FAILSAFE_CAP_HZ)
    hc_ping(state, fail=True, force=True)
    return ok


def hc_ping(state: ControllerState, fail: bool = False, force: bool = False) -> None:
    if not HC_PING_URL:
        return
    now = time.time()
    if not force and (now - state.last_hc_ping) < HC_PING_INTERVAL_SEC:
        return
    state.last_hc_ping = now
    url = HC_PING_URL.rstrip("/") + ("/fail" if fail else "")
    try:
        urllib.request.urlopen(url, timeout=5).read()
    except Exception as e:
        log("WARN", f"HC-Ping fehlgeschlagen: {e}")


def register_cycle_failure(reason: str, state: ControllerState) -> None:
    state.fail_count += 1
    log("WARN", f"Fehlzyklus {state.fail_count}/{FAILSAFE_AFTER_FAILS} ({reason})")
    # Erster Versuch nach FAILSAFE_AFTER_FAILS Fehlzyklen, danach erneut alle
    # FAILSAFE_AFTER_FAILS Zyklen, bis ein Schreiben gelingt.
    if (FAILSAFE_ENABLE and not state.failsafe_done and FAILSAFE_AFTER_FAILS > 0
            and state.fail_count >= FAILSAFE_AFTER_FAILS
            and state.fail_count % FAILSAFE_AFTER_FAILS == 0):
        state.failsafe_done = failsafe_release(f"{state.fail_count} Fehlzyklen", state)


def register_cycle_success(state: ControllerState) -> None:
    if state.fail_count:
        log("INFO", f"Zyklus wieder ok nach {state.fail_count} Fehlzyklen")
        if state.fail_count >= FAILSAFE_AFTER_FAILS:
            # Nach laengerem Ausfall (evtl. SMO-Neustart) den Deckel neu schreiben.
            state.last_cap = None
    state.fail_count = 0
    state.failsafe_done = False
    hc_ping(state)


def park_regulation(reason: str, context: ControlContext, state: ControllerState) -> None:
    log("INFO", f"{reason} -> regulation parked.")
    jlog(
        phase="decision",
        reason=reason,
        out=context.t_out,
        flow=context.t_flow,
        flow_set=context.t_flow_set,
        buf=context.t_buf,
        defrost=context.defrost,
        mode=("OFF" if reason == "OFF" else context.mode_str),
        comp_hz=context.comp_hz,
        target=None,
        last=state.last_cap,
    )
    time.sleep(CORE_LOOP_INTERVAL_SEC)

EPS = 0.5
state = ControllerState(startup_ramp_left=CORE_STARTUP_RAMP_SEC)
outdoor_filter = OutdoorFilter()


def _on_sigterm(signum, frame):
    # SystemExit wird von "except Exception" in der Schleife nicht gefangen und
    # landet im aeusseren finally -> Failsafe.
    raise SystemExit(0)


signal.signal(signal.SIGTERM, _on_sigterm)


def main_loop():
    global pid_setpoint
    while True:
        client = ModbusTcpClient(CORE_HOST, port=CORE_PORT)
        try:
            client.connect()

            def read_reg(name, reg):
                rr = client.read_input_registers(reg, 1, slave=CORE_MODBUS_UNIT_ID)
                if rr.isError():
                    log("ERROR", f"{name} read (reg {reg})")
                    return None
                if rr.registers[0] == 0x8000:
                    # SMO-Fehlwert "kein Messwert" (z.B. Neustart/Firmware-Update)
                    # wie Lesefehler behandeln -> nach CORE-Fehlzyklen Fail-safe
                    log("ERROR", f"{name} ungueltig 0x8000 (reg {reg})")
                    return None
                return rr.registers[0]

            v_out = read_reg("OUTDOOR", REG_OUTDOOR)
            v_fi  = read_reg("FLOW_IST", REG_FLOW_IST)
            v_fs  = read_reg("FLOW_SOLL", REG_FLOW_SOLL)
            v_buf = read_reg("BUFFER_IST", REG_BUFFER_IST)
            v_def = read_reg("DEFROST_FLAG", REG_DEFROST_FLAG)
            v_stat= read_reg("STATUS", REG_STATUS)
            v_chz = read_reg("COMPRESSOR_HZ", REG_COMPRESSOR_HZ) if REG_COMPRESSOR_HZ>0 else None

            if None in [v_out, v_fi, v_fs, v_buf, v_def, v_stat] or (REG_COMPRESSOR_HZ>0 and v_chz is None):
                register_cycle_failure("Lesefehler", state)
                time.sleep(CORE_LOOP_INTERVAL_SEC); continue
            register_cycle_success(state)

            if v_out is not None and v_out > 32767:
                v_out -= 65536
            t_out_raw = v_out / 10.0
            t_out = t_out_raw
            if OUTDOOR_FILTER_ENABLE:
                t_out, t_ok = outdoor_filter.update(t_out_raw, float(CORE_LOOP_INTERVAL_SEC))
                if not t_ok:
                    log("WARN", f"BT1 unplausibel: {t_out_raw:.1f} -> verwende {t_out:.1f}")
                state.band_idx = select_band(t_out, state.band_idx)
            t_fi  = v_fi / 10.0
            t_fs  = (v_fs / 10.0) + CORE_SETPOINT_OFFSET_C
            t_buf = v_buf / 10.0
            defrost = (v_def == 1)
            status  = v_stat

            # Modes (Nibe: 10=OFF, 20=DHW, 30=HEAT)
            dhw_mode  = (status == 20)
            heat_mode = (status == 30)
            off_mode  = (status == 10)

            if REG_COMPRESSOR_HZ > 0:
                comp_hz = v_chz / 10.0
                comp_running = comp_hz > 0.1
            else:
                comp_hz = None
                comp_running = (not defrost) and (state.last_cap is not None and state.last_cap > CORE_MIN_CAP_HZ + 0.1) and (dhw_mode or heat_mode)

            if comp_running and not state.prev_comp_running:
                reset_pid_state("compressor start")
            elif state.prev_comp_running and not comp_running:
                reset_pid_state("compressor stop")
            state.prev_comp_running = comp_running

            mode_str = "OFF" if off_mode else ("DHW" if dhw_mode else ("HEAT" if heat_mode else str(status)))
            log("INFO", (f"Out={t_out:.1f}{DEG} | FlowIst={t_fi:.1f}{DEG} | "
                         f"FlowSoll={t_fs:.1f}{DEG} | BufIst={t_buf:.1f}{DEG} | "
                         f"Mode={mode_str} | CompHz={comp_hz if comp_hz is not None else -1}"))

            jlog(phase="info", out=t_out, out_raw=t_out_raw, band=state.band_idx, flow=t_fi, flow_set=t_fs, buf=t_buf,
                 defrost=defrost, mode=mode_str, comp_hz=comp_hz,
                 startup_ramp_left=state.startup_ramp_left,
                 startup_after_off_left=state.startup_after_off_left, startup_after_off_ki_left=state.startup_after_off_ki_left)

            # ----------------- State Transitions -----------------
            pid_setpoint = t_fs

            # DEFROST handling
            if DEFROST_ENABLE:
                if defrost and not state.defrost_prev:
                    reset_pid_state("defrost start", reset_i=DEFROST_KI_RESET_ON_START)
                elif (not defrost) and state.defrost_prev:
                    reset_pid_state("defrost end", reset_i=DEFROST_KI_RESET_ON_END)
                    if DEFROST_KI_RESET_ON_END:
                        log("INFO", "DEFROST end: integrator reset")
                    else:
                        if DEFROST_KI_RESET_SCALE != 1.0:
                            scale_pid_i(DEFROST_KI_RESET_SCALE, "defrost end")
                            log("INFO", f"DEFROST end: I-state scaled to {DEFROST_KI_RESET_SCALE:.3f}")
                        else:
                            log("INFO", "DEFROST end: keeping I-state (no integrator reset)")
                    if DEFROST_KP_BOOST_SEC > 0:
                        state.defrost_boost_left = DEFROST_KP_BOOST_SEC
                        log("INFO", f"DEFROST boost window active for {DEFROST_KP_BOOST_SEC}s (Kp x{DEFROST_KP_SCALE})")
            state.defrost_prev = defrost
            # SMO40 OFF handling (immer loggen)
            if SMO40_ENABLE:
                if off_mode and not state.was_off:
                    reset_pid_state("SMO40 OFF")
                    log("INFO", "Mode switched to OFF (SMO40). Regulation parked.")
                elif (not off_mode) and state.was_off:
                    state.startup_after_off_left    = SMO40_STARTUP_AFTER_OFF_SEC
                    state.startup_after_off_ki_left = SMO40_KI_ZERO_AFTER_OFF_SEC
                    reset_pid_state("SMO40 restart")
                    log("INFO", f"OFF -> ON: startup window {SMO40_STARTUP_AFTER_OFF_SEC}s; KiZero {SMO40_KI_ZERO_AFTER_OFF_SEC}s")
                state.was_off = off_mode

            # DHW transition handling: fast step-down after DHW
            if state.was_dhw and (not dhw_mode):
                state.dhw_post_left = CORE_POST_DHW_WINDOW_SEC
                log("INFO", f"DHW -> {'HEAT' if heat_mode else 'OFF'}: post-DHW window {CORE_POST_DHW_WINDOW_SEC}s active")
            state.was_dhw = dhw_mode

            # SOLARLOCK state machine
            now = time.time()
            if SOLARLOCK_ENABLE:
                if not defrost and ((not dhw_mode) or SOLARLOCK_ACTIVE_IN_DHW):
                    if (t_buf > (t_fs + SOLARLOCK_ENGAGE_DELTA_K)) and not state.solar_lock_active:
                        state.solar_lock_active = True
                        state.solar_lock_until  = now + SOLARLOCK_MIN_HOLD_SEC
                        log("INFO", "SOLAR_LOCK engaged")
                    if state.solar_lock_active:
                        if (now >= state.solar_lock_until) and (t_buf <= (t_fs + SOLARLOCK_RELEASE_DELTA_K)):
                            state.solar_lock_active = False
                            log("INFO", "SOLAR_LOCK released")
            else:
                state.solar_lock_active = False

            buf_offset, buf_target, buf_err = compute_buf_offset(
                t_buf,
                t_fs,
                defrost=defrost,
                off_mode=off_mode,
                dhw_mode=dhw_mode,
                solar_lock_active=state.solar_lock_active,
            )
            pid_setpoint = t_fs + buf_offset

            # ----------------- Decision Logic -----------------
            context = build_context(t_out, t_fi, t_fs, t_buf, defrost, dhw_mode,
                                    heat_mode, off_mode, comp_hz, comp_running, mode_str)
            context.band_idx = state.band_idx if OUTDOOR_FILTER_ENABLE else None

            if DEFROST_ENABLE and context.defrost:
                park_regulation("DEFROST", context, state)
                continue

            if SMO40_ENABLE and off_mode and SMO40_SUSPEND_WRITES_WHEN_OFF:
                park_regulation("OFF", context, state)
                continue

            decision = compute_control(context, state, pid_setpoint)
            apply_decision(decision, context, state, pid_setpoint, client,
                           buf_offset=buf_offset, buf_target=buf_target, buf_err=buf_err)
            # Timers
            if state.startup_ramp_left > 0:
                state.startup_ramp_left = max(0, state.startup_ramp_left - CORE_LOOP_INTERVAL_SEC)
            if SMO40_ENABLE and state.startup_after_off_left > 0:
                state.startup_after_off_left = max(0, state.startup_after_off_left - CORE_LOOP_INTERVAL_SEC)
            if SMO40_ENABLE and state.startup_after_off_ki_left > 0:
                state.startup_after_off_ki_left = max(0, state.startup_after_off_ki_left - CORE_LOOP_INTERVAL_SEC)
            if state.dhw_post_left > 0:
                state.dhw_post_left = max(0, state.dhw_post_left - CORE_LOOP_INTERVAL_SEC)
            if state.defrost_boost_left > 0:
                state.defrost_boost_left = max(0, state.defrost_boost_left - CORE_LOOP_INTERVAL_SEC)

        except Exception as e:
            log("ERROR", f"main exception: {e}")
            register_cycle_failure("Exception", state)
        finally:
            try:
                client.close()
            except:
                pass

        time.sleep(CORE_LOOP_INTERVAL_SEC)


if __name__ == "__main__":
    try:
        main_loop()
    finally:
        # Stopp (SIGTERM), Strg+C oder unerwarteter Absturz: Deckel freigeben.
        failsafe_release("Programmende", state)
