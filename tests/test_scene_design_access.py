"""Nested scene plans and prior capture references retain conversation scope."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from capabilities.scene_authoring.contracts.scene_design import (
    saved_design, previous_capture, validate_brief_revision, plan_declaration_current, require_prior_brief,
    validate_scene_brief,
)
from database.access import AccessScope
from service_access.access_scope import TrustedAccess, access_context
from service_access.resource_files import read_owned_resource, resolve_owned_resource


class SceneDesignAccessTests(unittest.TestCase):
    # Establish session workspaces, private service artifacts, and trusted identities for scenario design source authorization validation.
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / 'workspace-a'
        self.workspace.mkdir()
        self.artifacts = self.root / 'artifacts'
        self.artifacts.mkdir()
        self.access = TrustedAccess(
            AccessScope('host', 'session-a', 'workspace-a', 'owner', 1, 1), str(self.workspace))

    # Write a minimal evaluation plan and return a scenario program fixture referencing that plan.
    def plan(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'schema': 'benchforge.assessment/v1',
                                   'scenes': {'designs': [{'id': 'room'}]}}), encoding='utf-8')
        return {'provenance': {'sources': [
            {'kind': 'scene_plan', 'path': str(path), 'scene_design_id': 'room'}]}}

    # Verify that external session plans are denied access before content parsing.
    def test_foreign_plan_is_denied_before_parsing(self):
        program = self.plan(self.root / 'workspace-b/plan.json')
        with access_context(self.access), patch.dict(os.environ, {'BENCHFORGE_ARTIFACTS': str(self.artifacts)}):
            with self.assertRaises(PermissionError):
                saved_design(program)

    @unittest.skipUnless(os.name == 'posix', 'Descriptor-relative file reads require Linux')
    def test_execution_repair_inherits_the_unchanged_frozen_brief(self):
        directory = self.workspace / 'prior'
        directory.mkdir()
        design = {'id': 'room', 'hard_requirements': ['retain real objects']}
        frozen = {**design, 'plan_version': [120, 10], 'plan_path': 'old-plan.json'}
        (directory / 'scene_brief.json').write_text(json.dumps(frozen), encoding='utf-8')
        current = {**design, 'plan_version': [155, 12], 'plan_path': 'current-plan.json'}
        with access_context(self.access):
            require_prior_brief(current, directory, self.artifacts)
            with self.assertRaisesRegex(ValueError, 'reference the frozen brief'):
                require_prior_brief({**current, 'hard_requirements': []}, directory, self.artifacts)

    def test_implicit_ground_is_support_and_requires_a_named_object_for_mounting(self):
        relation = {'type': 'mounted_to', 'source': 'cabinet', 'target': 'ground',
                    'description': 'Mount cabinet to the west wall.'}
        brief = {
            'name': 'Reading room', 'summary': 'Room with a mounted cabinet.',
            'hard_requirements': ['Keep the west wall cabinet'],
            'physical_assumptions': ['Static fixtures'],
            'object_roles': [{'object_id': 'cabinet', 'role': 'storage'}],
            'relations': [relation],
        }
        objects = {'cabinet', 'west_wall'}
        with self.assertRaisesRegex(ValueError, '/relations/0/target: mounted_to requires'):
            validate_scene_brief(brief, objects)
        validate_scene_brief(brief, objects | {'ground'})
        relation['target'] = 'west_wall'
        validate_scene_brief(brief, objects)
        relation.update(type='supported_by', target='ground', description='Cabinet rests on the ground.')
        validate_scene_brief(brief, objects)

    # Verify design briefs cannot be read from other sessions' collection directories.
    def test_initial_workspace_images_cannot_establish_a_capture_origin(self):
        draft = {'revision': 1, 'evidence_directory': 'work/design',
                 'evidence_refs': [{'path': 'work/design/preview/rgb.png'}]}
        brief = {'revision_history': [draft]}
        validate_brief_revision(brief, self.workspace / 'plan.json', self.artifacts)
        self.assertIsNone(previous_capture(brief))
        for update in ({'revision': 2}, {'previous_attempt': 'task'},
                       {'evidence_refs': [{'path': 'work/design/capture/view_0.png'}]},
                       {'evidence_refs': [{'path': 'work/design/../evidence.png'}]}):
            with self.assertRaises(ValueError):
                validate_brief_revision({'revision_history': [{**draft, **update}]}, self.workspace / 'plan.json')

    def test_foreign_brief_directory_is_denied(self):
        foreign = self.root / 'workspace-b/capture'
        foreign.mkdir(parents=True)
        (foreign / 'scene_brief.json').write_text('{}', encoding='utf-8')
        design = {'previous_capture_directory': str(foreign), 'revision_history': []}
        with access_context(self.access), self.assertRaises(PermissionError):
            validate_brief_revision(design, self.workspace / 'plan.json', self.artifacts)

    # Verify matching file versions cannot substitute for plan ownership validation.
    def test_matching_version_cannot_bypass_plan_ownership(self):
        path = self.root / 'workspace-b/plan.json'
        self.plan(path)
        declaration = {'plan_path': str(path),
                       'plan_version': [path.stat().st_size, path.stat().st_mtime_ns]}
        with access_context(self.access):
            self.assertFalse(plan_declaration_current(declaration))

    # Verify access to production resources requires database confirmation of session ownership.
    def test_production_resource_requires_matching_database_owner(self):
        path = self.artifacts / 'sf_private.scene0/revision_0/scene_brief.json'
        path.parent.mkdir(parents=True)
        path.write_text('{}', encoding='utf-8')
        engine = MagicMock()
        connection = engine.connect.return_value.__enter__.return_value
        with access_context(self.access), patch('service_access.resource_files.validate_scope'):
            for owner in (None, {'workspace_id': 'workspace-b', 'session_id': 'session-b'},
                          {'workspace_id': 'workspace-a', 'session_id': 'session-b'}):
                connection.execute.return_value.mappings.return_value.first.return_value = owner
                with self.subTest(owner=owner), self.assertRaises(PermissionError):
                    resolve_owned_resource(engine, self.artifacts, path)
            connection.execute.return_value.mappings.return_value.first.return_value = {
                'workspace_id': 'workspace-a', 'session_id': 'session-a'}
            self.assertEqual(resolve_owned_resource(engine, self.artifacts, path), path.resolve())

    # Verify that the current session's own plans and prior evidence can still be reused normally.
    @unittest.skipUnless(os.name == 'posix', 'Descriptor-relative file reads require Linux')
    def test_own_plan_and_prior_evidence_remain_usable(self):
        path = self.workspace / 'plan.json'
        program = self.plan(path)
        previous = self.workspace / 'previous'
        (previous / 'capture').mkdir(parents=True)
        (previous / 'scene_brief.json').write_text('{"hard_requirements": ["retain"], "revision_history": []}', encoding='utf-8')
        (previous / 'capture/view_0.png').write_bytes(b'OWN_EVIDENCE')
        (previous / 'capture/evidence.json').write_text('{}', encoding='utf-8')
        design = {'previous_capture_directory': str(previous), 'hard_requirements': ['retain'],
                  'revision_history': [{'revision': 1, 'evidence_directory': str(previous),
                       'changes': ['repaired position'], 'unresolved': [], 'evidence_refs': [
                           {'path': 'capture/view_0.png', 'observation': 'image'},
                           {'path': 'capture/evidence.json', 'observation': 'physical evidence'}]}]}
        with access_context(self.access):
            self.assertEqual(saved_design(program)[1]['id'], 'room')
            validate_brief_revision(design, path)

    # Verify that workspace and evidence authorizations remain consistent when Windows short and long paths are equivalent.
    @unittest.skipUnless(os.name == 'nt', 'Windows short-path aliases')
    def test_short_paths_preserve_workspace_and_evidence_ownership(self):
        import ctypes
        from ctypes import wintypes
        short_path = ctypes.WinDLL('kernel32', use_last_error=True).GetShortPathNameW
        short_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        short_path.restype = wintypes.DWORD
        directory = self.artifacts / 'sf_owned.scene0/revision_0'
        directory.mkdir(parents=True)
        engine = MagicMock()
        connection = engine.connect.return_value.__enter__.return_value
        owner = connection.execute.return_value.mappings.return_value.first
        for path in (self.workspace / 'scene plan.json', directory / 'scene brief.json'):
            path.write_text('{}', encoding='utf-8')
            buffer = ctypes.create_unicode_buffer(32768)
            length = short_path(str(path.resolve()), buffer, len(buffer))
            self.assertGreater(length, 0)
            self.assertLess(length, len(buffer))
            alias = Path(buffer.value)
            if alias == path.resolve():
                self.skipTest('Filesystem has 8.3 short names disabled')
            owner.return_value = {'workspace_id': 'workspace-a', 'session_id': 'session-a'}
            with self.subTest(path=path), access_context(self.access), patch('service_access.resource_files.validate_scope'):
                self.assertEqual(resolve_owned_resource(engine, self.artifacts, alias), path.resolve())
                if path.parent == directory:
                    owner.return_value = {'workspace_id': 'workspace-a', 'session_id': 'session-b'}
                    with self.assertRaises(PermissionError):
                        resolve_owned_resource(engine, self.artifacts, alias)

    # Verify that canonical path comparisons do not erroneously authorize self-owned evidence accessed via links.
    @unittest.skipUnless(os.name == 'posix', 'Symbolic link regression')
    def test_canonical_comparison_does_not_authorize_linked_owned_evidence(self):
        directory = self.artifacts / 'sf_owned.scene0/revision_0'
        directory.mkdir(parents=True)
        path = directory / 'scene_brief.json'
        path.write_text('{}', encoding='utf-8')
        link = self.root / 'evidence-link'
        link.symlink_to(directory, target_is_directory=True)
        engine = MagicMock()
        connection = engine.connect.return_value.__enter__.return_value
        connection.execute.return_value.mappings.return_value.first.return_value = {
            'workspace_id': 'workspace-a', 'session_id': 'session-a'}
        with access_context(self.access), patch('service_access.resource_files.validate_scope'):
            with self.assertRaises(PermissionError):
                resolve_owned_resource(engine, self.artifacts, link / path.name)

    # Verify that planned symlinks cannot obscure the true origin of other sessions.
    @unittest.skipUnless(os.name == 'posix', 'Descriptor-relative file reads require Linux')
    def test_plan_symlink_cannot_hide_foreign_file(self):
        foreign = self.root / 'workspace-b/plan.json'
        self.plan(foreign)
        link = self.workspace / 'plan.json'
        link.symlink_to(foreign)
        with access_context(self.access), self.assertRaises(PermissionError):
            saved_design({'provenance': {'sources': [
                {'kind': 'scene_plan', 'path': str(link), 'scene_design_id': 'room'}]}})

    # Verify that private owned evidence is read via validated file descriptors to prevent post-check substitution.
    @unittest.skipUnless(os.name == 'posix', 'Descriptor-relative file reads require Linux')
    def test_private_owned_evidence_uses_checked_file_descriptor(self):
        path = self.artifacts / 'sf_owned.scene0/revision_0/scene_brief.json'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'{"owned":true}')
        engine = MagicMock()
        connection = engine.connect.return_value.__enter__.return_value
        connection.execute.return_value.mappings.return_value.first.return_value = {
            'workspace_id': 'workspace-a', 'session_id': 'session-a'}
        with access_context(self.access), patch('service_access.resource_files.validate_scope'):
            content, version = read_owned_resource(path, limit=1024, engine=engine, artifact_root=self.artifacts)
        self.assertEqual(content, b'{"owned":true}')
        self.assertEqual(version[0], len(content))
