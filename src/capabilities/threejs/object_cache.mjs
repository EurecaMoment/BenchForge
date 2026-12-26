import * as THREE from 'three';

const VERSION = 1;
const MATERIALS = new Set(['MeshBasicMaterial', 'MeshStandardMaterial', 'MeshPhysicalMaterial']);
const OBJECTS = new Set(['Group', 'Object3D', 'Mesh']);
const GEOMETRY_ARRAYS = new Map([
  Float32Array, Float64Array, Uint32Array, Uint16Array, Uint8Array, Uint8ClampedArray,
  Int32Array, Int16Array, Int8Array,
].map(type => [type.name, type]));

function encodeAttribute(attribute, encodeBytes) {
  const {array, itemSize, normalized, usage, name, gpuType} = attribute;
  if (attribute.isInterleavedBufferAttribute || attribute.isFloat16BufferAttribute ||
      !GEOMETRY_ARRAYS.has(array?.constructor.name)) throw Error('Unsupported geometry attribute');
  const bytes = new Uint8Array(array.buffer, array.byteOffset, array.byteLength);
  return {type: array.constructor.name, bytes: encodeBytes(bytes), itemSize, normalized, usage, name, gpuType};
}

function decodeAttribute({type, bytes, itemSize, normalized, usage, name, gpuType}) {
  const array = new (GEOMETRY_ARRAYS.get(type))(Uint8Array.fromBase64(bytes).buffer);
  const attribute = new THREE.BufferAttribute(array, itemSize, normalized);
  attribute.setUsage(usage);
  attribute.name = name;
  attribute.gpuType = gpuType;
  return attribute;
}

function encodeGeometry(geometry, encodeBytes) {
  if (Object.keys(geometry.morphAttributes).length) throw Error('Unsupported morph geometry');
  return {
    uuid: geometry.uuid, name: geometry.name, userData: geometry.userData,
    groups: geometry.groups, drawRange: geometry.drawRange,
    index: geometry.index && encodeAttribute(geometry.index, encodeBytes),
    attributes: Object.fromEntries(Object.entries(geometry.attributes).map(
      ([name, attribute]) => [name, encodeAttribute(attribute, encodeBytes)])),
  };
}

function decodeGeometry(row) {
  const geometry = new THREE.BufferGeometry();
  geometry.uuid = row.uuid;
  geometry.name = row.name;
  geometry.userData = row.userData;
  geometry.groups = row.groups;
  geometry.setDrawRange(row.drawRange.start, row.drawRange.count ?? Infinity);
  if (row.index) geometry.setIndex(decodeAttribute(row.index));
  for (const [name, attribute] of Object.entries(row.attributes)) {
    geometry.setAttribute(name, decodeAttribute(attribute));
  }
  return geometry;
}

function serializeObject(object, {encodeBytes = bytes => bytes.toBase64(), encodeImage} = {}) {
  const meta = {geometries: {}, materials: {}, textures: {}, images: {}, shapes: {}};
  const transforms = {};
  const geometries = new Map();
  const materials = new Map();
  object.traverse(node => {
    if (!OBJECTS.has(node.type) || node.animations.length ||
        node.onBeforeRender !== THREE.Object3D.prototype.onBeforeRender ||
        node.onAfterRender !== THREE.Object3D.prototype.onAfterRender ||
        node.onBeforeShadow !== THREE.Object3D.prototype.onBeforeShadow ||
        node.onAfterShadow !== THREE.Object3D.prototype.onAfterShadow ||
        node.customDepthMaterial || node.customDistanceMaterial || !node.matrixWorldAutoUpdate) {
      throw Error('Unsupported object behavior');
    }
    if (node.matrixAutoUpdate) node.updateMatrix();
    transforms[node.uuid] = [node.position.toArray(), node.quaternion.toArray(), node.scale.toArray(), node.rotation.order];
    if (!node.isMesh) return;
    if (node.raycast !== THREE.Mesh.prototype.raycast) throw Error('Unsupported mesh raycast');
    geometries.set(node.geometry.uuid, node.geometry);
    // Object3D serializes geometry references. Keep the actual mesh buffers below,
    // including authored rotations, deformations and edited vertex attributes.
    meta.geometries[node.geometry.uuid] = true;
    for (const material of [node.material].flat()) {
      if (!MATERIALS.has(material.type) || material.clippingPlanes?.length ||
          material.onBeforeCompile !== THREE.Material.prototype.onBeforeCompile ||
          material.customProgramCacheKey !== THREE.Material.prototype.customProgramCacheKey) {
        throw Error('Unsupported material behavior');
      }
      for (const texture of Object.values(material).filter(value => value?.isTexture)) {
        if (texture.isRenderTargetTexture || texture.isVideoTexture || texture.isCompressedTexture ||
            texture.isDataArrayTexture || texture.isData3DTexture || texture.isCubeTexture ||
            texture.mipmaps?.length || !texture.matrixAutoUpdate) throw Error('Unsupported texture');
        const {source} = texture;
        if (encodeImage && !meta.images[source.uuid]) {
          meta.images[source.uuid] = {uuid: source.uuid, url: encodeImage(source.data)};
        }
      }
      materials.set(material.uuid, material);
    }
  });
  const root = object.toJSON(meta).object;
  const materialState = Object.fromEntries([...materials].map(([id, material]) => [id, {
    colors: Object.fromEntries(Object.entries(material).filter(([, value]) => value?.isColor)
      .map(([name, color]) => [name, color.toArray()])),
    // Keep render state that Material.toJSON may omit.
    properties: Object.fromEntries(Object.entries(material).filter(([name, value]) =>
      name !== 'id' && name !== 'version' && ['number', 'boolean', 'string'].includes(typeof value))),
  }]));
  return {root, transforms, geometries: [...geometries.values()].map(geometry => encodeGeometry(geometry, encodeBytes)), materialState,
    materials: Object.values(meta.materials), textures: Object.values(meta.textures),
    images: Object.values(meta.images)};
}

