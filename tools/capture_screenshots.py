"""Save a screenshot of every viewer tab, and a GIF of the Board tab's modes.

For README and documentation images. Opens the real viewer on a solved
design, grabs each tab as a PNG, cycles the Board tab through its display
modes into ``board_modes.gif``, then closes.

    uv run python FYPA.py solve path\\to\\Board.PrjPcb board.pkl
    uv run python tools/capture_screenshots.py board.pkl out_dir

Only publish images of a design you are free to show.
"""
from __future__ import annotations

import argparse
import faulthandler
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("solution", type=Path, help="pickle from `FYPA.py solve`")
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--size", default="1600x900", help="window size, WxH")
    ap.add_argument("--frame-ms", type=int, default=1500,
                    help="time each mode is shown in the GIF")
    args = ap.parse_args()
    width, height = (int(v) for v in args.size.lower().split("x"))
    args.out_dir.mkdir(parents=True, exist_ok=True)

    # Never leave a window behind if something blocks (a modal dialog, say).
    faulthandler.dump_traceback_later(120, exit=True)

    from PIL import Image
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from fypa.cli import _load_solution_pickle
    from fypa.viewer.prefs import _apply_performance_prefs
    from fypa.viewer.theme import apply_app_theme, load_saved_theme_mode
    from fypa.viewer.window import PdnViewer

    app = QApplication(sys.argv[:1])
    apply_app_theme(app, load_saved_theme_mode())
    _apply_performance_prefs()
    solution, metadata = _load_solution_pickle(args.solution)
    win = PdnViewer(solution, metadata=metadata)
    win.resize(width, height)
    win.show()

    def settle(ms: int = 400) -> None:
        timer = QTimer()
        timer.setSingleShot(True)
        timer.start(ms)
        while timer.isActive():
            app.processEvents()

    def capture() -> None:
        try:
            tabs = win.tabs
            for i in range(tabs.count()):
                tabs.setCurrentIndex(i)
                settle()
                name = re.sub(r"[^a-z0-9]+", "_",
                              tabs.tabText(i).lower()).strip("_")
                path = args.out_dir / f"tab_{i:02d}_{name}.png"
                win.grab().save(str(path))
                print(f"wrote {path}")

            tabs.setCurrentIndex(0)
            combo = win.mode_combo
            frames = []
            for i in range(combo.count()):
                combo.setCurrentIndex(i)
                settle(800)
                frame = args.out_dir / f"_mode_{i}.png"
                win.grab().save(str(frame))
                frames.append(Image.open(frame).convert("P",
                                                        palette=Image.Palette.ADAPTIVE))
            if frames:
                gif = args.out_dir / "board_modes.gif"
                frames[0].save(gif, save_all=True, append_images=frames[1:],
                               duration=args.frame_ms, loop=0)
                print(f"wrote {gif}")
            for i in range(combo.count()):
                (args.out_dir / f"_mode_{i}.png").unlink(missing_ok=True)
        finally:
            app.quit()

    QTimer.singleShot(3000, capture)
    app.exec()
    return 0


if __name__ == "__main__":
    sys.exit(main())
