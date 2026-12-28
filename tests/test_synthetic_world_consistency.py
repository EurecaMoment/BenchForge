"""A shared observation must have one trajectory and consistent geometric facts."""

from capabilities.dataset_authoring.spatial.generation import _item_identity, make_item
from capabilities.dataset_authoring.spatial.task_generators.motion import task as motion_task
from capabilities.task_catalog.registry import synthetic_selection


def test_turning_questions_reuse_the_same_trajectory_as_the_first_render():
    for capability in ('N05', 'N14'):
        templates = [row for row in synthetic_selection(capability=capability) if row['scene_profile'] == 'turning']
        assert len(templates) == 12
        for seed in range(42000, 42020):
            _, shared = make_item(templates[0], seed, 2, 'same-world')
            for template in templates[1:]:
                _, gold = make_item(template, seed, 2, 'same-world')
                assert gold['scene']['motion']['positions'] == shared['scene']['motion']['positions']
                assert gold['answer'] == motion_task(shared['scene'], capability, template['query'])['answer']


def test_equal_center_coordinates_are_neither_right_nor_below():
    for template in synthetic_selection(capability='N12'):
        if template['query'] != 'scene_facts':
            continue
        for seed in range(42000, 42020):
            question, gold = make_item(template, seed, 2, 'same-world')
            first, second = [obj['position'] for obj in gold['scene']['objects'][:2]]
            for axis, labels in enumerate((('left_of', 'same_x', 'right_of'), ('above', 'same_y', 'below'))):
                index = (first[axis] > second[axis]) - (first[axis] < second[axis])
                assert gold['answer'][axis][1] == labels[index + 1]
                assert labels[index + 1] in question['question']


def test_contact_cannot_have_positive_intersection_area():
    expected = {'touching': True, 'overlapping': False, 'intersection_area': 0}
    for template in synthetic_selection(capability='N08'):
        if template['query'] in expected:
            for seed in range(42001, 42020, 5):
                _, gold = make_item(template, seed, 2, 'same-world')
                assert gold['answer'] == expected[template['query']]



def test_modified_generators_do_not_reuse_old_item_identities():
    affected = next(row for row in synthetic_selection(capability='N12') if row['query'] == 'scene_facts')
    unaffected = next(row for row in synthetic_selection(capability='N12') if row['query'] == 'distance_fact')
    for condition in ('natural', 'text_only'):
        assert _item_identity(affected, 42001, condition) != f"{affected['id']}.42001.{condition}"
        assert _item_identity(unaffected, 42001, condition) == f"{unaffected['id']}.42001.{condition}"
