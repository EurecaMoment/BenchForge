import fs from 'node:fs/promises';
import path from 'node:path';
import {inside} from '../../host/session_scope.mjs';

const PARAMETER_STEPS = {
  'C01-T01': ['p, q = objects[0].center, objects[1].center', 'answer_m = math.dist(p, q)'],
  'C01-T02': ['p, q = objects[0], objects[1]', 'answer_m = max(0, math.dist(p.center, q.center) - p.radius - q.radius)'],
  'C01-T03': ['distance_m = math.dist(objects[0].center, objects[1].center)', 'answer = distance_m * (100 if requested_unit == "cm" else 1)'],
  'C04-T01': ['anchor, *candidates = objects', 'ordered = sorted((math.dist(anchor.center, o.center), o.id) for o in candidates)', 'answer = ordered[0][1]'],
  'C04-T02': ['anchor, *candidates = objects', 'ordered = sorted((math.dist(anchor.center, o.center), o.id) for o in candidates)', 'answer = [id for distance, id in ordered]'],
  'C04-T03': ['anchor, *candidates = objects', 'bucket = floor(math.dist(anchor.center, object.center) / epsilon)', 'answer = [sorted(ids_in_bucket) for bucket in sorted(buckets)]'],
  'C43-T01': ['answer_s = distance / speed'],
  'C43-T02': ['answer_m = sum(segment.speed * segment.duration for segment in segments)'],
  'C44': ['answer_s = (sqrt(v0² + 2 × gravity × height) − v0) / gravity'],
  'P001': ['area(points) = abs(Σ(xᵢyᵢ₊₁ − xᵢ₊₁yᵢ)) / 2', 'net_area = area(boundary) − Σ area(hole)', 'answer = region with the largest net_area'],
  'P002-T01': ['answer = visible_boxes[0]'],
  'P002-T02': ['answer = [{box: b, class: "disk", confidence: 1.0} for b in visible_boxes]'],
};
const NATIVE_STEPS = {
  'native-camera-distance/v1': ['camera_origin = T_world_camera_usd[3][:3]', 'object_center = entities[entity_id].current_center', 'answer_m = math.dist(camera_origin, object_center)'],
  'native-camera-depth-order/v1': ['origin = transform[3][:3]', 'forward = −transform[2][:3]', 'depth_A, depth_B = dot(center_A − origin, forward), dot(center_B − origin, forward)', 'Δ = depth_A − depth_B', '|Δ| ≤ epsilon → equal · Δ < 0 → smaller · Δ > 0 → larger'],
  'native-pixel-depth-groups/v1': ['z(point) = depth[row, column] where valid[row, column]', 'near = sort_by_z(point for point in points if z(point) < z(reference))', 'far = sort_by_z(point for point in points if z(point) > z(reference))', 'answer = [near, far]'],
  'native-mesh-axis/v1': ['Project mesh vertices of the actual rendering surface onto local axes after object settling.', 'span(axis) = max(projected_coordinate) − min(projected_coordinate)', 'answer_m = span(requested_axis)'],
  'native-longest-span/v1': ['Project grid vertices onto the local axes of the settled object. For validated axis-aligned native geometry, directly read the bounding box from the inspection receipt.', 'span(axis) = max(projected_coordinate) − min(projected_coordinate)', 'answer_cm = 100 × max(span(X), span(Y), span(Z))'],
  'native-mesh-size-order/v1': ['L(entity) = max(local_span_X, local_span_Y, local_span_Z)', 'Require |L(A) − L(B)| > epsilon.', 'answer = A if L(A) > L(B) else B'],
  'native-center-count/v1': ['anchor = objects[parameters.anchor].center', 'answer = sum(math.dist(anchor, object.center) <= radius for each candidate except anchor)'],
};

const objectValue = value => value && typeof value === 'object' && !Array.isArray(value);
const sourceLabel = file => typeof file === 'string' ? path.basename(file) : undefined;

