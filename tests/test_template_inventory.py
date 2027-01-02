"""A canonical library view with owner-scoped admission and profile resolution."""
from unittest import TestCase

from capabilities.task_catalog import registry
from capabilities.task_catalog.template_admission import planned_template_scope
from pipelines.catalog import catalog
from tests.test_template_proposal_v3 import proposal


class TemplateInventoryTests(TestCase):
    def test_library_contains_one_row_per_template_across_capabilities(self):
        results = catalog({'section': 'template_inventory', 'limit': 10000})
        identities = [row['id'] for row in results['items']]
        self.assertEqual(results['canonical_contracts'], len(registry.template_contracts()))
        self.assertEqual(len(identities), len(set(identities)))
        self.assertIn('C26-T01', identities)
        self.assertTrue(any('.' in identity for identity in identities))
        self.assertTrue(all('origin' not in row and 'uses' not in row for row in results['items']))

    def test_generation_profiles_are_configuration_not_duplicate_templates(self):
        profile = registry.profile_templates()[0]
        identity = profile['id']
        canonical = registry.resolve_template(identity)['contract_id']
        result = catalog({'section': 'template_inventory', 'item_id': identity,
                          'include_generation_profiles': True})
        row, = result['items']
        self.assertEqual(row['id'], canonical)
        self.assertEqual(row['requested_identity'], identity)
        self.assertTrue(row['generation_configurations'])

    def test_planned_templates_are_visible_within_their_existing_scope_only(self):
        declaration = {'design': proposal({'task_id': 'C01'}), 'candidate_key': 'inventory'}
        args = {'section': 'template_inventory', 'item_id': 'C01-T-inventory'}
        with planned_template_scope([declaration], registry.catalog_definitions()):
            row, = catalog(args)['items']
            self.assertEqual(row['binding_status'], 'planned')
        self.assertEqual(catalog(args)['total'], 0)

    def test_catalog_exposes_sensor_dependencies_before_allocation(self):
        result = catalog({'section': 'templates', 'item_id': 'C66-T01', 'executable_only': True})
        row, = result['items']
        self.assertIn('rgbd_point_cloud', row['observation_requirements']['channels'])
        self.assertIn('sensor_data', row['question_authoring']['assessment_input_contract']['required_roles'])


def test_approved_definition_is_visible_only_to_its_active_owner(tmp_path, monkeypatch):
    from sqlalchemy import JSON, MetaData, create_engine
    import pytest

    from capabilities.task_catalog.benchmark import approved_catalog
    from server.access_requests import authorize_request
    from capabilities.task_catalog.template_admission import (
        approval_contract, candidate_id, design_for, publish_definition, resolve_anchor,
    )
    from database.access import AccessScope
    from database.schema import production_template_versions, workspaces, workspace_sessions
    from service_access.access_scope import TrustedAccess, access_context
    from storage import template_definitions

    # Exercise the actual joins and scope checks on an isolated local database.
    engine = create_engine('sqlite://')
    metadata = MetaData()
    workspaces.to_metadata(metadata)
    workspace_sessions.to_metadata(metadata)
    table = production_template_versions.to_metadata(metadata)
    table.c.contract.type = JSON()
    metadata.create_all(engine)
    monkeypatch.setattr(template_definitions, 'lock_entity', lambda *_: None)

    def identity(workspace, *, owner='owner', host='host', key='test-key'):
        root = tmp_path / workspace
        access = TrustedAccess(AccessScope(host, 'session-' + workspace, workspace, owner, 1, 1),
                               str(root), key, template_store=engine)
        with engine.begin() as connection:
            connection.execute(workspaces.insert().values(
                workspace_id=workspace, host_id=host, owner_id=owner, root_path=str(root)))
            connection.execute(workspace_sessions.insert().values(
                workspace_id=workspace, host_id=host, session_id=access.scope.session_id))
        return access

    source, target = identity('source'), identity('target')
    design = proposal({'task_id': 'C01'})
    bases = registry.catalog_definitions()
    template = design_for(design, bases)
    tid = candidate_id(template, 'revision')
    record = {'id': tid, 'design': design, 'base_contract': approval_contract(resolve_anchor(design, bases)),
              'tolerance': None, 'reviewers': ['private-reviewer'], 'evidence': 'private-path'}
    route = '/production/template-catalog'
    with pytest.raises(PermissionError):
        authorize_request(None, route, {'view': 'revision'})
    with access_context(target):
        assert approved_catalog('revision') == {'revision': []}
        with pytest.raises(ValueError):
            authorize_request(None, route, {'view': 'templates', 'owner_id': 'other'})
    publish_definition(source, 'C01', record, template=template)
    publish_definition(target, 'C01', record, template=template)
    with pytest.raises(ValueError, match='already has an approved program'):
        publish_definition(target, 'C01', {**record, 'id': candidate_id(template, 'other')}, template=template)
    with access_context(target):
        revision, = approved_catalog('revision')['revision']
        assert revision[0] == tid
        visible, = approved_catalog('templates')['items']
        assert visible['id'] == tid and 'reviewers' not in visible
    stored, = template_definitions.definitions(engine, target.scope)
    assert 'private-reviewer' not in stored['contract']['payload']
    assert 'private-path' not in stored['contract']['payload']
    with pytest.raises(ValueError, match='immutable'):
        publish_definition(target, 'C01', {**record, 'design': {**design, 'title': 'different'}})
    with access_context(target):
        row, = catalog({'section': 'template_inventory', 'item_id': tid, 'executable_only': True})['items']
        assert registry.contract_reference(tid)['contract_version'] == row['contract_version']
    for other in (identity('other', owner='other'), identity('host2', host='different'),
                  identity('key2', key='invalid')):
        with access_context(other), pytest.raises(ValueError, match='Unknown template ID'):
            registry.resolve_template(tid)
    with engine.begin() as connection:
        connection.execute(workspaces.update().where(workspaces.c.workspace_id == 'source').values(state='revoked'))
    with access_context(target):
        assert approved_catalog('revision') == {'revision': []}
        assert approved_catalog('templates') == {'items': []}
        with pytest.raises(ValueError, match='Unknown template ID'):
            registry.resolve_template(tid)
