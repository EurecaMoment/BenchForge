"""Versioned scene/template bindings and shared native evidence in PostgreSQL."""

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import time

from sqlalchemy import func, select

from database.access import validate_scope
from database.config import resolve_workspace_url
from database.engine import engine_for
from database.migrations import initialize_schema
from database.schema import (
    production_evidence_requests as requests,
    production_group_evidence as subscriptions,
    production_item_evidence as items,
    production_question_groups as groups,
    production_scene_versions as scenes,
    production_template_versions as templates,
)
from database.transactions import insert_statement, lock_entities, lock_entity, transaction
from service_access.access_scope import current_access
from storage.access_identity import workspace_namespace


GROUP_STATES = frozenset({
    'pending_match', 'pending_solve', 'pending_capture', 'pending_validation',
    'pending_writing', 'delivered', 'cancelled',
})
CAPTURE_STATES = frozenset({'pending', 'running', 'completed', 'failed', 'invalidated', 'cancelled'})


def _identity(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise ValueError(f'{name} requires a bounded, nonempty business identity')
    return value


def _json(value):
    """Detach caller-owned values and reject non-finite observations."""
    return json.loads(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False))


def scene_version_id(task_id, revision):
    _identity(task_id, 'task_id')
    if type(revision) is not int or revision < 0:
        raise ValueError('Scene revision must be a nonnegative integer')
    return f'scene:{task_id}:r{revision}'


def template_version_id(template_id, version):
    return f'template:{_identity(template_id, "template_id")}:v{_identity(str(version), "version")}'


def _capture_id(scene_id, spec):
    identity = json.dumps([scene_id, spec], sort_keys=True, separators=(',', ':'), allow_nan=False)
    return 'capture_' + hashlib.blake2b(identity.encode(), digest_size=16).hexdigest()


def _record(row):
    return {key: value.isoformat() if hasattr(value, 'isoformat') else value for key, value in dict(row).items()}


