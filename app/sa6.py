import os
import re
import threading
from itertools import count
from struct import iter_unpack

SEGMENT_POINTS = 201  # максимум точек в одном запросе scn20
_CODE_MASK = 0x07FF
# Задержка синтезатора, число отсчётов АЦП, промежуточная частота и ослабление 0 дБ.
_FIXED_ARGS = b"200 20 10700000 10000"
# После отсчётов идут маркер конца данных, время замера и complete.
_TAIL = re.compile(rb"\xff\xff[0-9]+ \r\ncomplete\r\n")


class SA6Error(OSError):
    pass


def check_grid(start_hz, stop_hz, step_hz):
    if not (0 <= start_hz <= stop_hz and step_hz > 0 and (stop_hz - start_hz) % step_hz == 0):
        raise ValueError("Конечная частота должна лежать на сетке с шагом от начальной")
    points = (stop_hz - start_hz) // step_hz + 1
    if points > SEGMENT_POINTS:
        raise ValueError(f"За один запрос можно получить не более {SEGMENT_POINTS} точек")
    return points


class SA6:
    def __init__(self, port, timeout=3.0):
        self.port, self.timeout = port, timeout
        self._dev = None
        self._ids = count(1)
        self._lock = threading.Lock()

    def _open(self):
        try:
            import serial
        except ModuleNotFoundError as exc:
            raise SA6Error("Установите pySerial: pip install pyserial") from exc
        self._dev = serial.Serial(
            self.port, 115200, timeout=self.timeout, write_timeout=self.timeout,
            exclusive=True if os.name == "posix" else None,  # второй процесс не полезет в порт
        )
        return self._dev

    def _close(self):
        dev, self._dev = self._dev, None
        if dev is not None:
            try:
                dev.close()
            except OSError:
                pass

    def close(self):
        with self._lock:
            self._close()

    def check_connection(self):
        with self._lock:
            try:
                dev = self._dev or self._open()
                # Проверяем, отвечает ли открытый USB-порт после переподключения.
                _ = dev.in_waiting
            except OSError as exc:
                self._close()
                if isinstance(exc, SA6Error):
                    raise
                raise SA6Error(f"Ошибка связи с SA6 на порту {self.port}: {exc}") from exc

    def sweep(self, start_hz, stop_hz, step_hz):
        n = check_grid(start_hz, stop_hz, step_hz)
        try:
            return self._sweep(start_hz, stop_hz, step_hz, n)
        except SA6Error:
            # После сбоя порт уже закрыт. Повторяем только этот участок с новым номером запроса.
            return self._sweep(start_hz, stop_hz, step_hz, n)

    def _sweep(self, start_hz, stop_hz, step_hz, n):
        rid = next(self._ids)
        header = b"\r\nscn20 %d %d\r \r\n" % (start_hz, rid)
        command = b"scn20 %d %d %d %b %d\r\n" % (start_hz, stop_hz, step_hz, _FIXED_ARGS, rid)
        with self._lock:
            try:
                dev = self._dev or self._open()
                dev.reset_input_buffer()  # хвосты прошлых ответов не нужны
                if dev.write(command) != len(command):
                    raise SA6Error("Команда scn20 отправлена не полностью")
                # Номер в заголовке отличает текущий ответ от запоздавшего.
                if not dev.read_until(header, 16384).endswith(header):
                    raise SA6Error("SA6 не прислал заголовок ответа")
                body = dev.read(2 * n)  # внутри отсчётов бывают \r\n, поэтому читаем по размеру
                if len(body) != 2 * n:
                    raise SA6Error("SA6 прислал не все отсчёты")
                tail = dev.read_until(b"\r\n", 64) + dev.read_until(b"\r\n", 64)
                if not _TAIL.fullmatch(tail):
                    raise SA6Error("Некорректное окончание ответа SA6")
            except OSError as exc:
                self._close()  # следующий запрос откроет порт заново
                if isinstance(exc, SA6Error):
                    raise
                raise SA6Error(f"Ошибка связи с SA6 на порту {self.port}: {exc}") from exc
        return [(start_hz + i * step_hz, w & _CODE_MASK) for i, (w,) in enumerate(iter_unpack(">H", body))]

    def scan(self, start_hz, stop_hz, step_hz):
        if not (0 <= start_hz <= stop_hz and step_hz > 0 and (stop_hz - start_hz) % step_hz == 0):
            raise ValueError("Конечная частота должна лежать на сетке с шагом от начальной")
        # Каждый участок начинается со следующей точки, без пропусков и дублей.
        stride = SEGMENT_POINTS * step_hz
        for s in range(start_hz, stop_hz + 1, stride):
            yield self.sweep(s, min(s + stride - step_hz, stop_hz), step_hz)
