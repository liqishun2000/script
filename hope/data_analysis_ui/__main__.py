"""python -m hope.data_analysis_ui [--port 8765] [--no-browser]."""

import argparse
import logging
import threading
import webbrowser


def main(argv=None):
    parser = argparse.ArgumentParser(description="Hope 本地数据分析界面（仅限本机）。")
    parser.add_argument("--port", type=int, default=8765, help="本机端口，默认 8765")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("端口必须为 1024 到 65535。")
    try:
        from waitress import create_server
        from .app import create_app
    except ImportError:
        print("缺少依赖。请先执行：python -m pip install -r hope/data_analysis_ui/requirements.txt")
        return 2
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    app = create_app()
    try:
        server = create_server(app, host="127.0.0.1", port=args.port, threads=4)
    except OSError:
        print(f"无法使用端口 {args.port}。可执行 python -m hope.data_analysis_ui --port {args.port+1}")
        app.extensions["hope_service"].close()
        return 2
    url = f"http://127.0.0.1:{args.port}"
    print(f"Hope 数据分析  {url}", flush=True)
    print("仅本机可访问。账号使用 hope/data_analysis/config_local.py。", flush=True)
    print("关闭网页不会停止服务；在此窗口按 Ctrl+C 退出。查询数据和会话不写入磁盘。", flush=True)
    if not args.no_browser:
        opener = threading.Timer(0.5, lambda: webbrowser.open(url))
        opener.daemon = True
        opener.start()
    try:
        server.run()
    except KeyboardInterrupt:
        print("\n正在关闭本地服务…", flush=True)
    finally:
        server.close()
        app.extensions["hope_service"].close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
