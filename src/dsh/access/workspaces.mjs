import fs from 'node:fs/promises';
import path from 'node:path';
import {randomUUID} from 'node:crypto';
import {createWriteStream} from 'node:fs';
import {pipeline} from 'node:stream/promises';

export class AccessError extends Error {
  /** 创建带稳定业务错误码的访问异常，供宿主识别迁移和工作区授权失败。 */
  constructor(message, code = 'BENCHFORGE_ACCESS_DENIED') { super(message); this.code = code; }
}
/** 按路径分段判断候选是否位于根目录内，防止上级跳转和绝对路径逃逸。 */
export const within = (root, value) => {
  const relative = path.relative(root, value);
  return relative === '' || relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
};
/** 校验持久化会话标识的类型、长度和控制字符，拒绝无效归属信息。 */
const identity = value => {
  if (typeof value !== 'string' || !value || value.length > 256 || /[\0\r\n]/.test(value))
    throw new AccessError('Invalid session identity');
  return value;
};
/** 复制绑定记录，避免调用方直接修改持久化状态。 */
const copy = value => structuredClone(value);

/** 通过受限文件句柄读取工作区内的有界普通文件，并核对真实路径仍属于源工作区。 */
async function readOwnedFile(root, source, limit = 16 * 1024 * 1024) {
  const actual = await fs.realpath(source);
  if (!within(root, actual)) throw new AccessError('Input leaves its owning workspace');
  const handle = await fs.open(actual, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0));
  try {
    const stat = await handle.stat();
    if (!stat.isFile() || stat.size > limit) throw new AccessError('Input must be a bounded regular file');
    if (process.platform === 'linux' && !within(root, await fs.realpath('/proc/self/fd/' + handle.fd)))
      throw new AccessError('Input moved outside its owning workspace');
    const data = Buffer.alloc(stat.size + 1);
    let offset = 0;
    while (offset < data.length) {
      const {bytesRead} = await handle.read(data, offset, data.length - offset, offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    const after = await handle.stat();
    if (offset !== stat.size || after.size !== stat.size || after.mtimeMs !== stat.mtimeMs)
      throw new AccessError('Input changed during handoff; retry after its writer completes');
    return {actual, data: data.subarray(0, offset)};
  } finally { await handle.close(); }
}

/** 复制已批准的工作区文件，同时核验文件版本、真实归属及取消状态。 */
async function copyOwnedFile(root, source, destination, signal, version) {
  const actual = await fs.realpath(source);
  if (!within(root, actual)) throw new AccessError('Migration file leaves its approved source workspace');
  const handle = await fs.open(actual, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0));
  try {
    const before = await handle.stat();
    if (!before.isFile()) throw new AccessError('Migration entries must be regular files');
    if (version && (before.size !== version.size || before.mtimeMs !== version.mtimeMs))
      throw new AccessError('Migration input changed after owner review; refresh its preview');
    if (process.platform === 'linux' && !within(root, await fs.realpath('/proc/self/fd/' + handle.fd)))
      throw new AccessError('Migration input changed its owning directory');
    await fs.mkdir(path.dirname(destination), {recursive: true, mode: 0o700});
    await pipeline(handle.createReadStream({autoClose: false, ...(before.size>0 ? {end:before.size-1} : {})}), createWriteStream(destination, {flags: 'wx', mode: 0o600}), {signal});
    const after = await handle.stat();
    if (before.size !== after.size || before.mtimeMs !== after.mtimeMs || (await fs.stat(destination)).size !== before.size)
      throw new AccessError('Migration input changed; freeze its writer and retry');
  } finally { await handle.close(); }
}

