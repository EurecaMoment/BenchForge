"""Continuous swept-clearance checks for native trajectory collection plans."""
import math

from capabilities.scene_library.trajectory_geometry import (
    continuous_bounds_gap, continuous_pair_gap, continuous_pose_gap, continuous_support_gap, native_geometry,
    pose_box, route_poses, swept_bounds, bounds_gap, IDENTITY,
)


def _box_coordinates(point, obstacle):
    offset = [p - c for p, c in zip(point, obstacle['center'])]
    axes = obstacle.get('axes')
    if axes is not None:
        return [math.fsum(value * component for value, component in zip(offset, axis)) for axis in axes]
    return offset


def _distance_to_box(point, obstacle):
    coordinates = _box_coordinates(point, obstacle)
    return math.sqrt(sum(max(abs(value) - extent, 0.) ** 2
                         for value, extent in zip(coordinates, obstacle['half_extents'])))


def _distance_to_segment(point, start, end):
    direction = [b - a for a, b in zip(start, end)]
    length_sq = sum(d * d for d in direction)
    if not length_sq:
        return math.dist(point, start)
    t = sum((p - a) * d for p, a, d in zip(point, start, direction)) / length_sq
    t = min(1., max(0., t))
    return math.dist(point, [a + t * d for a, d in zip(start, direction)])


def _swept_box_distance(start, end, obstacle):
    # In the box frame, squared distance is piecewise quadratic in segment time.
    dimensions = list(zip(_box_coordinates(start, obstacle), _box_coordinates(end, obstacle),
                          obstacle['half_extents']))
    boundaries = {0., 1.}
    for a, b, extent in dimensions:
        if a != b:
            boundaries.update(t for edge in (-extent, extent)
                              if 0. < (t := (edge - a) / (b - a)) < 1.)
    boundaries = sorted(boundaries)

    def evaluate(t):
        return math.sqrt(sum(max(abs(a + (b - a) * t) - extent, 0.) ** 2
                             for a, b, extent in dimensions))

    best = min(map(evaluate, boundaries))
    for left, right in zip(boundaries, boundaries[1:]):
        mid = (left + right) / 2
        terms = []
        for a, b, extent in dimensions:
            delta = a + (b - a) * mid
            if abs(delta) > extent:
                terms.append((a - math.copysign(extent, delta), b - a))
        denominator = sum(d * d for _, d in terms)
        if denominator:
            t = -sum(a * d for a, d in terms) / denominator
            best = min(best, evaluate(min(right, max(left, t))))
    return best


def _inside_bounds(point, bounds, radius):
    return (bounds["x"][0] + radius <= point[0] <= bounds["x"][1] - radius
            and bounds["y"][0] + radius <= point[1] <= bounds["y"][1] - radius)



