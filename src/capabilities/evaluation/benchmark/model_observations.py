"""Turn the declared public evidence into actual model request parts."""
import base64
import json

from capabilities.dataset_authoring.observation_inputs import image_type, public_file, row_files
from capabilities.dataset_authoring.production import observation_bundles


class UnsupportedModelInput(ValueError):
    """The model endpoint cannot consume the required public representation."""


def build(row, root, config, read_bytes, legacy_path):
    presentation = row.get('question_presentation') or {}
    from capabilities.dataset_authoring.assessment_input_contracts import contract_for_row, input_role

    contract = contract_for_row(row)
    from capabilities.dataset_authoring.assessment_input_contracts import project_public_json

    explicit = 'observation_inputs' in presentation or 'image_display' in presentation
    content, receipt = [], []
    bytes_sent = 0
    byte_limit = config.get('max_observation_bytes', 64 * 1024 * 1024)
    def resolve(value):
        path = public_file(root, value) if explicit else legacy_path(value, base=root)
        return path.resolve()

    for ref, path, data, linked in observation_bundles(row, resolve, read_bytes):
        value = row_files(row, ref['source'])[ref['index']]
        label = {key: ref[key] for key in ('label', 'representation', 'timestamp_s') if key in ref}
        content.append({'type': 'text', 'text': json.dumps(label, ensure_ascii=False)})
        representation = ref['representation']
        part_start = len(content)
        if representation == 'image':
            content.append(_image_part(path, read_bytes, _size_remaining(byte_limit, bytes_sent), ref['label']))
        elif representation == 'public_json':
            if contract:
                data, _ = project_public_json(data, input_role(row, ref), contract)
            content.append({'type': 'text', 'text': json.dumps(data, ensure_ascii=False, allow_nan=False)})
            for file in linked:
                if file.suffix.lower() == '.json':
                    child = json.loads(read_bytes(file, limit=2 * 1024 * 1024))
                    if contract:
                        child_row = {'assets': [file.name]}
                        child_ref = {'source': 'assets', 'index': 0,
                                     'representation': 'public_json', 'label': file.name}
                        child_role = input_role(child_row, child_ref)
                        child, _ = project_public_json(child, child_role, contract)
                    content.append({'type': 'text', 'text': json.dumps(
                        {'file': file.name, 'data': child}, ensure_ascii=False, allow_nan=False)})
                elif image_type(file.name):
                    content.append({'type': 'text', 'text': file.name})
                    content.append(_image_part(file, read_bytes, _size_remaining(byte_limit, bytes_sent), file.name))
                else:
                    raise UnsupportedModelInput(f'Model has no calibration attachment adapter for {file.suffix}')
                pending = sum(len(json.dumps(part, ensure_ascii=False).encode())
                              for part in content[part_start - 1:])
                _size_remaining(byte_limit, bytes_sent + pending)
        else:
            manifest, pages = data, linked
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
        receipt.append({**label, 'source': ref['source'], 'index': ref['index'], 'file': value,
                        **({'role': input_role(row, ref)} if contract else {})})
    if contract:
        receipt.insert(0, {'kind': 'assessment_input_contract', 'schema': contract['schema'],
                           'template_id': contract['template_id'],
                           'target_capability': contract['target_capability'],
                           'allowed_roles': contract['allowed_roles'],
                           'required_roles': contract['required_roles']})
    return content, receipt


def _image_part(path, read_bytes, byte_limit, label):
    mime = image_type(path.name)
    if mime is None:
        raise ValueError(f'Model visual input is not a supported image: {label}')
    encoded = base64.b64encode(read_bytes(path, limit=byte_limit)).decode()
    return {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{encoded}'}}


def _size_remaining(limit, sent):
    remaining = limit - sent
    if remaining <= 0:
        raise ValueError('Public observations exceed the configured model input byte budget')
    return remaining


def _sensor_support(manifest, config, representation):
    allowed = config.get('observation_adapters', {}).get(representation, [])
    if manifest['sensor'] not in allowed:
        raise UnsupportedModelInput(f'Model has no {representation} adapter enabled for {manifest["sensor"]}')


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
            raise UnsupportedModelInput(f'{manifest["sensor"]} exceeds model sensor table capacity; use a supported file adapter')
        values.append({'page': path.name, 'rows': array.tolist()})
    return {'type': 'text', 'text': json.dumps({'sensor_manifest': manifest, 'data_pages': values},
                                               ensure_ascii=False, allow_nan=False)}


def _files(manifest, pages, config, read_bytes, max_bytes):
    _sensor_support(manifest, config, 'sensor_files')
    if config.get('api') != 'openai-responses':
        raise UnsupportedModelInput('Sensor file input requires a configured Responses file adapter')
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
