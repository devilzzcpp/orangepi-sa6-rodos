import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from math import isfinite
from tempfile import NamedTemporaryFile
from pathlib import Path

from .monitor import BACKGROUND_START_HZ, TOLERANCE_HZ
from .sa6 import check_grid

PRESET_VERSION = 1
MAX_EVENTS = 5000
log = logging.getLogger("orange-sa6-rodos")


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Storage:
    def __init__(self, data_dir):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.dir / "journal.db", check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ts TEXT NOT NULL, level TEXT NOT NULL, text TEXT NOT NULL)"
            )

    def event(self, text, level="info"):
        log.log(logging.ERROR if level == "error" else logging.INFO, text)
        with self._lock, self._db:
            self._db.execute("INSERT INTO events (ts, level, text) VALUES (?, ?, ?)", (now(), level, text))
            self._db.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - ?", (MAX_EVENTS,))

    def events(self, limit=100):
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, level, text FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [{"time": ts, "level": level, "text": text} for ts, level, text in rows]

    @contextmanager
    def stage_preset(self, preset):
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.dir, delete=False) as file:
                temporary = Path(file.name)
                json.dump(preset, file, ensure_ascii=False, indent=1, allow_nan=False)
                file.flush()
                os.fsync(file.fileno())
            yield lambda: temporary.replace(self.dir / "preset.json")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def load_preset(self):
        try:
            with (self.dir / "preset.json").open(encoding="utf-8") as file:
                data = json.load(file)
        except FileNotFoundError:
            return None

        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != PRESET_VERSION:
            raise ValueError("Неподдерживаемый формат пресета")

        try:
            datetime.fromisoformat(data["created_at"])
            hold = data["detection"]["hold_s"]
            if type(hold) not in (int, float) or not isfinite(hold) or hold <= 0:
                raise ValueError("Некорректная выдержка")

            scan = data["scan"]
            start, stop, scan_step = (scan[key] for key in ("start_hz", "stop_hz", "step_hz"))
            if any(type(value) is not int for value in (start, stop, scan_step)) or not (
                0 <= start < stop and scan_step > 0 and (stop - start) % scan_step == 0
            ):
                raise ValueError("Некорректная сетка обзора")

            span, step = data["window"]["span_hz"], data["window"]["step_hz"]
            if type(span) is not int or type(step) is not int or not (
                span >= BACKGROUND_START_HZ and 0 < step <= TOLERANCE_HZ and span % step == 0
            ):
                raise ValueError("Некорректное окно мониторинга")
            check_grid(0, 2 * span, step)

            channels = data["channels"]
            if not isinstance(channels, list) or len(channels) != 3:
                raise ValueError("Нужны три канала")
            relays = set()
            for channel in channels:
                relay, center, threshold = (channel[key] for key in ("relay", "center_hz", "threshold"))
                if type(relay) is not int or relay not in (1, 2, 3) or relay in relays:
                    raise ValueError("Номера реле должны быть разными и лежать в пределах от 1 до 3")
                relays.add(relay)
                if type(center) is not int or not start <= center - span <= center + span <= stop:
                    raise ValueError("Частота канала вне диапазона")
                if type(threshold) not in (int, float) or not 0 <= threshold <= 2047:
                    raise ValueError("Некорректный порог канала")

            overview = data.get("overview")
            if overview is not None:
                points = overview["points"]
                if not isinstance(points, list) or not all(
                    isinstance(point, list) and len(point) == 2
                    and all(type(value) in (int, float) and isfinite(value) for value in point)
                    for point in points
                ):
                    raise ValueError("Повреждён обзор спектра")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Повреждён пресет или отсутствуют обязательные параметры") from exc
        return data

    def clear_preset(self):
        (self.dir / "preset.json").unlink(missing_ok=True)

    def close(self):
        with self._lock:
            self._db.close()