class ProductionGraph:
    """Trusted production entry points register only their already validated inputs."""

    def __init__(self, workspace, *, session_id=None, database_url=None, run_id=None):
        self.root = Path(workspace).resolve()
        self.engine = engine_for(resolve_workspace_url(self.root, database_url))
        initialize_schema(self.engine)
        self.access = current_access()
        if self.access:
            if self.root != Path(self.access.root_path).resolve():
                raise PermissionError('Production graph belongs to the verified conversation workspace')
            if session_id not in (None, self.access.scope.session_id):
                raise PermissionError('Production graph belongs to the verified conversation session')
            self.namespace = self.access.scope.workspace_id
            self.session_id = self.access.scope.session_id
        else:
            self.namespace = workspace_namespace(self.engine, self.root, session_id=session_id)
            self.session_id = session_id
        self.run_id = str(run_id) if run_id is not None else None

    @contextmanager
    def _transaction(self):
        with transaction(self.engine) as connection:
            if self.access:
                validate_scope(connection, self.access.scope)
            yield connection

    def _query(self, table, **identity):
        return select(table).where(table.c.workspace_id == self.namespace,
                                   *(table.c[key] == value for key, value in identity.items()))

    def _read(self, connection, table, **identity):
        row = connection.execute(self._query(table, **identity)).mappings().first()
        return _record(row) if row else None

    def _require(self, connection, table, **identity):
        row = self._read(connection, table, **identity)
        if row is None:
            raise ValueError(f'Unknown production {table.name}: {identity}')
        if table is groups:
            self._check_group_owner(row)
        return row

    def _check_group_owner(self, group):
        if group['session_id'] != self.session_id:
            raise PermissionError('Question group belongs to another conversation')

    def _save_new(self, connection, table, values):
        connection.execute(table.insert().values(workspace_id=self.namespace, **values))

    def _update(self, connection, table, identity, values):
        connection.execute(table.update().where(table.c.workspace_id == self.namespace,
            *(table.c[key] == value for key, value in identity.items())).values(**values))

    def freeze_template(self, template_id, version, contract):
        key = template_version_id(template_id, version)
        contract = _json(contract)
        with self._transaction() as connection:
            lock_entity(connection, 'production-template', self.namespace, key)
            old = self._read(connection, templates, template_version_id=key)
            if old and old['contract'] != contract:
                raise ValueError('A frozen template version cannot change its contract')
            if old is None:
                self._save_new(connection, templates, dict(template_version_id=key, template_id=template_id,
                    version=str(version), task_id=contract.get('task_id'), contract=contract))
            return self._require(connection, templates, template_version_id=key)

    def register_scene(self, task_id, revision, snapshot, *, capabilities=None,
                       baseline_scene_version_id=None, acceptance=None):
        key = scene_version_id(task_id, revision)
        snapshot = _json(snapshot)
        with self._transaction() as connection:
            lock_entity(connection, 'production-scene', self.namespace, key)
            old = self._read(connection, scenes, scene_version_id=key)
            if old:
                if old['snapshot'] != snapshot or old['baseline_scene_version_id'] != baseline_scene_version_id:
                    raise ValueError('A frozen scene version cannot change its snapshot or baseline')
                updates = {name: _json(value) for name, value in
                           (('capabilities', capabilities), ('acceptance', acceptance)) if value is not None}
                # A lightweight legacy read must not erase a completed inventory backfill.
                previous = (old['capabilities'] or {}).get('inventory') or {}
                incoming = updates.get('capabilities', {}).get('inventory') or {}
                if (incoming and previous.get('probed') and not incoming.get('probed')
                        and previous.get('schema') == incoming.get('schema')
                        and previous.get('physical_id') == incoming.get('physical_id')
                        and old['acceptance'] == updates.get('acceptance', old['acceptance'])):
                    updates['capabilities']['inventory'] = previous
                if updates:
                    self._update(connection, scenes, {'scene_version_id': key}, updates)
            else:
                self._save_new(connection, scenes, dict(scene_version_id=key, task_id=task_id, revision=revision,
                    baseline_scene_version_id=baseline_scene_version_id, snapshot=snapshot,
                    capabilities=_json(capabilities or {}), acceptance=_json(acceptance or {})))
            return self._require(connection, scenes, scene_version_id=key)

    def ensure_group(self, group_id, template_version_id, scene_version_id, recipe=None):
        group_id = _identity(group_id, 'group_id')
        recipe = _json(recipe or {})
        with self._transaction() as connection:
            lock_entity(connection, 'production-group', self.namespace, group_id)
            old = self._read(connection, groups, group_id=group_id)
            if old:
                self._check_group_owner(old)
            expected = dict(template_version_id=template_version_id, scene_version_id=scene_version_id,
                            recipe=recipe, run_id=self.run_id)
            if old and any(old[name] != value for name, value in expected.items()):
                raise ValueError('A question group is already bound to another version, recipe or run')
            if old is None:
                self._save_new(connection, groups, dict(group_id=group_id, session_id=self.session_id,
                    state='pending_solve', version=1, receipts=[], **expected))
            return self._require(connection, groups, group_id=group_id)

    def capture_request(self, request_id):
        """Read the authoritative acquisition state without choosing a new attempt."""
        with self._transaction() as connection:
            row = self._require(connection, requests, request_id=request_id)
            row['subscriber_count'] = self._subscriber_count(connection, request_id)
            return row

    def scene_version(self, scene_id):
        """Return the registered version when its historical source has been indexed."""
        with self._transaction() as connection:
            return self._read(connection, scenes, scene_version_id=scene_id)

    def certify_observations(self, scene_id, observations):
        """Register sources after formal S3 verification, before question authoring."""
        batch = [(_capture_id(scene_id, spec), spec) for spec in map(_json, observations)]
        with self._transaction() as connection:
            self._require(connection, scenes, scene_version_id=scene_id)
            self._lock_captures(connection, (key for key, _ in batch))
            for key, spec in batch:
                row = self._read(connection, requests, request_id=key)
                if row is None:
                    self._save_new(connection, requests, dict(request_id=key, scene_version_id=scene_id,
                        spec=spec, state='completed', version=1, result={'service_verified': True, **spec}))
                elif row['state'] != 'completed' or row['spec'] != spec or row['scene_version_id'] != scene_id:
                    raise ValueError('A certified observation differs from its registered source')
        return [key for key, _ in batch]

    def _lock_captures(self, connection, request_ids):
        # Certification and member binding can share captures across runs.
        # Take all capture locks in the same order, independent of input order.
        lock_entities(connection, (
            ('production-capture', self.namespace, request_id)
            for request_id in sorted(set(request_ids))
        ))

    def subscribe_capture(self, group_id, spec, *, scene_version_id=None, resume_cancelled=True):
        spec = _json(spec)
        if not isinstance(spec, dict) or not spec:
            raise ValueError('Capture request requires its immutable observation specification')
        scene_id = scene_version_id or spec.get('scene_version_id')
        if not scene_id and spec.get('task_id') and type(spec.get('revision')) is int:
            scene_id = f"scene:{spec['task_id']}:r{spec['revision']}"
        key = _capture_id(scene_id, spec)
        with self._transaction() as connection:
            group = None
            if group_id is not None:
                lock_entity(connection, 'production-group', self.namespace, group_id)
                group = self._require(connection, groups, group_id=group_id)
                if group['state'] == 'cancelled':
                    raise ValueError('A cancelled question group cannot subscribe to evidence')
            lock_entity(connection, 'production-capture', self.namespace, key)
            old = self._read(connection, requests, request_id=key)
            if old is None:
                self._save_new(connection, requests, dict(request_id=key, scene_version_id=scene_id,
                    spec=spec, state='pending', version=1, result={}))
            elif old['spec'] != spec or old['scene_version_id'] != scene_id:
                raise ValueError('Capture identity has a different observation specification')
            elif old['state'] == 'cancelled' and not resume_cancelled:
                raise ValueError('This retained attempt was cancelled; submit a new acquisition request to resume')
            if group is not None:
                if group['state'] == 'delivered':
                    link = self._read(connection, subscriptions, group_id=group_id, request_id=key)
                    if not link or not link['active']:
                        raise ValueError('Delivered public evidence bindings are immutable')
                    row = self._require(connection, requests, request_id=key)
                    row['subscriber_count'] = self._subscriber_count(connection, key)
                    return row
                if scene_id and group['scene_version_id'] != scene_id:
                    variant = self._read(connection, scenes, scene_version_id=scene_id)
                    if not variant or variant['baseline_scene_version_id'] != group['scene_version_id']:
                        raise ValueError('Capture must belong to the group baseline or its registered variant')
                values = dict(workspace_id=self.namespace, group_id=group_id, request_id=key, active=True)
                connection.execute(insert_statement(connection, subscriptions).values(**values)
                    .on_conflict_do_update(index_elements=['workspace_id', 'group_id', 'request_id'],
                                           set_={'active': True}))
                if old and old['state'] == 'cancelled':
                    self._update(connection, requests, {'request_id': key},
                        dict(state='pending', version=old['version'] + 1, updated_at=func.now(),
                             job_id=None, result={}, lease_owner=None, lease_until=None))
            row = self._require(connection, requests, request_id=key)
            row['subscriber_count'] = self._subscriber_count(connection, key)
            return row

    def _subscriber_count(self, connection, request_id):
        return connection.execute(select(func.count()).select_from(subscriptions).where(
            subscriptions.c.workspace_id == self.namespace, subscriptions.c.request_id == request_id,
            subscriptions.c.active.is_(True))).scalar_one()

    def unsubscribe_capture(self, group_id, request_id):
        with self._transaction() as connection:
            lock_entity(connection, 'production-group', self.namespace, group_id)
            lock_entity(connection, 'production-capture', self.namespace, request_id)
            group = self._require(connection, groups, group_id=group_id)
            if group['state'] == 'delivered':
                raise ValueError('Delivered public evidence bindings are immutable')
            self._require(connection, subscriptions, group_id=group_id, request_id=request_id)
            self._update(connection, subscriptions, {'group_id': group_id, 'request_id': request_id}, {'active': False})
            row = self._require(connection, requests, request_id=request_id)
            remaining = self._subscriber_count(connection, request_id)
            if remaining == 0 and row['state'] in {'pending', 'running'}:
                self._update(connection, requests, {'request_id': request_id},
                    dict(state='cancelled', version=row['version'] + 1, updated_at=func.now(),
                         lease_owner=None, lease_until=None))
            result = self._require(connection, requests, request_id=request_id)
            result['subscriber_count'] = remaining
            return result

    def claim_capture(self, request_id, owner, lease_seconds=300):
        owner = _identity(owner, 'capture owner')
        if not 0 < lease_seconds <= 86400:
            raise ValueError('Capture lease must be positive and bounded')
        with self._transaction() as connection:
            lock_entity(connection, 'production-capture', self.namespace, request_id)
            row = self._require(connection, requests, request_id=request_id)
            if (row['state'] in {'completed', 'cancelled'}
                    or row['state'] == 'running' and row['result'].get('batch_id') is not None):
                return None
            if row['lease_owner'] is not None and (row['lease_until'] or 0) > time.time():
                return None
            self._update(connection, requests, {'request_id': request_id},
                dict(state='running', version=row['version'] + 1, lease_owner=owner,
                     lease_until=time.time() + lease_seconds, updated_at=func.now()))
            return self._require(connection, requests, request_id=request_id)

    def record_capture(self, request_id, state, *, job_id=None, result=None, expected_version=None,
                       owner=None, expected_batch_id=None):
        if state not in CAPTURE_STATES:
            raise ValueError('Unknown capture state')
        with self._transaction() as connection:
            lock_entity(connection, 'production-capture', self.namespace, request_id)
            row = self._require(connection, requests, request_id=request_id)
            self._check_version(row, expected_version)
            if owner is not None and row['lease_owner'] != owner:
                raise ValueError('Capture lease belongs to another worker')
            if owner is not None and (row['lease_until'] or 0) <= time.time():
                raise ValueError('Capture lease expired. Claim it again before recording a result.')
            if (row['state'] in {'completed', 'cancelled'}
                    or row['lease_owner'] is not None and (owner is None or expected_version is None)
                    or expected_batch_id is not None and row['result'].get('batch_id') != expected_batch_id
                    or state != 'running' and row['result'].get('batch_id') is not None
                    and expected_batch_id is None and expected_version is None):
                return row
            new_batch = (result is not None and result.get('batch_id') is not None
                         and result.get('batch_id') != row['result'].get('batch_id'))
            updates = dict(state=state,
                           job_id=job_id if job_id is not None else (None if new_batch else row['job_id']),
                           result=_json(result) if result is not None else row['result'])
            if all(row[key] == value for key, value in updates.items()):
                return row
            updates.update(version=row['version'] + 1, updated_at=func.now())
            if state != 'running':
                updates.update(lease_owner=None, lease_until=None)
            self._update(connection, requests, {'request_id': request_id}, updates)
            return self._require(connection, requests, request_id=request_id)

    @staticmethod
    def _check_version(row, expected_version):
        if expected_version is not None and row['version'] != expected_version:
            raise ValueError('Production state changed. Reload its latest version before retrying.')

    def transition_group(self, group_id, state, *, expected_version=None, receipt=None):
        if state not in GROUP_STATES:
            raise ValueError('Unknown question group state')
        with self._transaction() as connection:
            lock_entity(connection, 'production-group', self.namespace, group_id)
            row = self._require(connection, groups, group_id=group_id)
            self._check_version(row, expected_version)
            receipts = list(row['receipts'])
            if receipt is not None and _json(receipt) not in receipts:
                receipts.append(_json(receipt))
            if row['state'] == state and receipts == row['receipts']:
                return row
            if row['state'] == 'delivered':
                retry_fields = ('run_id', 'item_ids', 'dataset', 'recipe')
                if (state == 'delivered' and isinstance(receipt, dict) and receipt.get('dataset')
                        and any(all(previous.get(key) == receipt.get(key) for key in retry_fields)
                                for previous in row['receipts'] if isinstance(previous, dict))):
                    self._check_delivery(connection, row, receipt)
                    return row
                raise ValueError('Delivered question groups are immutable')
            if state == 'delivered':
                self._check_delivery(connection, row, receipt)
            self._update(connection, groups, {'group_id': group_id},
                dict(state=state, receipts=receipts, version=row['version'] + 1, updated_at=func.now()))
            return self._require(connection, groups, group_id=group_id)

    def _check_delivery(self, connection, group, receipt):
        if not isinstance(receipt, dict) or receipt.get('passed') is not True:
            raise ValueError('Question group delivery requires the passed formal acceptance receipt')
        bound = connection.execute(self._query(items, group_id=group['group_id'])).mappings().all()
        recipe = group['recipe']
        planned = recipe.get('planned_id')
        members = {member['member_id']: member for member in recipe.get('members', [])}
        bound_members = {row['member_id'] for row in bound}
        if not bound or not members.keys() <= bound_members or (planned and members.keys() != bound_members):
            raise ValueError('All planned question group members must be bound before atomic delivery')
        if planned and (receipt.get('recipe') != recipe or receipt.get('run_id') != group['run_id']
                        or receipt.get('item_ids') != [row['item_id'] for row in recipe['members']]):
            raise ValueError('Delivery receipt differs from the frozen question group recipe')
        for item in bound:
            version = None
            if planned:
                member = members[item['member_id']]
                if item['item_id'] != f"{group['group_id']}:{member['item_id']}":
                    raise ValueError('Delivered item identity differs from its frozen question group member')
                version = member['scene_version_id']
            self._check_item_evidence(connection, group['group_id'], item['evidence_request_ids'], version)

    def _check_item_evidence(self, connection, group_id, evidence_request_ids, version=None):
        for request_id in evidence_request_ids:
            subscription = self._read(connection, subscriptions, group_id=group_id, request_id=request_id)
            evidence = self._require(connection, requests, request_id=request_id)
            if (not subscription or not subscription['active'] or evidence['state'] != 'completed'
                    or version is not None and evidence['scene_version_id'] != version):
                raise ValueError('Public evidence requires a completed capture actively bound to this group')

    def bind_item(self, group_id, item_id, evidence_request_ids, member_id=None, *, public_evidence=None):
        item_id = _identity(item_id, 'item_id')
        request_ids = sorted(set(evidence_request_ids))
        if not request_ids:
            raise ValueError('A public item must bind its accepted observation requests')
        with self._transaction() as connection:
            lock_entity(connection, 'production-group', self.namespace, group_id)
            group = self._require(connection, groups, group_id=group_id)
            self._check_item_evidence(connection, group_id, request_ids)
            values = dict(group_id=group_id, member_id=member_id, evidence_request_ids=request_ids,
                          public_evidence=_json(public_evidence or []))
            old = self._read(connection, items, item_id=item_id)
            if old and any(old[key] != value for key, value in values.items()):
                raise ValueError('An item is already bound to another group, member or public evidence set')
            if old is None:
                if group['state'] == 'delivered':
                    raise ValueError('Delivered question group members are immutable')
                self._save_new(connection, items, dict(item_id=item_id, **values))
            return self._require(connection, items, item_id=item_id)

    def bind_certified_members(self, group_id, scene_id, members):
        """Install observations already verified by S3, then bind all members atomically."""
        members = list(members)

        with self._transaction() as connection:
            lock_entity(connection, 'production-group', self.namespace, group_id)
            group = self._require(connection, groups, group_id=group_id)
            if group['run_id'] != self.run_id or group['scene_version_id'] != scene_id:
                raise ValueError('Question group differs from the verified run or scene version')
            recipe = group['recipe']
            versions = {}
            if recipe.get('planned_id'):
                expected = {(row['item_id'], row['member_id']): row['scene_version_id']
                            for row in recipe['members']}
                if (len(members) != len(expected)
                        or {(item_id, member_id) for item_id, member_id, _, _ in members} != expected.keys()
                        or recipe['members'][0]['scene_version_id'] != scene_id):
                    raise ValueError('All planned question group members require their frozen scene versions')
                for version in set(expected.values()):
                    self._require(connection, scenes, scene_version_id=version)
                versions = {member_id: version for (_, member_id), version in expected.items()}
            specs = {}
            bindings = []
            for item_id, member_id, observations, media in members:
                version = versions.get(member_id, scene_id)
                evidence = {_capture_id(version, spec): (version, spec) for spec in observations}
                if not evidence:
                    raise ValueError('A public item must bind its accepted observation requests')
                specs.update(evidence)
                bindings.append((item_id, member_id, media, sorted(evidence)))
            delivered = group['state'] == 'delivered'
            self._lock_captures(connection, specs)
            for request_id, (version, spec) in sorted(specs.items()):
                row = self._read(connection, requests, request_id=request_id)
                if row is None and not delivered:
                    self._save_new(connection, requests, dict(request_id=request_id, scene_version_id=version,
                        spec=spec, state='completed', version=1, result={'service_verified': True, **spec}))
                elif row is None or row['state'] != 'completed' or row['spec'] != spec or row['scene_version_id'] != version:
                    raise ValueError('A frozen observation does not match the certified capture')
                if delivered:
                    continue
                values = dict(workspace_id=self.namespace, group_id=group_id, request_id=request_id, active=True)
                connection.execute(insert_statement(connection, subscriptions).values(**values)
                                   .on_conflict_do_update(index_elements=['workspace_id', 'group_id', 'request_id'],
                                                          set_={'active': True}))
            for item_id, member_id, media, evidence_request_ids in bindings:
                # S4 IDs are dataset-local. The graph key includes the immutable group.
                item_id = f'{group_id}:{item_id}'
                values = dict(group_id=group_id, member_id=member_id, public_evidence=_json(media),
                              evidence_request_ids=evidence_request_ids)
                old = self._read(connection, items, item_id=item_id)
                if old and any(old[key] != value for key, value in values.items()):
                    raise ValueError('An item is already bound to a different observation set')
                if old is None:
                    if delivered:
                        raise ValueError('Delivered question group members are immutable')
                    self._save_new(connection, items, dict(item_id=item_id, **values))
            if not delivered and group['state'] != 'pending_validation':
                self._update(connection, groups, {'group_id': group_id}, dict(
                    state='pending_validation', version=group['version'] + 1, updated_at=func.now()))

    def snapshot(self, run_id=None):
        selected_run = str(run_id) if run_id is not None else self.run_id
        with self._transaction() as connection:
            query = self._query(groups, session_id=self.session_id)
            if selected_run is not None:
                query = query.where(groups.c.run_id == selected_run)
            bound_groups = [_record(row) for row in connection.execute(query).mappings()]
            group_ids = [row['group_id'] for row in bound_groups]
            links = [_record(row) for row in connection.execute(self._query(subscriptions).where(
                subscriptions.c.group_id.in_(group_ids))).mappings()]
            request_ids = list({row['request_id'] for row in links})
            observations = [_record(row) for row in connection.execute(self._query(requests).where(
                requests.c.request_id.in_(request_ids))).mappings()]
            scene_ids = {row['scene_version_id'] for row in bound_groups}
            scene_ids.update(member['scene_version_id'] for row in bound_groups
                             if row['recipe'].get('planned_id') for member in row['recipe']['members'])
            return dict(schema='benchforge.production-graph/v1', authority='postgresql',
                groups=bound_groups, subscriptions=links,
                templates=[_record(row) for row in connection.execute(self._query(templates).where(
                    templates.c.template_version_id.in_({row['template_version_id'] for row in bound_groups}))).mappings()],
                scenes=[_record(row) for row in connection.execute(self._query(scenes).where(
                    scenes.c.scene_version_id.in_(scene_ids))).mappings()],
                requests=observations,
                items=[_record(row) for row in connection.execute(self._query(items).where(
                    items.c.group_id.in_(group_ids))).mappings()])
