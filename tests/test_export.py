"""Offline publication of verified revisions and protection of local changes."""
from pathlib import Path
import os
from unittest.mock import patch

from fakes import Base, report, wait_for
from workflow import cli
from workflow.common import WORKFLOW_DETAILS, atomic_json, read_json, sha256_file
from workflow.lean.libraries import PINNED
from workflow.workspace import history, publication, snapshot


class Publication(Base):
    def setUp(self):
        super().setUp()
        self.project = Path(self.d)
        self.name = 'theorem-3-2'
        self.runs = self.project / '.statformalizer'
        self.root = self.runs / self.name
        self.output = self.project / 'formalizations'
        self.dest = self.output / self.name
        env = patch.dict(os.environ, LW_ROOT=self.d)
        env.start()
        self.addCleanup(env.stop)

    def deliver(self):
        def finish(s):
            s.write('Formal/Main.lean', 'checked proof')
            s.wf('finish')
            wait_for(s, ['finish_result'])
        ep, _ = self.episode(0, {'formalizer': finish, 'auditor': report})
        self.assertEqual(ep.run()['terminal'], 'delivered')
        self.runs.mkdir()
        Path(ep.root).rename(self.root)
        self.assertFalse((self.root / 'final').exists())
        self.assertFalse(self.output.exists())

    def test_names(self):
        self.assertEqual(cli.fresh_name(self.runs, 'Theorem 3.2'), self.name)
        self.root.mkdir(parents=True)
        self.assertEqual(cli.fresh_name(self.runs, 'Theorem 3.2'), self.name + '-2')
        for name in ('..', '../other', '.git', 'cache', ''):
            self.assertFalse(publication.valid_name(name))

    def test_previous_fingerprint_requires_a_new_audit(self):
        self.deliver()
        result = read_json(self.root / 'result.json')
        result['workflow']['frozen_fingerprint'] = '0' * 64
        atomic_json(self.root / 'result.json', result)
        with self.assertRaisesRegex(ValueError, 'fresh audit'):
            publication.export(self.root, self.output)
        with self.assertRaisesRegex(ValueError, 'fresh audit'):
            cli.verify_saved({}, self.root, result)
        self.assertTrue((self.root / 'REPORT.html').is_file())

    def test_changed_approval_retires_the_reader_before_rechecking(self):
        self.deliver()
        reader = self.root / 'REPORT.html'
        original = reader.read_bytes()
        (self.root / 'audits/auditor-1.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'Approval record changed'):
            cli.verify_saved({}, self.root, read_json(self.root / 'result.json'))
        self.assertFalse(reader.exists())
        self.assertEqual((self.root / 'report/previous/REPORT.html').read_bytes(), original)
        self.assertFalse(read_json(self.root / 'result.json')[WORKFLOW_DETAILS]['report_verified'])

    def test_reader_and_export_require_the_verified_commit(self):
        self.deliver()
        (self.root / 'stable').rename(self.root / 'final')
        with self.assertRaisesRegex(ValueError, 'Missing stable Git repository'):
            publication.export(self.root, self.output)
        with self.assertRaisesRegex(ValueError, 'Missing stable Git repository'):
            cli.report.export(self.root)
        self.assertFalse(self.dest.exists())

    def test_export_uses_verified_commit_even_after_newer_edits(self):
        self.deliver()
        stable = self.root / 'stable'
        expected = (self.root / 'REPORT.html').read_bytes()
        (self.root / 'REPORT.html').write_text('local note')
        (stable / 'Formal/Main.lean').write_text('newer proof')
        history._git(stable, 'commit', '-qam', 'Local edit')
        (stable / 'Formal/Main.lean').write_text('unverified proof')
        (stable / 'Formal/Extra.lean').write_text('untracked')
        with patch.object(cli, 'load_config', side_effect=AssertionError), \
                patch.object(cli.environment, 'ensure_project', side_effect=AssertionError):
            self.assertEqual(cli.main(['export', self.name]), 0)
        self.assertEqual((self.dest / 'REPORT.html').read_bytes(), expected)
        self.assertEqual({p.name for p in self.dest.iterdir()}, {'REPORT.html', 'lean'})
        lean = self.dest / 'lean'
        self.assertEqual({p.name for p in lean.iterdir()}, {*PINNED, '.gitignore', 'Formal.lean', 'Formal'})
        self.assertEqual((lean / 'Formal/Main.lean').read_text(), 'checked proof')
        self.assertFalse((lean / 'Formal/Extra.lean').exists())

    def test_export_from_another_directory_follows_configured_layout(self):
        self.deliver()
        parent = self.project / 'work' / 'runs'
        parent.mkdir(parents=True)
        path = self.root.rename(parent / self.name)
        with patch.dict(os.environ, LW_ROOT=str(self.project / 'other')), \
                patch.dict(cli.config.DEFAULTS, runs_root='${LW_ROOT}/work/runs',
                           export_root='${LW_ROOT}/paper/results'):
            self.assertEqual(cli.main(['export', str(path)]), 0)
        self.assertTrue((self.project / 'paper/results' / self.name / 'REPORT.html').is_file())

    def test_repeat_and_options(self):
        self.deliver()
        self.assertEqual(cli.main(['export', str(self.root)]), 0)
        inode = self.dest.stat().st_ino
        self.assertEqual(cli.main(['export', self.name]), 0)
        self.assertEqual(self.dest.stat().st_ino, inode)
        self.assertEqual(cli.main(['export', self.name, '--include-blueprint', '--report-format', 'md']), 0)
        self.assertTrue((self.dest / 'REPORT.md').exists())
        self.assertTrue((self.dest / 'blueprint/fidelity.json').exists())
        self.assertFalse((self.dest / 'evidence').exists())
        self.assertEqual(cli.main(['export', self.name, '--include-evidence']), 0)
        evidence = self.dest / 'evidence'
        self.assertEqual((evidence / 'Task/PROBLEM.md').read_text(), 'fixture\n')
        self.assertTrue((evidence / 'Task/mapping.json').is_file())
        self.assertTrue((evidence / 'audits/auditor-1.json').is_file())
        summary = read_json(evidence / 'verification.json')
        self.assertNotIn('sessions', summary)
        self.assertEqual(read_json(evidence / 'verified.json')['checks']['delivery_commit'], summary['checkpoint'])
        (self.dest / 'lean/Formal/Main.lean').write_text('unverified proof')
        with self.assertRaisesRegex(ValueError, 'project or evidence changed'):
            publication.verify({}, self.dest, summary)

    def test_legacy_run_and_evidence_remain_readable(self):
        self.deliver()
        path = self.root / 'result.json'
        result = read_json(path)
        details = result[WORKFLOW_DETAILS]
        self.assertNotIn('trusted_report', details)
        details['trusted_report'] = details.pop('report_verified')
        (self.root / 'report/verified.json').rename(self.root / 'report/trusted.json')
        atomic_json(path, result)

        self.assertEqual(cli.main(['export', '--all', '--include-evidence']), 0)
        self.assertEqual(read_json(path), result)
        folder = self.dest / 'evidence'
        self.assertFalse((folder / 'trusted.json').exists())
        (folder / 'verified.json').rename(folder / 'trusted.json')
        summary = read_json(folder / 'verification.json')
        with patch('workflow.review.acceptance.accept_episode', return_value={'summary': {'mechanical_pass': True}}):
            self.assertTrue(publication.verify({}, self.dest, summary)['mechanical_pass'])
            summary['reader'].pop('name')
            (self.dest / 'REPORT.html').rename(self.dest / 'TRUSTED.html')
            self.assertTrue(publication.verify({}, self.dest, summary)['mechanical_pass'])
        self.assertTrue((folder / 'trusted.json').exists())

        details['trusted_file'] = 'TRUSTED.html'
        details.pop('report_file')
        (self.root / 'REPORT.html').rename(self.root / 'TRUSTED.html')
        atomic_json(path, result)
        self.assertEqual(cli.report.export(self.root).name, 'REPORT.html')
        updated = read_json(path)[WORKFLOW_DETAILS]
        self.assertTrue(updated['report_verified'])
        self.assertEqual(updated['report_file'], 'REPORT.html')
        self.assertNotIn('trusted_report', updated)
        self.assertNotIn('trusted_file', updated)
        self.assertEqual(sha256_file(self.root / 'report/verified.json'), details['report_hash'])
        publication.export(self.root, self.project / 'new')

    def test_legacy_record_cannot_replace_missing_current_evidence(self):
        self.deliver()
        (self.root / 'report/verified.json').rename(self.root / 'report/trusted.json')
        with self.assertRaises(FileNotFoundError):
            publication.export(self.root, self.output)
        with self.assertRaises(FileNotFoundError):
            cli.report.export(self.root)
        self.assertTrue((self.root / 'report/previous/trusted.json').is_file())
        self.assertFalse(read_json(self.root / 'result.json')[WORKFLOW_DETAILS]['report_verified'])

    def test_edited_export_reader_cannot_pass_recheck(self):
        self.deliver()
        publication.export(self.root, self.output, evidence=True)
        summary = read_json(self.dest / 'evidence/verification.json')
        (self.dest / 'REPORT.html').write_text('edited report')
        with self.assertRaisesRegex(ValueError, 'reader changed'):
            publication.verify({}, self.dest, summary)

    def test_portable_verification_requires_the_indexed_primary_approval(self):
        self.deliver()
        publication.export(self.root, self.output, evidence=True)
        folder = self.dest / 'evidence'
        result = read_json(folder / 'verification.json')
        details = result[WORKFLOW_DETAILS]
        name = details['approved_audit']
        for change in [{'approvals': {}}, {'terminal': 'partial'},
                       {WORKFLOW_DETAILS: dict(details, approved_audit='absent')}]:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'primary approval'):
                publication.verify({}, self.dest, {**result, **change})
        path = folder / 'audits' / (name + '.json')
        review = read_json(path)
        for change in [{'stage': 'alarm'}, {'auditor': 'another'}, {'valid': False},
                       {'verdict': 'INCOMPLETE'}, {'fingerprint': 'wrong'}]:
            atomic_json(path, {**review, **change})
            result['approvals'][name] = sha256_file(path)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'Approval'):
                publication.verify({}, self.dest, result)

    def test_reader_and_primary_approval_must_agree(self):
        self.deliver()
        publication.export(self.root, self.output, evidence=True)
        folder = self.dest / 'evidence'
        result = read_json(folder / 'verification.json')
        path = folder / 'verified.json'
        record = read_json(path)
        for change in [{'auditor': 'another'}, {'checks': dict(record['checks'], audit_stage='alarm')},
                       {'libraries': {'mathlib': 'unknown'}}]:
            atomic_json(path, {**record, **change})
            result[WORKFLOW_DETAILS]['report_hash'] = sha256_file(path)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'Report evidence'):
                publication.verify({}, self.dest, result)

    def test_unrelated_staged_files_stay_out_of_the_verified_commit(self):
        self.deliver()
        stable = self.root / 'stable'
        (stable / 'Formal/Main.lean').write_text('new proof')
        (stable / '.lake').mkdir()
        (stable / '.lake/log').write_text('private')
        history._git(stable, 'add', '-f', '.lake/log')
        with self.assertRaisesRegex(ValueError, 'Unrelated files'):
            history.commit_verified(self.root, snapshot.working_files(self.root))
        self.assertEqual(history._git(stable, 'rev-parse', 'HEAD').stdout.decode().strip(),
                         read_json(self.root / 'result.json')['checkpoint'])

    def test_all_excludes_unfinished_runs(self):
        self.deliver()
        for status in ('partial', 'needs_review', 'interrupted', 'timeout'):
            atomic_json(self.runs / status / 'result.json', dict(terminal=status))
            with self.assertRaisesRegex(ValueError, 'no current verified delivery'):
                publication.export(self.runs / status, self.output)
        atomic_json(self.runs / 'failed-recheck/result.json', dict(terminal='delivered', workflow={'report_verified': False}))
        self.assertEqual(cli.main(['export', '--all']), 0)
        self.assertEqual(list(self.output.iterdir()), [self.dest])

    def test_local_changes_are_preserved(self):
        self.deliver()
        self.dest.mkdir(parents=True)
        extra = self.dest / 'notes.txt'
        extra.write_text('handwritten')
        with self.assertRaisesRegex(ValueError, '--output'):
            publication.export(self.root, self.output)
        self.assertEqual(extra.read_text(), 'handwritten')
        alternate = self.project / 'release'
        self.assertEqual(cli.main(['export', self.name, '--output', str(alternate)]), 0)
        proof = alternate / self.name / 'lean/Formal/Main.lean'
        proof.write_text('user revision')
        with self.assertRaisesRegex(ValueError, '--output'):
            publication.export(self.root, alternate)
        self.assertEqual(proof.read_text(), 'user revision')
        proof.write_text('checked proof')
        (proof.parent / 'draft').symlink_to(extra)
        with self.assertRaisesRegex(ValueError, '--output'):
            publication.export(self.root, alternate, blueprint=True)
        self.assertTrue((proof.parent / 'draft').is_symlink())

    def test_changed_records_are_rejected(self):
        self.deliver()
        for name in ('report/verified.json', 'input/PROBLEM.md', 'audits/auditor-1.json'):
            path = self.root / name
            data = path.read_bytes()
            path.write_bytes(data + b' ')
            with self.assertRaises(ValueError):
                publication.export(self.root, self.output)
            self.assertFalse(self.dest.exists())
            path.write_bytes(data)

    def test_unavailable_reader_prevents_export(self):
        self.deliver()
        path = self.root / 'result.json'
        data = read_json(path)
        data['workflow']['trusted_report'] = True
        data['workflow']['report_verified'] = False
        atomic_json(path, data)
        with self.assertRaisesRegex(ValueError, 'no current verified delivery'):
            publication.export(self.root, self.output)
