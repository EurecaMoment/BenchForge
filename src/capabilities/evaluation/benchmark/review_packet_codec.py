"""Lossless, small packets for independent review of captured navigation.

The DSH Host still encrypts and authenticates the entire packet. This codec
only removes redundant representations; it grants no additional access.
"""
import base64
import json
import zlib


_CODEC = 'benchforge.compact-review-packet/v1'
_MAX_BYTES = 2 * 1024 * 1024


def _pack_grid(grid):
    cells = [tuple(cell) for cell in grid['walkable']]
    r0 = min(row for row, _ in cells)
    c0 = min(col for _, col in cells)
    height = max(row for row, _ in cells) - r0 + 1
    width = max(col for _, col in cells) - c0 + 1
    if not 1 <= height <= 256 or not 1 <= width <= 256:
        return grid
    length = (height * width + 7) // 8
    masks = [bytearray(length) for _ in range(3)]

    def mark(mask, cell):
        index = (cell[0] - r0) * width + cell[1] - c0
        mask[index // 8] |= 1 << (index % 8)

    for cell in cells:
        mark(masks[0], cell)
    for left, right in grid['links']:
        a, b = sorted((tuple(left), tuple(right)))
        delta = (b[0] - a[0], b[1] - a[1])
        if delta not in ((0, 1), (1, 0)):
            return grid
        mark(masks[1 if delta == (0, 1) else 2], a)
    encoded = [base64.b64encode(mask).decode('ascii') for mask in masks]
    return {**{k: v for k, v in grid.items() if k not in ('walkable', 'links')},
            'packed_topology': [r0, c0, height, width, *encoded]}


def _unpack_grid(grid):
    topology = grid.get('packed_topology')
    if topology is None:
        return grid
    r0, c0, height, width, *encoded = topology
    if (not all(type(x) is int for x in (r0, c0, height, width))
            or not 1 <= height <= 256 or not 1 <= width <= 256 or len(encoded) != 3):
        raise ValueError('Invalid certified review topology')
    masks = [base64.b64decode(value, validate=True) for value in encoded]
    if any(len(mask) != (height * width + 7) // 8 for mask in masks):
        raise ValueError('Invalid certified review topology size')

    def marked(mask, index):
        return bool(mask[index // 8] & (1 << (index % 8)))

    cells, links = [], []
    for index in range(height * width):
        row, col = divmod(index, width)
        cell = [row + r0, col + c0]
        if marked(masks[0], index):
            cells.append(cell)
        if marked(masks[1], index):
            links.append([cell, [cell[0], cell[1] + 1]])
        if marked(masks[2], index):
            links.append([cell, [cell[0] + 1, cell[1]]])
    return {**{k: v for k, v in grid.items() if k != 'packed_topology'},
            'walkable': cells, 'links': sorted(links)}


def compact_symbolic_review_packet(packet):
    template = packet['template']
    if ('operator_program' in template or template.get('controller_id') or template.get('base_template_id')
            or template['id'] not in {'C77-T01', 'C77-T02', 'C77-T03', 'C80-T01', 'P006-T01', 'P005-T01'}):
        return packet
    episode = packet['episode']
    if not any(key in episode for key in ('native_navigation', 'native_goal', 'native_exploration', 'native_information')):
        return packet
    episode = dict(episode)
    if 'native_goal' in episode:
        goal = episode['native_goal']
        episode['native_goal'] = {**goal, 'grid': _pack_grid(goal['grid'])}
    if 'native_navigation' in episode:
        episode['native_navigation'] = _pack_grid(episode['native_navigation'])
    # These three fixed replay adapters use their registered template ID.
    # The full scorer, contract and authority remain in the formal dataset.
    value = {**packet, 'template': {'id': template['id']}, 'episode': episode}
    data = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(data) > _MAX_BYTES:
        raise ValueError('Review packet exceeds its bounded data size')
    return {'codec': _CODEC, 'data': base64.b64encode(zlib.compress(data, 9)).decode('ascii')}


def expand_symbolic_review_packet(packet):
    if packet.get('codec') != _CODEC:
        return packet
    packed = base64.b64decode(packet['data'], validate=True)
    decoder = zlib.decompressobj()
    raw = decoder.decompress(packed, _MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES or not decoder.eof or decoder.unused_data:
        raise ValueError('Invalid bounded review packet')
    value = json.loads(raw)
    episode = value['episode']
    if 'native_goal' in episode:
        goal = episode['native_goal']
        episode['native_goal'] = {**goal, 'grid': _unpack_grid(goal['grid'])}
    if 'native_navigation' in episode:
        episode['native_navigation'] = _unpack_grid(episode['native_navigation'])
    return value
