"""Loopback-only web endpoints. Platform credentials never reach the browser."""

import secrets
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, render_template, request
from werkzeug.exceptions import BadRequest, HTTPException

from .contracts import InputError
from .service import BusyError, DataService, public_error


def create_app(service=None):
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=32768, JSON_SORT_KEYS=False, UI_TOKEN=secrets.token_urlsafe(32))
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    app.extensions["hope_service"] = service or DataService()

    @app.before_request
    def local_requests_only():
        if request.remote_addr not in ("127.0.0.1", "::1", None):
            return jsonify(error={"code": "LOCAL_ONLY", "message": "仅允许本机访问。"}), 403
        if urlsplit(request.host_url).hostname not in ("127.0.0.1", "localhost", "::1"):
            return jsonify(error={"code": "LOCAL_ONLY", "message": "请使用本机地址打开。"}), 403
        if request.path.startswith("/api/"):
            if not secrets.compare_digest(request.headers.get("X-Hope-Token", ""), app.config["UI_TOKEN"]):
                return jsonify(error={"code": "INVALID_TOKEN", "message": "页面连接已失效，请刷新本地页面。"}), 403
            origin = request.headers.get("Origin")
            if origin and origin != request.host_url.rstrip("/"):
                return jsonify(error={"code": "INVALID_ORIGIN", "message": "请从本地界面操作。"}), 403

    @app.after_request
    def response_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    def body():
        value = request.get_json()
        if not isinstance(value, dict):
            raise InputError("请求内容必须是 JSON 对象。")
        return value

    @app.get("/")
    def index():
        return render_template("index.html", api_token=app.config["UI_TOKEN"])

    @app.get("/api/status")
    def status():
        return jsonify(app.extensions["hope_service"].state())

    @app.get("/api/meta")
    def metadata():
        return jsonify(app.extensions["hope_service"].public_metadata())

    @app.post("/api/connect")
    def connect():
        return jsonify(app.extensions["hope_service"].submit("connect")), 202

    @app.post("/api/options")
    def options():
        return jsonify(app.extensions["hope_service"].submit("options", body())), 202

    @app.post("/api/queries")
    def query():
        return jsonify(app.extensions["hope_service"].submit("query", body())), 202

    @app.get("/api/jobs/<job_id>")
    def job(job_id):
        return jsonify(app.extensions["hope_service"].job(job_id))

    @app.get("/api/jobs/<job_id>/rows")
    def rows(job_id):
        try:
            page, size = int(request.args.get("page", 1)), int(request.args.get("size", 50))
        except ValueError:
            raise InputError("分页参数必须是整数。") from None
        if page < 1 or size not in (10, 25, 50, 100, 200):
            raise InputError("分页参数超出可用范围。")
        search = request.args.get("search", "")
        sort = request.args.get("sort")
        if len(search) > 512 or (sort and len(sort) > 80):
            raise InputError("搜索或排序字段过长。")
        return jsonify(app.extensions["hope_service"].page(job_id, page, size, search, sort, request.args.get("desc") == "1", request.args.get("row_view", "online")))

    @app.post("/api/jobs/<job_id>/export")
    def export(job_id):
        value = body()
        data, mime, filename = app.extensions["hope_service"].export(job_id, value.get("format"), value.get("row_view", "online"))
        return Response(data, content_type=mime, headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.errorhandler(InputError)
    def invalid_query(exc):
        return jsonify(error=public_error(exc)), 400

    @app.errorhandler(BusyError)
    def busy(exc):
        return jsonify(error={"code": "BUSY", "message": str(exc)}), 409

    @app.errorhandler(KeyError)
    def missing_result(exc):
        return jsonify(error={"code": "RESULT_EXPIRED", "message": "结果已从内存释放或服务已经重启，请重新查询。"}), 404

    @app.errorhandler(HTTPException)
    def http_error(exc):
        message = "请求不是有效的 JSON。" if isinstance(exc, BadRequest) else "请求无效或地址不存在。"
        return jsonify(error={"code": "INVALID_REQUEST", "message": message}), exc.code

    return app
