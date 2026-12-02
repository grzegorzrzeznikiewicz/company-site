"""Root-run off-host backup adapter for WordPress production releases (GSWEB-24).

The release host calls ``preflight`` and ``verify-backup`` with a bound JSON
request on stdin. Standard output must carry only the JSON evidence object, so
restic output goes to the private log file. Operators and the daily timer call
``scheduled`` and ``restore-drill``.

Backups are restic snapshots in an S3 (OVH Object Storage), SFTP or HTTPS REST
repository. restic encrypts every snapshot on the host before upload; the
password and S3 keys stay in root-only files that this module never prints.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import urllib.parse


CONFIG = '/etc/gama-wordpress-backup/adapter.json'
PROJECT = 'gama-wp-production'
HOST = 'gama-wp-production'
IDENTIFIER = r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}'
MEMBERS = ('database.sql', 'uploads.tar', 'manifest.txt')
CONFIG_KEYS = {'restic', 'repository', 'password_file', 'credentials_file', 'backup_root',
               'state_dir', 'log_file', 'keep_daily', 'keep_monthly', 'wordpress_root',
               'env_file', 'docker', 'staging_keep_days'}
CREDENTIAL_KEYS = {'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_DEFAULT_REGION'}


class BackupError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise BackupError(message)


def now_utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(value):
    return value.isoformat().replace('+00:00', 'Z')


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def protected(path, uid, directory=False, private=False):
    try:
        info = Path(path).lstat()
    except OSError as error:
        raise BackupError('protected path unavailable: ' + str(path)) from error
    require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            and info.st_uid == uid and not info.st_mode & 0o022, 'untrusted protected path: ' + str(path))
    require(not private or not info.st_mode & 0o077, 'secret file must be private: ' + str(path))
    return Path(path)


def offhost_uri(repository, allow_local=False):
    """Credential-free URI for the release evidence; restic syntax stays internal."""
    require(type(repository) is str and repository and not any(ord(c) < 32 for c in repository),
            'invalid repository')
    if repository.startswith('s3:'):
        rest = repository[3:]
        parsed = urllib.parse.urlsplit(rest if '://' in rest else 'https://' + rest)
        require(parsed.scheme == 'https', 'S3 repository must use HTTPS')
        uri = 's3://' + (parsed.hostname or '') + parsed.path
    elif repository.startswith('sftp:'):
        parsed = urllib.parse.urlsplit('ssh://' + repository[5:].replace(':/', '/', 1))
        uri = 'ssh://' + (parsed.hostname or '') + parsed.path
    elif repository.startswith('rest:https://'):
        parsed = urllib.parse.urlsplit(repository[5:])
        uri = 'https://' + (parsed.hostname or '') + parsed.path
    elif allow_local and repository.startswith('/'):
        return 's3://local-fixture' + repository
    else:
        raise BackupError('repository must be off-host S3, SFTP or HTTPS REST')
    require(parsed.hostname and not parsed.password and not parsed.query and not parsed.fragment
            and len(parsed.path.strip('/')) > 0, 'repository needs a host and path without credentials')
    return uri


class Adapter:
    def __init__(self, config_path=CONFIG, owner_uid=0, allow_local_repository=False):
        self.uid = owner_uid
        self.allow_local = allow_local_repository
        path = protected(config_path, owner_uid)
        try:
            config = json.loads(path.read_text())
        except ValueError as error:
            raise BackupError('invalid adapter configuration') from error
        require(type(config) is dict and set(config) == CONFIG_KEYS, 'adapter configuration keys mismatch')
        for key in ('keep_daily', 'keep_monthly', 'staging_keep_days'):
            require(type(config[key]) is int and config[key] > 0, 'retention values must be positive')
        self.config = config
        self.uri = offhost_uri(config['repository'], allow_local_repository)
        self.state = protected(config['state_dir'], owner_uid, directory=True)
        require(not self.state.stat().st_mode & 0o077, 'state directory must be private')
        self.backup_root = protected(config['backup_root'], owner_uid, directory=True)

    # restic boundary -------------------------------------------------------------
    def _environment(self):
        protected(self.config['password_file'], self.uid, private=True)
        environment = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin', 'LANG': 'C.UTF-8',
                       'HOME': '/root', 'RESTIC_REPOSITORY': self.config['repository'],
                       'RESTIC_PASSWORD_FILE': self.config['password_file'],
                       'RESTIC_CACHE_DIR': str(self.state / 'cache')}
        credentials = protected(self.config['credentials_file'], self.uid, private=True)
        for line in credentials.read_text().splitlines():
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            key, separator, value = line.partition('=')
            require(separator and key in CREDENTIAL_KEYS and value, 'invalid credentials file')
            environment[key] = value
        return environment

    def _log(self, text):
        log = Path(self.config['log_file'])
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'a') as handle:
            handle.write(text if text.endswith('\n') else text + '\n')

    def restic(self, *args, timeout=540):
        argv = [str(protected(self.config['restic'], self.uid)), *args]
        self._log(iso(now_utc()) + ' restic ' + ' '.join(args))
        try:
            result = subprocess.run(argv, env=self._environment(), stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise BackupError('restic timed out') from error
        self._log(result.stderr.decode(errors='replace'))
        require(result.returncode == 0, 'restic failed: ' + args[0])
        return result.stdout

    def _json(self, *args):
        try:
            return json.loads(self.restic(*args, '--json'))
        except ValueError as error:
            raise BackupError('restic returned invalid JSON') from error

    def repository_id(self):
        value = self._json('cat', 'config')
        require(type(value) is dict and type(value.get('id')) is str and re.fullmatch('[0-9a-f]{64}', value['id']),
                'repository identity unavailable')
        return value['id']

    @contextmanager
    def lock(self):
        fd = os.open(self.state / 'adapter.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise BackupError('another backup operation is running') from error
            yield
        finally:
            os.close(fd)

    # local backup directory ------------------------------------------------------
    def _verify_directory(self, directory, checksums=None):
        directory = protected(directory, self.uid, directory=True)
        require(directory.parent == self.backup_root, 'backup directory outside backup_root')
        found = {name: sha256_file(protected(directory / name, self.uid)) for name in MEMBERS}
        inventory = protected(directory / 'SHA256SUMS', self.uid).read_text().splitlines()
        require(sorted(inventory) == sorted(digest + '  ' + name for name, digest in found.items()),
                'backup checksum inventory mismatch')
        require(checksums is None or checksums == found, 'backup checksums differ from release binding')
        return directory, (directory / 'SHA256SUMS').read_bytes()

    def _upload(self, directory, tag):
        directory, inventory = self._verify_directory(directory)
        summary = None
        for line in self.restic('backup', '--json', '--host', HOST, '--tag', tag, str(directory)).splitlines():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if type(message) is dict and message.get('message_type') == 'summary':
                summary = message
        require(summary and type(summary.get('snapshot_id')) is str and re.fullmatch('[0-9a-f]{64}', summary['snapshot_id']),
                'restic did not report a snapshot')
        snapshot = summary['snapshot_id']
        # Read back from the remote repository: inventory bytes and member sizes.
        remote = self.restic('dump', snapshot, str(directory / 'SHA256SUMS'))
        require(remote == inventory, 'off-host inventory differs from local backup')
        sizes = {}
        for line in self.restic('ls', '--json', snapshot, str(directory)).splitlines():
            try:
                node = json.loads(line)
            except ValueError:
                continue
            if type(node) is dict and node.get('type') == 'file' and node.get('path', '').startswith(str(directory) + '/'):
                sizes[node['path'].rsplit('/', 1)[1]] = node.get('size')
        require(all(sizes.get(name) == (directory / name).stat().st_size for name in (*MEMBERS, 'SHA256SUMS')),
                'off-host snapshot is incomplete')
        return snapshot, hashlib.sha256(inventory).hexdigest()

    # restore drill state ------------------------------------------------------------
    def _drill(self):
        path = self.state / 'restore-drill.json'
        protected(path, self.uid, private=True)
        try:
            drill = json.loads(path.read_text())
        except ValueError as error:
            raise BackupError('invalid restore drill record') from error
        require(type(drill) is dict and type(drill.get('restore_verified_utc')) is str
                and re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', drill['restore_verified_utc'])
                and drill.get('repository_id') and type(drill.get('snapshot_id')) is str,
                'invalid restore drill record')
        return drill, path.read_bytes()

    def _evidence(self, binding, reference, digest, drill):
        return {'binding_sha256': fingerprint(binding), 'reference': reference, 'sha256': digest,
                'offhost_uri': self.uri, 'encrypted': True, 'retention_days': self.config['keep_daily'],
                'created_utc': iso(now_utc()), 'restore_verified_utc': drill['restore_verified_utc'],
                'routing_recovery_reference': None}

    # release actions ---------------------------------------------------------------
    def _binding(self, binding, keys):
        require(type(binding) is dict and set(binding) == keys, 'malformed backup request')
        require(type(binding['operation_id']) is str and re.fullmatch(IDENTIFIER, binding['operation_id']),
                'invalid operation ID')
        require(binding['scope'] == 'wordpress', 'only WordPress scope is supported')
        require(type(binding['git_sha']) is str and re.fullmatch('[0-9a-f]{40}', binding['git_sha'])
                and type(binding['image']) is str and binding['image']
                and type(binding['backup_source']) is str and binding['backup_source']
                and type(binding['checksums']) is dict, 'invalid backup request identity')

    def preflight(self, binding):
        self._binding(binding, {'operation_id', 'git_sha', 'image', 'resources', 'backup_source', 'scope', 'checksums'})
        require(binding['checksums'] == {}, 'preflight carries no checksums')
        with self.lock():
            repository = self.repository_id()
            drill, raw = self._drill()
            require(drill['repository_id'] == repository, 'restore drill belongs to another repository')
        return self._evidence(binding, 'restic:repository/' + repository, hashlib.sha256(raw).hexdigest(), drill)

    def verify_backup(self, binding):
        self._binding(binding, {'operation_id', 'git_sha', 'image', 'resources', 'backup_source', 'scope',
                                'directory', 'checksums'})
        directory = Path(binding['directory'])
        require(directory.name == binding['operation_id'], 'backup directory does not match operation')
        with self.lock():
            self._verify_directory(directory, binding['checksums'])
            drill, _ = self._drill()
            require(drill['repository_id'] == self.repository_id(), 'restore drill belongs to another repository')
            snapshot, digest = self._upload(directory, 'gama-release')
        return self._evidence(binding, 'restic:snapshot/' + snapshot, digest, drill)

    # operator / timer actions ---------------------------------------------------------
    def _docker(self):
        return str(protected(self.config['docker'], self.uid))

    def _helper(self, name):
        root = protected(self.config['wordpress_root'], self.uid, directory=True)
        return str(protected(root / 'bin' / name, self.uid))

    def scheduled(self):
        """Daily: fresh backup of the live project, upload, retention, local staging cleanup."""
        with self.lock():
            stamp = now_utc().strftime('%Y%m%dT%H%M%SZ')
            destination = self.backup_root / ('scheduled-' + stamp)
            subprocess.run([self._helper('backup'), '--project', PROJECT, str(destination)],
                           check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=1800, env={'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin', 'HOME': '/root'})
            snapshot, digest = self._upload(destination, 'gama-scheduled')
            self.restic('forget', '--host', HOST, '--group-by', 'host', '--keep-daily', str(self.config['keep_daily']),
                        '--keep-monthly', str(self.config['keep_monthly']), '--prune', timeout=3600)
            self._prune_staging()
            record = {'snapshot_id': snapshot, 'sha256': digest, 'created_utc': iso(now_utc())}
            self._write_private(self.state / 'last-backup.json', record)
            return record

    def _prune_staging(self):
        limit = now_utc().timestamp() - self.config['staging_keep_days'] * 86400
        for entry in self.backup_root.iterdir():
            info = entry.lstat()
            if stat.S_ISDIR(info.st_mode) and info.st_uid == self.uid and info.st_mtime < limit:
                shutil.rmtree(entry)

    def _write_private(self, path, value):
        temporary = path.with_name(path.name + '.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as handle:
            json.dump(value, handle, sort_keys=True)
        os.replace(temporary, path)

    def restore_drill(self, snapshot='latest'):
        """Download a snapshot, verify checksums, restore into a fresh gama-restore-* namespace, clean up."""
        require(snapshot == 'latest' or re.fullmatch('[0-9a-f]{8,64}', snapshot), 'invalid snapshot')
        with self.lock():
            repository = self.repository_id()
            started = now_utc()
            stamp = started.strftime('%Y%m%dt%H%M%Sz')
            target = self.state / ('drill-' + stamp)
            target.mkdir(mode=0o700)
            try:
                # 'latest' means the newest daily snapshot: a release snapshot is taken before its
                # deploy, so its image no longer matches the deployment env that bin/restore checks.
                self.restic('restore', snapshot, '--host', HOST, '--tag', 'gama-scheduled',
                            '--target', str(target), timeout=3600)
                candidates = [path.parent for path in target.rglob('SHA256SUMS')]
                require(len(candidates) == 1, 'restored snapshot must hold one backup directory')
                restored = candidates[0]
                for line in (restored / 'SHA256SUMS').read_text().splitlines():
                    digest, _, name = line.partition('  ')
                    require(name in MEMBERS and sha256_file(restored / name) == digest, 'restored checksum mismatch')
                project = 'gama-restore-drill-' + stamp
                env_file = str(protected(self.config['env_file'], self.uid, private=True))
                env = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin', 'HOME': '/root'}
                restored_ok = False
                try:
                    subprocess.run([self._helper('restore'), '--project', project, '--env-file', env_file,
                                    '--confirm', str(restored)], check=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800, env=env)
                    restored_ok = True
                finally:
                    root = Path(self.config['wordpress_root'])
                    subprocess.run([self._docker(), 'compose', '--project-name', project, '--env-file', env_file,
                                    '--file', str(root / 'deploy/compose.yaml'),
                                    '--file', str(root / 'deploy/restore.override.yaml'), 'down', '--volumes'],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=600, env=env)
                require(restored_ok, 'restore drill failed')
                snapshots = self._json('snapshots', '--host', HOST, snapshot) if snapshot != 'latest' else \
                    self._json('snapshots', '--host', HOST, '--tag', 'gama-scheduled', '--latest', '1')
                require(type(snapshots) is list and len(snapshots) >= 1, 'snapshot listing unavailable')
                record = {'repository_id': repository, 'snapshot_id': snapshots[-1]['id'],
                          'restore_verified_utc': iso(now_utc()), 'project': project,
                          'elapsed_seconds': int((now_utc() - started).total_seconds())}
                self._write_private(self.state / 'restore-drill.json', record)
                return record
            finally:
                shutil.rmtree(target, ignore_errors=True)


def main(argv=None, adapter=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        require(len(argv) >= 1, 'action required')
        action = argv[0]
        adapter = adapter or Adapter()
        if action in ('preflight', 'verify-backup'):
            require(len(argv) == 1, 'unexpected arguments')
            try:
                binding = json.loads(sys.stdin.read())
            except ValueError as error:
                raise BackupError('invalid bound request') from error
            result = adapter.preflight(binding) if action == 'preflight' else adapter.verify_backup(binding)
        elif action == 'scheduled':
            require(len(argv) == 1, 'unexpected arguments')
            result = adapter.scheduled()
        elif action == 'restore-drill':
            require(len(argv) in (1, 2), 'unexpected arguments')
            result = adapter.restore_drill(*argv[1:])
        else:
            raise BackupError('unknown action')
    except (BackupError, OSError, subprocess.SubprocessError) as error:
        print('gama-wordpress-backup: ' + str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0
