"""Off-host backup adapter (GSWEB-24) against a real restic repository when restic is installed.

The restic-backed tests use a local repository directory; production
configuration only accepts S3, SFTP or HTTPS REST repositories.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from wordpress.backup.offhost import Adapter, BackupError, main, offhost_uri
from wordpress.release.host_ops import HostOps, ReleaseValidationError


IMAGE = 'ghcr.io/grzegorzrzeznikiewicz/gama-wordpress@sha256:' + 'a' * 64
RESTIC = shutil.which('restic')


class UriTests(unittest.TestCase):
    def test_offhost_uri_is_credential_free_and_remote(self):
        self.assertEqual('s3://s3.waw.io.cloud.ovh.net/gama-backups/production',
                         offhost_uri('s3:https://s3.waw.io.cloud.ovh.net/gama-backups/production'))
        self.assertEqual('ssh://backup.example.test/srv/restic/gama',
                         offhost_uri('sftp:restic@backup.example.test:/srv/restic/gama'))
        self.assertEqual('https://rest.example.test/gama', offhost_uri('rest:https://rest.example.test/gama'))
        for bad in ('/var/backups/gama', 'local:/tmp/x', 's3:http://s3.example.test/b/p',
                    'rest:https://user:secret@rest.example.test/gama', 's3:https://s3.example.test/'):
            with self.subTest(bad=bad), self.assertRaises(BackupError):
                offhost_uri(bad)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        os.chmod(self.root, 0o755)
        for name in ('backups', 'state', 'repo', 'wp/bin', 'wp/deploy'):
            (self.root / name).mkdir(parents=True)
        os.chmod(self.root / 'state', 0o700)
        self.password = self.private('password', 'fixture-restic-password\n')
        self.credentials = self.private('credentials', '# none needed for a local repository\n')
        self.env_file = self.private('production.env', 'WORDPRESS_IMAGE=' + IMAGE + '\n')
        self.calls = self.root / 'calls'
        for name in ('backup', 'restore'):
            helper = self.root / 'wp/bin' / name
            helper.write_text('#!/bin/sh\necho "%s $*" >> %s\n' % (name, self.calls))
            helper.chmod(0o755)
        docker = self.root / 'docker'
        docker.write_text('#!/bin/sh\necho "docker $*" >> %s\n' % self.calls)
        docker.chmod(0o755)
        self.config = {
            'restic': RESTIC or '/usr/bin/restic', 'repository': str(self.root / 'repo'),
            'password_file': str(self.password), 'credentials_file': str(self.credentials),
            'backup_root': str(self.root / 'backups'), 'state_dir': str(self.root / 'state'),
            'log_file': str(self.root / 'state/adapter.log'), 'keep_daily': 30, 'keep_monthly': 12,
            'wordpress_root': str(self.root / 'wp'), 'env_file': str(self.env_file),
            'docker': str(docker), 'staging_keep_days': 2}
        self.config_path = self.root / 'adapter.json'
        self.write_config()

    def private(self, name, text):
        path = self.root / name
        path.write_text(text)
        path.chmod(0o600)
        return path

    def write_config(self):
        self.config_path.write_text(json.dumps(self.config))
        self.config_path.chmod(0o644)

    def adapter(self):
        return Adapter(self.config_path, owner_uid=os.getuid(), allow_local_repository=True)

    def backup_dir(self, name):
        directory = self.root / 'backups' / name
        directory.mkdir(mode=0o700)
        lines = []
        for member, content in (('database.sql', b'-- dump\nINSERT 1;\n'), ('uploads.tar', b'tar' * 100),
                                ('manifest.txt', b'format_version=1\nsource_project=gama-wp-production\n')):
            (directory / member).write_bytes(content)
            lines.append(hashlib.sha256(content).hexdigest() + '  ' + member)
        (directory / 'SHA256SUMS').write_text('\n'.join(lines) + '\n')
        return directory, {line.split('  ')[1]: line.split('  ')[0] for line in lines}

    def binding(self, **extra):
        return {'operation_id': 'run-101', 'git_sha': 'b' * 40, 'image': IMAGE,
                'resources': {'containers': ['wp']}, 'backup_source': '/dev/sdb1', 'scope': 'wordpress', **extra}


class ConfigTests(Fixture):
    def test_rejects_unknown_keys_writable_config_and_local_repository(self):
        self.config['extra'] = 1
        self.write_config()
        with self.assertRaises(BackupError):
            self.adapter()
        del self.config['extra']
        self.write_config()
        self.config_path.chmod(0o666)
        with self.assertRaises(BackupError):
            self.adapter()
        self.config_path.chmod(0o644)
        with self.assertRaises(BackupError):
            Adapter(self.config_path, owner_uid=os.getuid())

    def test_public_secret_files_are_refused(self):
        self.password.chmod(0o644)
        with self.assertRaises(BackupError):
            self.adapter()._environment()

    def test_unknown_credentials_are_refused(self):
        self.credentials.write_text('LD_PRELOAD=/tmp/x.so\n')
        with self.assertRaises(BackupError):
            self.adapter()._environment()

    def test_preflight_without_restore_drill_is_refused(self):
        with mock.patch.object(Adapter, 'repository_id', return_value='c' * 64), self.assertRaises(BackupError):
            self.adapter().preflight(self.binding(checksums={}))


@unittest.skipUnless(RESTIC, 'restic is not installed')
class ResticTests(Fixture):
    def setUp(self):
        super().setUp()
        self.adapter().restic('init')

    def drill(self):
        directory, _ = self.backup_dir('scheduled-fixture')
        adapter = self.adapter()
        adapter._upload(directory, 'gama-scheduled')
        return adapter.restore_drill()

    def test_restore_drill_restores_checksummed_snapshot_into_isolated_namespace_and_cleans_up(self):
        record = self.drill()
        calls = self.calls.read_text().splitlines()
        self.assertTrue(calls[0].startswith('restore --project gama-restore-drill-'))
        self.assertIn('--env-file ' + str(self.env_file), calls[0])
        self.assertTrue(calls[1].startswith('docker compose --project-name gama-restore-drill-'))
        self.assertTrue(calls[1].endswith('down --volumes'))
        self.assertEqual([], [p for p in (self.root / 'state').iterdir() if p.name.startswith('drill-')])
        self.assertEqual(self.adapter().repository_id(), record['repository_id'])

    def test_release_evidence_is_accepted_by_host_and_bound_to_request(self):
        self.drill()
        directory, checksums = self.backup_dir('run-101')
        adapter = self.adapter()

        def run(argv, data=None, **kwargs):
            stdin, stdout = io.StringIO(json.dumps(data)), io.StringIO()
            with mock.patch('sys.stdin', stdin), mock.patch('sys.stdout', stdout), \
                    mock.patch('sys.stderr', io.StringIO()):
                status = main([argv[1]], adapter=adapter)
            if status != 0:  # the host's run() refuses a failing tool the same way
                raise ReleaseValidationError('operational tool failed')
            return stdout.getvalue()

        ops = HostOps({'backup_adapter': '/usr/local/sbin/gama-wordpress-backup-adapter', 'backup_source': '/dev/sdb1',
                       'minimum_retention_days': 30, 'restore_max_age_seconds': 2592000})
        ops.request = {'operation_id': 'run-101', 'git_sha': 'b' * 40, 'image': IMAGE}
        with mock.patch('wordpress.release.host_ops.run', side_effect=run), \
                mock.patch.object(HostOps, '_tool', return_value='/usr/local/sbin/gama-wordpress-backup-adapter'), \
                mock.patch.object(HostOps, 'current_state', return_value={'resources': {'containers': ['wp']}}):
            pre = ops._evidence('backup_adapter', 'preflight', {'scope': 'wordpress', 'checksums': {}})
            self.assertTrue(pre['reference'].startswith('restic:repository/'))
            proof = ops._evidence('backup_adapter', 'verify-backup',
                                  {'scope': 'wordpress', 'directory': str(directory), 'checksums': checksums})
            self.assertTrue(proof['reference'].startswith('restic:snapshot/'))
            self.assertEqual(hashlib.sha256((directory / 'SHA256SUMS').read_bytes()).hexdigest(), proof['sha256'])
            self.assertTrue(proof['encrypted'])
            bad = dict(checksums, **{'database.sql': '0' * 64})
            with self.assertRaises(ReleaseValidationError):
                ops._evidence('backup_adapter', 'verify-backup',
                              {'scope': 'wordpress', 'directory': str(directory), 'checksums': bad})
            ops.config['restore_max_age_seconds'] = 1
            record = json.loads((self.root / 'state/restore-drill.json').read_text())
            record['restore_verified_utc'] = '2026-01-01T00:00:00Z'
            (self.root / 'state/restore-drill.json').write_text(json.dumps(record))
            with self.assertRaises(ReleaseValidationError):
                ops._evidence('backup_adapter', 'preflight', {'scope': 'wordpress', 'checksums': {}})
        self.assertNotIn('fixture-restic-password', (self.root / 'state/adapter.log').read_text())

    def test_verify_refuses_directory_outside_backup_root_or_wrong_operation(self):
        self.drill()
        directory, checksums = self.backup_dir('run-102')
        with self.assertRaises(BackupError):
            self.adapter().verify_backup(self.binding(directory=str(directory), checksums=checksums))
        outside = self.root / 'run-101'
        shutil.copytree(directory, outside)
        with self.assertRaises(BackupError):
            self.adapter().verify_backup(self.binding(directory=str(outside), checksums=checksums))

    def test_scheduled_uploads_applies_retention_and_records(self):
        backup = self.root / 'wp/bin/backup'
        backup.write_text('''#!/bin/sh
set -e
d="$3"; mkdir -m 700 "$d"; cd "$d"
printf 'db' > database.sql; printf 'up' > uploads.tar; printf 'format_version=1\\n' > manifest.txt
sha256sum database.sql uploads.tar manifest.txt > SHA256SUMS
''')
        record = self.adapter().scheduled()
        self.assertEqual(json.loads((self.root / 'state/last-backup.json').read_text()), record)
        self.assertIn('forget --host gama-wp-production --group-by host --keep-daily 30 --keep-monthly 12 --prune',
                      (self.root / 'state/adapter.log').read_text())


if __name__ == '__main__':
    unittest.main()
