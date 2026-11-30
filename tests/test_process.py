"""The subprocess runner: streaming, deadlines and confirmed cancellation."""

import sys
import threading
import time

import pytest

from reclip.process import (
    Deadlines,
    ProcessCancelled,
    ProcessStopError,
    ProcessTimeout,
    run_streaming,
)

PY = sys.executable


def _python(code):
    return [PY, "-c", code]


def test_output_is_streamed_line_by_line():
    lines = []
    code = "import sys\nfor i in range(3): print('line', i)"
    assert run_streaming(_python(code), lines.append, label="test") == 0
    assert lines == ["line 0", "line 1", "line 2"]


def test_stderr_is_merged_into_the_stream():
    lines = []
    code = "import sys\nprint('out')\nprint('err', file=sys.stderr)"
    run_streaming(_python(code), lines.append, label="test")
    assert "out" in lines and "err" in lines


def test_exit_code_is_returned():
    assert run_streaming(_python("raise SystemExit(3)"), lambda _line: None, label="test") == 3


def test_missing_executable_raises_stop_error():
    with pytest.raises(ProcessStopError):
        run_streaming(["/nonexistent/binary-reclip"], lambda _line: None, label="test")


def test_cancellation_stops_a_running_child():
    event = threading.Event()
    started = time.monotonic()

    def cancel_soon():
        time.sleep(0.4)
        event.set()

    threading.Thread(target=cancel_soon, daemon=True).start()
    deadlines = Deadlines(prepare=60, idle=60, process=60, attempt=60)
    with pytest.raises(ProcessCancelled):
        run_streaming(
            _python("import time; time.sleep(30)"),
            lambda _line: None,
            deadlines=deadlines,
            cancel_event=event,
            label="test",
        )
    assert time.monotonic() - started < 15


def test_a_pre_set_cancel_event_never_starts_the_child():
    event = threading.Event()
    event.set()
    with pytest.raises(ProcessCancelled):
        run_streaming(_python("import time; time.sleep(5)"), lambda _line: None,
                      cancel_event=event, label="test")


def test_attempt_deadline_stops_a_silent_child():
    deadlines = Deadlines(prepare=0.5, idle=0.5, process=0.5, attempt=0.5)
    started = time.monotonic()
    with pytest.raises(ProcessTimeout) as caught:
        run_streaming(_python("import time; time.sleep(30)"), lambda _line: None,
                      deadlines=deadlines, label="test")
    assert caught.value.reason == "attempt_timeout"
    assert time.monotonic() - started < 15


def test_prepare_deadline_is_reported():
    deadlines = Deadlines(prepare=0.3, idle=60, process=60, attempt=60)
    with pytest.raises(ProcessTimeout) as caught:
        run_streaming(_python("import time; time.sleep(30)"), lambda _line: None,
                      deadlines=deadlines, label="test")
    assert caught.value.reason == "prepare_timeout"


def test_hung_merge_is_caught_by_the_process_deadline():
    deadlines = Deadlines(prepare=60, idle=60, process=0.3, attempt=60)
    deadlines.start_phase("processing")
    with pytest.raises(ProcessTimeout) as caught:
        run_streaming(_python("import time; time.sleep(30)"), lambda _line: None,
                      deadlines=deadlines, label="test")
    assert caught.value.reason == "process_timeout"


def test_large_output_does_not_deadlock():
    lines = []
    code = "import sys\nfor i in range(4000): print('x' * 200)"
    assert run_streaming(_python(code), lines.append, label="test") == 0
    assert len(lines) == 4000


def test_callback_failure_propagates_and_stops_the_child():
    def explode(_line):
        raise RuntimeError("callback blew up")

    with pytest.raises(RuntimeError):
        run_streaming(_python("import time\nprint('x')\ntime.sleep(30)"), explode, label="test")


class FakeClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_progress_restarts_the_idle_clock():
    clock = FakeClock()
    deadlines = Deadlines(idle=100, attempt=10000, clock=clock)
    deadlines.start_phase("downloading")
    deadlines.observe({"kind": "download", "data": {"status": "downloading",
                                                    "downloaded_bytes": 1}})
    clock.advance(90)
    assert deadlines.expired_reason() is None
    # Bytes keep arriving, so the idle budget keeps being renewed.
    deadlines.observe({"kind": "download", "data": {"status": "downloading",
                                                    "downloaded_bytes": 2}})
    clock.advance(90)
    assert deadlines.expired_reason() is None


def test_a_stalled_download_trips_the_idle_deadline():
    clock = FakeClock()
    deadlines = Deadlines(idle=100, attempt=10000, clock=clock)
    deadlines.start_phase("downloading")
    deadlines.observe({"kind": "download", "data": {"status": "downloading",
                                                    "downloaded_bytes": 1}})
    clock.advance(150)
    assert deadlines.expired_reason() == "idle_timeout"


def test_the_hard_ceiling_beats_phase_budgets():
    clock = FakeClock()
    deadlines = Deadlines(prepare=10000, idle=10000, process=10000, attempt=500, clock=clock)
    clock.advance(600)
    assert deadlines.expired_reason() == "attempt_timeout"


def test_finished_download_moves_to_the_processing_phase():
    deadlines = Deadlines()
    deadlines.observe({"kind": "download", "data": {"status": "finished"}})
    assert deadlines.phase == "processing"
