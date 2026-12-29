"""Hot-update the BenchForge preset and its workbench."""
import argparse
import http.cookiejar
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
from urllib.parse import unquote, urlparse
from urllib.request import Request
from urllib.request import ProxyHandler
from urllib.request import HTTPCookieProcessor
from urllib.request import build_opener

if __package__:
    from dsh.presets.build_presets import base, build, yaml
    from dsh.presets.profile_migration import managed_bundle_root, migrate_profile, RELEASE_COMPONENTS
else:
    from build_presets import base, build, yaml
    from profile_migration import managed_bundle_root, migrate_profile, RELEASE_COMPONENTS

ROOT = Path(__file__).resolve().parents[3]
Loader, Dumper = base.Loader, base.Dumper


# Rebuild presets based on currently public resources, and migrate/merge them into existing profiles.
def update_profile(profile, python, mode_config, service_config, revision, *, sources):
    generated = build(sources, str(python), mode_config, service_config)
    return migrate_profile(profile, generated, revision)


# Read the user service's main process and active status for verification before and after hot updates.
def service_state(service):
    return dict(line.split("=", 1) for line in subprocess.check_output(
        ["systemctl", "--user", "show", service, "-p", "MainPID", "-p", "ActiveState"], text=True).splitlines())


# Snapshot DSH and backend service states simultaneously for monitoring during updates.
def monitored_services(dsh_service):
    return {name: service_state(name) for name in (dsh_service, "benchforge.service")}


class DshRpc:
    # Complete administrator authentication via explicit or current service startup links, establishing an RPC client that holds session cookies.
    def __init__(self, url, service, pid):
        auth_url = os.environ.get("DSH_ADMIN_URL")
        if not auth_url:
            if service:
                log = subprocess.check_output(["journalctl", "--user", "-u", service, "_PID=" + pid,
                                               "-n", "100", "--no-pager", "-o", "cat"], text=True)
            else:
                log_path = Path('/proc', pid, 'fd/1').resolve(strict=True)
                if not log_path.is_file():
                    raise RuntimeError('Set DSH_ADMIN_URL to the current authenticated startup URL')
                with log_path.open('rb') as stream:
                    log = stream.read(1024 * 1024).decode(errors='replace')
            matches = re.findall(r"dsh web: (http[^\s]+\?token=[A-Za-z0-9_-]+)", log)
            if not matches:
                raise RuntimeError("Set DSH_ADMIN_URL to the current authenticated startup URL")
            auth_url = matches[-1]
        self.url = url.rstrip("/")
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.opener.open(auth_url, timeout=15).read()

    # Send client requests with unique RPC identities, parse results, and reject failure receipts.
    def call(self, method, args):
        body = {"type": "client-request", "rpcId": str(uuid.uuid4()), "method": method, "payload": {"args": args}}
        request = Request(self.url + "/api/" + method, data=json.dumps(body).encode(),
                          headers={"Content-Type": "application/json", "Origin": self.url})
        with self.opener.open(request, timeout=15) as response:
            result = json.load(response)["result"]
        if not result["ok"]:
            raise RuntimeError("DSH RPC failed: " + method)
        return result["value"]


def profile_rows(profile):
    """Yield Host declarations and preset plugins without copying identities."""
    for patch in profile:
        for row in patch.get('insert', []):
            yield row
            if base.preset_id(row) in base.PRESETS:
                yield from row.get('config', {}).get('plugins', [])