/** Compare legacy handoff bytes without buffering an asset. */
async function sameFile(left, right) {
  const mode = fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0);
  const first = await fs.open(left,mode);
  try {
    const second = await fs.open(right,mode);
    try {
      const [a,b] = await Promise.all([first.stat(),second.stat()]);
      if (a.size !== b.size) return false;
      const one = Buffer.allocUnsafe(1024 * 1024), two = Buffer.allocUnsafe(one.length);
      for (let offset=0; offset<a.size; offset+=one.length) {
        const size = Math.min(one.length,a.size-offset);
        const [x,y] = await Promise.all([first.read(one,0,size,offset),second.read(two,0,size,offset)]);
        if (x.bytesRead !== size || y.bytesRead !== size || !one.subarray(0,size).equals(two.subarray(0,size))) return false;
      }
      return (await second.stat()).mtimeMs === b.mtimeMs;
    } finally {await second.close();}
  } finally {await first.close();}
}

/** Durable Host-owned bindings; no model file or path is an ownership record. */
export class WorkspaceBindings {
  /** 保存绑定表、宿主及所有者身份和两个受管根目录，并初始化每会话的串行队列。 */
  constructor({table, hostId, ownerId, workspaceRoot, resourceRoot}) {
    Object.assign(this, {table, hostId, ownerId, workspaceRoot, resourceRoot});
    this.pending = new Map();
  }
  /** 创建并解析受管工作区和资源根目录，确保两个根目录互不包含。 */
  async initialize() {
    for (const key of ['workspaceRoot', 'resourceRoot']) {
      if (!path.isAbsolute(this[key])) throw new AccessError('Managed roots must be absolute');
      await fs.mkdir(this[key], {recursive: true, mode: 0o700});
      this[key] = await fs.realpath(this[key]);
    }
    if (within(this.workspaceRoot, this.resourceRoot) || within(this.resourceRoot, this.workspaceRoot))
      throw new AccessError('Workspace and read-only resource roots must be disjoint');
  }
  /** 按会话串行执行绑定变更；先前失败不会阻断后续任务，完成后清理队列。 */
  async serial(sessionId, operation) {
    identity(sessionId);
    const task = (this.pending.get(sessionId) || Promise.resolve()).catch(() => {}).then(operation);
    this.pending.set(sessionId, task);
    try { return await task; } finally { if (this.pending.get(sessionId) === task) this.pending.delete(sessionId); }
  }
  /** 读取会话绑定的副本；没有受管工作区时要求显式迁移。 */
  get(sessionId) {
    const row = this.table.get(identity(sessionId));
    if (!row) throw new AccessError('This conversation has no managed workspace; explicit migration is required.', 'BENCHFORGE_WORKSPACE_MIGRATION_REQUIRED');
    return copy(row);
  }
  /** 为新会话建立独立目录与保留状态；重入时核对父会话归属并复用已有绑定。 */
  async reserve(sessionId, parentSessionId, project) {
    return this.serial(sessionId, async () => {
      const prior = this.table.get(sessionId);
      if (prior) {
        if (prior.parentSessionId !== parentSessionId) throw new AccessError('Session parent binding changed');
        if (project && (!prior.registeredProject || prior.rootPath !== project.path))
          throw new AccessError('Session project binding changed');
        await this.verifyRoot(prior);
        return copy(prior);
      }
      if (parentSessionId) {
        const parent = this.get(parentSessionId);
        if (parent.state !== 'active') throw new AccessError('Parent workspace is not active');
      }
      // 侧栏移除后重新登记同一路径会分配新 ID，已持久化的数据库项目身份仍须复用。
      const previousProject = project && [...this.table.entries()].find(([, row]) => row.registeredProject &&
        row.hostId === this.hostId && row.ownerId === this.ownerId && row.rootPath === project.path)?.[1];
      const workspaceId = project ? (previousProject?.workspaceId ?? project.id) : randomUUID();
      const rootPath = project ? project.path : path.join(this.workspaceRoot, workspaceId);
      const row = {hostId: this.hostId, ownerId: this.ownerId, sessionId, workspaceId, rootPath,
        state: 'reserved', policyEpoch: 1, rootGeneration: 1, createdAt: Date.now(), grants: [],
        ...(project ? {registeredProject: true} : {}),
        ...(parentSessionId ? {parentSessionId} : {})};
      if (project) {
        await this.verifyRoot(row);
      } else {
        await fs.mkdir(rootPath, {mode: 0o700});
        await Promise.all(['tasks', 'inputs', 'outputs'].map(name => fs.mkdir(path.join(rootPath, name))));
      }
      await this.table.put(sessionId, row);
      return copy(row);
    });
  }
  sceneOwner(parentId, family, designId) {
    for (const [, row] of this.table.entries()) {
      const assignment = row.sceneAssignment;
      if (row.parentSessionId === parentId && assignment?.parent_session_id === parentId &&
          (assignment.plan_family || assignment.plan_path) === family && assignment.design_id === designId)
        return copy(row);
    }
  }
  async assignScene(childId, parentId, planPath, designId) {
    return this.serial(parentId, () => this.serial(childId, async () => {
      const child = this.get(childId), parent = this.get(parentId);
      if (child.parentSessionId !== parentId || parent.parentSessionId || parent.state !== 'active' ||
          path.dirname(path.dirname(planPath)) !== path.join(parent.rootPath, 'operations') ||
          path.basename(planPath) !== 'plan.json' || await fs.realpath(planPath) !== planPath ||
          !child.grants.some(grant => grant.source === planPath) || typeof designId !== 'string' || !designId)
        throw new AccessError('Scene assignment must bind the child to a frozen parent plan and design');
      const readPlan = async file => JSON.parse((await readOwnedFile(parent.rootPath,file,2*1024*1024)).data);
      const plan = await readPlan(planPath);
      const family = plan.stage_review_key || planPath;
      const validPlanPath = file => path.isAbsolute(file) && path.basename(file) === 'plan.json' &&
        path.dirname(path.dirname(file)) === path.join(parent.rootPath,'operations');
      if (!validPlanPath(family) || await fs.realpath(family) !== family)
        throw new AccessError('Scene assignment has no stable plan family');
      const assignment = {parent_session_id:parentId, plan_path:planPath, design_id:designId,
        workspace_id:parent.workspaceId, plan_family:family, revision:1, prior_plan_paths:[]};
      const prior = child.sceneAssignment;
      if (prior) {
        if (prior.plan_path === planPath && prior.design_id === designId) return false;
        const original = await readPlan(prior.plan_path);
        if (prior.parent_session_id !== parentId || prior.design_id !== designId ||
            (prior.plan_family || original.stage_review_key || prior.plan_path) !== family ||
            prior.workspace_id && prior.workspace_id !== parent.workspaceId)
          throw new AccessError('A worker already owns a different scene assignment');
        let next = plan, file = planPath;
        const visited = new Set([file]);
        while (file !== prior.plan_path) {
          const amendment = next.review_revision;
          file = amendment?.base_plan;
          if (amendment?.kind !== 'execution_repair' || amendment.review_reused !== true ||
              amendment.changed_fields?.length || typeof file !== 'string' || !validPlanPath(file) ||
              visited.has(file) || await fs.realpath(file) !== file)
            throw new AccessError('The replacement plan is not an authorized equivalent revision');
          visited.add(file);
          next = await readPlan(file);
          if ((next.stage_review_key || file) !== family)
            throw new AccessError('The replacement plan leaves the assigned plan family');
        }
        assignment.revision = (prior.revision || 1)+1;
        assignment.prior_plan_paths = [...new Set([...(prior.prior_plan_paths || []), prior.plan_path])];
      }
      const owner = this.sceneOwner(parentId, family, designId);
      if (!prior && owner && owner.sessionId !== childId) {
        const error = new AccessError('This frozen scene already belongs to child ' + owner.sessionId,
          'BENCHFORGE_SCENE_OWNER_EXISTS');
        error.ownerSessionId = owner.sessionId;
        throw error;
      }
      await this.table.put(childId, {...child, sceneAssignment: assignment});
      return true;
    }));
  }
  /** 确认工作区真实目录仍匹配持久化身份，拒绝丢失、替换或越界的目录。 */
  async verifyRoot(row) {
    let actual;
    try { actual = await fs.realpath(row.rootPath); }
    catch { throw new AccessError('Managed workspace is missing; restore it explicitly.', 'BENCHFORGE_WORKSPACE_UNAVAILABLE'); }
    if (actual !== row.rootPath || !(await fs.stat(actual)).isDirectory())
      throw new AccessError('Managed workspace identity changed');
    if (row.registeredProject) {
      if (row.parentSessionId || [this.workspaceRoot, this.resourceRoot].some(root => within(root, actual) || within(actual, root)))
        throw new AccessError('Selected project overlaps a managed session or resource directory');
    } else if (actual !== path.join(this.workspaceRoot, row.workspaceId) || !within(this.workspaceRoot, actual) || actual === this.workspaceRoot)
      throw new AccessError('Managed workspace identity changed');
    return actual;
  }
  /** 核对会话头中的目录和父会话绑定，将通过校验的预留工作区标为激活。 */
  async activate(header) {
    return this.serial(header.id, async () => {
      const row = this.get(header.id);
      await this.verifyRoot(row);
      if (!header.cwd || await fs.realpath(header.cwd) !== row.rootPath || header.parentSession !== row.parentSessionId)
        throw new AccessError('Stored conversation directory differs from its managed binding; explicit migration is required.', 'BENCHFORGE_WORKSPACE_MIGRATION_REQUIRED');
      if (row.state !== 'active') { row.state = 'active'; await this.table.put(row.sessionId, row); }
      return copy(row);
    });
  }
  /** 发布父输入的只读快照；已激活的子会话须显式追加新版本。 */
  async snapshotInput(childId,parentId,source,{append=false,signal}={}){
    return this.serial(childId,async()=>{
      const child=this.get(childId),parent=this.get(parentId),actual=await fs.realpath(source);
      if(actual===parent.rootPath||!within(parent.rootPath,actual))throw new AccessError('Input leaves its owning workspace');
      if(child.parentSessionId!==parentId)throw new AccessError('Input parent identity differs');
      const versions=child.grants.filter(grant=>grant.source===actual);
      if(!append && versions.length)return versions.at(-1).path;
      if(!append && child.state!=='reserved')throw new AccessError('Appending live inputs requires an explicit revision');
      signal?.throwIfAborted();
      const destination=path.join(this.resourceRoot,child.workspaceId,randomUUID(),path.basename(actual));
      const stat=await fs.stat(actual);
      try {
        if(stat.isFile()){
          await copyOwnedFile(parent.rootPath,actual,destination,signal,stat);
          await fs.chmod(destination,0o400);
        }else if(stat.isDirectory()){
          let count=0;
          await fs.mkdir(destination,{recursive:true,mode:0o700});
          async function copyTree(directory,relative=''){
            for(const entry of await fs.readdir(directory,{withFileTypes:true})){
              signal?.throwIfAborted();
              if(entry.name.startsWith('.')||['node_modules','__pycache__','dist','.cache'].includes(entry.name))continue;
              const sourcePath=path.join(directory,entry.name),relativePath=path.join(relative,entry.name);
              if(entry.isDirectory()){await copyTree(sourcePath,relativePath);continue;}
              if(!entry.isFile())continue;
              if(++count>512)throw new AccessError('Input directory exceeds its file count budget; split explicit grants');
              const targetPath=path.join(destination,relativePath);
              await copyOwnedFile(parent.rootPath,sourcePath,targetPath,signal);
              await fs.chmod(targetPath,0o400);
            }
          }
          await copyTree(actual);
        }else throw new AccessError('Input must be a regular file or directory');
        child.grants.push({path:destination,source:actual,kind:'input',parentSessionId:parentId,
          revision:(versions.at(-1)?.revision || versions.length)+1});
        child.grantEpoch=(child.grantEpoch || 0)+1;
        signal?.throwIfAborted();
        await this.table.put(childId,child);
        return destination;
      } catch (error) {
        await fs.rm(path.dirname(destination),{recursive:true,force:true});
        throw error;
      }
    });
  }

