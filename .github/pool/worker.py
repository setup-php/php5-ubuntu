"""One disposable runner per host VM. Never forward parent workflow credentials."""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile

VERSION = '2.339.0'
ARCHES = {
    'x64': ('ubuntu-24.04', 'f0838d46be1acab720e7d01fdb60ff7b3b5b6c763c3de9d045aadfcbbb4a1599'),
    'arm64': ('ubuntu-24.04-arm', 'e129f0ffb318df105d5bfe077981e1e064fda500be5e9f115574f490d0e21429'),
}
MAC_ARCHES = {
    'x64': 'c71fdd3b8544d96690619995332493c75e106f84784adbe215afc1e347e46763',
    'arm64': '663c02b9a236af59c56083952e19e0e8a92db6118f6dd6bb57f65bb40085d1a0',
}
WINDOWS_CHECKSUM = '49e22434985b55afba13e17301bdb2a67eee043f5528f65f261a6e7dda2bfded'


def host_spec(platform_name, arch):
    from profiles import PROFILES
    if not any(pair[:2]==(platform_name,arch) for pair in PROFILES.values()):
        raise ValueError('Unknown runner platform')
    if platform_name.startswith('macos-'):
        return dict(package='osx',checksum=MAC_ARCHES[arch])
    if platform_name=='windows-2022':
        return dict(package='win',checksum=WINDOWS_CHECKSUM)
    return dict(package='linux',checksum=ARCHES[arch][1])


def validate_host(host_platform,arch,system,machine,version):
    kind=host_spec(host_platform,arch)['package']
    if kind=='win':
        if system!='Windows' or machine.upper() not in ('AMD64','X86_64') or not re.fullmatch(r'10\.0\.20348(?:\.\d+)?',version):
            raise ValueError('Windows Server 2022 x64 is required')
        return
    expected='Linux' if kind=='linux' else 'Darwin'
    cpu='x86_64' if arch=='x64' else ('arm64' if kind=='osx' else 'aarch64')
    actual=version if kind=='linux' else version.split('.')[0]
    if (system,machine,actual)!=(expected,cpu,host_platform.split('-')[1]):
        raise ValueError('Host cannot serve the requested label')


def child_environment(parent):
    # In particular, omit GITHUB_*, ACTIONS_*, RUNNER_*, GH_TOKEN and our
    # registration secrets. The nested runner creates its own job context.
    allowed = ('HOME', 'USER', 'LOGNAME', 'PATH', 'LANG', 'LC_ALL', 'SHELL', 'TERM',
               'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'PATHEXT',
               'TEMP', 'TMP', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
               'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMW6432',
               'PROGRAMDATA', 'ALLUSERSPROFILE', 'USERNAME', 'USERDOMAIN',
               'HOMEDRIVE', 'HOMEPATH', 'OS', 'PROCESSOR_ARCHITECTURE',
               'NUMBER_OF_PROCESSORS', 'CHOCOLATEYINSTALL', 'PGBIN')
    return {key: value for key, value in parent.items() if key.upper() in allowed}


