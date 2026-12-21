import * as THREE from 'three';
import {GLTFLoader} from 'three/addons/loaders/GLTFLoader.js';
import {GLTFExporter} from 'three/addons/exporters/GLTFExporter.js';
import {objectReuse, publicationKey} from './object_cache.mjs';

const zUp = v => [v.x, -v.z, v.y];
async function save(name, data) {
  const url = await new Promise((resolve,reject)=>{
    const reader = new FileReader();
    reader.onload = ()=>resolve(reader.result);
    reader.onerror = ()=>reject(reader.error);
    reader.readAsDataURL(new Blob([data]));
  });
  await window.writeArtifact(name,url.split(',')[1]);
}
const json = (name,value)=>save(name,JSON.stringify(value,null,2));
const png = (name,canvas)=>window.writeArtifact(name,canvas.toDataURL().split(',')[1]);

function cameraRecord(camera,index) {
  if (!camera.isPerspectiveCamera || camera.view?.enabled || camera.filmOffset) throw Error('Expected centered perspective camera');
  const position = camera.getWorldPosition(new THREE.Vector3());
  const up = new THREE.Vector3(0,1,0).transformDirection(camera.matrixWorld);
  const targets = camera.userData.required_object_ids;
  return {id: camera.userData.benchforge?.id || 'view_' + index, position: zUp(position),
    target: zUp(camera.getWorldDirection(new THREE.Vector3()).add(position)),
    up: zUp(up), horizontal_aperture_mm: 36, focal_length_mm: 18 * camera.projectionMatrix.elements[0],
    ...(targets?.length ? {required_object_ids: targets} : {})};
}

function lightingRecord(scene, renderer) {
  const lights = [];
  scene.traverseVisible(light => {
    if (!light.isLight) return;
    const row = {type: light.type, color: light.color.toArray(), intensity: light.intensity,
      position_m: zUp(light.getWorldPosition(new THREE.Vector3())), casts_shadow: light.castShadow};
    if (light.target) row.target_m = zUp(light.target.getWorldPosition(new THREE.Vector3()));
    if (light.groundColor) row.ground_color = light.groundColor.toArray();
    for (const key of ['distance', 'decay', 'angle', 'penumbra', 'width', 'height']) {
      if (typeof light[key] === 'number') row[key] = light[key];
    }
    if (light.shadow) row.shadow_map_size = light.shadow.mapSize.toArray();
    lights.push(row);
  });
  return {lights, environment_map: Boolean(scene.environment),
    environment_intensity: scene.environmentIntensity, tone_mapping: renderer.toneMapping,
    tone_mapping_exposure: renderer.toneMappingExposure, output_color_space: renderer.outputColorSpace};
}

function isAuxiliaryObject(node) {
  const spec = node.userData.benchforge || {};
  return node.isHelper || node.type?.endsWith('Helper') || node.userData.marker === true
    || node.userData.auxiliary === true || spec.metadata?.auxiliary === true
    || [spec.id, node.name].some(id => /^(?:marker_p_\d+(?:_|$)|(?:measurement|calibration|annotation|debug)_(?:marker|pin|helper)(?:_|$))/i.test(id || ''));
}

function stripAuxiliaryObjects(scene, entities, cameras) {
  const removed = new Set();
  const removedIds = new Set();
  scene.traverse(node => {
    if (!isAuxiliaryObject(node)) return;
    node.traverse(child => {
      removed.add(child);
      const id = child.userData.benchforge?.id || child.name;
      if (id) removedIds.add(id);
    });
  });
  for (const camera of cameras) {
    const targets = camera.userData.required_object_ids;
    if (!targets?.some(id => removedIds.has(id))) continue;
    const retained = targets.filter(id => !removedIds.has(id));
    if (!retained.length) {
      throw Error('Bind camera coverage to real objects before publication: ' + targets.join(', '));
    }
    camera.userData.required_object_ids = retained;
  }
  for (const node of removed) {
    if (!removed.has(node.parent)) node.removeFromParent();
  }
  return entities.filter(node => !removed.has(node));
}

