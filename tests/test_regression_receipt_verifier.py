"""A failed, skipped or missing test must not satisfy a historical regression."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from xml.etree.ElementTree import Element, SubElement, ElementTree

from tests.verify_defect_regressions import verify


class RegressionReceiptVerifierTests(TestCase):
    def test_exact_python_and_node_receipts_are_required(self):
        manifest = {
            'PY': ['tests/test_production_contract.py::ProductionContractTests::test_new_capture_must_match_the_complete_scene_design'],
            'JS': ['src/dsh/host/output_limit_recovery_retry.test.mjs::resume'],
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'receipts.xml'
            root = Element('testsuites')
            suite = SubElement(root, 'testsuite')
            python = SubElement(suite, 'testcase', classname='tests.test_production_contract.ProductionContractTests',
                                name='test_new_capture_must_match_the_complete_scene_design')
            node = SubElement(suite, 'testcase', classname='test', file='/checkout/src/dsh/host/output_limit_recovery_retry.test.mjs',
                              name='resume')
            ElementTree(root).write(path)
            self.assertEqual(verify(manifest, [path]), [])
            for tag in ('failure', 'error', 'skipped'):
                with self.subTest(tag=tag):
                    outcome = SubElement(python, tag)
                    ElementTree(root).write(path)
                    self.assertEqual(len(verify(manifest, [path])), 1)
                    python.remove(outcome)
            suite.remove(node)
            ElementTree(root).write(path)
            self.assertEqual(verify(manifest, [path], python_only=True), [])
            self.assertEqual(verify(manifest, [path]), ['JS: ' + manifest['JS'][0]])

    def test_other_class_and_partially_skipped_parameter_group_do_not_pass(self):
        manifest = {'test': ['tests/test_production_contract.py::ProductionContractTests::test_case']}
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'receipts.xml'
            suite = Element('testsuite')
            SubElement(suite, 'testcase', classname='tests.test_production_contract.OtherTests', name='test_case')
            ElementTree(suite).write(path)
            self.assertEqual(len(verify(manifest, [path])), 1)
            classname = 'tests.test_production_contract.ProductionContractTests'
            SubElement(suite, 'testcase', classname=classname, name='test_case[first]')
            skipped = SubElement(suite, 'testcase', classname=classname, name='test_case[second]')
            SubElement(skipped, 'skipped')
            ElementTree(suite).write(path)
            self.assertEqual(len(verify(manifest, [path])), 1)
            skipped.remove(skipped.find('skipped'))
            ElementTree(suite).write(path)
            self.assertEqual(verify(manifest, [path]), [])
