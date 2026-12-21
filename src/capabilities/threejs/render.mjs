import {createRequire} from 'node:module';
import {execFileSync} from 'node:child_process';
import path from 'node:path';
import fs from 'node:fs/promises';
import {constants, createWriteStream} from 'node:fs';
import {pipeline} from 'node:stream/promises';
import {performance} from 'node:perf_hooks';

const runtime = process.env.BENCHFORGE_THREEJS_RUNTIME || path.resolve(import.meta.dirname, '../../../.benchforge/runtime/threejs');
const require = createRequire(path.join(runtime, 'package.json'));
const puppeteer = require('puppeteer-core');
const [action='preview', entry='scene.js', directory='preview', size='768'] = process.argv.slice(2);
if (!['preview','publish','inspect','compare','capture'].includes(action)) throw Error('Invalid Three.js render action');
const width = Number(size);
if (!Number.isInteger(width) || width < 128 || width > 4096) throw Error('Invalid image size');
const project = await fs.realpath('.');
const output = path.resolve(directory);
if (!output.startsWith(project + '/')) throw Error('Use a project output directory');
await fs.mkdir(output, {recursive:true});
if (await fs.realpath(output) !== output) throw Error('Use a real output directory');
const profile = await fs.mkdtemp('/dev/shm/benchforge-three-');
const start = performance.now();
const mime = {'.js':'text/javascript','.mjs':'text/javascript','.png':'image/png','.jpg':'image/jpeg','.json':'application/json','.glb':'model/gltf-binary','.gltf':'model/gltf+json','.webp':'image/webp','.svg':'image/svg+xml'};
const origin = 'https://scene.invalid';
const html = '<script type="importmap">{"imports":{"three":"/lib/build/three.module.js","three/addons/":"/lib/examples/jsm/"}}</script>';
const inputs = new Map();
// Keep snapshots in the task project, so later revisions can use a different
// publication directory. The checkout and other conversations are never writable here.
const objectPath = path.resolve(project, path.dirname(entry), '.benchforge-threejs-' + path.basename(entry));
const cacheLimit = 16 * 1024 * 1024;
async function cacheFile(id, create = false, extension = ".json") {
  if (!/^[A-Za-z_][A-Za-z_0-9]{0,63}$/.test(id) || !objectPath.startsWith(project + '/')) return;
  const parent = path.dirname(objectPath);
  if (await fs.realpath(parent) !== parent) return;
  if (create) {
    await fs.mkdir(objectPath).catch(error => {if (error.code !== 'EEXIST') throw error;});
  }
  if (await fs.realpath(objectPath) !== objectPath) return;
  return path.join(objectPath, id + extension);
}

async function readObject(id, key) {
  try {
    const file = await cacheFile(id);
    if (!file) return null;
    const handle = await fs.open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    try {
      const stat = await handle.stat();
      if (!stat.isFile() || stat.size > cacheLimit) return null;
      const data = await handle.readFile('utf8');
      const separator = data.indexOf('\n');
      if (separator < 0 || data.slice(0, separator) !== key) return null;
      return data.slice(separator + 1);
    } finally {
      await handle.close();
    }
  } catch {
    return null;
  }
}

async function writeObject(id, key, snapshot) {
  if (typeof key !== 'string' || key.includes('\n') || typeof snapshot !== 'string' ||
      Buffer.byteLength(key) + Buffer.byteLength(snapshot) + 1 > cacheLimit) return false;
  try {
    const file = await cacheFile(id, true);
    if (!file) return false;
    const directory = await fs.mkdtemp(path.join(objectPath, '.part-'));
    try {
      const staged = path.join(directory, 'object');
      await fs.writeFile(staged, key + '\n' + snapshot, {flag:'wx'});
      await fs.rename(staged, file);
    } finally {
      await fs.rm(directory, {recursive:true, force:true});
    }
    return true;
  } catch {
    return false;
  }
}

// The key and GLB live in one atomically replaced file, so concurrent
// publications cannot combine the geometry from one revision with another.
const glbLimit = 128 * 1024 * 1024;
const glbPrefix = key => typeof key === 'string' && /^[0-9a-f]{64}$/.test(key) ? Buffer.from(key + '\n') : null;

async function stageFile(target, write) {
  const directory = await fs.mkdtemp(path.join(path.dirname(target), '.part-'));
  const staged = path.join(directory, 'data');
  try {
    await write(staged);
    await fs.rename(staged, target);
  } finally {
    await fs.unlink(staged).catch(error => {if (error.code !== 'ENOENT') throw error;});
    await fs.rmdir(directory);
  }
}

async function artifactPath(name) {
  if (!/^[a-zA-Z0-9_-]+\.(json|png|glb|raw)$/.test(name)) throw Error('Invalid artifact name');
  const parent = name.endsWith('.glb') ? path.join(output,'meshes') : output;
  await fs.mkdir(parent,{recursive:true});
  if (await fs.realpath(parent)!==parent) throw Error('Invalid output folder');
  return path.join(parent,name);
}

