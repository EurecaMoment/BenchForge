"""Use observed BenchForge backlog to admit registered standby workers."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time
from urllib.request import Request, urlopen

if __package__:
    from .corex_capacity import worker_capacity
    from .corex_resources import CARD_COUNT, HOSTS, drain_marker, fleet_snapshots, idle_cards, paused_loan, pending_isaac
    from .corex_transfer import give_back, handoff, isaac_drained
else:
    from corex_capacity import worker_capacity
    from corex_resources import CARD_COUNT, HOSTS, drain_marker, fleet_snapshots, idle_cards, paused_loan, pending_isaac
    from corex_transfer import give_back, handoff, isaac_drained


MODEL_PORTS = {'trellis': 19301, 'sam': 19302, 'da': 19303, 'flux': 19304}
MODEL_KEYS = {'trellis': 'FASTTRELLIS2_API_KEY', 'sam': 'SAM3_API_KEY',
              'da': 'DA3_API_KEY', 'flux': 'FLUX2KLEIN_API_KEY'}
LOG = logging.getLogger(__name__)
PERIOD = 4
SUSTAINED_SAMPLES = 3
MAX_SAMPLE_AGE = 20
COOLDOWN = 60
QUIET_SAMPLES = 6


@dataclass(frozen=True)
class Donor:
    unit: str
    spec: Path
    port: int
    family: str = 'trellis'


@dataclass(frozen=True)
class Standby:
    family: str
    host: str
    gpu: int
    port: int
    unit: str
    spec: Path
    companions: tuple
    donor: Donor | None = None
    scene_port: int | None = None
    preferred_family: str | None = None


def read_standbys(registry, *, enrollment=None):
    """Load the local units behind exact fleet routes.

    An optional enrollment supplies the candidate manifest for one host before
    it is written. Route ports are on the coordinator's loopback interface.
    """
    standbys = []
    ports = set()
    units = set()
    donor_devices = set()
    donor_ports = set()
    for host in HOSTS:
        folder = registry / host
        manifest = folder / 'autoscale.json'
        if enrollment is not None and enrollment[0] == host:
            records = enrollment[1]
        elif manifest.is_file():
            records = json.loads(manifest.read_text())
        else:
            continue
        if not isinstance(records, list):
            raise ValueError(f'Expected a list of standbys in {manifest}')

        def unit_and_spec(record):
            unit, spec = record['unit'], record['spec']
            if (not re.fullmatch(r'benchforge-corex-[a-z0-9-]+\.service', unit)
                    or not re.fullmatch(r'[a-zA-Z0-9_-]+\.json', spec)):
                raise ValueError(f'Invalid standby unit or specification in {manifest}')
            return unit, folder / spec

        for record in records:
            family, gpu, port = record['family'], record['gpu'], record['port']
            preferred = record.get('preferred_family')
            if preferred not in (None, 'isaac', 'trellis'):
                raise ValueError(f'Invalid preferred family in {manifest}')
            scene_port = record.get('scene_port')
            if (family not in {*MODEL_PORTS, 'isaac'} or type(gpu) is not int
                    or not 0 <= gpu < CARD_COUNT or type(port) is not int
                    or not 1 <= port <= 65535 or port in ports
                    or scene_port is not None and (family != 'isaac' or type(scene_port) is not int
                                                   or not 1 <= scene_port <= 65535 or scene_port == port)):
                raise ValueError(f'Invalid or duplicate standby in {manifest}')
            unit, spec = unit_and_spec(record)
            companions = tuple(unit_and_spec(item) for item in record.get('companions', ()))
            target_units = {unit, *(item[0] for item in companions)}
            if len(target_units) != 1 + len(companions) or any((host, item) in units for item in target_units):
                raise ValueError(f'Duplicate standby unit in {manifest}')
            donor = None
            if 'donor' in record:
                donor_unit, donor_spec = unit_and_spec(record['donor'])
                donor_port = record['donor']['port']
                donor_family = record['donor'].get('family', 'trellis')
                if (family != 'isaac' or donor_family not in ('trellis', 'da')
                        or not donor_unit.startswith(f'benchforge-corex-{donor_family}-')
                        or type(donor_port) is not int or not 1 <= donor_port <= 65535
                        or donor_port == port or donor_unit in target_units
                        or (host, gpu) in donor_devices or donor_port in donor_ports):
                    raise ValueError(f'Invalid TRELLIS donor in {manifest}')
                donor = Donor(donor_unit, donor_spec, donor_port, donor_family)
                donor_devices.add((host, gpu))
                donor_ports.add(donor_port)
            units.update((host, item) for item in target_units)
            ports.add(port)
            standbys.append(Standby(family, host, gpu, port, unit, spec, companions, donor, scene_port, preferred))
    return standbys


def pressure(workers, waiting=0):
    active = [worker for worker in workers if worker['accepting_placement']]
    pending = sum(worker['demand'] for worker in active)
    if waiting:
        return waiting + pending
    if active and all(worker['demand'] > 0 for worker in active):
        return pending if pending > len(active) else 0
    return 0


def model_demand(family, fleet):
    key = json.loads((fleet / '242' / 'credentials' / f'{family}.json').read_text())[MODEL_KEYS[family]]
    request = Request(f'http://127.0.0.1:{MODEL_PORTS[family]}/pool',
                      headers={'Authorization': 'Bearer ' + key})
    with urlopen(request, timeout=3) as result:
        rows = json.load(result)
        waiting = int(result.headers.get('X-BenchForge-Waiting', 0))
    workers = [{'accepting_placement': row['ready'] and row['gpu_memory_mib'] is not None
                and not row.get('draining'),
                'demand': max(row['backlog'], row['inflight']) + row['pending_admissions']}
               for row in rows]
    routes = [[next(host for host, label in HOSTS.items() if label == row['host']), row['gpu'], row['port']]
              for row in rows if 'port' in row and not row['ready'] and not row.get('draining')]
    devices = [[next(host for host, label in HOSTS.items() if label == row['host']),
                row['gpu'], worker['demand']] for row, worker in zip(rows, workers)
               if worker['accepting_placement'] and worker['demand']]
    idle_routes = [[next(host for host, label in HOSTS.items() if label == row['host']), row['gpu'], row['port']]
                   for row, worker in zip(rows, workers)
                   if worker['accepting_placement'] and worker['demand'] == 0 and 'port' in row]
    donor_routes = [[next(host for host, label in HOSTS.items() if label == row['host']),
                     row['gpu'], row['port']] for row in rows if row.get('has_affinity') is False]
    ready_routes = [[next(host for host, label in HOSTS.items() if label == row['host']),
                     row['gpu'], row['port']] for row in rows if row['ready'] and 'port' in row]
    history_routes = [[next(host for host, label in HOSTS.items() if label == row['host']),
                       row['gpu'], row['port']] for row in rows if row.get('history_available') is True]
    load_pressure = pressure(workers, waiting)
    if family in ('trellis', 'da') and workers:
        active = [worker for worker in workers if worker['accepting_placement']]
        if active and all(worker['demand'] > 0 for worker in active):
            load_pressure = max(load_pressure, sum(worker['demand'] for worker in active))
    return {'pressure': load_pressure, 'standby_routes': routes, 'device_demand': devices,
            'idle_routes': idle_routes, 'unbound_routes': donor_routes, 'history_routes': history_routes,
            'ready_routes': ready_routes, 'waiting': waiting}


def isaac_demand(python, inventory, fleet):
    router = Path(__file__).with_name('isaac_fleet.py')
    output = subprocess.check_output([python, '-B', str(router), '--inventory', str(inventory),
                                      '--state', str(fleet), '--plan'], timeout=10, text=True)
    rows = json.loads(output)['workers']
    routes = [[*row['registered_device'], row['port']] for row in rows
              if row['demand'] is None
              or ((row.get('drain_status') or {}).get('draining') is True and not row.get('physical_ready'))]
    devices = [[*row['device'], row['demand']] for row in rows if row['demand']]
    ready = [[*row['device'], row['port']] for row in rows if row.get('physical_ready')]
    waiting = sum(row['queued'] + int(bool(row.get('requested')))
                  for row in rows if not row['accepting_placement'])
    drain_reports = {str(row['port']): row['drain_status'] for row in rows if row.get('drain_status')}
    idle_routes = [[*row['device'], row['port']] for row in rows if row.get('physical_ready') and row['demand'] == 0]
    drained_renderers = [[*row['device'], row['port']] for row in rows if row.get('renderer_idle')]
    requested_routes = [[*row['registered_device'], row['port']] for row in rows if row.get('requested')]
    return {'pressure': pressure(rows, waiting), 'standby_routes': routes, 'device_demand': devices,
            'ready_routes': ready, 'waiting': waiting, 'drain_reports': drain_reports,
            'idle_routes': idle_routes, 'drained_renderers': drained_renderers, 'requested_routes': requested_routes}


def fetch_demands(python, inventory, fleet):
    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = {family: executor.submit(model_demand, family, fleet) for family in MODEL_PORTS}
        futures['isaac'] = executor.submit(isaac_demand, python, inventory, fleet)
        result = {}
        for family, future in futures.items():
            try:
                result[family] = future.result()
            except (OSError, ValueError, KeyError, TypeError, StopIteration, subprocess.SubprocessError) as error:
                LOG.warning('%s pressure sample unavailable: %s', family, error)
        return result


def write_signal(path, demands):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            json.dump({'timestamp': time.time(), 'families': demands}, out)
            out.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_signal(path):
    try:
        sample = json.loads(path.read_text())
        if (-2 <= time.time() - sample['timestamp'] <= MAX_SAMPLE_AGE
                and isinstance(sample['families'], dict)):
            return {family: state for family, state in sample['families'].items()
                    if isinstance(state, dict)}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


def shared_device_load(registry, families):
    signal = read_signal(registry / 'autoscale-demand.json')
    load = {}
    for family in families:
        rows = signal.get(family, {}).get('device_demand')
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, list) or len(row) != 3:
                continue
            host, gpu, demand = row
            if (not isinstance(host, str) or host not in HOSTS
                    or type(gpu) is not int or not 0 <= gpu < CARD_COUNT
                    or type(demand) is not int or demand < 1):
                continue
            device = host, gpu
            load[device] = load.get(device, 0) + demand
    return load


def select_standbys(standbys, host, idle, families):
    eligible = []
    for worker in standbys:
        state = families.get(worker.family, {})
        if (worker.host == host and worker.donor is None and (host, worker.gpu) in idle
                and state.get('streak', 0) >= SUSTAINED_SAMPLES
                and [host, worker.gpu, worker.port] in state.get('standby_routes', ())):
            eligible.append(worker)
    return sorted(eligible, key=lambda worker: (-families[worker.family]['pressure'], worker.gpu))


def can_lend(worker, families, *, require_donor_idle=True):
    model = families.get(worker.donor.family, {})
    isaac = families.get('isaac', {})
    route = [worker.host, worker.gpu, worker.donor.port]
    idle_routes = model.get('idle_routes', ())
    historical = worker.donor.family != 'trellis' or route in model.get('history_routes', ())
    return (bool(model) and not model.get('pressure') and not model.get('waiting')
            and worker.preferred_family != 'trellis'
            and (isaac.get('streak', 0) >= SUSTAINED_SAMPLES
                 or worker.preferred_family == 'isaac' and model.get('quiet_streak', 0) >= QUIET_SAMPLES)
            and (not require_donor_idle or route in idle_routes) and historical
            and any(other[:2] != route[:2] for other in idle_routes))


def select_donors(standbys, host, families):
    isaac = families.get('isaac', {})
    candidates = [worker for worker in standbys
                  if worker.host == host and worker.donor is not None
                  and [host, worker.gpu, worker.port] in isaac.get('standby_routes', ())
                  and can_lend(worker, families)]
    return sorted(candidates, key=lambda worker: (
        [host, worker.gpu, worker.port] not in isaac.get('requested_routes', ()), worker.gpu,
    ))


def select_returns(standbys, host, registry, families):
    isaac = families.get('isaac', {})
    if not isaac:
        return []
    selected = []
    for worker in standbys:
        if (worker.host != host or worker.donor is None or worker.preferred_family == 'trellis'
                or not drain_marker(registry, host, worker.donor.port).is_file()):
            continue
        model = families.get(worker.donor.family, {})
        if not model:
            continue
        if (pending_isaac(registry, host, worker.port).is_file()
                or paused_loan(registry, host, worker.port).is_file()
                or model.get('streak', 0) >= SUSTAINED_SAMPLES
                or (worker.preferred_family != 'isaac' and isaac.get('quiet_streak', 0) >= QUIET_SAMPLES
                    and [host, worker.gpu, worker.port] in isaac.get('idle_routes', ())
                    and [host, worker.gpu, worker.port] not in isaac.get('requested_routes', ()))):
            selected.append(worker)
    return selected


class Admission:
    def __init__(self, host, registry, resources, signal):
        self.host, self.registry, self.resources, self.signal = host, registry, resources, signal
        self.retry_after = {}

    def run(self, *, dry_run=False):
        idle = idle_cards(fleet_snapshots(self.resources, self.registry))
        families = read_signal(self.signal)
        try:
            standbys = read_standbys(self.registry)
        except (OSError, ValueError, KeyError, TypeError) as error:
            LOG.warning('Standby registration unavailable: %s', error)
            standbys = []
        candidates = select_standbys(standbys, self.host, idle, families)
        donors = [worker for worker in select_donors(standbys, self.host, families)
                  if not paused_loan(self.registry, self.host, worker.port).is_file()]
        returns = select_returns(standbys, self.host, self.registry, families)
        result = {'host': self.host, 'idle_cards': idle,
                  'registered_standbys': [w.unit for w in standbys if w.host == self.host],
                  'eligible_standbys': [w.unit for w in candidates],
                  'eligible_donors': [w.donor.unit for w in donors],
                  'returning_donors': [w.donor.unit for w in returns]}
        if dry_run:
            return result
        for worker in returns:
            if not self.model_capacity_needed(worker) or not self.take_turn(worker):
                continue
            try:
                if give_back(worker, self.registry, self.resources,
                             lambda: self.route_ready(worker, 'isaac', worker.port),
                             lambda: self.gateway_drained(worker),
                             lambda: self.renderer_drained(worker),
                             lambda: self.route_ready(worker, worker.donor.family, worker.donor.port),
                             **({'allow_start': lambda: self.model_capacity_needed(worker)}
                                if worker.preferred_family == 'isaac' else {})):
                    LOG.info('Returned %s to %s and retained Isaac gateway %s', worker.donor.unit, worker.donor.family, worker.unit)
                    return result
            except BlockingIOError:
                LOG.debug('Card transfer busy while returning %s', worker.donor.unit)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
                LOG.warning('Could not return %s: %s', worker.donor.unit, error)
            # One return attempt per tick. A blocked return cannot starve idle standbys.
            break
        for worker in candidates:
            if not self.take_turn(worker):
                continue
            try:
                started = worker_capacity(worker.unit, worker.spec, self.resources,
                                          start=True, companions=worker.companions, expected_gpu=worker.gpu)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                LOG.warning('Standby %s failed admission: %s', worker.unit, error)
                continue
            if started['status'] == 'started':
                LOG.info('Admitted %s for %s on %s:%s', worker.unit, worker.family, self.host, worker.gpu)
                return result
        for worker in donors:
            if not self.take_turn(worker):
                continue
            def still_needed():
                return (not paused_loan(self.registry, self.host, worker.port).is_file()
                        and can_lend(worker, read_signal(self.signal), require_donor_idle=False))

            try:
                if handoff(worker, self.registry, self.resources,
                           lambda: self.route_ready(worker, 'isaac', worker.port),
                           still_needed, lambda: self.gateway_drained(worker)):
                    LOG.info('Assigned %s to Isaac after draining %s', worker.unit, worker.donor.unit)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
                LOG.warning('Could not hand off %s to %s: %s', worker.donor.unit, worker.unit, error)
            break
        return result

    def model_capacity_needed(self, worker):
        if worker.preferred_family != 'isaac' or worker.donor.family != 'trellis':
            return True
        state = read_signal(self.signal).get('trellis', {})
        # The four dedicated replicas plus at most four elastic replicas.
        return bool(state) and len(state.get('ready_routes', ())) < 8

    def take_turn(self, worker):
        now = time.monotonic()
        if now < self.retry_after.get(worker.gpu, 0):
            return False
        self.retry_after[worker.gpu] = now + COOLDOWN
        return True

    def route_ready(self, worker, family, port):
        state = read_signal(self.signal).get(family, {})
        return [worker.host, worker.gpu, port] in state.get('ready_routes', ())

    def renderer_drained(self, worker):
        state = read_signal(self.signal).get('isaac', {})
        route = [worker.host, worker.gpu, worker.port]
        return route in state.get('drained_renderers', ())

    def gateway_drained(self, worker):
        state = read_signal(self.signal).get('isaac', {})
        report = state.get('drain_reports', {}).get(str(worker.port))
        return isaac_drained(report, pending_isaac(self.registry, worker.host, worker.port))


def main():
    deployment = Path(__file__).resolve().parents[3]
    registry = deployment / '.benchforge/run/corex-workers'
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fleet', type=Path, required=True)
    parser.add_argument('--python', default='python3', help='Python interpreter with Isaac gRPC dependencies')
    parser.add_argument('--once', action='store_true', help='Report the latest live plan without activating units')
    options = parser.parse_args()
    host = socket.gethostname().split('.', 1)[0]
    if host not in HOSTS:
        parser.error('Expected a Tianshu GPU host')
    signal = registry / 'autoscale-demand.json'
    inventory = registry / 'gpu2/isaac-scheduler.json'
    admission = Admission(host, registry, options.fleet.parent / 'benchforge-cluster', signal)
    if options.once:
        result = admission.run(dry_run=True)
        if host == 'gpu2':
            result['observed_pressure'] = fetch_demands(options.python, inventory, options.fleet)
        print(json.dumps(result))
        return
    logging.basicConfig(level=logging.INFO)
    streaks = {}
    quiet_streaks = {}
    pending = None
    with ThreadPoolExecutor(max_workers=1) as transfers:
        while True:
            if host == 'gpu2':
                families = fetch_demands(options.python, inventory, options.fleet)
                streaks = {family: streaks.get(family, 0) + 1 if state['pressure'] else 0
                           for family, state in families.items()}
                quiet_streaks = {family: quiet_streaks.get(family, 0) + 1 if not state['pressure'] else 0
                                 for family, state in families.items()}
                for family, state in families.items():
                    state['streak'] = streaks[family]
                    state['quiet_streak'] = quiet_streaks[family]
                write_signal(signal, families)
            if pending is None or pending.done():
                if pending is not None:
                    pending.result()
                pending = transfers.submit(admission.run)
            time.sleep(PERIOD)


if __name__ == '__main__':
    main()