def release_modules(components, revision, dsh=base.DSH_ROOT, build_root=None):
    """Freeze one build generation before any profile points at it."""
    declared = {row['id']: row for group in ('host', 'preset')
                for row in RELEASE_COMPONENTS.get(group, [])}
    build_root = build_root or dsh
    modules = {}
    for component in dict.fromkeys(components):
        row = declared[component]
        bundle = row['bundle']
        source = build_root / 'dist' / (bundle + '.mjs')
        target = dsh / 'dist' / (bundle + '-' + revision + '.mjs')
        content = source.read_bytes()
        if target.exists():
            if target.read_bytes() != content:
                raise RuntimeError('Release generation already binds different built content')
        else:
            target.write_bytes(content)
        if component == base.WORKBENCH_PLUGIN_ID:
            # Browser assets carry the same release identity as their Host
            # wrapper. Existing pages keep their previously published bundle.
            client = dsh / 'dist' / ('client-' + revision)
            client.mkdir(exist_ok=True)
            declaration = ("export {name, inject, Config, apply, createWorkbenchHandler} "
                           "from '../workbench-" + revision + ".mjs';\n")
            files = {'index.js': declaration.encode(),
                     'client.js': (build_root / 'client/client.js').read_bytes(),
                     'package.json': (dsh / 'client/package.json').read_bytes()}
            for name, content in files.items():
                file = client / name
                if file.exists() and file.read_bytes() != content:
                    raise RuntimeError('Release browser bundle already differs')
                if not file.exists():
                    file.write_bytes(content)
            target = client / 'index.js'
        modules[component] = target.resolve().as_uri()
    observer = dsh / 'dist' / ('live-release-' + revision + '.mjs')
    content = (build_root / 'dist/live-release.mjs').read_bytes()
    if observer.exists() and observer.read_bytes() != content:
        raise RuntimeError('Release observer generation already differs')
    if not observer.exists():
        observer.write_bytes(content)
    return modules


def bind_release(profile, modules, revision, *, drain_timeout=210):
    rows = list(profile_rows(profile))
    declared = {row['id']: row for row in RELEASE_COMPONENTS['host']}
    for component, module in modules.items():
        matches = [row for row in rows if row.get('id') == component]
        if len(matches) != 1:
            raise RuntimeError('Expected exactly one installed declaration for ' + component)
        row = matches[0]
        row['name'] = module
        if field := declared.get(component, {}).get('revision_field'):
            row.setdefault('config', {})[field] = revision
    # The launch overlay is snapshotted at boot. Refresh its trusted watcher
    # using a new module identity as part of the same profile publication.
    for row in rows:
        if row.get('id') == 'benchforge-live-preset':
            row['name'] = (base.DSH_ROOT / 'dist' / ('live-release-' + revision + '.mjs')).as_uri()
            row.setdefault('config', {})['receiptPath'] = str(ROOT / '.benchforge/run' / ('dsh-live-release-' + revision + '.json'))
            row['config']['drainTimeoutMs'] = observer_timeout_ms(drain_timeout)
    managed_ids = {row['id'] for group in ('host', 'preset') for row in RELEASE_COMPONENTS.get(group, [])}
    roots = [unquote(urlparse(row['name']).path) for row in rows
             if row.get('id') in managed_ids and row.get('name', '').startswith('file:')]
    for patch in profile:
        if patch.get('id') == 'hmr' and not patch.get('disabled'):
            config = patch.setdefault('config', {})
            previous = config.get('root', ())
            if isinstance(previous, str):
                previous = [previous]
            config['root'] = list(dict.fromkeys([
                *(value for value in previous if not managed_bundle_root(value)), *roots]))
    return profile


def write_release_receipt(revision, modules, runtime, directory=None):
    directory = directory or ROOT / '.benchforge/run'
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / 'dsh-release.json'
    previous = json.loads(file.read_text()) if file.is_file() else None
    installed = dict(previous.get('modules', {})) if previous else {}
    installed.update({key: row['module'] for group in ('components', 'preset_components')
                      for key, row in runtime.get(group, {}).items() if row.get('module')})
    installed.update(modules)
    receipt = {'schema': 'benchforge.dsh-release/v1', 'revision': revision,
               'modules': installed, 'loaded_components': runtime.get('components', {}),
               'loaded_presets': runtime.get('preset_components', {}),
               'observer': (base.DSH_ROOT / 'dist' / ('live-release-' + revision + '.mjs')).as_uri(),
               'rollback': {key: previous[key] for key in ('revision', 'modules') if key in previous}
               if previous else None}
    atomic_write(file, json.dumps(receipt, indent=2).encode())
    return receipt


def adopted_components(runtime, profile, revision):
    """Verify each declared Host module and its configured generation."""
    expected = {row['id']: row for patch in profile for row in patch.get('insert', [])}
    actual = runtime.get('components', {})
    for component in RELEASE_COMPONENTS['host']:
        row = actual.get(component['id'], {})
        if row.get('module') != expected[component['id']]['name']:
            return False
        if component.get('revision_field') and row.get('revision') != revision:
            return False
    return True


# Preserve original file permissions, atomically updating the profile via a temporary file in the same directory.
def atomic_write(path, content):
    temporary = path.with_name(path.name + ".benchforge-new")
    temporary.write_bytes(content)
    temporary.chmod(path.stat().st_mode if path.exists() else 0o600)
    temporary.replace(path)


