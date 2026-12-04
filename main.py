import json
import logging
import os
import signal
import sys
from pathlib import Path

from waitress import serve

from app.rodos import RodosHttp
from app.sa6 import SA6
from app.service import Service
from app.storage import Storage
from app.web import create_app


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if os.environ.get("ORANGE_SA6_RODOS_SIM") == "1":
            from app.sim import SimRodos, SimSA6

            rodos = SimRodos()
            sa6 = SimSA6(rodos, delay=0.01)
            storage = Storage(os.environ.get("ORANGE_SA6_RODOS_DATA", "./orange-sa6-rodos-data"))
            host, port = "127.0.0.1", int(os.environ.get("ORANGE_SA6_RODOS_PORT", "8080"))
        else:
            config_path = Path(os.environ.get("RF_MONITOR_CONFIG", "/etc/orange-sa6-rodos/config.json"))
            config = json.loads(config_path.read_text(encoding="utf-8-sig"))
            rodos = RodosHttp(**config["rodos"])
            if not isinstance(config["sa6_port"], str) or not config["sa6_port"]:
                raise ValueError("Укажите порт SA6")
            sa6 = SA6(config["sa6_port"])
            storage = Storage(config["data_dir"])
            host, port = config.get("web_host", "0.0.0.0"), int(config.get("web_port", 8080))
        if not 1 <= port <= 65535:
            raise ValueError("Номер веб-порта должен быть от 1 до 65535")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        logging.error("Не удалось загрузить настройки. %s", exc)
        return 1

    service = Service(rodos, sa6, storage)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    service.start()
    try:
        logging.info("Веб-интерфейс слушает порт %s", port)
        serve(create_app(service), host=host, port=port)
    except KeyboardInterrupt:
        pass
    finally:
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
