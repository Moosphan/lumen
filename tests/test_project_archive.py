import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from engine.lumen import project_archive
from engine.lumen.service import dispatch


class ProjectArchiveTests(unittest.TestCase):
    def setUp(self):
        lab = tempfile.TemporaryDirectory()
        self.addCleanup(lab.cleanup)
        self.lab = Path(lab.name).resolve()
        self.source = self.lab / 'project'
        self.destination = self.lab / 'destination'
        self.source.mkdir()
        self.destination.mkdir()
        self.state = self.lab / 'state'
        self.write('media/clip.mov', b'film' * 1024)
        self.write('page.html', b'<video src="media/clip.mov"></video>')
        (self.source / 'preview.mov').symlink_to('media/clip.mov')
        self.call('scan', roots=[str(self.source)])
        self.report = self.call('settings', projects={str(self.source): ['Codex']})
        # Filesystem workflow tests use private directories. A separate hosted test uses two real volumes.
        volume = patch.object(project_archive, '_require_distinct_volume', return_value=None)
        volume.start()
        self.addCleanup(volume.stop)

    def write(self, name, contents):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def call(self, cmd, *, cancel=None, **args):
        return dispatch(self.state, dict(cmd=cmd, **args), local_home=self.lab, cancel=cancel)

    def preview(self):
        return self.call('project_archive_preview', project=str(self.source), destination=str(self.destination),
                         scan_id=self.report['scan_id'])

    def archive(self, preview, **kwargs):
        return self.call('project_archive', preview_id=preview['preview_id'], scan_id=self.report['scan_id'], **kwargs)

    def test_copy_verifies_bytes_references_and_relative_symbolic_links(self):
        preview = self.preview()
        result = self.archive(preview)
        archive = self.destination / self.source.name
        self.assertEqual(result['archive'], str(archive))
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(result['references'], 1)
        self.assertEqual(result['links'], 1)
        self.assertEqual((archive / 'media/clip.mov').read_bytes(), (self.source / 'media/clip.mov').read_bytes())
        self.assertEqual(os.readlink(archive / 'preview.mov'), 'media/clip.mov')
        self.assertEqual((archive / 'page.html').read_bytes(), (self.source / 'page.html').read_bytes())
        self.assertEqual(list(self.destination.iterdir()), [archive])

    def test_stale_source_and_replaced_destination_preserve_original(self):
        preview = self.preview()
        changed = self.write('media/clip.mov', b'changed')
        with self.assertRaises(ValueError):
            self.archive(preview)
        self.assertEqual(changed.read_bytes(), b'changed')
        self.assertEqual(list(self.destination.iterdir()), [])

        preview = self.preview()
        replacement = self.lab / 'disconnected'
        self.destination.rename(replacement)
        self.destination.mkdir()
        with self.assertRaises(ValueError):
            self.archive(preview)
        self.assertEqual(list(replacement.iterdir()), [])
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertTrue(self.source.exists())

    def test_nonportable_reference_prevents_publication_after_copy(self):
        original = self.write('page.html', f'<video src="{(self.source / "media/clip.mov").as_uri()}"></video>'.encode())
        preview = self.preview()
        with self.assertRaisesRegex(ValueError, '引用'):
            self.archive(preview)
        self.assertTrue(original.is_file())
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_exclusions_and_unparsed_project_formats_are_reported(self):
        scratch = self.write('scratch.tmp', b'ignore me')
        self.write('edit.prproj', b'opaque editing project')
        self.report = self.call('settings', exclude=[str(scratch)])
        preview = self.preview()
        self.assertEqual(preview['omitted'], [scratch.name])
        result = self.archive(preview)
        archive = Path(result['archive'])
        self.assertEqual(result['warning_count'], 1)
        self.assertIn('edit.prproj', result['warnings'][0])
        self.assertTrue((archive / 'edit.prproj').is_file())
        self.assertFalse((archive / scratch.name).exists())
        self.assertTrue(scratch.is_file())

    def test_missing_reference_does_not_publish(self):
        self.write('page.html', b'<video src="missing.mov"></video>')
        with self.assertRaisesRegex(ValueError, '缺失'):
            self.archive(self.preview())
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_detected_project_needs_no_manual_source_selection(self):
        project = self.lab / 'Documents/Codex/Example'
        project.mkdir(parents=True)
        (project / 'source.txt').write_text('agent input')
        sessions = self.lab / '.codex/sessions'
        sessions.mkdir(parents=True)
        (sessions / 'rollout-fixture.jsonl').write_text(json.dumps({
            'type': 'session_meta', 'payload': {'cwd': str(project)},
        }))
        self.report = self.call('scan_local', startup=True)
        result = self.call('project_archive_preview', project=str(project), destination=str(self.destination),
                           scan_id=self.report['scan_id'])
        self.assertEqual(result['files'], 1)

    def test_cancel_corruption_and_concurrent_name_leave_original_and_target_intact(self):
        preview = self.preview()
        result = self.archive(preview, cancel=lambda: True)
        self.assertEqual(result, {'status': 'cancelled'})
        self.assertEqual(list(self.destination.iterdir()), [])
        with patch.object(project_archive, '_digest_fd', return_value='corrupted'):
            with self.assertRaisesRegex(ValueError, '校验'):
                self.archive(preview)
        self.assertEqual(list(self.destination.iterdir()), [])

        archive = self.destination / self.source.name
        original_commit = project_archive.actions._rename
        def compete(*args, **kwargs):
            archive.mkdir()
            (archive / 'owner.txt').write_text('existing')
            return original_commit(*args, **kwargs)
        with patch.object(project_archive.actions, '_rename', side_effect=compete):
            with self.assertRaisesRegex(ValueError, '同名'):
                self.archive(preview)
        self.assertEqual((archive / 'owner.txt').read_text(), 'existing')
        self.assertEqual(list(self.destination.iterdir()), [archive])
        self.assertEqual((self.source / 'media/clip.mov').read_bytes(), b'film' * 1024)

    def test_target_replaced_during_copy_never_receives_the_archive(self):
        preview = self.preview()
        original = project_archive._copy
        detached = self.lab / 'previous-mount'
        def swap(*args):
            verified = original(*args)
            self.destination.rename(detached)
            self.destination.mkdir()
            return verified
        with patch.object(project_archive, '_copy', side_effect=swap):
            with self.assertRaises((OSError, ValueError)):
                self.archive(preview)
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertEqual(list(detached.iterdir()), [])
        self.assertEqual((self.source / 'media/clip.mov').read_bytes(), b'film' * 1024)
