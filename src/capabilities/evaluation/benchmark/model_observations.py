"""Turn the declared public evidence into actual model request parts."""
import base64
import json

from capabilities.dataset_authoring.observation_inputs import image_type, public_file, references, row_files

_SUPPORTED_SENSOR_SCHEMAS = {'public-sensor-observations/v1', 'public-sensor-observations/v2'}


def sensor_files(manifest_path, approved, read_bytes):
    from capabilities.dataset_authoring.production import sensor_page_references, validate_public_assets

    manifest = json.loads(read_bytes(manifest_path, limit=2 * 1024 * 1024))
    if not isinstance(manifest, dict) or manifest.get('schema') not in _SUPPORTED_SENSOR_SCHEMAS:
        raise ValueError('Sensor observation requires a public sensor manifest')
    pages = [public_file(manifest_path.parent, name) for name, _ in sensor_page_references(manifest)]
    if not set(pages) <= approved:
        raise ValueError('Sensor page is absent from declared public assets')
    validate_public_assets([manifest_path, *pages])
    return manifest, pages


def build(row, root, config, read_bytes, legacy_path):
    presentation = row.get('question_presentation') or {}
    explicit = 'observation_inputs' in presentation or 'image_display' in presentation
    content, receipt = [], []
    asset_paths = None
    bytes_sent = 0
    byte_limit = config.get('max_observation_bytes', 64 * 1024 * 1024)
    for ref in references(row):
        value = row_files(row, ref['source'])[ref['index']]
        path = public_file(root, value) if explicit else legacy_path(value, base=root)
        label = {key: ref[key] for key in ('label', 'representation', 'timestamp_s') if key in ref}
        content.append({'type': 'text', 'text': json.dumps(label, ensure_ascii=False)})
        representation = ref['representation']
        part_start = len(content)
        if representation == 'image':
            mime = image_type(path.name)
            if mime is None:
                raise ValueError(f'Model visual input is not a supported image: {ref["label"]}')
            encoded = base64.b64encode(read_bytes(path, limit=_size_remaining(byte_limit, bytes_sent))).decode()
            content.append({'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{encoded}'}})
        else:
            if asset_paths is None:
                asset_paths = {public_file(root, asset) for asset in row_files(row, 'assets')}
            manifest, pages = sensor_files(path, asset_paths, read_bytes)
            if representation == 'sensor_table':
                content.append(_table(manifest, pages, config))
            else:
                content.extend(_files(manifest, pages, config, read_bytes, byte_limit))
            label = {**label, 'channel': manifest['sensor'], 'pages': len(pages),
                     **({'time_range_s': [manifest['time_index'][0]['timestamp_s'],
                                          manifest['time_index'][-1]['timestamp_s']]}
                        if manifest.get('time_index') else {})}
        bytes_sent += sum(len(json.dumps(part, ensure_ascii=False).encode()) for part in content[part_start - 1:])
        _size_remaining(byte_limit, bytes_sent)
        receipt.append({**label, 'source': ref['source'], 'index': ref['index'], 'file': value})
    return content, receipt


def _size_remaining(limit, sent):
    remaining = limit - sent
    if remaining <= 0:
        raise ValueError('Public observations exceed the configured model input byte budget')
    return remaining


def _sensor_support(manifest, config, representation):
    allowed = config.get('observation_adapters', {}).get(representation, [])
    if manifest['sensor'] not in allowed:
        raise ValueError(f'Model has no {representation} adapter enabled for {manifest["sensor"]}')


def _table(manifest, pages, config):
    from capabilities.dataset_authoring.public_sensors import load_sensor_page

    _sensor_support(manifest, config, 'sensor_table')
    cap = config.get('max_sensor_table_cells', 4096)
    values = []
    count = 0
    for path in pages:
        array = load_sensor_page(path)
        count += array.size
        if count > cap:
            raise ValueError(f'{manifest["sensor"]} exceeds model sensor table capacity; use a supported file adapter')
        values.append({'page': path.name, 'rows': array.tolist()})
    return {'type': 'text', 'text': json.dumps({'sensor_manifest': manifest, 'data_pages': values},
                                               ensure_ascii=False, allow_nan=False)}


def _files(manifest, pages, config, read_bytes, max_bytes):
    _sensor_support(manifest, config, 'sensor_files')
    if config.get('api') != 'openai-responses':
        raise ValueError('Sensor file input requires a configured Responses file adapter')
    result = [{'type': 'text', 'text': json.dumps({'sensor_manifest': manifest}, ensure_ascii=False)}]
    sent = 0
    for path in pages:
        data = read_bytes(path, limit=_size_remaining(max_bytes, sent))
        encoded = base64.b64encode(data).decode()
        sent += len(encoded)
        _size_remaining(max_bytes, sent)
        result.append({'type': 'input_file', 'filename': path.name,
                       'file_data': 'data:application/octet-stream;base64,' + encoded})
    return result
