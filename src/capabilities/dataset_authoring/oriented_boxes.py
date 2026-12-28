"""Intersection of upright yaw-oriented 3D boxes."""

from math import cos, pi, sin


def _cross(edge, vector):
    return edge[0] * vector[1] - edge[1] * vector[0]


def _vertices(box, origin):
    x, y = (box['center'][i] - origin[i] for i in range(2))
    dx, dy = (length / 2 for length in box['size'][:2])
    angle = box.get('yaw', 0) % pi
    c, s = cos(angle), sin(angle)
    return [(x + c * a - s * b, y + s * a + c * b)
            for a, b in ((-dx, -dy), (dx, -dy), (dx, dy), (-dx, dy))]


def _polygon_intersection(subject, clip):
    for a, b in zip(clip, clip[1:] + clip[:1]):
        if not subject:
            return []
        edge = (b[0] - a[0], b[1] - a[1])
        output = []
        previous = subject[-1]
        prev_cross = _cross(edge, (previous[0] - a[0], previous[1] - a[1]))
        for point in subject:
            current = _cross(edge, (point[0] - a[0], point[1] - a[1]))
            if (prev_cross < 0) != (current < 0):
                ratio = prev_cross / (prev_cross - current)
                output.append(tuple(p + ratio * (q - p) for p, q in zip(previous, point)))
            if current >= 0:
                output.append(point)
            previous, prev_cross = point, current
        subject = output
    return subject


def oriented_iou(first, second):
    polygon = _polygon_intersection(
        _vertices(first, first['center']), _vertices(second, first['center']))
    area = abs(sum(_cross(a, b) for a, b in zip(polygon, polygon[1:] + polygon[:1]))) / 2
    height_a, height_b = first['size'][2], second['size'][2]
    separation = second['center'][2] - first['center'][2]
    overlap = max(0, min(height_a / 2, separation + height_b / 2)
                  - max(-height_a / 2, separation - height_b / 2))
    volume_a = first['size'][0] * first['size'][1] * height_a
    volume_b = second['size'][0] * second['size'][1] * height_b
    common = min(volume_a, volume_b, area * overlap)
    union = volume_a + volume_b - common
    return common / union if union > 0 else 0