function pointerValue(data, pointer) {
  if (pointer === '') return data;
  if (typeof pointer !== 'string' || !pointer.startsWith('/')) return undefined;
  for (const part of pointer.slice(1).split('/')) {
    const key = part.replaceAll('~1','/').replaceAll('~0','~');
    if (!data || typeof data !== 'object' || !Object.hasOwn(data,key)) return undefined;
    data = data[key];
  }
  return data;
}

async function smallJson(file, signal) {
  const stat = await fs.stat(file);
  if (!stat.isFile() || stat.size > 8 * 1024 * 1024) return null;
  return JSON.parse(await fs.readFile(file,{encoding:'utf8',signal}));
}

async function frozenCollection(directory, root, provenance, jsonLines, signal) {
  if (path.basename(path.dirname(directory)) !== 'questions' || path.basename(path.dirname(path.dirname(directory))) !== 'steps') return {};
  const result = await inside(root,path.resolve(directory,'../../collection/result.json'));
  const receipt = await smallJson(result,signal);
  if (!receipt?.evidence || receipt.state !== 'completed') return {};
  const evidence = await inside(root,receipt.evidence);
  for await (const {row} of jsonLines(evidence,signal)) {
    if (row.provenance?.path === provenance.path && row.answer_selector === provenance.answer_selector) {
      return {versions:receipt.source_versions, record:row};
    }
  }
  return {};
}

