"""A canonical library view with workspace visibility and legacy ID resolution."""
from unittest import TestCase

from capabilities.task_catalog import registry
from capabilities.task_catalog.template_admission import planned_template_scope
from pipelines.catalog import catalog
from tests.test_template_proposal_v3 import proposal


class TemplateInventoryTests(TestCase):
    def test_library_contains_one_row_per_template_from_both_implementations(self):
        results = catalog({'section': 'template_inventory', 'limit': 10000})
        identities = [row['id'] for row in results['items']]
        self.assertEqual(results['canonical_contracts'], len(registry.template_contracts()))
        self.assertEqual(len(identities), len(set(identities)))
        self.assertIn('C26-T01', identities)
        self.assertTrue(any('.' in identity for identity in identities))
        self.assertTrue(all('origin' not in row and 'uses' not in row for row in results['items']))

    def test_generation_profiles_are_configuration_not_duplicate_templates(self):
        profile = registry.synthetic_templates()[0]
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
        args = {'section': 'template_inventory', 'item_id': 'C01-X-inventory'}
        with planned_template_scope([declaration], registry.formal_templates()):
            row, = catalog(args)['items']
            self.assertEqual(row['binding_status'], 'planned')
        self.assertEqual(catalog(args)['total'], 0)

    def test_catalog_exposes_sensor_dependencies_before_allocation(self):
        result = catalog({'section': 'templates', 'item_id': 'C66-T01', 'executable_only': True})
        row, = result['items']
        self.assertIn('rgbd_point_cloud', row['observation_requirements']['channels'])
        self.assertIn('sensor_data', row['question_authoring']['assessment_input_contract']['required_roles'])
