"""Web UI for sampling the distance sensor and analysing reps.

Run ``webapp.py`` and open the printed address in a browser. The page has a
single toggle button that starts and stops the sampler. While sampling, the
page shows the elapsed time and sample count; after stopping it adds that
run's latched load and up speeds as a new column in the Sets table. The full
rep table, raw samples, and down-phase columns are opt-in with
``-r/--reps-too``, ``-s/--samples``, and ``--down-data-too``. The New Block
button writes the accumulated sets to a timestamped CSV file in ``log/``,
named after the chosen exercise, plus a ``_long`` CSV with every raw sensor
reading and its time; both include each set's load. Then it clears them. On
Ctrl-C, accumulated data is saved as ``Unnamed``.

The sampler itself is the background process provided by ``sampler.py``. The
server keeps one sampler at a time in memory; it is not a multi-client or
production deployment. By default it binds to all interfaces (``0.0.0.0``),
so the page can be opened from other machines on the network; pass
``--host 127.0.0.1`` to restrict it to the local machine.

Third-party package: Flask. The sensor dependency is the VL53L1X on a
Raspberry Pi (see ``sensors/``); use ``--platform pc`` for the dummy
sensor when testing without hardware.
"""

import argparse
import csv
import dataclasses
import logging
import math
import multiprocessing
import signal
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, render_template, request

import analysis
import sampler

WEBAPP_LOG_PATH = Path(__file__).resolve().with_suffix(".log")
BLOCK_LOG_DIR = Path(__file__).resolve().parent / "log"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 5000
# Shortest lift counted in the web UI's rep/sets statistics; shorter ones are
# rejected by the analysis. Both defaults can be overridden on the command line.
MIN_VALID_LIFT_MM = 150.0
DEFAULT_MIN_REP_DURATION_S = 0.2
EXERCISES = ("BSS", "Seated Press", "Pendlay", "St_Squat", "Bench press", "Deadlift")

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


@dataclasses.dataclass
class SetRecord:
    """One completed set: its latched load and rep up speeds."""

    load_kg: float | None
    up_speeds: list[float]


