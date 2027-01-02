"""Select critical observations using the original PhysX clock and readouts."""
import json
import math
from pathlib import Path

from capabilities.scene_library.trajectory_samples import _finite, _vector
from storage.capture_arrays import open_capture_array


ROLES = ("before", "event", "after")
CHANNELS = {"rgb", "depth_m", "instance_id"}
PREDICATE_FIELDS = {"body_displacement": "threshold_m", "body_speed": "threshold_m_s",
                    "contact": "minimum_normal_force_n", "contact_impulse": "minimum_normal_impulse_n_s",
                    "body_region": "region_world_m"}


def _bounded_int(value, low, high):
    return type(value) is int and low <= value <= high


def validate_event(spec, *, subject_key="subject_path"):
    if (not isinstance(spec, dict) or not isinstance(spec.get("kind"), str)
            or spec["kind"] not in PREDICATE_FIELDS):
        raise ValueError("Expected a supported native trajectory event")
    kind = spec["kind"]
    predicate = PREDICATE_FIELDS[kind]
    required = {"kind", subject_key, predicate, "minimum_duration_ticks", "window", "observations"}
    other = "other_path" if subject_key == "subject_path" else "other_role"
    if kind == "contact_impulse":
        required.update({other, "integration_ticks"})
    optional = {"visibility"} | ({other, "phase"} if kind == "contact" else set())
    missing, extra = required - spec.keys(), spec.keys() - required - optional
    if missing or extra:
        raise ValueError(f"Native event {kind}: missing {sorted(missing)}, unexpected {sorted(extra)}")
    if other in spec and (not isinstance(spec[other], str) or not spec[other]
                          or (subject_key == "subject_path" and not spec[other].startswith("/World/"))
                          or spec[other] == spec[subject_key]):
        raise ValueError(f"Native contact {other} must identify a different native body")
    if spec.get("phase", "contact") not in ("contact", "separation"):
        raise ValueError("Native contact phase must be contact or separation")
    subject = spec[subject_key]
    if (not isinstance(subject, str) or not subject
            or (subject_key == "subject_path" and not subject.startswith("/World/"))):
        raise ValueError("Native event requires a bound subject")
    value = spec[predicate]
    if kind == "body_region":
        if (not isinstance(value, dict) or value.keys() != {"min", "max"}
                or not all(_vector(point, 3) for point in value.values())
                or any(low >= high for low, high in zip(value["min"], value["max"]))):
            raise ValueError("Native body_region event requires increasing world-coordinate bounds in meters")
    elif not _finite(value) or value < 0 or (kind != "contact" and value == 0):
        raise ValueError("Native event threshold must be finite and positive, or zero for contact")
    window = spec["window"]
    duration = spec["minimum_duration_ticks"]
    if kind == "contact_impulse" and not _bounded_int(spec["integration_ticks"], 1, 64):
        raise ValueError("Native contact impulse needs 1..64 integration_ticks")
    if (not isinstance(window, dict) or set(window) != {"before_ticks", "after_ticks"}
            or not all(_bounded_int(n, 0, 63) for n in window.values())
            or not _bounded_int(duration, 1, 64)
            or window["before_ticks"] + max(window["after_ticks"], duration - 1) >= 64):
        raise ValueError("Native event window and duration must fit within 64 ticks")
    if not isinstance(spec["observations"], list) or len(spec["observations"]) > len(ROLES):
        raise ValueError("Native event requires a list of observation roles")
    roles = []
    for row in spec["observations"]:
        if (not isinstance(row, dict) or row.keys() != {"role", "channels"}
                or row["role"] not in ROLES or not isinstance(row["channels"], list) or not row["channels"]
                or any(not isinstance(channel, str) or channel not in CHANNELS for channel in row["channels"])
                or len(set(row["channels"])) != len(row["channels"])):
            raise ValueError("Native event observation must use a known role and supported channels")
        roles.append(row["role"])
    if len(set(roles)) != len(roles):
        raise ValueError("Native event observation roles must be unique")
    visibility = spec.get("visibility")
    if "visibility" in spec:
        if (not isinstance(visibility, dict) or visibility.keys() != {"check", "minimum_pixels", "roles"}
                or visibility["check"] != "sufficient_visible_pixels"
                or not _bounded_int(visibility["minimum_pixels"], 1, 100_000_000)
                or not isinstance(visibility["roles"], list) or not visibility["roles"]
                or any(role not in roles for role in visibility["roles"])
                or len(set(visibility["roles"])) != len(visibility["roles"])):
            raise ValueError("Native event visibility requires a pixel threshold and captured roles")
    return spec


