import base64
from http.client import HTTPException
import math
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from xml.etree import ElementTree


_CHANNELS = (1, 2, 3)
_MAX_RESPONSE_BYTES = 16 * 1024


class RodosError(OSError):
    pass


class RodosConnectionError(RodosError):
    pass


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RodosHttp:
    def __init__(self, base_url: str, username: str, password: str, *, timeout: float = 3.0):
        address = urlsplit(base_url)
        if (
            address.scheme not in ("http", "https")
            or not address.hostname
            or address.username is not None
            or address.query
            or address.fragment
        ):
            raise ValueError("Укажите HTTP-адрес RODOS без учётных данных, строки запроса и фрагмента")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Тайм-аут должен быть положительным конечным числом")

        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        credentials = f"{username}:{password}".encode("utf-8")
        self._authorization = "Basic " + base64.b64encode(credentials).decode("ascii")
        # Отправляем запрос прямо на RODOS по локальной сети.
        self._opener = build_opener(ProxyHandler({}), _NoRedirects())

    def _get(self, path: str, action: str, *, protected: bool = False) -> bytes:
        request = Request(self._base_url + path, headers={"Cache-Control": "no-cache"})
        if protected:
            request.add_unredirected_header("Authorization", self._authorization)

        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                body = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            exc.close()
            raise RodosError(f"RODOS не выполнил {action}. Код HTTP {exc.code}") from exc
        except OSError as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(cause, TimeoutError):
                raise RodosConnectionError(f"Истекло время ожидания RODOS при операции «{action}»") from exc
            raise RodosConnectionError(f"Ошибка связи с RODOS при операции «{action}»") from exc
        except HTTPException as exc:
            raise RodosError(f"Некорректный ответ RODOS при операции «{action}»") from exc

        if len(body) > _MAX_RESPONSE_BYTES:
            raise RodosError(f"Слишком большой ответ RODOS при операции «{action}»")
        return body

    def read_states(self) -> tuple[bool, bool, bool]:
        body = self._get("/pstat.xml", "чтение состояния реле")
        try:
            root = ElementTree.fromstring(body)
        except (ElementTree.ParseError, LookupError, ValueError) as exc:
            raise RodosError("RODOS вернул некорректный XML состояния реле") from exc

        states = []
        for channel in _CHANNELS:
            name = f"rl{channel - 1}string"
            fields = root.findall(name)
            if len(fields) != 1 or len(fields[0]):
                raise RodosError(f"Поле {name} в ответе RODOS должно содержать одно состояние реле")
            value = (fields[0].text or "").strip()
            if value not in ("0", "1"):
                raise RodosError(f"В поле {name} ответа RODOS ожидалось 0 или 1")
            states.append(value == "1")
        return states[0], states[1], states[2]

    def _send_relay(self, channel: int, on: bool) -> None:
        suffix = "n" if on else "f"
        body = self._get(
            f"/protect/rb{channel - 1}{suffix}.cgi", f"команду для реле {channel}", protected=True
        )
        if body.strip() != b"Success!":
            raise RodosError(f"RODOS не подтвердил приём команды для реле {channel}")

    def set_relay(self, channel: int, on: bool) -> tuple[bool, bool, bool]:
        if type(channel) is not int or channel not in _CHANNELS:
            raise ValueError("Номер реле должен быть целым числом от 1 до 3")
        if type(on) is not bool:
            raise ValueError("Состояние реле должно быть логическим значением")

        command_error = None
        try:
            self._send_relay(channel, on)
        except RodosError as exc:
            command_error = exc

        try:
            states = self.read_states()
        except RodosError:
            if command_error is not None:
                raise command_error
            raise
        # Подтверждённое состояние важнее ответа на саму команду.
        if states[channel - 1] == on:
            return states
        if command_error is not None:
            raise command_error
        raise RodosError(f"XML от RODOS не подтвердил заданное состояние реле {channel}")

    def all_off(self) -> tuple[bool, bool, bool]:
        errors = []
        for channel in _CHANNELS:
            try:
                self._send_relay(channel, False)
            except RodosConnectionError:
                # После обрыва полный OFF повторится при следующем опросе.
                raise
            except RodosError as exc:
                errors.append(exc)

        try:
            states = self.read_states()
        except RodosConnectionError:
            raise
        except RodosError as exc:
            errors.append(exc)
            details = ". ".join(str(error) for error in errors)
            raise RodosError(f"Не удалось подтвердить выключение всех реле. {details}") from exc

        details = [str(error) for error in errors]
        details.extend(f"реле {channel} осталось включено" for channel, on in zip(_CHANNELS, states) if on)
        if any(states):
            cause = errors[0] if errors else None
            raise RodosError(f"Выключение всех реле завершилось с ошибками. {'. '.join(details)}") from cause
        return states