def _audit_motion(plan, poses, body_geometry, obstacles, margin, bounds, conflict):
    bodies = {track['body_path'] for track in plan['tracks'] if track.get('body_path')}
    attached = {track['camera_path']: track.get('body_path')
                for track in plan['tracks'] if track.get('camera_path')}
    cameras = set(attached)
    rotating = {change['path'] for sample in plan['samples'] for change in sample
                if 'rotation_deg' in change and change['path'] in bodies
                and body_geometry.get(change['path'], {}).get('oriented')}
    point = native_geometry({'center': [0., 0., 0.], 'half_extents': [0., 0., 0.]},
                            [0., 0., 0.], IDENTITY)
    minimum = math.inf
    paths = sorted(bodies | cameras)
    required = set(paths) | {row['path'] for row in plan['clearance']['parked_paths']}
    if any(not required <= sample.keys() for sample in poses):
        raise ValueError('Each clearance sample must position its camera, tracked and parked bodies')
    for segment, (previous, current) in enumerate(zip(poses, poses[1:]), 1):
        envelopes = {path: swept_bounds(body_geometry.get(path, {}).get('oriented') or point,
                                        previous[path], current[path])
                     for path in paths if path in cameras or body_geometry.get(path, {}).get('oriented')}
        for path in rotating:
            geometry = body_geometry[path]['oriented']
            gap = continuous_bounds_gap(geometry, previous[path], current[path], bounds, margin)
            if gap <= 0:
                conflict(f'clearance body rotation leaves audited bounds between samples {segment}–{segment+1} ({path})')
            for obstacle in obstacles:
                if len(obstacle['center']) != 3:
                    obstacle = {**obstacle, 'center': [*obstacle['center'], 0.],
                                'half_extents': [*obstacle['half_extents'], 1e12]}
                # A declared support remains a permitted contact, provided the
                # entire rotating body stays above its measured top.
                support = body_geometry[path].get('support')
                if support in ('ground', obstacle['id']):
                    vertical = sum(abs(axis[2]) * extent for axis, extent in zip(
                        obstacle.get('axes', IDENTITY), obstacle['half_extents']))
                    top = obstacle['center'][2] + vertical
                    # The box's support plane is tested as a zero-margin slab.
                    slab = {'center': [0., 0., top - 1e6 - .002],
                            'half_extents': [1e12, 1e12, 1e6]}
                    if continuous_pose_gap(geometry, previous[path], current[path], slab, 0.) > 0:
                        continue
                gap = continuous_pose_gap(geometry, previous[path], current[path], obstacle, margin)
                if gap <= 0:
                    conflict(f'clearance body rotation hits static obstacle {obstacle["id"]} between samples {segment}–{segment+1} ({path})')
            for parked in plan['clearance']['parked_paths']:
                other = parked['path']
                other_geometry = body_geometry.get(other, {}).get('oriented')
                if other_geometry:
                    obstacle = pose_box(other_geometry, previous[other])
                    gap = continuous_pose_gap(geometry, previous[path], current[path], obstacle, margin)
                else:
                    radius = geometry['sweep_radius']
                    gap = _distance_to_segment(previous[other]['translation'],
                        previous[path]['translation'], current[path]['translation']) - radius - parked['radius_m'] - margin
                if gap <= 0:
                    conflict(f'clearance body rotation hits parked body {other} between samples {segment}–{segment+1} ({path})')
        for i, left in enumerate(paths):
            for right in paths[i+1:]:
                if (left in cameras and right in cameras or attached.get(left) == right
                        or attached.get(right) == left):
                    continue
                left_geometry = body_geometry.get(left, {}).get('oriented')
                right_geometry = body_geometry.get(right, {}).get('oriented')
                if left_geometry and right_geometry:
                    supported = None
                    if (body_geometry[left].get('support') is not None
                            and body_geometry[left]['support'] == body_geometry[right].get('object_id')):
                        supported = (left, right, left_geometry, right_geometry)
                    elif (body_geometry[right].get('support') is not None
                          and body_geometry[right]['support'] == body_geometry[left].get('object_id')):
                        supported = (right, left, right_geometry, left_geometry)
                    if supported:
                        upper, lower, upper_geometry, lower_geometry = supported
                        if continuous_support_gap(upper_geometry, previous[upper], current[upper],
                                                  lower_geometry, previous[lower], current[lower]) > 0:
                            continue
                left_radius = plan['clearance']['camera_radius_m'] if left in cameras else plan['clearance']['body_radius_m']
                right_radius = plan['clearance']['camera_radius_m'] if right in cameras else plan['clearance']['body_radius_m']
                if (left_geometry or left in cameras) and (right_geometry or right in cameras):
                    padding = margin + (left_radius if left in cameras else 0.) + (right_radius if right in cameras else 0.)
                    broad_gap = bounds_gap(envelopes[left], envelopes[right]) - padding
                    if broad_gap > 0:
                        minimum = min(minimum, broad_gap)
                        continue
                    gap = continuous_pair_gap(left_geometry or point, previous[left], current[left],
                                              right_geometry or point, previous[right], current[right], padding)
                else:
                    relative_start = [a-b for a,b in zip(previous[left]['translation'],previous[right]['translation'])]
                    relative_end = [a-b for a,b in zip(current[left]['translation'],current[right]['translation'])]
                    gap = _distance_to_segment([0.,0.,0.], relative_start, relative_end) - left_radius - right_radius - margin
                minimum = min(minimum, gap)
                if gap <= 0:
                    conflict(f'clearance moving bodies {left} and {right} collide between samples {segment}–{segment+1}')
    return rotating, minimum