async function reuseGlb(id, key) {
  const expected = glbPrefix(key);
  if (!expected) return false;
  try {
    const file = await cacheFile(id, false, '.glb-cache');
    if (!file) return false;
    const handle = await fs.open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    try {
      const stat = await handle.stat();
      const size = stat.size - expected.length;
      if (!stat.isFile() || size < 12 || size > glbLimit) return false;
      const stored = Buffer.allocUnsafe(expected.length + 12);
      let offset = 0;
      while (offset < stored.length) {
        const {bytesRead} = await handle.read(stored, offset, stored.length - offset, offset);
        if (!bytesRead) return false;
        offset += bytesRead;
      }
      if (!stored.subarray(0, expected.length).equals(expected) ||
          stored.toString('ascii', expected.length, expected.length + 4) !== 'glTF' ||
          stored.readUInt32LE(expected.length + 4) !== 2 ||
          stored.readUInt32LE(expected.length + 8) !== size) return false;
      const target = await artifactPath(id + '.glb');
      await stageFile(target, staged => pipeline(
        handle.createReadStream({start:expected.length, autoClose:false}),
        createWriteStream(staged,{flags:'wx'})));
      return true;
    } finally {
      await handle.close();
    }
  } catch {
    return false;
  }
}

async function publishGlb(id, key, base64) {
  if (!/^[A-Za-z_][A-Za-z_0-9]{0,63}$/.test(id)) throw Error('Invalid GLB object ID');
  const data = Buffer.from(base64, 'base64');
  const target = await artifactPath(id + '.glb');
  await stageFile(target, staged => fs.writeFile(staged, data, {flag:'wx'}));
  const prefix = glbPrefix(key);
  if (!prefix || data.length > glbLimit) return;
  try {
    const file = await cacheFile(id, true, '.glb-cache');
    if (!file) return;
    await stageFile(file, async staged => {
      const handle = await fs.open(staged, 'wx');
      try {
        await handle.writeFile(prefix);
        await handle.writeFile(data);
      } finally {
        await handle.close();
      }
    });
  } catch {
    // The published GLB is already complete. An unwritable cache is a miss.
  }
}

