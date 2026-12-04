import threading
from contextlib import suppress

from . import calibration
from .monitor import Monitor
from .rodos import RodosConnectionError, RodosError
from .sa6 import SA6Error
from .storage import now

RELAYS = (1, 2, 3)
NOMINAL_MHZ = {1: 423, 2: 433, 3: 443}  # подписи каналов из ТЗ; в алгоритм поиска не передаются


class Busy(RuntimeError):
    pass


class _CalibrationRelays:

    def __init__(self, service):
        self.service = service

    def set(self, channel, on):
        self.service._rodos(self.service.rodos.set_relay, channel, on, guard=True)

    def all_off(self):
        self.service._off(cancel=False)

    def set_all(self, on):
        for channel in RELAYS:
            self.set(channel, on)


class Service:
    def __init__(self, rodos, sa6, storage):
        self.rodos, self.sa6, self.storage = rodos, sa6, storage
        self.lock = threading.Lock()         # защищает состояние для status()
        self.rodos_lock = threading.RLock()   # одна команда RODOS за раз
        # Общий OFF отменяет ON, даже если тот уже ждал освобождения замка.
        self.off_epoch = self.off_pending = 0
        self.stop = threading.Event()
        self.cancel = threading.Event()      # отмена калибровки
        self.calibration_active = threading.Event()
        self.relays = (None, None, None)     # None = неизвестно
        self.relay_error = None
        self.relay_time = None
        self.ready = False                   # RODOS подтвердил «всё выключено» в этой сессии связи
        self.calibration = None
        self.sa6_connected = None
        self.sa6_error = None
        self.measurements, self.spectra = {}, {}
        self.preset = self.overview = None
        self.threads = []
        try:
            self.preset = storage.load_preset()
        except (OSError, ValueError) as exc:
            storage.event(f"Пресет не загружен: {exc}", "error")
        self.overview = self.preset.get("overview") if self.preset else None

    @property
    def calibrating(self):
        return self.calibration_active.is_set()

    def start(self):
        self.storage.event("Приложение запущено")
        with suppress(RodosError):
            self._off()  # при старте всегда выключаем все три реле
        self.threads = [
            threading.Thread(target=self._poll, name="rodos", daemon=True),
            threading.Thread(target=self._worker, name="sa6", daemon=True),
        ]
        for thread in self.threads:
            thread.start()

    def close(self):
        if self.stop.is_set():
            return
        self.stop.set()
        self.cancel.set()
        # Выключение реле может дождаться запроса RODOS, но не чтения SA6.
        with suppress(RodosError):
            self._off()
        for thread in self.threads:
            thread.join()
        self.sa6.close()
        self.storage.event("Приложение остановлено")
        self.storage.close()

    def _rodos(self, fn, *args, guard=False):
        with self.rodos_lock:
            # Проверяем отмену уже под замком, прямо перед командой калибровки.
            if guard and self.cancel.is_set():
                raise calibration.Cancelled("Калибровка отменена")
            try:
                states = fn(*args)
            except RodosError as exc:
                with self.lock:
                    self.ready = False
                    if self.calibrating:
                        self.cancel.set()
                self._publish_relays((None, None, None), str(exc))  # не выдаём старое состояние за актуальное
                raise
            self._publish_relays(states, None)
            return states

    def _publish_relays(self, states, error):
        with self.lock:
            old_states, old_error = self.relays, self.relay_error
            self.relays, self.relay_error = states, error
            self.relay_time = now() if error is None else None
        if error and error != old_error:
            self.storage.event(error, "error")
        elif not error and (states != old_states or old_error):
            self.storage.event("Состояние реле RODOS: " + "".join("1" if s else "0" for s in states))

    def _off(self, *, cancel=True):
        with self.lock:
            self.off_pending += 1
            self.off_epoch += 1
            if cancel and self.calibrating:
                self.cancel.set()
        try:
            with self.rodos_lock:
                states = self._rodos(self.rodos.all_off)
                with self.lock:
                    self.ready = True
                return states
        finally:
            with self.lock:
                self.off_pending -= 1

    def _poll(self):
        while not self.stop.wait(1.0):
            with self.rodos_lock, suppress(RodosError):
                if self.stop.is_set():
                    return
                if self.ready:
                    self._rodos(self.rodos.read_states)
                else:
                    self._off()

    def command(self, target, on):
        if target != "all" and (type(target) is not int or target not in RELAYS):
            raise ValueError("Канал должен быть 1, 2, 3 или all")
        what = "все реле" if target == "all" else f"реле {target}"
        if target == "all" and not on:
            self.storage.event("Команда: выключить все реле")
            return self._off()
        with self.lock:
            epoch = self.off_epoch

        with self.rodos_lock:
            with self.lock:
                if self.stop.is_set() or self.calibrating:
                    raise Busy("Управление реле временно недоступно")
                if self.off_pending or self.off_epoch != epoch:
                    raise Busy("Команда прервана общим выключением")
            if on and not self.ready:
                self._off(cancel=False)
                epoch += 1
            self.storage.event(f"Команда: {'включить' if on else 'выключить'} {what}")
            try:
                for channel in (RELAYS if target == "all" else (target,)):
                    with self.lock:
                        if self.stop.is_set() or self.off_epoch != epoch or self.off_pending:
                            raise Busy("Команда прервана общим выключением")
                    states = self._rodos(self.rodos.set_relay, channel, on)
            except RodosConnectionError:
                raise
            except RodosError:
                with suppress(RodosError):
                    self._off()
                raise
            return states

    def start_calibration(self):
        with self.rodos_lock, self.lock:
            if self.calibrating or self.off_pending:
                raise Busy("Дождитесь окончания текущей операции")
            if self.stop.is_set() or not self.ready:
                raise Busy("Для калибровки нужна связь с RODOS и подтверждённое выключение реле")
            self.cancel.clear()
            self.calibration = {"status": "running", "phase": "Подготовка", "progress": 0.0, "started_at": now()}
            self.calibration_active.set()

    def cancel_calibration(self):
        with self.lock:
            if not self.calibrating:
                raise Busy("Калибровка сейчас не выполняется")
            self.cancel.set()
        self._off()

    def reset_preset(self):
        with self.lock:
            if self.calibrating:
                raise Busy("Дождитесь окончания калибровки")
            self.storage.clear_preset()
            self.preset = self.overview = None
            self.measurements, self.spectra = {}, {}
        self.storage.event("Пресет удалён")

    def _progress(self, phase, fraction, *, scan_eta=None, scan_s=None):
        with self.lock:
            self.calibration.update(phase=phase, progress=round(fraction, 3), scan_eta=scan_eta)
            if scan_s is not None:
                self.calibration["scan_s"] = scan_s

    def _publish_overview(self, overview):
        with self.lock:
            self.overview = overview

    def _run_calibration(self):
        status, message = "failed", "Калибровка завершилась с ошибкой"
        try:
            self.storage.event("Начата первичная калибровка")
            result = calibration.calibrate(
                self.sa6, _CalibrationRelays(self), self.cancel, self._progress, self._publish_overview,
            )
            self._off(cancel=False)
            preset = {**result["preset"], "overview": result["overview"]}
            # Готовим файл заранее. При отмене оставить прежний пресет ещё можно.
            with self.storage.stage_preset(preset) as commit:
                with self.lock:
                    if self.cancel.is_set():
                        raise calibration.Cancelled("Калибровка отменена")
                    commit()
                    self.preset, self.overview = preset, result["overview"]
                    self.measurements, self.spectra, self.sa6_error = {}, {}, None
                    self.sa6_connected = True
            status, message = "done", "Калибровка завершена, пресет сохранён"
        except calibration.Cancelled as exc:
            status, message = "cancelled", str(exc)
        except (OSError, ValueError, calibration.CalibrationError) as exc:
            message = str(exc)
            if isinstance(exc, SA6Error):
                with self.lock:
                    self.sa6_connected = None
                    self.sa6_error = message
        except Exception as exc:  # ошибка в коде не должна убивать рабочий поток
            message = f"Внутренняя ошибка калибровки: {exc!r}"
        finally:
            if status != "done" and not self.stop.is_set():
                with suppress(RodosError):
                    self._off(cancel=False)
            with self.lock:
                self.calibration.update(
                    status=status, phase=message, finished_at=now(), scan_eta=None,
                    progress=1.0 if status == "done" else self.calibration["progress"],
                )
                self.calibration_active.clear()
                scan_s = self.calibration.get("scan_s")
            if scan_s is not None:
                self.storage.event(f"Последний полный обзор SA6: {scan_s:.1f} с")
            self.storage.event(message, "info" if status != "failed" else "error")

    def _worker(self):
        monitor = None
        while not self.stop.is_set():
            try:
                if self.calibrating:
                    monitor = None
                    self._run_calibration()
                    continue
                preset = self.preset
                if preset is None:
                    self._check_sa6()
                    self.calibration_active.wait(1)
                    continue
                if monitor is None or monitor.preset is not preset:
                    monitor = Monitor(preset)
                self._monitor_cycle(monitor, preset)
                self.stop.wait(0.1)
            except Exception as exc:
                self.storage.event(f"Внутренняя ошибка потока измерений: {exc!r}", "error")
                self.stop.wait(2.0)

    def _check_sa6(self):
        error = None
        try:
            self.sa6.check_connection()
        except SA6Error as exc:
            error = str(exc)
        with self.lock:
            previous = self.sa6_error
            self.sa6_connected = error is None
            self.sa6_error = error
        if error and previous != error:
            self.storage.event(error, "error")
        elif previous and not error:
            self.storage.event("Связь с USB-портом SA6 восстановлена")

    def _monitor_cycle(self, monitor, preset):
        for channel in preset["channels"]:
            if self.stop.is_set() or self.calibrating or self.preset is not preset:
                return
            try:
                result, spectrum = monitor.measure(self.sa6, channel)
            except SA6Error as exc:
                monitor.reset()
                for item in preset["channels"]:
                    self._publish(preset, item["relay"], {"status": "error", "error": str(exc)}, None)
                self.stop.wait(2.0)
                return
            self._publish(preset, channel["relay"], result, spectrum)

    def _publish(self, preset, relay, result, spectrum):
        result["time"] = now()
        with self.lock:
            if self.preset is not preset or self.calibrating:
                return
            previous = self.measurements.get(relay, {}).get("status")
            self.measurements[relay] = result
            if spectrum is not None:
                self.spectra[relay] = {"points": spectrum, "time": result["time"]}
            self.sa6_error = next((m["error"] for m in self.measurements.values() if "error" in m), None)
            self.sa6_connected = True if self.sa6_error is None else None
        status = result["status"]
        if status != previous:
            names = {"detected": "сигнал обнаружен", "absent": "сигнал не обнаружен", "error": "ошибка измерения"}
            text = f"Канал {relay}. {names[status]}"
            if status == "error":
                text += f". {result['error']}"
            else:
                text += (f". Пик {result['peak_hz'] / 1e6:.3f} МГц, {result['level_dbm']} дБм, "
                         f"фон {result['background_dbm']} дБм")
            self.storage.event(text, "error" if status == "error" else "info")

    def status(self):
        with self.lock:
            calibrated = {c["relay"]: c for c in self.preset["channels"]} if self.preset else {}
            return {
                "time": now(),
                "rodos": {"error": self.relay_error, "time": self.relay_time, "ready": self.ready},
                "sa6": {"connected": self.sa6_connected, "error": self.sa6_error},
                "channels": [
                    {"relay": r, "nominal_mhz": NOMINAL_MHZ[r], "on": self.relays[r - 1],
                     "calibration": calibrated.get(r), "measurement": self.measurements.get(r)}
                    for r in RELAYS
                ],
                "preset": {k: v for k, v in self.preset.items() if k not in ("channels", "overview")} if self.preset else None,
                "calibration": dict(self.calibration) if self.calibration else None,
            }

    def spectrum(self):
        with self.lock:
            return dict(self.spectra)