// Identify the actual exporter input. Three.js assigns transient UUIDs even
// for identical meshes and recreates Source UUIDs when loading image textures.
export async function publicationKey(group) {
  try {
    const buffers = [];
    let length = 0;
    const encodeBytes = bytes => {
      length += bytes.byteLength;
      if (length > 256 * 1024 * 1024) throw Error('Published object cache budget exceeded');
      return [buffers.push(bytes) - 1, bytes.byteLength];
    };
    let canvas;
    const encodeImage = image => {
      if (!image?.width || !image?.height) throw Error('Missing texture image');
      const {width, height, data} = image;
      if (ArrayBuffer.isView(data)) {
        return [width, height, data.constructor.name, encodeBytes(new Uint8Array(
          data.buffer, data.byteOffset, data.byteLength))];
      }
      if (length + width * height * 4 > 256 * 1024 * 1024) throw Error('Published texture cache budget exceeded');
      canvas ??= new OffscreenCanvas(width, height);
      canvas.width = width;
      canvas.height = height;
      const context = canvas.getContext('2d', {willReadFrequently:true});
      context.drawImage(image, 0, 0, width, height);
      return [width, height, 'rgba', encodeBytes(context.getImageData(0, 0, width, height).data)];
    };
    const record = serializeObject(group, {encodeBytes, encodeImage});
    const ids = new Map();
    group.traverse(node => ids.set(node.uuid, ids.size));
    for (const list of [record.geometries, record.materials, record.textures, record.images]) {
      for (const row of list) ids.set(row.uuid, ids.size);
    }
    for (const key of ['transforms', 'materialState']) {
      record[key] = Object.entries(record[key]).map(([id, value]) => [ids.get(id), value]);
    }
    const metadata = JSON.stringify(['glb-v1', THREE.REVISION, record],
      (_name, value) => ids.has(value) ? ids.get(value) : value);
    // Only a compact cache identity crosses the browser boundary. Source
    // assets, exported GLBs and existing receipts are never re-read to key it.
    const input = await new Blob([metadata, '\n', ...buffers]).arrayBuffer();
    const signature = await crypto.subtle.digest('SHA-256', input);
    return new Uint8Array(signature).toHex();
  } catch {
    return null;
  }
}

async function restoreObject(record) {
  const loader = new THREE.ObjectLoader();
  const images = await loader.parseImagesAsync(record.images);
  const textures = loader.parseTextures(record.textures, images);
  const materials = loader.parseMaterials(record.materials, textures);
  for (const [id, {colors, properties}] of Object.entries(record.materialState)) {
    const material = materials[id];
    Object.assign(material, properties);
    // JSON represents the physical material's unbounded attenuation as null.
    // Restore Three.js's default before the object is rendered or re-keyed.
    if (material.isMeshPhysicalMaterial && properties.attenuationDistance === null) {
      material.attenuationDistance = Infinity;
    }
    for (const [name, channels] of Object.entries(colors)) material[name].fromArray(channels);
  }
  const geometries = Object.fromEntries(record.geometries.map(row => [row.uuid, decodeGeometry(row)]));
  const object = loader.parseObject(record.root, geometries, materials, textures, {});
  object.traverse(node => {
    const [position, rotation, scale, order] = record.transforms[node.uuid];
    node.rotation.order = order;
    node.position.fromArray(position);
    node.quaternion.fromArray(rotation);
    node.scale.fromArray(scale);
  });
  return object;
}

export function objectReuse({entry, action}) {
  const enabled = ['preview', 'compare', 'publish'].includes(action);
  const summary = {built: [], reused: [], uncached: []};
  const pending = new Set();
  const object = async (id, {inputs = null, files = []}, build) => {
    if (!/^[A-Za-z_][A-Za-z_0-9]{0,63}$/.test(id) || pending.has(id) ||
        typeof build !== 'function') throw Error('Use a unique stable Three.js object ID: ' + id);
    pending.add(id);
    let key;
    if (enabled && typeof Uint8Array.prototype.toBase64 === 'function') {
      const versions = await window.threejsObjectFiles(files);
      if (versions) {
        key = JSON.stringify([VERSION, THREE.REVISION, entry, inputs, versions, build.toString()],
          (_name, value) => typeof value === 'function' ? value.toString() : value);
        const cached = await window.readThreejsObject(id, key);
        if (cached) {
          try {
            const restored = await restoreObject(JSON.parse(cached));
            summary.reused.push(id);
            return restored;
          } catch {
            // Corrupt or incompatible snapshots have the same behavior as a cold build.
          }
        }
      }
    }
    const result = await build();
    if (!result?.isObject3D || result.parent) throw Error('Return a detached Three.js object: ' + id);
    summary.built.push(id);
    if (key) {
      try {
        const snapshot = JSON.stringify(serializeObject(result));
        if (await window.writeThreejsObject(id, key, snapshot)) return result;
      } catch {
        // Freely authored meshes and shaders remain valid on the ordinary build path.
      }
    }
    summary.uncached.push(id);
    return result;
  };
  return {object, summary};
}