async function publish({scene,cameras,entities=scene.children,program={}},renderer,width) {
  const objects=[], sources=[], imports=[], table=[];
  const owners=new Map();
  const exporter=new GLTFExporter();
  const glbPublish = {exported: [], reused: []};
  const ids=new Set();
  for(const node of entities) {
    const meshes=[];
    node.traverseVisible(child=>{if(child.isMesh) meshes.push(child)});
    if(!meshes.length || node.userData.background) continue;
    const spec=node.userData.benchforge || {};
    const id=spec.id || node.name;
    if(!/^[A-Za-z_][A-Za-z_0-9]{0,63}$/.test(id) || ids.has(id)) throw Error('Give distinct objects stable names: '+id);
    ids.add(id);
    const group=new THREE.Group();
    for(const m of meshes) {
      if(owners.has(m) || m.isSkinnedMesh || m.isBatchedMesh) {
        throw Error('Publish a rigid mesh snapshot for overlapping, skinned or batched geometry: '+id);
      }
      owners.set(m,objects.length+1);
      for (let instance = 0; instance < (m.isInstancedMesh ? m.count : 1); instance++) {
        const part = new THREE.Mesh(m.geometry, m.material);
        part.matrixAutoUpdate = false;
        part.matrix.copy(m.matrixWorld);
        if (m.isInstancedMesh) {
          const local = new THREE.Matrix4();
          m.getMatrixAt(instance, local);
          part.matrix.multiply(local);
        }
        group.add(part);
      }
    }
    const bounds=new THREE.Box3().setFromObject(group,true);
    const center=bounds.getCenter(new THREE.Vector3());
    const size=zUp(bounds.getSize(new THREE.Vector3())).map(Math.abs);
    if(!size.every(x=>Number.isFinite(x)&&x>0)) throw Error('Give physical surfaces thickness: '+id);
    group.position.copy(center).negate();
    group.updateMatrixWorld(true);
    const mesh='meshes/'+id+'.glb';
    const key = await publicationKey(group);
    if (key && await window.reuseThreejsGlb(id, key)) {
      glbPublish.reused.push(id);
    } else {
      const data = await exporter.parseAsync(group, {binary:true});
      const encoded = new Uint8Array(data);
      if (key && typeof encoded.toBase64 === 'function') {
        await window.publishThreejsGlb(id, key, encoded.toBase64());
      } else {
        await save(id+'.glb', data);
      }
      glbPublish.exported.push(id);
    }
    const label=spec.label || node.name || id;
    objects.push({label,support:'ground',dynamic:false,mass_kg:0,...spec,id,kind:'mesh',size,
      xy:zUp(center).slice(0,2),base_z:bounds.min.y});
    sources.push({object_id:id,mesh,center_m:zUp(center),asset_transform:new THREE.Matrix4().identity().toArray().reduce((a,v,i)=>{
      if(i%4===0)a.push([]);
      a.at(-1).push(v);return a;
    },[]),yaw_deg:0});
    imports.push({object_id:id,mesh,authored_surface:true,request:{source_mesh:mesh,source_frame:'y_up',label}});
    table.push({object_id:id,pixel_id:objects.length});
  }
  if(!objects.length || objects.length>512) throw Error('Expected 1–512 semantic entities. Group parts by object.');
  const byId=new Map(objects.map(o=>[o.id,o]));
  for(const o of objects) if(o.support!=='ground'){
    const parent=byId.get(o.support);
    if(!parent) throw Error('Unknown support '+o.support);
    o.base_z-=sources[objects.indexOf(parent)].center_m[2]+parent.size[2]/2;
  }
  const data={schema:'benchforge.scene/v2',scene_id:'scene',title:'Three.js',assumptions:[],
    ...program,objects,cameras:cameras.map(cameraRecord)};
  await json('scene_program.json',data);
  await json('render_source.json',{scene_id:data.scene_id,objects:sources});
  await json('camera.json',{camera:data.cameras[0]});
  const views = [];
  for (const [index, camera] of cameras.entries()) {
    const prefix = index ? `view_${index}_` : '';
    await save(prefix + 'ids.raw', await instancePixels(scene, camera, renderer, width, owners));
    views.push({camera_id: data.cameras[index].id, rgb: index ? `view_${index}.png` : 'rgb.png',
      object_ids: prefix + 'object_ids.png'});
  }
  await json('manifest.json',{schema:'benchforge.pbr-first-build/v1',renderer:'threejs',scene_id:data.scene_id,
    camera_id:data.cameras[0].id,camera:'camera.json',program:'scene_program.json',width,height:width,
    rgb:'rgb.png',object_ids:'object_ids.png',objects:table,mesh_imports:imports,views,
    lighting:lightingRecord(scene, renderer)});
  return glbPublish;
}

