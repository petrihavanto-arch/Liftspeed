"""Turn distance samples into repetitions and their up/down speeds.

The web app uses ``analyze_reps`` to convert the raw ``(t, distance_m)``
samples collected by the sampler into reps and measure each phase's average
speed.
"""

import logging
from dataclasses import dataclass

DEFAULT_SMOOTH_WINDOW = 3
DEFAULT_TURN_THRESHOLD_MM = 3.0

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


@dataclass
class Rep:
    """One repetition: an upward movement and, when present, the down movement.

    The up-phase runs from a bottom to a top. The down-phase, when the
    recording contains one, runs from that top to the next bottom; without a
    following down-phase it is ``None`` and the rep is still valid.
    ``*_t10_s``/``*_t90_s`` delimit the part of each phase used for its
    average speed (10%-90% going up, 90%-10% going down).
    """

    up_start_s: float
    up_end_s: float
    up_t10_s: float
    up_t90_s: float
    up_amplitude_m: float
    up_speed_m_s: float
    down_start_s: float | None = None
    down_end_s: float | None = None
    down_t90_s: float | None = None
    down_t10_s: float | None = None
    down_amplitude_m: float | None = None
    down_speed_m_s: float | None = None


def moving_average(values: list[float], window: int) -> list[float]:
    """Centered moving average; the window shrinks at the series edges."""
    if window <= 1 or len(values) < 3:
        return list(values)
    half = window // 2
    last = len(values) - 1
    smoothed: list[float] = []
    for index in range(len(values)):
        low = max(0, index - half)
        high = min(last, index + half)
        smoothed.append(sum(values[low : high + 1]) / (high - low + 1))
    return smoothed


def find_extrema(
    values: list[float], threshold: float
) -> list[tuple[int, str, bool]]:
    """Find alternating minima and maxima with a `threshold` hysteresis.

    Returns ``(index, kind, confirmed)`` tuples in time order, where kind is
    ``"min"`` or ``"max"``. A turn is recorded at the actual extreme sample,
    but only confirmed once the signal has moved `threshold` away from it.
    The first and last turns cannot be confirmed and are marked ``False``.
    """
    extrema: list[tuple[int, str, bool]] = []
    if not values:
        return extrema

    direction = 0
    min_index = 0
    max_index = 0
    for index, value in enumerate(values):
        if direction == 0:
            if value >= values[min_index] + threshold:
                extrema.append((min_index, "min", False))
                direction = 1
                max_index = index
            elif value <= values[max_index] - threshold:
                extrema.append((max_index, "max", False))
                direction = -1
                min_index = index
            else:
                if value < values[min_index]:
                    min_index = index
                if value > values[max_index]:
                    max_index = index
        elif direction == 1:
            if value > values[max_index]:
                max_index = index
            elif value <= values[max_index] - threshold:
                extrema.append((max_index, "max", True))
                direction = -1
                min_index = index
        else:
            if value < values[min_index]:
                min_index = index
            elif value >= values[min_index] + threshold:
                extrema.append((min_index, "min", True))
                direction = 1
                max_index = index

    if direction == 1:
        extrema.append((max_index, "max", False))
    elif direction == -1:
        extrema.append((min_index, "min", False))
    return extrema


def crossing_time(
    times: list[float],
    values: list[float],
    start_index: int,
    end_index: int,
    level: float,
) -> float:
    """Linearly interpolate when `values` first reaches `level`."""
    if values[start_index] >= level:
        return times[start_index]
    for index in range(start_index + 1, end_index + 1):
        previous = values[index - 1]
        current = values[index]
        if current >= level and previous < level:
            span = current - previous
            if span <= 0:
                return times[index]
            fraction = (level - previous) / span
            return times[index - 1] + fraction * (
                times[index] - times[index - 1]
            )
    return times[end_index]


def descending_crossing_time(
    times: list[float],
    values: list[float],
    start_index: int,
    end_index: int,
    level: float,
) -> float:
    """Linearly interpolate when `values` first drops to `level`."""
    if values[start_index] <= level:
        return times[start_index]
    for index in range(start_index + 1, end_index + 1):
        previous = values[index - 1]
        current = values[index]
        if current <= level and previous > level:
            span = previous - current
            if span <= 0:
                return times[index]
            fraction = (previous - level) / span
            return times[index - 1] + fraction * (
                times[index] - times[index - 1]
            )
    return times[end_index]