async function objectFiles(files) {
  if (!Array.isArray(files) || files.length > 128) return null;
  const versions = [];
  try {
    for (const relative of files) {
      if (typeof relative !== 'string' || path.isAbsolute(relative)) return null;
      const file = await fs.realpath(path.resolve(project, relative));
      if (!file.startsWith(project + '/')) return null;
      const stat = await fs.stat(file, {bigint:true});
      if (!stat.isFile()) return null;
      const name = path.relative(project, file);
      const stamp = [Number(stat.size), String(stat.mtimeNs), String(stat.ino), String(stat.ctimeNs)];
      if (action === 'publish') inputs.set(name, stamp);
      versions.push([name, ...stamp]);
    }
  } catch {
    return null;
  }
  return versions;
}
// A full GLB in Fetch.fulfillRequest can exceed Chromium's IPC message limit.
// Serve ranges from the same project-checked path as any other scene resource.
async function serveRange(request, file, range) {
  const match = /^bytes=(\d+)-(\d+)$/.exec(range);
  if (!match) return request.respond({status:416});
  const start = Number(match[1]);
  const handle = await fs.open(file, 'r');
  try {
    const {size} = await handle.stat();
    const end = Math.min(Number(match[2]), size - 1, start + 8 * 1024 * 1024 - 1);
    if (end < start) return request.respond({status:416});
    const body = Buffer.allocUnsafe(end - start + 1);
    let offset = 0;
    while (offset < body.length) {
      const {bytesRead} = await handle.read(body, offset, body.length - offset, start + offset);
      if (!bytesRead) throw Error('Truncated GLB ' + path.basename(file));
      offset += bytesRead;
    }
    return request.respond({status:206, contentType:mime['.glb'], body,
      headers:{'content-range':`bytes ${start}-${end}/${size}`}});
  } finally {
    await handle.close();
  }
}
async function serve(request) {
  const url = new URL(request.url());
  if (url.origin !== origin) return request.abort();
  const key = decodeURIComponent(url.pathname);
  if (key === '/') return request.respond({contentType:'text/html',body:html});
  if (key === '/favicon.ico') return request.respond({status:204});
  const library = key.startsWith('/lib/');
  const root = library ? path.join(runtime,'node_modules/three') : project;
  const internal = key === '/adapter.mjs' || key === '/object_cache.mjs';
  const file = internal ? path.join(import.meta.dirname,path.basename(key))
    : await fs.realpath(path.join(root, key.slice(library ? 5 : 1)));
  if (!internal && !file.startsWith(root+'/')) return request.abort();
  if (action === 'publish' && !library && !internal) {
    const stat = await fs.stat(file, {bigint: true});
    inputs.set(path.relative(project, file), [Number(stat.size), String(stat.mtimeNs), String(stat.ino), String(stat.ctimeNs)]);
  }
  if (key.endsWith('.glb') && request.headers().range) {
    return serveRange(request, file, request.headers().range);
  }
  return request.respond({contentType:mime[path.extname(file)] || 'application/octet-stream',body:await fs.readFile(file)});
}
let browser;
let stage = 'launch';
try {
  browser = await puppeteer.launch({
    executablePath:path.join(runtime,'edge/opt/microsoft/msedge/msedge'),
    userDataDir:profile, headless:true, pipe:true, timeout:15000,
    env:{HOME:profile,TMPDIR:profile,PATH:'/usr/bin:/bin',LD_LIBRARY_PATH:path.join(runtime,'sysroot/usr/lib/x86_64-linux-gnu')},
    args:['--use-gl=angle','--use-angle=swiftshader','--enable-unsafe-swiftshader','--disable-background-networking']
  });
  const child = browser.process();
  let diagnostics = '';
  child.stderr?.on('data', chunk => { diagnostics = (diagnostics + chunk).slice(-1600); });
  child.stdio[3]?.on('error', error => {
    console.error('Chromium transport error', stage, error.message, diagnostics);
    browser.disconnect();
  });
  child.on('exit', (code, signal) => {
    if (stage !== 'close' || code !== 0) {
      console.error('Chromium exit', {stage, code, signal}, diagnostics);
    }
  });
  stage = 'newPage';
  const page = await browser.newPage();
  page.on('error', error => console.error('Chromium page error', stage, error.message, diagnostics));
  await page.setRequestInterception(true);
  page.on('request', req => {
    stage = 'load ' + new URL(req.url()).pathname.slice(0, 100);
    serve(req).catch(error => {
      console.error('Three.js resource error', stage, error.message);
      return req.abort().catch(() => {});
    });
  });
  page.on('pageerror',err=>console.error(err.message));
  await page.goto(origin);
  const writeArtifact = async (name, base64) => {
    stage = 'write ' + name;
    const target = await artifactPath(name);
    await stageFile(target, staged => fs.writeFile(staged, Buffer.from(base64,'base64'), {flag:'wx'}));
  };
  await page.exposeFunction('writeArtifact', writeArtifact);
  if (['preview', 'compare', 'publish'].includes(action)) {
    await page.exposeFunction('threejsObjectFiles', objectFiles);
    await page.exposeFunction('readThreejsObject', readObject);
    await page.exposeFunction('writeThreejsObject', writeObject);
  }
  if (action === 'publish') {
    await page.exposeFunction('reuseThreejsGlb', reuseGlb);
    await page.exposeFunction('publishThreejsGlb', publishGlb);
  }
  stage = 'build scene';
  const options = {entry, action, width};
  const build = async opts => (await import('/adapter.mjs')).run(opts);
  let stats;
  if (action === 'capture') {
    const capture = await page.evaluateHandle(build, options);
    try {
      stats = await capture.evaluate(({action, width, buildMs, capturePrefixes}) =>
        ({action, width, buildMs, capturePrefixes}));
      const renderStart = performance.now();
      for (const [index, prefix] of stats.capturePrefixes.entries()) {
        stage = 'capture view ' + (prefix || index);
        await capture.evaluate((session, cameraIndex) => session.renderView(cameraIndex), index);
      }
      stats.renderMs = Math.round(performance.now() - renderStart);
    } finally {
      await capture.dispose();
    }
  } else {
    stats = await page.evaluate(build, options);
  }
  if (action==='publish' || action==='capture') {
    execFileSync(process.env.BENCHFORGE_THREEJS_PYTHON || path.resolve(runtime,'../../backend/venv/bin/python'),['-B','-c',`
import numpy as np
from PIL import Image
from pathlib import Path
for prefix in ${JSON.stringify(stats.capturePrefixes || [''])}:
 path=Path(prefix + 'ids.raw')
 raw=np.fromfile(path,dtype=np.uint8).reshape((-1,${width},4))[::-1]
 Image.fromarray(raw[:,:,0].astype('uint16')+256*raw[:,:,1].astype('uint16')).save(prefix + 'object_ids.png')
 path.unlink()
`],{cwd:output});
  }
  if (action === 'publish') {
    await fs.writeFile(path.join(output, 'threejs_source.json'), JSON.stringify({
      project, entry, inputs: Object.fromEntries(inputs)
    }));
  }
  const receipt = {...stats,totalMs:Math.round(performance.now()-start)};
  if (action === 'preview' || action === 'publish' || action === 'compare') {
    if (!receipt.objectBuild) {
      receipt.objectBuildGuide = 'For local revisions, move expensive mesh and PBR texture creation into ' +
        'the entry callback’s await object(id, {inputs, files}, build). Return a detached Object3D, ' +
        'then assemble the scene and cameras. Declare the values, helper implementations and project-relative ' +
        'files used by each build. Reuse the same entry and stable object IDs across preview, compare and publish.';
    }
    await writeArtifact('threejs_timings.json', Buffer.from(JSON.stringify(receipt)).toString('base64'));
  }
  console.log(JSON.stringify({...receipt,output}));
} finally {
  if (browser) {
    stage = 'close';
    // All output writes have settled. The sandbox's zygote can hang on SIGTERM.
    const shutdown = setTimeout(() => browser.process()?.kill('SIGKILL'), 2000);
    shutdown.unref();
    try {
      await browser.close();
    } finally {
      clearTimeout(shutdown);
    }
  }
  await fs.rm(profile,{recursive:true,force:true});
}
