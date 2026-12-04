from statistics import median
from time import monotonic

from .monitor import DB_PER_CODE, HOLD_S, TOLERANCE_HZ, analyze, level_dbm, sweep_window
from .sa6 import SEGMENT_POINTS
from .storage import PRESET_VERSION, now

SCAN = {"start_hz": 100_000_000, "stop_hz": 2_000_000_000, "step_hz": 100_000}
WINDOW = {"span_hz": 1_000_000, "step_hz": 10_000}
NOMINAL_HZ = (423_000_000, 433_000_000, 443_000_000)
NOMINAL_TOLERANCE_HZ = 1_000_000
MIN_SEPARATION_HZ = 3_000_000
MIN_WIDE_RISE = 100
MAX_RELAY_SWEEPS = 3
MAX_CANDIDATES = 12
MIN_RISE_CODES = 250
SETTLE_S = 0.5
OBSERVATION_S = 0.8
JOINT_OBSERVATION_S = 1.6


class Cancelled(Exception):
    pass


class CalibrationError(Exception):
    pass


def find_peaks(off, on):
    changes = []
    for (hz, before), (active_hz, after) in zip(off, on, strict=True):
        if hz != active_hz:
            raise CalibrationError("Сетки обзорных измерений не совпадают")
        changes.append((hz, before - after))
    floor = median(code for _, code in changes)
    mad = median(abs(code - floor) for _, code in changes)
    threshold = max(MIN_WIDE_RISE, floor + 8 * mad)
    candidates = []
    for hz, rise in sorted(changes, key=lambda point: point[1], reverse=True):
        if rise < threshold or len(candidates) == MAX_CANDIDATES:
            break
        if all(abs(hz - other) >= MIN_SEPARATION_HZ for other in candidates):
            candidates.append(hz)
    return candidates


def decimate(points, limit=800):
    stride = max(1, -(-len(points) // limit))
    groups = (points[i:i + stride] for i in range(0, len(points), stride))
    return [(hz, level_dbm(code)) for hz, code in (min(group, key=lambda p: p[1]) for group in groups)]


def fundamental_candidates(changes, active):
    fundamentals = []
    for candidate in sorted(changes, key=lambda hz: active[hz]["peak_hz"]):
        if changes[candidate] < MIN_RISE_CODES:
            continue
        peak = active[candidate]["peak_hz"]
        # Более слабый кратный пик может быть гармоникой уже найденного сигнала.
        for lower in fundamentals:
            base = active[lower]["peak_hz"]
            harmonic = (peak + base // 2) // base
            if (harmonic >= 2 and changes[lower] > changes[candidate]
                    and abs(peak - harmonic * base) <= SCAN["step_hz"] * harmonic):
                break
        else:
            fundamentals.append(candidate)
    return fundamentals


def calibrate(sa6, relays, cancel, progress, on_overview):
    def check():
        if cancel.is_set():
            raise Cancelled("Калибровка отменена")

    def settle():
        if cancel.wait(SETTLE_S):
            check()

    def wide(phase, start, portion):
        count = (SCAN["stop_hz"] - SCAN["start_hz"]) // SCAN["step_hz"] + 1
        segments = -(-count // SEGMENT_POINTS)
        points = []
        started = monotonic()
        for index, segment in enumerate(sa6.scan(**SCAN), 1):
            check()
            points.extend(segment)
            elapsed = monotonic() - started
            progress(
                phase, start + portion * index / segments,
                scan_eta=elapsed / index * (segments - index),
                scan_s=elapsed if index == segments else None,
            )
        return points

    def capture(centers, tolerance=TOLERANCE_HZ, duration=OBSERVATION_S):
        strongest = {}
        deadline = monotonic() + duration
        while True:
            for center in centers:
                check()
                sample = analyze(sweep_window(sa6, center, WINDOW), center, tolerance)
                if center not in strongest or sample["contrast"] > strongest[center]["contrast"]:
                    strongest[center] = sample
            if monotonic() >= deadline:
                return strongest

    progress("Измерение фона", 0.0)
    relays.all_off()
    settle()
    off = wide("Обзор при выключенных реле", 0.0, 0.15)
    relays.set_all(True)
    settle()
    combined = wide("Обзор при трёх включённых реле", 0.15, 0.12)
    overview = {"time": now(), "points": decimate(combined)}
    on_overview(overview)
    relays.all_off()
    settle()

    channels = []
    portion = 0.66 / (len(NOMINAL_HZ) * MAX_RELAY_SWEEPS)
    for relay, nominal in enumerate(NOMINAL_HZ, 1):
        # Ищем кандидатов по всему диапазону с одним реле и проверяем их узкими замерами ON/OFF.
        for attempt in range(MAX_RELAY_SWEEPS):
            start = 0.27 + ((relay - 1) * MAX_RELAY_SWEEPS + attempt) * portion
            phase = f"Обзор для реле {relay}, проход {attempt + 1} из {MAX_RELAY_SWEEPS}"
            relays.set(relay, True)
            settle()
            candidates = find_peaks(off, wide(phase, start, portion))
            active = capture(candidates, 400_000) if candidates else {}
            relays.set(relay, False)
            settle()
            background = capture(candidates, 400_000) if candidates else {}

            changes = {hz: active[hz]["contrast"] - background[hz]["contrast"] for hz in candidates}
            affected = fundamental_candidates(changes, active)
            if len(affected) == 1:
                break
        else:
            details = ", ".join(f"{hz / 1e6:.3f} МГц: {rise * DB_PER_CODE:+.1f} дБ"
                                for hz, rise in changes.items()) or "кандидатов нет"
            raise CalibrationError(f"Реле {relay}: не удалось выделить один пик. Изменения: {details}")
        candidate = affected[0]
        peak, quiet = active[candidate], background[candidate]
        center = peak["peak_hz"]
        if abs(center - nominal) > NOMINAL_TOLERANCE_HZ:
            raise CalibrationError(
                f"Реле {relay}: ожидали {nominal / 1e6:.0f} МГц, измерили {center / 1e6:.3f} МГц"
            )
        channels.append({
            "relay": relay, "center_hz": center, "level_dbm": level_dbm(peak["peak_code"]),
            "background_dbm": level_dbm(peak["background_code"]),
            "contrast_on_db": round(peak["contrast"] * DB_PER_CODE, 1),
            "contrast_off_db": round(quiet["contrast"] * DB_PER_CODE, 1),
            "threshold": (peak["contrast"] + quiet["contrast"]) / 2,
        })

    progress("Проверяем все три сигнала вместе", 0.94)
    relays.set_all(True)
    settle()
    joint = capture([channel["center_hz"] for channel in channels], duration=JOINT_OBSERVATION_S)
    missing = [str(channel["relay"]) for channel in channels
               if joint[channel["center_hz"]]["contrast"] < channel["threshold"]]
    if missing:
        raise CalibrationError("При включённых трёх реле не обнаружены сигналы каналов " + ", ".join(missing))

    check()
    preset = {
        "version": PRESET_VERSION, "created_at": now(), "scan": SCAN, "window": WINDOW,
        "detection": {"hold_s": HOLD_S, "tolerance_hz": TOLERANCE_HZ,
                      "calibration_window_s": OBSERVATION_S, "joint_window_s": JOINT_OBSERVATION_S,
                      "min_rise_codes": MIN_RISE_CODES,
                      "max_relay_sweeps": MAX_RELAY_SWEEPS},
        "channels": channels,
    }
    return {"preset": preset, "overview": overview}
