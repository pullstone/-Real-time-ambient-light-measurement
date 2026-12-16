"""실행 옵션 처리와 프로그램 시작."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import traceback

from . import APP_NAME, __version__


def _ensure_std_streams() -> None:
    """창 모드 exe에서는 stdout/stderr가 없다. print가 죽지 않게 막아 둔다."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="luxmon",
        description=f"{APP_NAME} — Lutron LX-1148SD 조도계의 RS232 출력을 실시간으로 표시하고 CSV로 저장합니다.",
    )
    parser.add_argument("--simulate", action="store_true",
                        help="장비 없이 가상 조도 프레임과 가상 GPS 경로로 실행합니다.")
    parser.add_argument("--sim-interval", type=float, default=1.0, metavar="초",
                        help="시뮬레이터의 프레임 간격 (기본 1.0초)")
    parser.add_argument("--sim-noise", action="store_true",
                        help="시뮬레이터에 잡음 바이트, 깨진 프레임, 모르는 단위 코드를 섞습니다.")
    parser.add_argument("--sim-no-gps", action="store_true",
                        help="시뮬레이터에서 가상 GPS 경로를 만들지 않습니다 (조도계만 쓰는 경우).")
    parser.add_argument("--config", metavar="파일",
                        help="설정을 저장할 INI 파일 경로 (기본: 사용자 프로필)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def install_exception_hooks(window) -> None:
    """처리되지 않은 예외가 나도 프로그램을 끝내지 않고 로그 창에 표시한다."""

    def report(exc_type, exc, tb, where: str = "") -> None:
        text = "".join(traceback.format_exception(exc_type, exc, tb)).rstrip()
        try:
            print(text, file=sys.stderr)
        except Exception:
            pass
        try:
            window.log(f"예기치 않은 오류{where} (프로그램은 계속 실행됩니다)\n{text}", "error")
        except Exception:
            pass

    def excepthook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        report(exc_type, exc, tb)

    def thread_hook(args) -> None:
        if issubclass(args.exc_type, SystemExit):
            return
        name = args.thread.name if args.thread else "?"
        report(args.exc_type, args.exc_value, args.exc_traceback, f" [스레드 {name}]")

    sys.excepthook = excepthook
    threading.excepthook = thread_hook


def create_application(argv: list[str] | None = None):
    """QApplication을 만들고 글꼴과 색 구성을 정한다."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFont, QFontDatabase
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(argv or sys.argv[:1])
    app.setApplicationName("LX1148SD-Monitor")
    app.setStyle("Fusion")
    try:  # 그래프 색을 밝은 화면에 맞췄으므로 Windows 다크 모드를 따라가지 않는다.
        app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    except Exception:
        pass
    if "Malgun Gothic" in QFontDatabase.families():
        app.setFont(QFont("Malgun Gothic", 10))
    return app


def main(argv: list[str] | None = None) -> int:
    _ensure_std_streams()
    args = build_parser().parse_args(argv)

    from .settings import AppSettings
    from .ui.main_window import MainWindow

    app = create_application()
    window = MainWindow(
        AppSettings(args.config),
        simulate=args.simulate,
        sim_interval=args.sim_interval,
        sim_noise=args.sim_noise,
        simulate_gps=args.simulate and not args.sim_no_gps,
    )
    install_exception_hooks(window)
    window.show()
    return app.exec()
