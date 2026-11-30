"""Flask app exposing the namespace teardown drill over HTTP."""

from __future__ import annotations

import os
from typing import Any

from flask import Flask, Response, jsonify, render_template, request

from .controlplane import DrillControlPlane, Rejection

DEFAULT_NAMESPACE = os.environ.get("DRILL_NAMESPACE", "drill-preview")


def create_app(controlplane: DrillControlPlane | None = None) -> Flask:
    app = Flask(__name__)
    plane = controlplane or DrillControlPlane(namespace=DEFAULT_NAMESPACE)
    app.extensions["drill"] = plane

    @app.get("/")
    def index() -> str:
        return render_template("index.html", namespace=plane.namespace_name)

    @app.get("/healthz")
    def healthz() -> Response:
        return jsonify({"status": "ok", "namespace": plane.namespace_name})

    @app.get("/api/state")
    def api_state() -> Response:
        return jsonify(plane.state())

    @app.get("/api/events")
    def api_events() -> Response:
        return jsonify({"events": plane.events()})

    @app.post("/api/teardown")
    def api_start_teardown() -> Response:
        return jsonify(plane.start_teardown())

    @app.post("/api/reset")
    def api_reset() -> Response:
        return jsonify(plane.reset())

    @app.post("/api/extension")
    def api_extension() -> Response:
        body = _json_body()
        online = body.get("online")
        if not isinstance(online, bool):
            raise Rejection(400, "BadRequest", "字段 online 必须为布尔值")
        return jsonify(plane.set_extension_online(online))

    @app.post("/api/jobs/list")
    def api_list_jobs() -> Response:
        body = _json_body()
        delay_ms = body.get("delay_ms", 0)
        if isinstance(delay_ms, bool) or not isinstance(delay_ms, int):
            raise Rejection(400, "BadRequest", "字段 delay_ms 必须为整数毫秒")
        return jsonify(plane.list_jobs(delay_ms=delay_ms))

    @app.post("/api/jobs/<job_name>/volume-cleanup")
    def api_volume_cleanup(job_name: str) -> Response:
        return jsonify(plane.report_volume_cleanup(job_name))

    @app.post("/api/namespace/delete")
    def api_delete_namespace() -> Response:
        return jsonify(plane.attempt_namespace_delete())

    @app.post("/api/resources")
    def api_create_resource() -> Response:
        body = _json_body()
        return jsonify(
            plane.create_resource(
                str(body.get("kind", "")),
                str(body.get("name", "")),
                image=body.get("image"),
                finalizer=bool(body.get("finalizer", False)),
            )
        )

    @app.errorhandler(Rejection)
    def handle_rejection(exc: Rejection) -> tuple[Response, int]:
        return jsonify(exc.to_dict()), exc.status

    return app


def _json_body() -> dict[str, Any]:
    if not request.data:
        return {}
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise Rejection(400, "BadRequest", "请求体必须为 JSON 对象")
    return body


app = create_app()


def main() -> None:
    app.run(
        host=os.environ.get("DRILL_HOST", "0.0.0.0"),
        port=int(os.environ.get("DRILL_PORT", "5000")),
        debug=False,
        threaded=True,
    )


if __name__ == "__main__":
    main()