async function instancePixels(scene, camera, renderer, width, owners, depth = false, doubleSided = false, prefix = '') {
  // An odd scale preserves every pixel center while improving subpixel
  // precision for the small triangles in low-resolution exposure probes.
  const scale = depth && width <= 256 ? 9 : 1;
  const size = width * scale;
  const target = new THREE.WebGLRenderTarget(size, size);
  if (depth) target.depthTexture = new THREE.DepthTexture(size, size, THREE.UnsignedIntType);
  const background = scene.background;
  const fog = scene.fog;
  const originals = [];
  scene.background=new THREE.Color(0);
  scene.fog=null;
  scene.traverseVisible(node=>{
    if(!node.isMesh) {
      if(node.isPoints || node.isLine || node.isSprite) {
        originals.push([node, node.visible, undefined]);
        node.visible=false;
      }
      return;
    }
    originals.push([node, node.visible, node.material]);
    if(!owners.has(node)){node.visible=false;return;}
    const index=owners.get(node);
    // Keep alpha-cutout silhouettes without letting a base-color texture change the ID.
    const make = source => {
      const material = new THREE.MeshBasicMaterial({
        color: new THREE.Color((index & 255) / 255, (index >> 8) / 255, 0),
        side: doubleSided ? THREE.DoubleSide : source.side, toneMapped: false, alphaTest: source.alphaTest,
        alphaMap: source.alphaMap, map: source.alphaTest > 0 ? source.map : null,
        opacity: source.alphaTest > 0 ? source.opacity : 1, blending: THREE.NoBlending,
      });
      material.onBeforeCompile = shader => {
        shader.fragmentShader = shader.fragmentShader.replace('#include <map_fragment>', `
          #ifdef USE_MAP
            diffuseColor.a *= texture2D(map, vMapUv).a;
          #endif
        `).replace('#include <color_fragment>', '');
      };
      return material;
    };
    node.material=Array.isArray(node.material)?node.material.map(make):make(node.material);
  });
  renderer.setRenderTarget(target);
  renderer.render(scene,camera);
  const pixels = new Uint8Array(size * size * 4);
  renderer.readRenderTargetPixels(target, 0, 0, size, size, pixels);
  if (scale > 1) {
    const center = Math.floor(scale / 2);
    const ids = new Uint32Array(pixels.buffer);
    for (let y = 0; y < width; y++) {
      for (let x = 0; x < width; x++) {
        ids[y * width + x] = ids[(y * scale + center) * size + x * scale + center];
      }
    }
  }
  if (depth) {
    const metric = new THREE.WebGLRenderTarget(width, width, {type: THREE.FloatType, depthBuffer: false});
    const material = new THREE.ShaderMaterial({
      uniforms: {depthMap: {value: target.depthTexture}, near: {value: camera.near}, far: {value: camera.far}},
      vertexShader: 'varying vec2 tex; void main(){tex=uv; gl_Position=vec4(position.xy,0.,1.);}',
      fragmentShader: 'varying vec2 tex; uniform highp sampler2D depthMap; uniform float near,far; void main(){float d=texture2D(depthMap,tex).r; gl_FragColor=vec4(near*far/(far-d*(far-near)),0.,0.,1.);}'
    });
    const quad = new THREE.Mesh(new THREE.PlaneGeometry(2, 2), material);
    quad.frustumCulled = false;
    const pass = new THREE.Scene();
    pass.add(quad);
    renderer.setRenderTarget(metric);
    renderer.render(pass, new THREE.Camera());
    const values = new Float32Array(width * width * 4);
    renderer.readRenderTargetPixels(metric, 0, 0, width, width, values);
    // Readback is RGBA; only R holds optical-axis depth.
    for (let i = 0; i < width * width; i++) values[i] = values[i * 4];
    await save(prefix + 'depth.raw', new Uint8Array(values.buffer, 0, width * width * 4));
    quad.geometry.dispose();
    material.dispose();
    metric.dispose();
  }
  renderer.setRenderTarget(null);
  target.dispose();
  scene.background = background;
  scene.fog = fog;
  for (const [node, visible, material] of originals) {
    node.visible = visible;
    if (material === undefined || node.material === material) continue;
    for (const replacement of [node.material].flat()) replacement.dispose();
    node.material = material;
  }
  return pixels.subarray(0, width * width * 4);
}

// USD supplies row-vector, Z-up object poses. Three.js uses column-vector Y-up.
const toYUp = new THREE.Matrix4().makeRotationX(-Math.PI / 2);
const toZUp = new THREE.Matrix4().makeRotationX(Math.PI / 2);

