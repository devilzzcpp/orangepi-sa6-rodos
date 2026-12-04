from pathlib import Path
from secrets import compare_digest, token_urlsafe

from flask import Flask, abort, redirect, render_template, request, send_from_directory, url_for

from .rodos import RodosError
from .sa6 import SA6Error
from .service import Busy


def spectrum_chart(points, levels=None, *, width=700):
    if len(points) < 2:
        return None

    start, stop = points[0][0], points[-1][0]
    if levels is None:
        levels = [level for _, level in points]
    low = min(levels)
    high = max(low + 1, max(levels))
    left, right, top, bottom = 65, width - 20, 15, 220

    def x(hz):
        return left + (hz - start) / max(1, stop - start) * (right - left)

    def y(db):
        return bottom - (db - low) / (high - low) * (bottom - top)

    return {
        "width": width,
        "right": right,
        "trace": " ".join(f"{x(hz):.1f},{y(db):.1f}" for hz, db in points),
        "horizontal": [(y(db), f"{db:.0f} дБм") for db in (low, (low + high) / 2, high)],
        "vertical": [(x(hz), f"{hz / 1e6:.2f} МГц") for hz in (start, (start + stop) / 2, stop)],
    }


def create_app(service):
    app = Flask(__name__, static_folder=None, template_folder=".")
    form_token = token_urlsafe(24)
    views = {"overview": "Обзор 100–2000 МГц", "all": "Все три канала", "1": "Канал 1", "2": "Канал 2", "3": "Канал 3"}

    @app.after_request
    def prevent_cached_status(response):
        if request.path == "/":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/style.css")
    def stylesheet():
        return send_from_directory(Path(__file__).resolve().parent, "style.css")

    @app.get("/refresh.js")
    def refresh_script():
        return send_from_directory(Path(__file__).resolve().parent, "refresh.js")

    @app.get("/")
    def index():
        view = request.args.get("view", "overview")
        if view not in views:
            view = "overview"
        status = service.status()
        data, channel_charts = {}, []
        if view == "overview":
            data = service.overview or {}
        else:
            spectra = service.spectrum()
            if view == "all":
                # Для всех окон используем один диапазон уровней, чтобы пики можно было сравнить.
                levels = [level for spectrum in spectra.values() for _, level in spectrum["points"]]
                for channel in status["channels"]:
                    spectrum = spectra.get(channel["relay"], {})
                    channel_charts.append({
                        "nominal_mhz": channel["nominal_mhz"], "time": spectrum.get("time"),
                        "chart": spectrum_chart(spectrum.get("points", []), levels, width=425),
                        "stale": (channel["measurement"] or {}).get("status") == "error",
                    })
            else:
                data = spectra.get(int(view), {})
        return render_template(
            "index.html", status=status, views=views, view=view, token=form_token,
            chart=spectrum_chart(data.get("points", [])), events=service.storage.events(50),
            spectrum_time=data.get("time"), spectrum_stale=view != "overview" and bool(status["sa6"]["error"]),
            channel_charts=channel_charts,
            error=request.args.get("error", ""),
        )

    @app.post("/command")
    def command():
        if not compare_digest(request.form.get("token", "").encode(), form_token.encode()):
            abort(403)
        view = request.form.get("view", "overview")
        selected = request.form.get("command", "")
        try:
            if selected in ("calibrate", "cancel", "reset"):
                handlers = {
                    "calibrate": service.start_calibration,
                    "cancel": service.cancel_calibration,
                    "reset": service.reset_preset,
                }
                handlers[selected]()
            else:
                action, _, target = selected.partition("-")
                if action not in ("on", "off") or target not in ("1", "2", "3", "all"):
                    raise ValueError("Неизвестная команда")
                service.command(target if target == "all" else int(target), action == "on")
        except (Busy, RodosError, SA6Error, ValueError) as exc:
            return redirect(url_for("index", view=view, error=str(exc)), code=303)
        return redirect(url_for("index", view=view), code=303)

    return app