async function referenceValues(inputs, versions, artifacts, provenance, signal) {
  const rows=[];
  const docs=new Map();
  const task=provenance.task_id, revision=provenance.revision;
  const base=typeof artifacts === 'string' && /^sf_[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+$/.test(task || '') &&
    Number.isSafeInteger(revision) && revision >= 0 ? path.join(artifacts,task,'revision_'+revision,'capture') : null;
  async function visit(node, keys) {
    if (!node || typeof node !== 'object' || rows.length >= 100) return;
    if (typeof node.selector === 'string') {
      const origin={input:keys.join('.'),file:sourceLabel(node.path || node.artifact),selector:node.selector};
      rows.push(origin);
      const file=node.path;
      if (!base || typeof file !== 'string' || path.dirname(file) !== base || !Array.isArray(versions?.[file])
        || !/^(?:evidence|view_\d+)\.json$/.test(path.basename(file))) return;
      if (!docs.has(file)) {
        let data;
        try {
          if (await fs.realpath(file) === file) {
            const stat=await fs.stat(file,{bigint:true});
            if (Number(stat.size) === versions[file][0] && Number(stat.mtimeNs) === versions[file][1]) data=await smallJson(file,signal);
          }
        } catch (error) {if (error.name === 'AbortError') throw error;}
        docs.set(file,data);
      }
      const value=pointerValue(docs.get(file),node.selector);
      if (value !== undefined) origin.value=value;
      return;
    }
    for (const [key, value] of Object.entries(node)) await visit(value,[...keys,key]);
  }
  await visit(inputs,[]);
  return rows;
}

/** Project a single accepted answer with its actual computation and bound input fields. */
export async function answerDerivation({authority, directory, root, jsonLines, artifacts, signal}) {
  const provenance=objectValue(authority.source_provenance) ? authority.source_provenance : {};
  const derivation=objectValue(provenance.derivation) ? provenance.derivation : {};
  const parameterOracle=derivation.oracle === 'parameter-oracle/v1' || provenance.generator === 'pipeline-program-v1';
  const steps=parameterOracle ? PARAMETER_STEPS[authority.template_id] || PARAMETER_STEPS[authority.template_id.split('-')[0]] :
    NATIVE_STEPS[derivation.oracle] || (provenance.answer_selector ? [
      'answer = JSON_POINTER(receipt, ' + JSON.stringify(provenance.answer_selector) + ')'
    ] : undefined);
  let frozen={};
  try {frozen=await frozenCollection(directory,root,provenance,jsonLines,signal);}
  catch (error) {if (error.name === 'AbortError') throw error;}
  const parameters = authority.parameters || frozen.record?.parameters;
  let bindings = derivation.inputs;
  const annotationPath = provenance.annotation_source;
  const frame=derivation.frame_id;
  const object=derivation.entity_id;
  if (derivation.oracle === 'native-camera-distance/v1' && /^view_\d+$/.test(frame) && typeof object === 'string') {
    const dir = path.dirname(annotationPath || '.');
    bindings={camera:{path:path.join(dir,frame+'.json'),selector:'/camera/T_world_camera_usd/3'},
      center:{path:annotationPath,selector:'/entities/'+object.replaceAll('~','~0').replaceAll('/','~1')+'/current_center'}};
  }
  const extent = ['native-mesh-axis/v1', 'native-longest-span/v1', 'native-mesh-size-order/v1'].includes(derivation.oracle);
  if (extent && typeof annotationPath === 'string') {
    const ids = typeof object === 'string' ? [object] : [parameters?.A, parameters?.B].filter(id => typeof id === 'string');
    bindings = Object.fromEntries(ids.map(id => {
      const prefix = '/entities/' + id.replaceAll('~', '~0').replaceAll('/', '~1');
      return [id, {
        prim: {path: annotationPath, selector: prefix + '/prim_path'},
        transform: {path: annotationPath, selector: prefix + '/world_transform'},
      }];
    }));
  }
  const inputs = await referenceValues(bindings, frozen.versions, artifacts, provenance, signal);
  if (extent && typeof annotationPath === 'string') {
    const captureDirectory = path.dirname(annotationPath);
    const geometry = Object.keys(frozen.versions || {}).find(file =>
      path.dirname(file) === captureDirectory && /^(native_geometry|scene)\.usdc$/.test(path.basename(file)));
    if (geometry) inputs.push({input: 'mesh', file: sourceLabel(geometry)});
    else if (bindings) {
      const bounds = Object.fromEntries(Object.entries(bindings).map(([id, fields]) =>
        [id, {bounds: {...fields.prim, selector: fields.prim.selector.replace(/prim_path$/, 'world_aabb')}}]));
      inputs.push(...await referenceValues(bounds, frozen.versions, artifacts, provenance, signal));
    }
  }
  if (derivation.oracle === 'native-pixel-depth-groups/v1' && /^view_\d+$/.test(frame) && typeof annotationPath === 'string') {
    const dir = path.dirname(annotationPath);
    for (const channel of ['depth', 'valid']) {
      const file = [frame + '_' + channel + '.npy.zst', frame + '_' + channel + '.npy']
        .find(name => Object.hasOwn(frozen.versions || {}, path.join(dir, name)));
      if (file) inputs.push({input: channel, file, selector: '[row, column]'});
    }
    const points = [parameters?.reference, ...(Array.isArray(parameters?.points) ? parameters.points : [])];
    for (const point of points.filter(Boolean)) {
      inputs.push({input: point.id, selector: '[' + point.row + ', ' + point.column + ']', value: [point.row, point.column]});
    }
  }
  if (provenance.generator === 'pipeline-program-v1' && typeof authority.source === 'string') {
    const sourcePath = path.resolve(directory, authority.source);
    const expected = path.join(directory, 'authority', 'sources');
    if (path.dirname(sourcePath) === expected && await inside(root, sourcePath) === sourcePath) {
      const world = await smallJson(sourcePath, signal);
      const used = ['objects', 'epsilon', 'requested_unit', 'distance', 'speed', 'segments', 'v0',
        'gravity', 'height', 'regions', 'visible_boxes'];
      for (const key of used.filter(name => Object.hasOwn(world || {}, name))) {
        inputs.push({input: key, file: sourceLabel(sourcePath), selector: '/' + key, value: world[key]});
      }
    }
  }
  const extras=Object.fromEntries(Object.entries({frame,entity:object,episode:provenance.native_episode_id})
    .filter(([,value])=>typeof value === 'string'));
  return {answer:authority.answer, oracle:derivation.oracle || authority.oracle_version,
    source:sourceLabel(provenance.path || authority.source), selector:provenance.answer_selector,
    source_kind:provenance.kind, steps, inputs, ...extras,
    parameters,
    scoring:authority.scoring_contract, tolerance:authority.tolerance};
}