async function loadReplacement(file) {
  const chunkSize = 8 * 1024 * 1024;
  let bytes;
  let offset = 0;
  do {
    const response = await fetch('/' + file, {
      cache: 'no-store',
      headers: {Range: `bytes=${offset}-${offset + chunkSize - 1}`},
    });
    const range = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(response.headers.get('content-range'));
    if (response.status !== 206 || !range || Number(range[1]) !== offset) {
      throw Error(`Missing GLB range at byte ${offset} for ${file}`);
    }
    const chunk = new Uint8Array(await response.arrayBuffer());
    bytes ??= new Uint8Array(Number(range[3]));
    if (chunk.length === 0 || offset + chunk.length !== Number(range[2]) + 1 ||
        bytes.length !== Number(range[3])) {
      throw Error('Inconsistent GLB range for ' + file);
    }
    bytes.set(chunk, offset);
    offset += chunk.length;
  } while (offset < bytes.length);
  return (await new GLTFLoader().parseAsync(bytes.buffer, '/')).scene;
}

async function synchronize(result, capture) {
  const {scene, entities=scene.children} = result;
  const owners = new Map();
  const objectTable = new Map(capture.objects.map(object => [object.id, object]));
  for (const node of [...entities]) {
    const id = node.userData.benchforge?.id || node.name;
    const object = objectTable.get(id);
    if (!object) continue;
    objectTable.delete(id);
    if (!node.parent) throw Error('Capture entity has no scene parent: ' + id);
    const usd = new THREE.Matrix4().fromArray(object.world_transform.flat());
    const world = toYUp.clone().multiply(usd).multiply(toZUp);
    let visual = node;
    if (object.replacement) {
      const replacement = object.replacement;
      visual = await loadReplacement(replacement.file);
      // glTF does not store the Three.js shadow flags.
      const authored = [];
      node.traverseVisible(child => { if (child.isMesh) authored.push(child); });
      const meshes = [];
      visual.traverseVisible(child => { if (child.isMesh) meshes.push(child); });
      const cast = authored.some(child => child.castShadow);
      const receive = authored.some(child => child.receiveShadow);
      meshes.forEach((child, index) => {
        const source = meshes.length === authored.length ? authored[index] : null;
        child.castShadow = source?.castShadow ?? cast;
        child.receiveShadow = source?.receiveShadow ?? receive;
      });
      node.parent.add(visual);
      node.visible = false;
      const local = new THREE.Matrix4().set(...replacement.transform.flat());
      world.multiply(toYUp).multiply(local);
      if (replacement.source_frame === 'y_up') world.multiply(toZUp);
    } else {
      const authored = new THREE.Vector3(...object.authored_center_m).applyMatrix4(toYUp);
      world.multiply(new THREE.Matrix4().makeTranslation(-authored.x, -authored.y, -authored.z));
      world.multiply(node.matrixWorld);
    }
    visual.matrixAutoUpdate = false;
    visual.matrix.copy(visual.parent.matrixWorld.clone().invert().multiply(world));
    visual.traverseVisible(child => {
      if (!child.isMesh) return;
      if (owners.has(child)) throw Error('Capture has overlapping entity ownership: ' + id);
      owners.set(child, object.pixel_id);
    });
  }
  if (objectTable.size) throw Error('Missing Three.js capture entities: ' + [...objectTable.keys()].join(', '));
  scene.updateMatrixWorld(true);
  return owners;
}

async function captureSettled(result, renderer, width) {
  const response = await fetch('/benchforge_capture.json');
  if (!response.ok) throw Error('Frozen capture state is unavailable');
  const capture = await response.json();
  if (capture.expected_lighting && JSON.stringify(lightingRecord(result.scene, renderer)) !== JSON.stringify(capture.expected_lighting)) {
    throw Error('Frozen authored lights or display settings changed during replay');
  }
  const owners = await synchronize(result, capture);
  const views = capture.views || [{...capture, prefix: ''}];
  if (views.length < 1 || views.length > 32) throw Error('Invalid frozen camera batch');
  const prefixes = views.map(view => view.prefix);
  if (prefixes.some(prefix => typeof prefix !== 'string' || (prefix !== '' && !/^view_[0-9]+_$/.test(prefix)))
      || new Set(prefixes).size !== views.length) throw Error('Invalid capture view prefix');
  renderer.setSize(width, width);
  return {capturePrefixes: prefixes, async renderView(index) {
    const view = views[index];
    const prefix = view.prefix;
    const camera = new THREE.PerspectiveCamera(view.fov_degrees, 1, capture.near_m, capture.far_m);
    const nativeCamera = new THREE.Matrix4().set(...view.camera_world.flat());
    const cameraWorld = toYUp.clone().multiply(nativeCamera);
    camera.matrixAutoUpdate = false;
    camera.matrix.copy(cameraWorld);
    camera.updateMatrixWorld(true);
    renderer.render(result.scene, camera);
    // Geometry and lights are frozen, and every view uses the same layers.
    // Keep the RGB shadow maps across views and out of the ID/depth pass.
    renderer.shadowMap.autoUpdate = false;
    await png(prefix + 'rgb.png', renderer.domElement);
    await save(prefix + 'ids.raw', await instancePixels(result.scene, camera, renderer, width, owners, true,
      capture.geometry_witness, prefix));
  }};
}