def validate_parked_paths(parked):
    """Check the same parked-body records before native admission and during the sweep."""
    if not isinstance(parked, list):
        raise ValueError("clearance.parked_paths must be a list of {path, radius_m} objects")
    paths = set()
    for index, row in enumerate(parked):
        field = f"clearance.parked_paths[{index}]"
        if not isinstance(row, dict) or set(row) != {"path", "radius_m"}:
            raise ValueError(f"{field} requires an object with exactly path and radius_m. "
                             "Use the absolute /World/ prim path from the imported scene and "
                             "a positive radius_m covering the frozen horizontal bounds. "
                             "A path string alone is insufficient.")
        path = row["path"]
        if not isinstance(path, str) or not path.startswith("/World/"):
            raise ValueError(f"{field}.path requires an absolute /World/ prim path from the imported scene")
        radius = row["radius_m"]
        if type(radius) not in (int, float) or not math.isfinite(radius) or radius <= 0:
            raise ValueError(f"{field}.radius_m must be a positive finite number covering the frozen horizontal bounds")
        if path in paths:
            raise ValueError(f"{field}.path repeats a parked body. Keep one record per native path.")
        paths.add(path)
    return paths


def audit_trajectory_clearance(plan, *, native_obstacles=(), initial_poses=None, body_geometry=None):
    """Audit each tracked body's and camera's swept corridor against scene geometry."""
    contract = plan.get("clearance")
    required = {"bounds", "margin_m", "body_radius_m", "camera_radius_m",
                "parked_paths", "static_obstacles"}
    if not isinstance(contract, dict) or set(contract) != required:
        raise ValueError("clearance requires bounds, margin_m, body_radius_m, camera_radius_m, parked_paths and static_obstacles")
    bounds = contract["bounds"]
    if (not isinstance(bounds, dict) or set(bounds) != {"x", "y"}
            or any(not isinstance(bounds[axis], list) or len(bounds[axis]) != 2
                   or not all(type(v) in (int, float) and math.isfinite(v) for v in bounds[axis])
                   or bounds[axis][0] >= bounds[axis][1] for axis in ("x", "y"))):
        raise ValueError("clearance bounds must contain increasing finite x and y limits")
    margin, body_radius, camera_radius = (contract[key] for key in
                                           ("margin_m", "body_radius_m", "camera_radius_m"))
    if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0
           for v in (margin, body_radius, camera_radius)):
        raise ValueError("clearance radii and margin must be finite nonnegative metres. "
                         "Use nonnegative margin_m, body_radius_m and camera_radius_m. Resolve collisions "
                         "by changing the route or selecting a compatible approved scene.")
    parked, obstacles = contract["parked_paths"], contract["static_obstacles"]
    if not isinstance(obstacles, list):
        raise ValueError("clearance.static_obstacles must be a list")
    parked_paths = validate_parked_paths(parked)
    for row in obstacles:
        if (not isinstance(row, dict) or set(row) != {"id", "center", "half_extents"}
                or not isinstance(row["id"], str)
                or not isinstance(row["center"], list) or len(row["center"]) not in (2, 3)
                or not isinstance(row["half_extents"], list) or len(row["half_extents"]) != len(row["center"])
                or any(type(v) not in (int, float) or not math.isfinite(v)
                       for v in row["center"] + row["half_extents"])
                or any(v < 0 for v in row["half_extents"])):
            raise ValueError("Each static obstacle requires id, center and nonnegative half_extents")

    # XY author hints remain useful in offline preflight. The production
    # decision uses measured scene bounds and explicit 3-D constraints.
    if native_obstacles:
        obstacles = [*native_obstacles, *(row for row in obstacles if len(row['center']) == 3)]
    body_geometry = body_geometry or {}
    conflicts = set()

    def position(path, pose):
        geometry = body_geometry.get(path)
        point = pose['translation']
        if geometry is None:
            return point
        if geometry.get('oriented'):
            return pose_box(geometry['oriented'], pose)['center']
        return [point[0], point[1], point[2] + geometry['center_offset_z']]

    def support_gap(path, obstacle, start, end):
        geometry = body_geometry[path]
        if geometry['support'] not in ('ground', obstacle['id']):
            return None
        axes = obstacle.get('axes')
        vertical = [abs(axis[2]) for axis in axes] if axes is not None else [0., 0., 1.]
        half_height = sum(extent * component for extent, component in zip(obstacle['half_extents'], vertical))
        world_top = obstacle['center'][2] + half_height
        return min(start[2], end[2]) - geometry['half_height'] - world_top

    def obstacle_for(path, obstacle, start, end):
        geometry = body_geometry.get(path)
        if geometry is None or len(obstacle['center']) != 3:
            return obstacle
        axes = obstacle.get('axes')
        vertical = [abs(axis[2]) for axis in axes] if axes is not None else [0., 0., 1.]
        body_height = geometry['half_height']
        # Keep the support-contact test independent of the horizontal clearance margin.
        gap = support_gap(path, obstacle, start, end)
        if gap is not None and gap >= -.002:
            return None
        return {**obstacle, 'half_extents': [extent + body_height * component
                                             for extent, component in zip(obstacle['half_extents'], vertical)]}


    def conflict(message):
        conflicts.add(message)
        if len(conflicts) > 24:
            raise ValueError("; ".join(sorted(conflicts)[:24]) + "; additional conflicts remain")

    poses = route_poses(plan, initial_poses, body_geometry)
    rotating, minimum_moving = _audit_motion(plan, poses, body_geometry, obstacles,
                                            margin, bounds, conflict)
    minimum_static = math.inf
    minimum_parked = math.inf
    for track in plan["tracks"]:
        body_path, camera_path = track.get("body_path"), track.get("camera_path")
        sample_positions = []
        for sample_index, (changes, sample_poses) in enumerate(zip(plan["samples"], poses)):
            if len({row["path"] for row in changes}) != len(changes):
                raise ValueError(f"clearance sample {sample_index + 1} repeats a prim path")
            by_path = {path: pose['translation'] for path, pose in sample_poses.items()}
            if any(path is not None and path not in by_path for path in (camera_path, body_path)):
                raise ValueError(f"clearance sample {sample_index + 1} must position its camera and any tracked body")
            if any(path not in by_path for path in parked_paths):
                raise ValueError(f"clearance sample {sample_index + 1} is missing a parked body transform")
            parked_points = [(row["path"], position(row["path"], sample_poses[row["path"]]), row["radius_m"])
                             for row in parked]
            moving = [("camera", by_path[camera_path], camera_radius)] if camera_path else []
            if body_path is not None and body_path not in rotating:
                moving.append(("body", position(body_path, sample_poses[body_path]), body_radius))
            for name, point, radius in moving:
                if not _inside_bounds(point, bounds, radius + margin):
                    conflict(f"clearance {name} corridor leaves audited bounds at sample {sample_index + 1} "
                                  f"({camera_path if name == 'camera' else body_path})")
                for obstacle in obstacles:
                    obstacle_box = obstacle_for(body_path if name == 'body' else camera_path, obstacle, point, point)
                    if obstacle_box is None:
                        continue
                    gap = _distance_to_box(point, obstacle_box) - radius - margin
                    if gap <= 0:
                        conflict(f"clearance {name} corridor hits static obstacle {obstacle['id']} at sample "
                                      f"{sample_index + 1} ({camera_path if name == 'camera' else body_path})")
                    minimum_static = min(minimum_static, gap)
                for parked_path, parked_position, parked_radius in parked_points:
                    gap = math.dist(point, parked_position) - radius - parked_radius - margin
                    if gap <= 0:
                        conflict(f"clearance {name} corridor hits parked body {parked_path} at sample "
                                      f"{sample_index + 1} ({camera_path if name == 'camera' else body_path})")
                    minimum_parked = min(minimum_parked, gap)
            for index, (left_path, left, left_radius) in enumerate(parked_points):
                if not _inside_bounds(left, bounds, left_radius + margin):
                    conflict(f"parked body {left_path} lies outside audited bounds")
                for right_path, right, right_radius in parked_points[index + 1:]:
                    if math.dist(left, right) < left_radius + right_radius + margin:
                        conflict(f"parked bodies {left_path} and {right_path} overlap")
                for obstacle in obstacles:
                    obstacle_box = obstacle_for(left_path, obstacle, left, left)
                    if obstacle_box is not None and _distance_to_box(left, obstacle_box) < left_radius + margin:
                        message = f"parked body {left_path} overlaps static obstacle {obstacle['id']}"
                        if left_path in body_geometry and len(obstacle['center']) == 3:
                            gap = support_gap(left_path, obstacle, left, left)
                            if gap is not None and gap < -.002 and left[2] >= obstacle['center'][2]:
                                message += (f" (bottom {abs(gap):.6f} m below support top, tolerance 0.002 m). "
                                            "Changing margin or radius cannot correct support penetration. "
                                            "Check the native pose and use a valid placement or another accepted scene.")
                        conflict(message)
            sample_positions.append((moving, parked_points))

        for segment, ((previous, previous_parked), (current, current_parked)) in enumerate(
                zip(sample_positions, sample_positions[1:]), 1):
            if any(left[0] != right[0] or left[1] != right[1]
                   for left, right in zip(previous_parked, current_parked)):
                conflict(f"parked-body positions must remain fixed during one trajectory (samples {segment}–{segment + 1})")
            for (name, start, radius), (_, end, _) in zip(previous, current):
                # Valid endpoints imply a valid segment inside the convex inset bounds.
                for obstacle in obstacles:
                    obstacle_box = obstacle_for(body_path if name == 'body' else camera_path, obstacle, start, end)
                    if obstacle_box is None:
                        continue
                    gap = _swept_box_distance(start, end, obstacle_box) - radius - margin
                    if gap <= 0:
                        conflict(f"clearance {name} swept corridor hits static obstacle {obstacle['id']} "
                                      f"between samples {segment}–{segment + 1} ({camera_path if name == 'camera' else body_path})")
                    minimum_static = min(minimum_static, gap)
                for parked_path, parked_position, parked_radius in previous_parked:
                    gap = _distance_to_segment(parked_position, start, end) - radius - parked_radius - margin
                    if gap <= 0:
                        conflict(f"clearance {name} swept corridor hits parked body {parked_path} "
                                      f"between samples {segment}–{segment + 1} ({camera_path if name == 'camera' else body_path})")
                    minimum_parked = min(minimum_parked, gap)
    if conflicts:
        raise ValueError("; ".join(sorted(conflicts)))
    return {"samples": len(plan["samples"]),
            "tracks": len(plan["tracks"]),
            "minimum_static_clearance_m": minimum_static if math.isfinite(minimum_static) else None,
            "minimum_body_to_parked_clearance_m": minimum_parked if math.isfinite(minimum_parked) else None,
            "minimum_moving_clearance_m": minimum_moving if math.isfinite(minimum_moving) else None,
            "continuous_segment_method": "analytic_with_pose_bounds" if rotating else "analytic"}
