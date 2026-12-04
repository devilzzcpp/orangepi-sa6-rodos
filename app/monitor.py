from statistics import median
from time import monotonic

DB_PER_CODE = 0.1
HOLD_S = 0.8
HOLD_CYCLES = 2.25
TOLERANCE_HZ = 100_000
BACKGROUND_START_HZ = 300_000


def level_dbm(code):
    return round((800 - code) * DB_PER_CODE, 1)


def sweep_window(sa6, center_hz, window):
    span, step = window["span_hz"], window["step_hz"]
    grid_center = ((center_hz + step // 2) // step) * step
    return sa6.sweep(grid_center - span, grid_center + span, step)


def analyze(points, center_hz, tolerance_hz=TOLERANCE_HZ):
    nearby = [(hz, code) for hz, code in points if abs(hz - center_hz) <= tolerance_hz]
    background = median(code for hz, code in points if abs(hz - center_hz) >= BACKGROUND_START_HZ)
    first = min(range(len(nearby)), key=lambda index: nearby[index][1])
    last = first
    strongest = nearby[first][1]
    while last + 1 < len(nearby) and nearby[last + 1][1] == strongest:
        last += 1
    center = (nearby[first][0] + nearby[last][0]) // 2
    return {"peak_hz": center, "peak_code": strongest, "background_code": background,
            "contrast": background - strongest}


class Monitor:
    def __init__(self, preset):
        self.preset = preset
        self.last_hit = {}
        self.last_measurement = {}

    def reset(self):
        self.last_hit.clear()
        self.last_measurement.clear()

    def measure(self, sa6, channel):
        center = channel["center_hz"]
        started = monotonic()
        points = sweep_window(sa6, center, self.preset["window"])
        measured_at = monotonic()
        peak = analyze(points, center)
        relay = channel["relay"]
        previous = self.last_measurement.get(relay)
        cycle = measured_at - previous if previous is not None else None
        self.last_measurement[relay] = measured_at

        # Если круг замедлился, оставляем запас на два замера этого канала.
        hold = self.preset["detection"]["hold_s"]
        if cycle is not None:
            hold = max(hold, HOLD_CYCLES * cycle)
        if peak["contrast"] >= channel["threshold"]:
            self.last_hit[relay] = measured_at
        detected = measured_at - self.last_hit.get(relay, float("-inf")) <= hold
        if not detected:
            self.last_hit.pop(relay, None)
        result = {
            "status": "detected" if detected else "absent",
            "peak_hz": peak["peak_hz"],
            "level_dbm": level_dbm(peak["peak_code"]),
            "background_dbm": level_dbm(peak["background_code"]),
            "contrast_db": round(peak["contrast"] * DB_PER_CODE, 1),
            "sweep_s": round(measured_at - started, 3),
            "cycle_s": round(cycle, 3) if cycle is not None else None,
            "hold_s": round(hold, 3),
        }
        return result, [(hz, level_dbm(code)) for hz, code in points]