def reconcile_release_observer(pid, module):
    """Ask the existing native Loader to adopt only the staged observer row."""
    node = Path('/proc', pid, 'exe').resolve(strict=True)
    result = subprocess.run([str(node), str(base.DSH_ROOT / 'presets/reconcile_release.mjs')],
                            input=json.dumps({'pid': int(pid), 'module': module}),
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError('Native release observer reconciliation failed: ' + result.stderr.strip())


def observer_timeout_ms(timeout):
    # Leave time for the host to publish the adoption or rollback receipt before
    # the client expires. A single step may include several serial native calls.
    if not 0 < timeout < float('inf'):
        raise ValueError('The release drain timeout must be finite and positive')
    return max(1, int((timeout - min(30, timeout / 3)) * 1000))


def rolling_tool_update(profile, overlay, url, components, timeout=210, build_root=None):
    """Update built tool bundles and verify adoption by the detached, running Host."""
    declared = {row['id']: row for group in ('host', 'preset')
                for row in RELEASE_COMPONENTS.get(group, [])}
    components = list(declared) if 'all' in components else list(dict.fromkeys(components))
    run = ROOT / '.benchforge/run'
    def process(purpose):
        pid = (run / (purpose + '.pid')).read_text().strip()
        proc = Path('/proc', pid)
        return pid, proc, (proc / 'stat').read_text().rsplit(')', 1)[1].split()[19]

    host, host_proc, host_start = process('dsh')
    backend, _, backend_start = process('benchforge')
    rpc = DshRpc(url, None, host)
    revision = str(time.time_ns())
    modules = release_modules(components, revision, build_root=build_root)

    def update(content):
        patches = yaml.load(content.decode(), Loader=Loader)
        bind_release(patches, modules, revision, drain_timeout=timeout)
        return yaml.dump(patches, Dumper=Dumper, sort_keys=False, allow_unicode=True).encode()

    def active_backend_tools():
        children = set()
        for thread in (host_proc / 'task').iterdir():
            try:
                children.update((thread / 'children').read_text().split())
            except FileNotFoundError:
                continue
        for pid in children:
            try:
                command = Path('/proc', pid, 'cmdline').read_bytes().split(b'\0')
            except FileNotFoundError:
                continue
            if any(part in command for part in (b'server.cli', b'server.operations', b'server.stage_review_cli')):
                return True
        return False

    if overlay is None:
        command = (host_proc / 'cmdline').read_bytes().split(b'\0')
        if b'--patch' in command:
            overlay = Path(command[command.index(b'--patch') + 1].decode())
    files = [overlay, profile] if overlay and overlay.resolve() != profile.resolve() else [profile]
    previous = {file: file.read_bytes() for file in files}
    next_content = {file: update(content) for file, content in previous.items()}
    if overlay is None or overlay.resolve() == profile.resolve():
        raise RuntimeError('The live Host launch overlay is required for a rolling component update')
    # Updating every profile declaration first lets the native profile watcher
    # race the domain drain. Install just the trusted release observer first.
    staged = yaml.load(previous[profile].decode(), Loader=Loader)
    incoming = yaml.load(next_content[profile].decode(), Loader=Loader)
    watcher = next((row for row in profile_rows(incoming) if row.get('id') == 'benchforge-live-preset'), None)
    if watcher is None:
        watcher = {'id': 'benchforge-live-preset',
                   'name': (base.DSH_ROOT / 'dist' / ('live-release-' + revision + '.mjs')).as_uri(),
                   'config': {'overlayPath': str(overlay), 'drainTimeoutMs': observer_timeout_ms(timeout),
                              'receiptPath': str(run / ('dsh-live-release-' + revision + '.json'))}}
        staged.append({'insert': [watcher]})
        incoming.append({'insert': [watcher]})
        next_content[profile] = yaml.dump(incoming, Dumper=Dumper, sort_keys=False, allow_unicode=True).encode()
    else:
        for row in profile_rows(staged):
            if row.get('id') == watcher['id']:
                row.update(watcher)
    ready_file = Path(watcher['config']['receiptPath'])
    def loaded_runtime(*, require_native=False):
        if require_native:
            return rpc.call('benchforgeWorkbench/read', {'query': {'view': 'runtime'}})
        with rpc.opener.open(rpc.url + '/api/benchforge/workbench?view=runtime', timeout=10) as response:
            return json.load(response)

    written = []
    try:
        atomic_write(profile, yaml.dump(staged, Dumper=Dumper, sort_keys=False, allow_unicode=True).encode())
        written.append(profile)
        reconcile_release_observer(host, watcher['name'])
        deadline = time.monotonic() + timeout
        while True:
            ready = json.loads(ready_file.read_text()) if ready_file.is_file() else {}
            if ready.get('pid') == int(host) and ready.get('module') == watcher['name']:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError('The trusted DSH release observer has not loaded')
            time.sleep(.5)
        atomic_write(overlay, next_content[overlay])
        written.append(overlay)
        deadline = time.monotonic() + timeout
        host_ids = {row['id'] for row in RELEASE_COMPONENTS['host']}
        last_status = {}
        while time.monotonic() < deadline:
            tools_ready = host_ready = False
            missing_tools = []
            read_error = None
            observer = json.loads(ready_file.read_text()) if ready_file.is_file() else {}
            if observer.get('error'):
                raise RuntimeError('DSH release observer failed: ' + observer['error'])
            try:
                runtime = loaded_runtime(require_native=base.WORKBENCH_PLUGIN_ID in modules)
                missing_tools = [key for key, value in modules.items() if key not in host_ids and
                                 (runtime.get('preset_components', {}).get(key, {}).get('module') != value or
                                  runtime.get('preset_components', {}).get(key, {}).get('state') != 2)]
                tools_ready = not missing_tools
                host_ready = all(
                    runtime.get('components', {}).get(component, {}).get('module') == module and
                    (not declared[component].get('revision_field') or
                     str(runtime['components'][component].get('revision')) == revision)
                    for component, module in modules.items() if component in host_ids
                )
            except (OSError, ValueError, RuntimeError) as error:
                read_error = str(error)
            last_status = {'host_ready': host_ready, 'missing_preset_components': missing_tools,
                           'read_error': read_error}
            if tools_ready and host_ready:
                if process('dsh')[::2] != (host, host_start) or process('benchforge')[::2] != (backend, backend_start):
                    raise RuntimeError('A monitored process changed during the DSH update')
                atomic_write(profile, next_content[profile])
                write_release_receipt(revision, modules, runtime)
                print(json.dumps({'dsh_pid': host, 'backend_pid': backend, 'revision': revision, 'modules': modules}))
                return
            time.sleep(1)
        raise TimeoutError('The running DSH has not reported the selected revision: ' + json.dumps(last_status))
    except BaseException:
        # Keep the new observer mounted until it has restored the old Host.
        if overlay in written:
            atomic_write(overlay, previous[overlay])
            deadline = time.monotonic() + timeout
            old_rows = {row['id']: row for row in profile_rows(yaml.load(previous[overlay].decode(), Loader=Loader))}
            while time.monotonic() < deadline:
                try:
                    restored = loaded_runtime().get('components', {})
                    if all(restored.get(key, {}).get('module') == row['name']
                           for key, row in old_rows.items() if key in {item['id'] for item in RELEASE_COMPONENTS['host']}):
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(1)
        if profile in written:
            atomic_write(profile, previous[profile])
        raise


# Backup and hot-update existing presets and host declarations, reload via RPC, and verify service process status.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    base.add_source_arguments(parser)
    parser.add_argument("--profile", type=Path, default=Path.home() / ".local/share/dsh-qwen/home/profiles/web/cordis.patch.yml")
    parser.add_argument("--python", type=Path, default=ROOT / ".deployment/python-development")
    parser.add_argument("--mode-config", type=Path, default=ROOT / "config/benchforge.local.json")
    parser.add_argument("--service-config", type=Path, default=base.default_service_config(ROOT))
    parser.add_argument("--dsh-service", default="dsh-qwen.service")
    parser.add_argument("--dsh-url", default="http://127.0.0.1:3080")
    parser.add_argument("--pull", action="store_true", help="First fast-forward the checkout's current branch")
    parser.add_argument("--rolling-tool", action="append", choices=(
        'all', *(row['id'] for group in ('host', 'preset') for row in RELEASE_COMPONENTS.get(group, []))),
        help="Replace a built BenchForge component in the live detached DSH process")
    parser.add_argument("--launcher-overlay", type=Path)
    parser.add_argument("--build-root", type=Path,
                        help="Use build.mjs --release-dir output without rewriting watched Host bundles")
    parser.add_argument("--drain-timeout", type=float, default=210)
    args = parser.parse_args()
    if args.rolling_tool:
        if args.pull:
            parser.error('--rolling-tool uses already built checkout bundles')
        return rolling_tool_update(args.profile, args.launcher_overlay, args.dsh_url,
                                   args.rolling_tool, args.drain_timeout, args.build_root)
    if args.pull:
        branch = subprocess.check_output(["git", "branch", "--show-current"], cwd=ROOT, text=True).strip()
        if not branch:
            raise RuntimeError("--pull requires a checked-out branch")
        subprocess.run(["git", "pull", "--ff-only", "origin", branch], cwd=ROOT, check=True)
        script = ROOT / 'src/dsh/presets/hot_update.py'
        remaining = [argument for argument in sys.argv[1:] if argument != '--pull']
        return subprocess.run([sys.executable, str(script), *remaining], check=True).returncode
    for file in [args.profile, args.python, args.mode_config, args.service_config]:
        if not file.is_file():
            raise FileNotFoundError(file)
    services_before = monitored_services(args.dsh_service)
    if services_before[args.dsh_service]["ActiveState"] != "active":
        raise RuntimeError("DSH must already be running; this script never starts or restarts it")
    rpc = DshRpc(args.dsh_url, args.dsh_service, services_before[args.dsh_service]["MainPID"])
    revision = str(time.time_ns())
    previous = args.profile.read_bytes()
    profile = yaml.load(previous.decode("utf-8"), Loader=Loader)
    sources = base.load_sources(args.dsh_root, args.node, args.dsh_resolve_from)
    updated = update_profile(profile, args.python, args.mode_config, args.service_config, revision, sources=sources)
    components = [row['id'] for group in ('host', 'preset') for row in RELEASE_COMPONENTS.get(group, [])]
    modules = release_modules(components, revision, build_root=args.build_root)
    bind_release(updated, modules, revision)
    deployment = ROOT / ".deployment"
    deployment.mkdir(exist_ok=True)
    backup = deployment / "benchforge-before-hot-update.yml"
    backup.write_bytes(previous)
    atomic_write(args.profile, yaml.dump(updated, Dumper=Dumper, sort_keys=False, allow_unicode=True).encode("utf-8"))
    try:
        deadline = time.monotonic() + 40
        while True:
            roster = rpc.call("agentPresets/list", {})
            presets = {row['id']: row for row in roster['presets']}
            ready = all(preset_id in presets and not presets[preset_id].get('broken')
                        and presets[preset_id].get('name') == metadata['name']
                        for preset_id, metadata in base.PRESETS.items())
            if ready and all(revision in json.dumps(rpc.call('agentPresets/read', {'agentPreset': preset_id}))
                             for preset_id in base.PRESETS):
                try:
                    with rpc.opener.open(args.dsh_url.rstrip('/') + '/api/benchforge/workbench?view=runtime',
                                         timeout=10) as response:
                        runtime = json.load(response)
                    if runtime.get('ui_revision') == revision and adopted_components(runtime, updated, revision):
                        break
                except (OSError, ValueError):
                    pass  # The old reader may still be retiring; never count it as adoption.
            if time.monotonic() >= deadline:
                raise TimeoutError("DSH did not adopt the BenchForge preset within 40 seconds")
            time.sleep(2)
        services_after = {name: service_state(name) for name in services_before}
        if services_after != services_before:
            raise RuntimeError("A monitored service changed during the hot update")
        write_release_receipt(revision, modules, runtime)
        receipt = {"repository": str(ROOT), "preset": base.BENCHFORGE_ID, "revision": revision,
                   "presets": {key: value['name'] for key, value in base.PRESETS.items()},
                   "workbench_revision": runtime['ui_revision'], "components": runtime['components'],
                   "services_before": services_before,
                   "services_after": services_after, "restarted": False,
                   "profile_backup": str(backup), "heavy_model_start": False}
        (deployment / "benchforge-hot-update.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        print(json.dumps(receipt, ensure_ascii=False))
    except Exception:
        atomic_write(args.profile, previous)
        raise


if __name__ == "__main__":
    main()