def parse_load(value) -> float | None:
    """Parse a load in kilograms from JSON or form input.

    A missing or blank value means no load was entered and returns ``None``.
    A single comma is accepted as the decimal separator.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("load must be a number")
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        if "," in text and "." in text:
            raise ValueError("load must be a number")
        try:
            number = float(text.replace(",", "."))
        except ValueError:
            raise ValueError("load must be a number") from None
    if not math.isfinite(number):
        raise ValueError("load must be a finite number")
    if number < 0:
        raise ValueError("load must not be negative")
    return number


def format_load(load_kg: float | None) -> str:
    """Format a load for the block CSV files; blank when it is missing."""
    return "" if load_kg is None else f"{load_kg:.2f}"


class SamplerManager:
    """Own the single background sampler and its collected samples.

    All public methods take the lock, so the Flask request threads and the
    status polling cannot race each other. The sampler runs with an unlimited
    duration and is stopped explicitly through the web UI.
    """

    def __init__(
        self,
        *,
        platform: str,
        i2c_bus: int,
        i2c_address: int,
        debug: bool,
        log_path: Path = WEBAPP_LOG_PATH,
        block_log_dir: Path = BLOCK_LOG_DIR,
        min_rep_mm: float = MIN_VALID_LIFT_MM,
        min_rep_duration_s: float = DEFAULT_MIN_REP_DURATION_S,
    ) -> None:
        self._platform = platform
        self._i2c_bus = i2c_bus
        self._i2c_address = i2c_address
        self._debug = debug
        self._log_path = log_path
        self._block_log_dir = block_log_dir
        self._min_rep_m = min_rep_mm / 1000.0
        self._min_rep_duration_s = min_rep_duration_s

        self._lock = threading.Lock()
        self._process = None

        self._sample_queue = None
        self._stop_event = None
        self._samples: list[tuple[float, float]] = []
        self._error: str | None = None
        self._started_at: float | None = None
        self._elapsed_s = 0.0
        self._running = False
        self._result: dict | None = None
        self._sets: list[SetRecord] = []
        self._last_set_load_pending = False
        self._block_samples: list[tuple[int, float, float]] = []

    def start(self) -> dict:
        """Start sampling; return the current status."""
        with self._lock:
            if self._running:
                raise RuntimeError("sampling is already running")

            context = multiprocessing.get_context("spawn")
            sample_queue = context.Queue()
            stop_event = context.Event()
            process = context.Process(
                target=sampler.sample_worker,
                args=(
                    float("inf"),
                    self._i2c_bus,
                    self._i2c_address,
                    stop_event,
                    sample_queue,
                    self._debug,
                    self._platform,
                    self._log_path,
                ),
                name="vl53l1x-sampler",
            )

            self._samples = []
            self._error = None
            self._result = None
            self._last_set_load_pending = False
            self._elapsed_s = 0.0
            self._sample_queue = sample_queue
            self._stop_event = stop_event
            self._process = process

            try:
                process.start()
            except Exception as exc:  # noqa: BLE001 - report start failures
                logger.exception("failed to start sampler")
                self._error = str(exc)
                self._process = None
                self._sample_queue = None
                self._stop_event = None
                return self._status_locked()

            self._started_at = time.monotonic()
            self._running = True
            logger.debug("sampler started")
            return self._status_locked()

    def status(self) -> dict:
        """Drain queued samples and report the sampler state."""
        with self._lock:
            if self._running:
                self._drain_locked()
                if self._process is not None and not self._process.is_alive():
                    # The worker stopped on its own, normally because the
                    # sensor failed. Finalise so the results are available;
                    # the load is attached when the client's stop arrives.
                    logger.debug("sampler exited without a stop request")
                    self._finalize_locked(load_pending=True)
            return self._status_locked()

    def stop(self, load_kg: float | None = None) -> dict:
        """Stop sampling if needed and return samples, reps, and any error.

        `load_kg` is the value entered in the web UI when Stop was pressed; it
        is latched with this set. Calling this when nothing is running is
        harmless and returns the last result again.
        """
        with self._lock:
            if self._running or self._process is not None:
                self._finalize_locked(load_kg)
            elif (
                self._result is not None
                and self._last_set_load_pending
                and self._sets
            ):
                # The worker stopped by itself and status() finalised the set
                # before the client's stop request arrived with the load.
                self._sets[-1].load_kg = load_kg
                self._last_set_load_pending = False
                self._result["sets"] = self._sets_copy()
            if self._result is not None:
                return self._result
            return {
                "samples": [],
                "reps": [],
                "sets": self._sets_copy(),
                "error": self._error,
            }

    def save_interrupted(self) -> tuple[Path, Path] | None:
        """Stop any active sampler and save collected data as ``Unnamed``."""
        with self._lock:
            if self._running or self._process is not None:
                self._finalize_locked()
            if not self._sets:
                logger.info("Ctrl-C received with no collected data to save")
                return None
            paths = self._write_block_locked("Unnamed")
            logger.info("saved interrupted data to %s and %s", *paths)
            self._sets = []
            self._last_set_load_pending = False
            self._block_samples = []
            self._samples = []
            self._result = None
            self._error = None
            self._elapsed_s = 0.0
            return paths

    def new_block(self, exercise: str) -> dict:
        """Write both block reports and clear the collected data.

        The files are named after the local time in ISO 8601 form and the
        chosen exercise, and placed in the block log directory. One holds the
        load and up speeds per set/rep; the ``_long`` one holds every raw
        reading with its time and set load. Starting a new block discards the
        in-memory data, so the next Start/Stop run begins a fresh block.
        """
        with self._lock:
            if exercise not in EXERCISES:
                raise ValueError("choose an exercise before saving a block")
            if self._running:
                raise RuntimeError("stop sampling before starting a new block")
            if not self._sets:
                raise RuntimeError("there is no collected data to save")

            path, long_path = self._write_block_locked(exercise)
            self._sets = []
            self._last_set_load_pending = False
            self._block_samples = []
            self._samples = []
            self._result = None
            self._error = None
            self._elapsed_s = 0.0
            logger.debug(
                "saved %s block to %s and %s", exercise, path, long_path
            )
            return {
                "file": str(path),
                "long_file": str(long_path),
                "exercise": exercise,
                "sets": self._sets_copy(),
            }

    def _write_block_locked(self, exercise: str) -> tuple[Path, Path]:
        """Write the summary and long CSV reports, returning both paths."""
        path, long_path = self._block_paths(exercise)

        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["set", "load_kg", "rep", "up_speed_m_s"])
            for set_number, record in enumerate(self._sets, start=1):
                load = format_load(record.load_kg)
                for rep_number, speed in enumerate(record.up_speeds, start=1):
                    writer.writerow([set_number, load, rep_number, f"{speed:.6f}"])

        with long_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["set", "load_kg", "time_s", "distance_m"])
            for set_number, t, distance in self._block_samples:
                record = None
                if 1 <= set_number <= len(self._sets):
                    record = self._sets[set_number - 1]
                load = format_load(record.load_kg) if record else ""
                writer.writerow(
                    [set_number, load, f"{t:.4f}", f"{distance:.6f}"]
                )
        return path, long_path

    def _block_paths(self, exercise: str) -> tuple[Path, Path]:
        """Pick a free pair of summary/long filenames for this block."""
        self._block_log_dir.mkdir(parents=True, exist_ok=True)

        # Colons are not valid in Windows filenames, so use dashes in the
        # time part while keeping the ISO 8601 ordering.
        stamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H-%M-%S")
        exercise_slug = exercise.replace(" ", "_")
        base = f"{stamp}_{exercise_slug}"
        path = self._block_log_dir / f"{base}_Block_data.csv"
        long_path = self._block_log_dir / f"{base}_Block_data_long.csv"

        suffix = 1
        while path.exists() or long_path.exists():
            base = f"{stamp}-{suffix}_{exercise_slug}"
            path = self._block_log_dir / f"{base}_Block_data.csv"
            long_path = self._block_log_dir / f"{base}_Block_data_long.csv"
            suffix += 1
        return path, long_path

    def _sets_copy(self) -> list[dict]:
        """Return the completed sets, safe to serialise outside the lock."""
        return [
            {
                "load_kg": record.load_kg,
                "up_speeds": list(record.up_speeds),
            }
            for record in self._sets
        ]

    def _status_locked(self) -> dict:
        if self._running and self._started_at is not None:
            self._elapsed_s = time.monotonic() - self._started_at
        return {
            "running": self._running,
            "sample_count": len(self._samples),
            "elapsed_s": round(self._elapsed_s, 2),
            "error": self._error,
            "has_result": self._result is not None,
            "sets": self._sets_copy(),
        }

    def _drain_locked(self) -> None:
        if self._sample_queue is None:
            return
        error = sampler.drain_queue(self._sample_queue, self._samples)
        if error is not None:
            self._error = error

    def _finalize_locked(
        self,
        load_kg: float | None = None,
        *,
        load_pending: bool = False,
    ) -> None:
        """Stop the worker, collect the rest, and analyse the samples.

        `load_kg` is latched with the new set. When `load_pending` is true the
        set was finalised before a stop request delivered its load, so a later
        `stop` may fill it in.
        """
        process = self._process
        if process is None:
            return

        self._drain_locked()
        self._stop_event.set()
        process.join(timeout=5.0)
        if process.is_alive():
            logger.warning("sampler did not stop in time; terminating it")
            process.terminate()
            process.join(timeout=1.0)
        self._drain_locked()

        if process.exitcode not in (0, None) and self._error is None:
            self._error = f"sampler process exited with code {process.exitcode}"

        if self._started_at is not None:
            self._elapsed_s = time.monotonic() - self._started_at

        reps = analysis.analyze_reps(
            self._samples,
            smooth_window=analysis.DEFAULT_SMOOTH_WINDOW,
            turn_threshold_m=analysis.DEFAULT_TURN_THRESHOLD_MM / 1000.0,
            min_rep_m=self._min_rep_m,
            min_rep_duration_s=self._min_rep_duration_s,
        )

        # Each Start/Stop cycle is one set; keep its load, up speeds, and all
        # of its raw readings for the two block reports.
        set_number = len(self._sets) + 1
        self._block_samples.extend(
            (set_number, t, distance) for t, distance in self._samples
        )
        self._sets.append(
            SetRecord(
                load_kg=load_kg,
                up_speeds=[rep.up_speed_m_s for rep in reps],
            )
        )
        self._last_set_load_pending = load_pending

        self._result = {
            "samples": [[t, distance] for t, distance in self._samples],
            "reps": [dataclasses.asdict(rep) for rep in reps],
            "sets": self._sets_copy(),
            "error": self._error,
        }
        self._running = False
        self._process = None
        self._sample_queue = None
        self._stop_event = None
        logger.debug(
            "sampler stopped with %d samples, %d reps, %d sets",
            len(self._samples),
            len(reps),
            len(self._sets),
        )


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the web server."""
    parser = argparse.ArgumentParser(
        description=(
            "Serve a web page that starts and stops distance sampling and "
            "shows each set's up speeds. Use -r/--reps-too to also show the "
            "full rep table, -s/--samples to also show the raw samples, and "
            "--down-data-too to include the down-phase columns. "
            "--min-rep-mm and --min-rep-duration control which lifts count "
            "as reps."
        ),
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help=f"write DEBUG-level logs to {WEBAPP_LOG_PATH.name} next to this script",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=(
            "address to bind; 0.0.0.0 accepts connections from other "
            f"machines (default: {DEFAULT_HOST})"
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"port to bind (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "-s",
        "--samples",
        action="store_true",
        help=(
            "show the raw samples table; samples are always collected for "
            "the rep analysis"
        ),
    )
    parser.add_argument(
        "-r",
        "--reps-too",
        action="store_true",
        help="show the full per-rep table in addition to the sets",
    )
    parser.add_argument(
        "--down-data-too",
        action="store_true",
        help="include the down-phase columns in the rep table (-r only)",
    )
    parser.add_argument(
        "--min-rep-mm",
        type=float,
        default=MIN_VALID_LIFT_MM,
        metavar="MM",
        help=(
            "smallest up-phase counted as a rep, and smallest down-phase "
            f"reported, in millimetres (default: {MIN_VALID_LIFT_MM:g})"
        ),
    )
    parser.add_argument(
        "--min-rep-duration",
        type=float,
        default=DEFAULT_MIN_REP_DURATION_S,
        metavar="SECONDS",
        help=(
            "shortest up-phase of a rep, in seconds "
            f"(default: {DEFAULT_MIN_REP_DURATION_S:g})"
        ),
    )
    parser.add_argument(
        "--platform",
        choices=("rpi", "pc"),
        default="rpi",
        help=(
            "sensor backend: 'rpi' for the VL53L1X, 'pc' for the dummy "
            "sensor (default: rpi)"
        ),
    )
    parser.add_argument(
        "--i2c-bus",
        type=int,
        default=1,
        metavar="BUS",
        help="I2C bus number (default: 1)",
    )
    parser.add_argument(
        "--i2c-address",
        type=lambda value: int(value, 0),
        default=0x29,
        metavar="ADDR",
        help="I2C address, decimal or 0x-prefixed (default: 0x29)",
    )
    return parser


def create_app(
    manager: SamplerManager,
    *,
    show_reps: bool = False,
    show_samples: bool = False,
    show_down_data: bool = False,
) -> Flask:
    """Create the Flask application backed by `manager`."""
    app = Flask(__name__)

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            exercises=EXERCISES,
            show_reps=show_reps,
            show_samples=show_samples,
            show_down_data=show_down_data,
        )

    @app.post("/api/start")
    def start():
        try:
            status = manager.start()
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify(status)

    @app.post("/api/stop")
    def stop():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = {}
        try:
            load_kg = parse_load(payload.get("load"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(manager.stop(load_kg))

    @app.get("/api/status")
    def status():
        return jsonify(manager.status())

    @app.post("/api/new-block")
    def new_block():
        payload = request.get_json(silent=True) or {}
        exercise = payload.get("exercise")
        if not isinstance(exercise, str):
            exercise = ""
        try:
            saved = manager.new_block(exercise)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify(saved)

    return app


def main_cli(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.min_rep_mm <= 0:
        parser.error("--min-rep-mm must be greater than zero")
    if args.min_rep_duration <= 0:
        parser.error("--min-rep-duration must be greater than zero")

    sampler.configure_logging(args.debug, WEBAPP_LOG_PATH)
    logger.debug("starting web server with arguments: %s", args)

    manager = SamplerManager(
        platform=args.platform,
        i2c_bus=args.i2c_bus,
        i2c_address=args.i2c_address,
        debug=args.debug,
        log_path=WEBAPP_LOG_PATH,
        min_rep_mm=args.min_rep_mm,
        min_rep_duration_s=args.min_rep_duration,
    )
    app = create_app(
        manager,
        show_reps=args.reps_too,
        show_samples=args.samples,
        show_down_data=args.down_data_too,
    )

    print(f"Serving on http://{args.host}:{args.port}", flush=True)
    if args.host in ("0.0.0.0", "::"):
        print(
            "Reachable from other machines via this machine's network "
            "address.",
            flush=True,
        )
    # The reloader would start a second sampler manager in a child process.
    # -d only adds our log file; Flask's debugger stays off.
    # Werkzeug swallows KeyboardInterrupt in serve_forever(), so app.run()
    # returns normally after Ctrl-C. Record the interrupt in our own handler
    # and save after app.run() has returned, rather than in an except block
    # that Werkzeug prevents from running.
    interrupted = False

    def handle_sigint(signum, frame) -> None:
        nonlocal interrupted
        interrupted = True
        raise KeyboardInterrupt

    previous_sigint_handler = signal.signal(signal.SIGINT, handle_sigint)
    exit_code = 0
    try:
        app.run(host=args.host, port=args.port, use_reloader=False)
    except KeyboardInterrupt:
        # Also covers an interrupt delivered outside Werkzeug's server loop.
        interrupted = True
    finally:
        # Avoid a second Ctrl-C aborting queue draining or the CSV write.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            if interrupted:
                saved = manager.save_interrupted()
                if saved is not None:
                    print(
                        f"Saved interrupted data to {saved[0]} and {saved[1]}.",
                        flush=True,
                    )
                exit_code = 130
        except Exception:  # noqa: BLE001 - report save/finalization failures
            logger.exception("failed to save data after Ctrl-C")
            exit_code = 1
        finally:
            signal.signal(signal.SIGINT, previous_sigint_handler)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main_cli())
