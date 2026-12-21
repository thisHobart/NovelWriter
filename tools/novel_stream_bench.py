"""离线回放固定节奏的输出，测量 Qt 讨论气泡更新开销。"""
import argparse
import json
import os
import time
from math import ceil
from statistics import median
from threading import Event, Thread

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from core.generation.novel import Conversation, DiscussionTurn, Message
from core.gui import theme
from core.gui.pages.novel.revision_panel import RevisionPanel


def _paint() -> None:
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def _p95(values: list[float]) -> float:
    return sorted(values)[ceil(len(values) * 0.95) - 1]


def _run(pairs: int, chunks: int, interval: int, spacing: int, timed: bool = False) -> dict:
    panel = RevisionPanel()
    panel.resize(380, 760)
    session = Conversation(draft="铜牌藏在哪里？")
    for i in range(pairs):
        session.messages.extend((Message("user", f"第 {i + 1} 章的线索呢？"),
                                 Message("assistant", "渡口边的**旧钟**响了。\n\n她回头看了一眼。")))
    panel.set_sessions([session])
    panel.show()
    panel.begin_pending(session.draft, DiscussionTurn(2 * pairs, "world", None, ""))
    _paint()
    text = ("清晨，**渡口**传来一声钟响。🍃\n\n" * chunks)[:chunks]
    run = _timed if timed else _replay
    result = run(panel, text, interval, spacing)
    panel.close()
    panel.deleteLater()
    _paint()
    return result


def _replay(panel: RevisionPanel, text: str, interval: int, spacing: int) -> dict:
    """按理想时钟分组，计时包括控件更新、事件处理与回收。"""
    times, delays = [], []
    sent = 0
    transferred = 0
    for i in range(len(text)):
        if i and (i * spacing) % interval and i != len(text) - 1:
            continue
        start = time.perf_counter()
        if hasattr(panel, "append_pending_text"):
            panel.append_pending_text(text[sent:i + 1])
            transferred += i + 1 - sent
        else:  # 可将本文件复制到 47bbfd5，复跑累计全文版本。
            panel.update_pending_text(text[:i + 1])
            transferred += i + 1
        _paint()
        times.append((time.perf_counter() - start) * 1000)
        delays.extend((i - j) * spacing for j in range(sent, i + 1))
        sent = i + 1
    return dict(interval_ms=interval, updates=len(times), characters=transferred,
                first_ms=times[0], total_ms=sum(times),
                p95_ms=_p95(times), max_delay_ms=max(delays))


def _timed(panel: RevisionPanel, text: str, interval: int, spacing: int) -> dict:
    """在工作线程按节奏发送，记录每个字符从入队到写入 Qt 文档的实际延迟。"""
    from core.common.cancellation import CancelToken
    from core.generation.streaming import StreamEvent
    from core.gui.pages.novel.stream import StreamRelay

    arrivals, delays, updates = [], [], []
    loop = QEventLoop()
    stop = Event()

    def display(event: StreamEvent) -> None:
        if event.kind == "stream_completed":
            loop.quit()
        elif event.kind == "text_delta":
            panel.append_pending_text(event.text)
            now = time.perf_counter()
            start = len(delays)
            delays.extend(1000 * (now - t) for t in arrivals[start:start + len(event.text)])
            updates.append(event.text)

    relay = StreamRelay(panel, CancelToken(), display, interval_ms=interval)

    def produce() -> None:
        start = time.perf_counter()
        for i, char in enumerate(text):
            if stop.wait(max(0, start + spacing * i / 1000 - time.perf_counter())):
                return
            arrivals.append(time.perf_counter())
            relay.push(StreamEvent("text_delta", text=char))
        relay.push(StreamEvent("stream_completed"))

    worker = Thread(target=produce)
    QTimer.singleShot(spacing * len(text) + 10000, loop, loop.quit)
    worker.start()
    loop.exec()
    stop.set()
    worker.join()
    relay.close()
    if "".join(updates) != text or len(delays) != len(text):
        raise RuntimeError("回放未完成或输出不一致")
    return dict(interval_ms=interval, updates=len(updates), characters=len(delays),
                first_delay_ms=delays[0], p95_delay_ms=_p95(delays), max_delay_ms=max(delays))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=12)
    parser.add_argument("--chunks", type=int, default=121)
    parser.add_argument("--spacing", type=int, default=5)
    parser.add_argument("--intervals", type=int, nargs="+", default=[5, 30, 50, 80])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--timed", action="store_true", help="使用实际工作线程和 Qt 定时器测量延迟")
    args = parser.parse_args()
    if (args.pairs < 0 or min(args.chunks, args.repeat, args.spacing, *args.intervals) <= 0
            or any(n % args.spacing for n in args.intervals)):
        parser.error("次数和间隔须为正数，刷新间隔须为分片间隔的整数倍。")
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(theme.build_qss())
    app.setQuitOnLastWindowClosed(False)
    _run(1, 3, 1, 1)
    print(json.dumps(vars(args)))
    for interval in args.intervals:
        trials = [_run(args.pairs, args.chunks, interval, args.spacing, args.timed)
                  for _ in range(args.repeat)]
        print(json.dumps({k: round(median(t[k] for t in trials), 3) for k in trials[0]}),
              flush=True)


if __name__ == "__main__":
    main()