// Some scene audits query the same camera grid once per object. Share those
// intersections only for an explicitly read-only pass over an unchanged scene.
function sceneAudit() {
  let pass;
  class AuditRaycaster extends THREE.Raycaster {
    intersectObjects(objects, recursive = true, target) {
      if (!pass || objects !== pass.objects || recursive !== true || target !== undefined) {
        return super.intersectObjects(objects, recursive, target);
      }
      const {origin, direction} = this.ray;
      const key = JSON.stringify([origin.toArray(), direction.toArray(), this.near, this.far,
        this.layers.mask, this.params, this.camera?.uuid]);
      if (!pass.rays.has(key)) {
        const found = super.intersectObjects(objects, true);
        if (pass.rays.size < 4096) pass.rays.set(key, found);
        return [...found];
      }
      pass.reused++;
      return [...pass.rays.get(key)];
    }
  }
  const audit = (scene, inspect) => {
    const previous = pass;
    pass = {objects: scene.children, rays: new Map(), reused: 0};
    try {
      return inspect();
    } finally {
      audit.reused += pass.reused;
      pass = previous;
    }
  };
  audit.reused = 0;
  return {audit, authoringThree: {...THREE, Raycaster: AuditRaycaster}};
}

export async function run({entry,width,action}) {
  const renderer=new THREE.WebGLRenderer({antialias:true,preserveDrawingBuffer:true});
  renderer.shadowMap.enabled=true;
  renderer.shadowMap.type=THREE.PCFSoftShadowMap;
  renderer.toneMapping=THREE.ACESFilmicToneMapping;
  const buildStart = performance.now();
  const module=await import('/'+entry);
  const {object, summary} = objectReuse({entry,action});
  const {audit, authoringThree} = sceneAudit();
  const result=await module.default({THREE:authoringThree,renderer,width,object,audit});
  const {scene,cameras=[result.camera]}=result;
  if (action === 'publish' || action === 'capture') {
    result.entities = stripAuxiliaryObjects(scene, result.entities ?? scene.children, cameras);
  }
  scene.updateMatrixWorld(true);
  const buildMs = Math.round(performance.now() - buildStart);
  const reuse = summary.built.length || summary.reused.length ? {objectBuild:summary} : {};
  if (audit.reused) reuse.auditRaysReused = audit.reused;
  const renderStart = performance.now();
  if (action === 'capture') {
    return {action, width, buildMs, ...await captureSettled(result, renderer, width)};
  }
  renderer.setSize(width,width);
  for(const [i,camera] of cameras.entries()) {
    camera.aspect=1;
    camera.updateProjectionMatrix();
    camera.updateMatrixWorld(true);
    renderer.render(scene,camera);
    await png(i?'view_'+i+'.png':'rgb.png',renderer.domElement);
    if(!i && action==='compare'){
      const image=new Image();
      image.src='/reference.png';
      await image.decode();
      const canvas=document.createElement('canvas');
      canvas.width=width*2;
      canvas.height=width;
      const ctx=canvas.getContext('2d');
      ctx.drawImage(image,0,0,width,width);
      ctx.drawImage(renderer.domElement,width,0);
      await png('compare.png',canvas);
    }
    if(action==='preview'||action==='compare') break;
  }
  const renderMs = Math.round(performance.now() - renderStart);
  const publishStart = performance.now();
  const glbPublish = action === 'publish' ? await publish({...result,cameras},renderer,width) : null;
  return {action,width,triangles:renderer.info.render.triangles,buildMs,renderMs,...reuse,
    ...(glbPublish ? {glbPublish, publishMs: Math.round(performance.now() - publishStart),
      capturePrefixes: cameras.map((_camera, index) => index ? `view_${index}_` : '')} : {})};
}