  /** 校验父子绑定后把准备产物复制到父会话草稿目录，并限制文件类型与复制预算。 */
  async exportPreparation(childId, parentId, destination, assignedDirectory, signal) {
    return this.serial(childId, async () => {
      const child = this.get(childId), parent = this.get(parentId);
      signal?.throwIfAborted();
      if (child.parentSessionId !== parentId || child.state !== 'active') throw new AccessError('Unknown preparation child');
      await Promise.all([this.verifyRoot(child), this.verifyRoot(parent)]);
      const target = await fs.realpath(destination), relative = path.relative(parent.rootPath, target);
      if (target !== destination || !/^(tasks|synthesis)[\\/]/.test(relative))
        throw new AccessError('Handoff destination must be a parent draft directory');
      const mirror = path.resolve(child.rootPath, relative);
      const legacy = path.join(child.rootPath, 'tasks', 'preparation');
      if (assignedDirectory !== undefined && ![mirror, legacy].includes(assignedDirectory))
        throw new AccessError('Preparation source differs from its assigned directory');

      const allowed = /\.(?:py|sh|bash|ps1|js|mjs|ts|json|jsonl|md|ya?ml|txt|log|csv|tsv|parquet|html|css|svg|png|jpe?g|webp|tif|tiff|hdr|exr|gltf|bin|glb|obj|mtl|fbx|stl|ply|dae|abc|blend|usd|usda|usdc|usdz|npy|npz|mp4|webm|zip|pdf|zst|mdl|ktx2|woff2?|ttf|otf|dds|wav|ogg|mp3)$/i;
      const textual = /\.(?:py|sh|bash|ps1|js|mjs|ts|json|jsonl|md|ya?ml|txt|log|csv|tsv|html|css|svg)$/i;
      const absent = error => { if (error.code !== 'ENOENT') throw error; };
      const fileVersion = stat => ({size:stat.size, mtimeMs:stat.mtimeMs, ctimeMs:stat.ctimeMs, ino:stat.ino});
      const versionMatches = (record, stat) => JSON.stringify(record) === JSON.stringify(fileVersion(stat));
      async function collect(source) {
        const real = await fs.realpath(source).catch(absent);
        if (!real) return null;
        if (!within(child.rootPath, real) || real !== source)
          throw new AccessError('Preparation source no longer matches its managed draft directory');
        const files = [], omitted = [];
        const manifestPath = path.join(source, 'manifest.json');
        const manifest = await readOwnedFile(source, manifestPath).then(({data, actual}) => {
          if (actual !== manifestPath) throw new AccessError('Preparation manifest was redirected');
          try {
            return JSON.parse(data.toString('utf8'));
          } catch {
            omitted.push({file:'manifest.json', reason:'invalid JSON; dependency list unverified'});
            return null;
          }
        }).catch(absent);
        const declared = manifest?.handoff_files;
        async function add(name) {
          signal?.throwIfAborted();
          if (typeof name !== 'string' || !name || name.includes('\\') || path.isAbsolute(name) ||
              name.split('/').some(part => ['', '.', '..'].includes(part) || part.startsWith('.')))
            throw new AccessError('Invalid preparation handoff manifest path');
          const file = path.join(source, name);
          const stat = await fs.lstat(file).catch(absent);
          const regular = stat?.isFile() && await fs.realpath(file) === file;
          if (!regular || !allowed.test(name)) {
            omitted.push({file:name,reason:regular ? 'unsupported file type' : 'missing or redirected file'});
            return;
          }
          files.push({name, version:fileVersion(stat)});
        }
        async function walk(directory, prefix = '') {
          const entries = await fs.readdir(directory, {withFileTypes:true});
          for (const entry of entries) {
            if (entry.name.startsWith('.')) continue;
            const name = prefix + entry.name;
            if (entry.isDirectory()) await walk(path.join(directory,entry.name), name + '/');
            else await add(name);
          }
        }
        if (declared !== undefined) {
          if (!Array.isArray(declared) || declared.length > 10000)
            throw new AccessError('handoff_files must list at most 10000 workspace-relative dependencies');
          for (const name of new Set(['manifest.json', ...declared])) await add(name);
        } else await walk(source);
        files.sort((a,b) => a.name.localeCompare(b.name));
        return {source, files, omitted};
      }
      let draft = await collect(assignedDirectory || mirror);
      if (assignedDirectory === legacy && legacy !== mirror &&
          (!draft || draft.files.every(file => file.name === 'manifest.json'))) {
        const current = await collect(mirror);
        if (current?.files.length) draft = current;
      }
      if (!draft?.files.length) throw new AccessError('No supported drafts found in the assigned output directory');
      const {source, files, omitted} = draft;
      const signature = JSON.stringify(files);
      const key = parentId + ':' + relative;
      const prior = child.handoffs?.[key];
      let published = prior?.directory || target;
      const destinations = [], conflicts = [];
      if (!prior || prior.signature !== signature) {
        const revision = (prior?.revision || 0) + 1;
        const versionRoot = path.join(target, '.handoff-versions');
        if (prior) {
          await fs.mkdir(versionRoot,{mode:0o700}).catch(error=>{if(error.code!=='EEXIST')throw error;});
          if (await fs.realpath(versionRoot) !== versionRoot) throw new AccessError('Parent handoff directory was redirected');
          published = path.join(versionRoot, String(revision) + '-' + randomUUID());
        }
        const temporary = await fs.mkdtemp(path.join(prior ? versionRoot : target, '.handoff-'));
        try {
          for (const file of files) {
            signal?.throwIfAborted();
            const input = path.join(source, file.name), staged = path.join(temporary, file.name);
            if (textual.test(file.name) && file.version.size <= 16 * 1024 * 1024) {
              const {data, actual} = await readOwnedFile(source, input);
              if (actual !== input || !versionMatches(file.version,await fs.lstat(input)))
                throw new AccessError('Preparation changed during handoff; retry after its writer completes');
              await fs.mkdir(path.dirname(staged),{recursive:true,mode:0o700});
              await fs.writeFile(staged,data.toString('utf8').replaceAll(source,published),{flag:'wx',mode:0o600});
            } else await copyOwnedFile(source,input,staged,signal,file.version);
          }
          signal?.throwIfAborted();
          if (!prior) for (const file of files) {
            const staged = path.join(temporary,file.name);
            let folder = target;
            for (const part of file.name.split('/').slice(0,-1)) {
              folder = path.join(folder,part);
              await fs.mkdir(folder,{mode:0o700}).catch(error=>{if(error.code!=='EEXIST')throw error;});
              if (await fs.realpath(folder) !== folder) {
                conflicts.push({file:file.name,reason:'Parent handoff directory was redirected'});
                break;
              }
            }
            if (conflicts.some(conflict => conflict.file === file.name)) continue;
            const output = path.join(target,file.name);
            try {
              await fs.link(staged,output);
            } catch (error) {
              if (error.code!=='EEXIST') throw error;
              const existing = await fs.lstat(output);
              if (!existing.isFile() || !await sameFile(staged,output))
                conflicts.push({file:file.name,reason:'Parent draft already differs'});
            }
            if (!conflicts.some(conflict => conflict.file === file.name)) destinations.push(output);
          }
          if (prior) {
            await fs.rename(temporary,published);
            for (const file of files) destinations.push(path.join(published,file.name));
          }
        } finally {
          await fs.rm(temporary,{recursive:true,force:true});
        }
        child.handoffs = {...child.handoffs,[key]:{signature,directory:published,revision,files:destinations,
          versions:Object.fromEntries(await Promise.all(destinations.map(async file=>[file,fileVersion(await fs.lstat(file))]))) }};
        await this.table.put(childId,child);
      } else {
        for (const file of prior.files) {
          const stat = await fs.lstat(file).catch(absent);
          if (stat?.isFile() && versionMatches(prior.versions[file],stat)) destinations.push(file);
          else conflicts.push({file:path.relative(published,file),reason:'Parent draft already differs'});
        }
        for (const {name} of files) {
          if (!prior.files.includes(path.join(published,name)))
            conflicts.push({file:name,reason:'Parent draft already differs'});
        }
      }
      return {files:destinations,directory:published,revision:child.handoffs[key].revision,accepted:false,
        ...(omitted.length ? {omitted} : {}), ...(conflicts.length ? {conflicts} : {}),
        ...(omitted.length || conflicts.length ? {partial:true} : {}),
        ...(source !== assignedDirectory && assignedDirectory ? {sourceDirectory:source} : {})};
    });
  }
  /** Host-derived manifest, after the owner selected native/PG-proven candidates. */
  /** 只向全新预留工作区迁入已批准且版本一致的文件，并在提交前再次验证源会话。 */
  async migrateFiles(newSessionId, sourceHeader, sourceRevision, files, signal, verifySource = async () => {}) {
    return this.serial(newSessionId, async () => {
      const row = this.get(newSessionId);
      if (row.state !== 'reserved' || row.parentSessionId || row.migrationFrom)
        throw new AccessError('Migration requires a fresh reserved destination conversation');
      const sourceRoot = await fs.realpath(sourceHeader.cwd);
      if (!Array.isArray(files) || files.length > 902) throw new AccessError('An explicitly approved migration file manifest is required');
      const seen = new Set(), entries = files.map(file => {
        const relative = file.relativePath;
        if (typeof relative !== 'string' || path.isAbsolute(relative) || relative.includes('\\') ||
            relative.split('/').some(part => ['', '.', '..'].includes(part)) || !/^(tasks|operations|artifacts)\//.test(relative) ||
            !['draft', 'artifact'].includes(file.kind) || seen.has(relative)) throw new AccessError('Invalid migration manifest entry');
        if (file.kind === 'draft' && !relative.startsWith('tasks/')) throw new AccessError('Only task drafts are writable migration inputs');
        seen.add(relative);
        return file;
      });
      const stage = await fs.mkdtemp(path.join(this.resourceRoot, 'migration-'));
      const drafts = [];
      try {
        for (const file of entries) {
          signal?.throwIfAborted();
          await copyOwnedFile(sourceRoot, path.join(sourceRoot, file.relativePath), path.join(stage, file.relativePath), signal, file.version);
        }
        await verifySource();
        for (const file of entries) {
          const snapshot = path.join(stage, file.relativePath);
          await fs.chmod(snapshot, 0o444);
          if (file.kind === 'draft') {
            const target = path.join(row.rootPath, file.relativePath);
            await fs.mkdir(path.dirname(target), {recursive: true});
            await fs.copyFile(snapshot, target, fs.constants.COPYFILE_EXCL);
            drafts.push(target);
            await fs.chmod(target, 0o600);
          } else {
            row.grants.push({path: snapshot, source: path.join(sourceRoot, file.relativePath),
              kind: 'input', parentSessionId: sourceHeader.id});
          }
        }
        signal?.throwIfAborted();
        await verifySource();
        row.migrationFrom = {sessionId: sourceHeader.id, revision: JSON.stringify(sourceRevision), copiedAt: Date.now()};
        await this.table.put(newSessionId, row);
      } catch (error) {
        await Promise.all(drafts.map(file => fs.rm(file, {force: true})));
        await fs.rm(stage, {recursive: true, force: true});
        throw error;
      }
      if (!row.grants.length) await fs.rm(stage, {recursive: true, force: true});
      return {...copy(row), importedFiles: entries.length, productionAuthorityTransferred: false};
    });
  }
  /** 从已激活且目录匹配的绑定生成冻结的访问凭据，包含宿主、所有者和策略代际。 */
  scope(session) {
    const row = this.get(session.header.id);
    if (row.state !== 'active' || session.header.cwd !== row.rootPath)
      throw new AccessError('Conversation workspace is not active');
    return Object.freeze({host_id: row.hostId, owner_id: row.ownerId, session_id: row.sessionId,
      workspace_id: row.workspaceId, root_path: row.rootPath, root_generation: row.rootGeneration,
      policy_epoch: row.policyEpoch, ...(row.parentSessionId ? {parent_session_id: row.parentSessionId} : {}),
      ...(row.sceneAssignment ? {scene_assignment: Object.freeze(row.sceneAssignment)} : {})});
  }
}