def analyze_reps(
    samples: list[tuple[float, float]],
    *,
    smooth_window: int,
    turn_threshold_m: float,
    min_rep_m: float,
    min_rep_duration_s: float,
) -> list[Rep]:
    """Detect reps and measure their up speed and, when present, down speed.

    Turns are found on a smoothed copy of the signal, so sensor noise does not
    create spurious reps. A rep is an upward phase (minimum to maximum); the
    downward phase (that maximum to the next minimum) is included when the
    recording contains one. An up-phase without a following down is still a
    valid rep. The up-phase must be at least `min_rep_m` tall and last at
    least `min_rep_duration_s`; the down-phase is reported only when it is at
    least `min_rep_m` tall.

    Each speed is the distance covered between the 10% and 90% levels of that
    phase's own amplitude divided by the time between those two crossings.
    The down speed is measured over the 90%-10% part of the down-phase.
    """
    if len(samples) < 2:
        return []

    times = [t for t, _ in samples]
    distances = [distance for _, distance in samples]
    smoothed = moving_average(distances, smooth_window)
    extrema = find_extrema(smoothed, turn_threshold_m)
    logger.debug("found %d turns: %s", len(extrema), extrema)

    reps: list[Rep] = []
    last_position = len(extrema) - 1
    for position, (up_start_index, up_start_kind, _) in enumerate(extrema):
        if up_start_kind != "min" or position + 1 > last_position:
            continue
        top_index, top_kind, _ = extrema[position + 1]
        if top_kind != "max":
            continue

        # The first turn of the recording is unconfirmed but still usable as
        # a start, since a rep can begin at rest. An unconfirmed top is the
        # last sample of the recording; the up-phase is kept anyway, because
        # an up without a following down is still a valid rep.
        up_amplitude = smoothed[top_index] - smoothed[up_start_index]
        up_duration = times[top_index] - times[up_start_index]
        if up_amplitude < min_rep_m or up_duration < min_rep_duration_s:
            logger.debug(
                "ignoring up-phase at %.4f-%.4f s: amplitude %.3f m, "
                "duration %.3f s",
                times[up_start_index],
                times[top_index],
                up_amplitude,
                up_duration,
            )
            continue

        up_lower = smoothed[up_start_index] + 0.10 * up_amplitude
        up_upper = smoothed[up_start_index] + 0.90 * up_amplitude
        up_t10 = crossing_time(
            times, smoothed, up_start_index, top_index, up_lower
        )
        up_t90 = crossing_time(
            times, smoothed, up_start_index, top_index, up_upper
        )
        if up_t90 <= up_t10:
            logger.debug(
                "ignoring up-phase at %.4f-%.4f s: no usable speed window",
                times[up_start_index],
                times[top_index],
            )
            continue

        down_start_s: float | None = None
        down_end_s: float | None = None
        down_t90_s: float | None = None
        down_t10_s: float | None = None
        down_amplitude_m: float | None = None
        down_speed_m_s: float | None = None

        if position + 2 <= last_position:
            down_end_index, down_end_kind, down_end_confirmed = extrema[
                position + 2
            ]
            down_is_usable = down_end_confirmed or position + 2 == last_position
            if down_end_kind == "min" and down_is_usable:
                down_amplitude = (
                    smoothed[top_index] - smoothed[down_end_index]
                )
                if down_amplitude >= min_rep_m:
                    down_lower = (
                        smoothed[down_end_index] + 0.10 * down_amplitude
                    )
                    down_upper = (
                        smoothed[down_end_index] + 0.90 * down_amplitude
                    )
                    down_t90 = descending_crossing_time(
                        times, smoothed, top_index, down_end_index, down_upper
                    )
                    down_t10 = descending_crossing_time(
                        times, smoothed, top_index, down_end_index, down_lower
                    )
                    if down_t10 > down_t90:
                        down_start_s = times[top_index]
                        down_end_s = times[down_end_index]
                        down_t90_s = down_t90
                        down_t10_s = down_t10
                        down_amplitude_m = down_amplitude
                        down_speed_m_s = (down_upper - down_lower) / (
                            down_t10 - down_t90
                        )
                    else:
                        logger.debug(
                            "no usable down speed for rep at %.4f-%.4f s",
                            times[up_start_index],
                            times[top_index],
                        )
                else:
                    logger.debug(
                        "no down data for rep at %.4f-%.4f s: "
                        "down amplitude %.3f m",
                        times[up_start_index],
                        times[top_index],
                        down_amplitude,
                    )

        reps.append(
            Rep(
                up_start_s=times[up_start_index],
                up_end_s=times[top_index],
                up_t10_s=up_t10,
                up_t90_s=up_t90,
                up_amplitude_m=up_amplitude,
                up_speed_m_s=(up_upper - up_lower) / (up_t90 - up_t10),
                down_start_s=down_start_s,
                down_end_s=down_end_s,
                down_t90_s=down_t90_s,
                down_t10_s=down_t10_s,
                down_amplitude_m=down_amplitude_m,
                down_speed_m_s=down_speed_m_s,
            )
        )
    logger.debug("detected %d reps", len(reps))
    return reps