def start_runner(directory, jit, env, log):
    # Keep the supervisor's directory and diagnostics private, while matching
    # normal hosted-runner permissions for checkouts and generated packages.
    arguments = ['--jitconfig', jit] if jit is not None else ['--once']
    if os.name == 'nt':
        # Invoke the listener directly so cmd.exe cannot truncate a long JIT configuration.
        return subprocess.Popen([str(directory / 'bin' / 'Runner.Listener.exe'), 'run', *arguments],
                                cwd=directory, env=env, stdout=log, stderr=log,
                                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    return subprocess.Popen(['./run.sh', *arguments], cwd=directory, env=env,
                            stdout=log, stderr=log, start_new_session=True, umask=0o022)


def download_runner(directory, arch, host_platform='linux'):
    spec = host_spec(host_platform, arch)
    extension = 'zip' if spec['package'] == 'win' else 'tar.gz'
    archive = directory / ('runner.' + extension)
    url = f'https://github.com/actions/runner/releases/download/v{VERSION}/actions-runner-{spec["package"]}-{arch}-{VERSION}.{extension}'
    for attempt in range(8):
        try:
            with urllib.request.urlopen(url, timeout=120) as response, archive.open('wb') as output:
                shutil.copyfileobj(response, output)
            with archive.open('rb') as downloaded:
                checksum = hashlib.file_digest(downloaded, 'sha256').hexdigest()
            if checksum != spec['checksum']:
                raise RuntimeError('Runner archive verification failed')
            break
        except (OSError, RuntimeError):
            if attempt == 7:
                raise
            print(f'Retrying pinned runner download, attempt {attempt + 2}/8.', flush=True)
            time.sleep(min(120, 2 ** (attempt + 1)))
    if extension == 'zip':
        with zipfile.ZipFile(archive) as package:
            for name in package.namelist():
                if Path(name).is_absolute() or '..' in Path(name).parts or ':' in name:
                    raise RuntimeError('Unsafe runner ZIP member')
            package.extractall(directory)
    else:
        with tarfile.open(archive) as package:
            package.extractall(directory, filter='data')
    archive.unlink()


def stop(process):
    if process is None or process.poll() is not None:
        return
    if os.name == 'nt':
        try:
            process.send_signal(signal.CTRL_BREAK_EVENT)
            process.wait(timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            process.wait(timeout=30)
        return
    try:
        os.killpg(process.pid, signal.SIGINT)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=10)


def serve():
    os.umask(0o077)
    jit = os.environ.pop('RUNNER_JIT_CONFIG')
    arch = os.environ.pop('POOL_ARCH')
    slot = os.environ.pop('POOL_SLOT')
    host_platform = os.environ.pop('POOL_PLATFORM', 'linux')
    if not re.fullmatch(r'[A-Za-z0-9+/=]+', jit):
        raise ValueError('Missing or invalid single-runner configuration')
    if arch not in ARCHES or not re.fullmatch(r'[1-9][0-9]?', slot):
        raise ValueError('Invalid runner slot')
    system = platform.system()
    version = (platform.freedesktop_os_release()['VERSION_ID'] if system == 'Linux'
               else platform.version() if system == 'Windows' else platform.mac_ver()[0])
    validate_host(host_platform, arch, system, platform.machine(), version)
    env = child_environment(os.environ)
    process = None
    directory = Path(tempfile.mkdtemp(prefix='temporary-runner-', dir=os.environ['RUNNER_TEMP']))
    if os.name == 'nt':
        # Remove inherited ACLs; only this VM user, SYSTEM and Administrators.
        identity = subprocess.check_output(['whoami'], text=True).strip()
        subprocess.run(['icacls', str(directory), '/inheritance:r', '/grant:r',
                        identity + ':(OI)(CI)F', '*S-1-5-18:(OI)(CI)F',
                        '*S-1-5-32-544:(OI)(CI)F'], stdout=subprocess.DEVNULL, check=True)
    def interrupted(signum, frame):
        raise InterruptedError('Host workflow interrupted')
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        download_runner(directory, arch, host_platform)
        print('Pinned runner download verified.', flush=True)
        with (directory / 'host.log').open('wb') as log:
            # Runner diagnostics and console output stay on this disposable VM.
            # The target workflow controls its own logs and package storage.
            # A JIT credential can start only this pre-registered, one-job
            # runner. It cannot register additional runners for the repository.
            print('Starting temporary runner for one job.', flush=True)
            process = start_runner(directory, jit, env, log)
            jit = ''
            started = time.monotonic()
            assigned = False
            while process.poll() is None:
                assigned = assigned or any((directory / '_diag').glob('Worker_*.log'))
                elapsed = time.monotonic() - started
                # Do not hold an unused host for six hours. Once assigned,
                # allow the complete job to finish before the host deadline.
                if not assigned and elapsed >= int(os.environ.get('POOL_ACCEPT_SECONDS', '900')):
                    print('No queued job claimed this runner; retiring idle host.', flush=True)
                    return
                time.sleep(2)
            if process.returncode != 0 or not assigned:
                raise RuntimeError('Temporary runner did not complete a job')
            print('Temporary runner finished its job.', flush=True)
    finally:
        stop(process)
        # Successful JIT runners deregister themselves. External cleanup uses
        # local admin credentials for interrupted/unassigned registrations.
        # Container workspaces can contain root-owned files; destroy only our
        # dedicated temporary tree, never the parent runner workspace.
        if os.name == 'nt':
            def writable_remove(function, path, error):
                os.chmod(path, 0o700)
                function(path)
            shutil.rmtree(directory, onexc=writable_remove)
        else:
            subprocess.run(['sudo', 'rm', '-rf', '--', str(directory)], check=False)


if __name__=='__main__':
    try:
        serve()
    except BaseException as error:
        print(f'::error::One-job host stopped ({type(error).__name__}). See the target job.',file=sys.stderr)
        sys.exit(1)