def event_measurement(spec, native):
    subject = spec["subject_path"]
    if spec["kind"] in {"contact", "contact_impulse"}:
        contacts = native.get("contacts")
        points = contacts.get(subject) if isinstance(contacts, dict) else None
        if not isinstance(points, list) or any(
                not isinstance(point, dict) or not _finite(point.get("normal_force_n")) for point in points):
            raise ValueError("Native tick is missing contact reports for the event subject")
        # None represents an explicit empty report. Zero can be a reported force.
        other = spec.get("other_path")
        forces = [point["normal_force_n"] for point in points
                  if not other or point.get("other_prim_path") == other]
        if spec["kind"] == "contact_impulse":
            dt = native.get("dt")
            if not _finite(dt) or dt <= 0:
                raise ValueError("Native contact impulse requires the physics step duration")
            return math.fsum(forces) * dt
        return max(forces, default=None)
    key = "linear_velocity_world_m_s" if spec["kind"] == "body_speed" else "position_world_m"
    bodies = native.get("bodies") or []
    matches = [body.get(key) for body in bodies if body.get("prim_path") == subject]
    if len(matches) != 1 or not _vector(matches[0], 3):
        raise ValueError("Native tick is missing rigid body state for the event subject")
    return matches[0] if key == "position_world_m" else math.hypot(*matches[0])


def event_onset(spec, timeline):
    """Return the first onset and confirmation tick supported by consecutive native readouts."""
    if not timeline:
        return
    for left, right in zip(timeline, timeline[1:]):
        if right["tick"] != left["tick"] + 1:
            raise ValueError("Native event clock must include every physics tick in the episode")
    kind = spec["kind"]
    threshold = spec[PREDICATE_FIELDS[kind]]
    baseline = timeline[0]["value"]
    start = None
    separation = kind == "contact" and spec.get("phase") == "separation"
    prior_contact = False
    for index, row in enumerate(timeline):
        value = row["value"]
        if kind == "contact_impulse":
            width = spec["integration_ticks"]
            value = math.fsum(item["value"] for item in timeline[index + 1 - width:index + 1]) if index + 1 >= width else None
        if kind == "body_region":
            satisfied = all(low <= coordinate <= high for low, coordinate, high in
                            zip(threshold["min"], value, threshold["max"]))
        else:
            if kind == "body_displacement":
                value = math.dist(baseline, value)
            if separation:
                prior_contact = prior_contact or (value is not None and value >= threshold)
                satisfied = prior_contact and value is None
            else:
                satisfied = value is not None and value >= threshold
        if not satisfied:
            start = None
            continue
        if start is None:
            start = row["tick"]
        if row["tick"] - start + 1 >= spec["minimum_duration_ticks"]:
            return start, row["tick"]


def event_ticks(spec, onset):
    return {"before": onset - spec["window"]["before_ticks"],
            "event": onset, "after": onset + spec["window"]["after_ticks"]}


def event_needs_capture(spec, timeline):
    """Capture a still-possible target tick before any subsequent physics advance."""
    tick = timeline[-1]["tick"]
    found = event_onset(spec, timeline)
    roles = [row["role"] for row in spec["observations"]]
    if found:
        targets = event_ticks(spec, found[0])
        return any(tick == targets[role] for role in roles)
    # A before frame or an onset with persistence must be acquired before
    # we know whether it will qualify. Zero-lookback roles can wait when the
    # predicate certifies on the current tick.
    duration = spec["minimum_duration_ticks"] - 1
    offsets = event_ticks(spec, 0)
    return any(offsets[role] < duration for role in roles)


def require_window(spec, timeline):
    found = event_onset(spec, timeline)
    if found is None:
        raise ValueError("Required native event did not reach its threshold and duration")
    onset, confirmed = found
    targets = event_ticks(spec, onset)
    if targets["before"] < timeline[0]["tick"] or targets["after"] > timeline[-1]["tick"]:
        raise ValueError("Required native event is missing its before or after window")
    return {"onset_tick": onset, "confirmed_tick": confirmed, "ticks": targets}


def visible_pixels(frame, subject):
    import numpy as np

    files = frame["private_inputs"]
    labels = json.loads(Path(files["labels.json"]["path"]).read_bytes())["instances"]
    instances = [int(index) for index, row in labels.items()
                 if isinstance(row, dict) and (row.get("prim_path") == subject
                     or str(row.get("prim_path", "")).startswith(subject + "/"))]
    with open_capture_array(files["annotations.npz"]["path"]) as stream:
        with np.load(stream, allow_pickle=False) as arrays:
            return int(np.count_nonzero(arrays["valid"] & np.isin(arrays["instance_id"], instances)))


def event_observations(spec, summary, frames):
    by_tick = {frame["physics_tick"]: frame for frame in frames}
    visibility = spec.get("visibility") or {}
    observations = []
    for row in spec["observations"]:
        role = row["role"]
        tick = summary["ticks"][role]
        frame = by_tick.get(tick)
        if frame is None:
            raise ValueError(f"Native event is missing its {role} capture at tick {tick}")
        observation = {**row, "tick": tick, "job_id": frame["job_id"], "view_id": frame["view_id"]}
        if role in visibility.get("roles", []):
            count = visible_pixels(frame, spec["subject_path"])
            if count < visibility["minimum_pixels"]:
                raise ValueError(f"Native event target has {count} visible pixels in its {role} capture at tick {tick}")
            observation["visible_pixels"] = count
        observations.append(observation)
    return observations
