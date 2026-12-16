"""Seed the verified source archive for Homebrew's Intel bottling dependency."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

ARCHIVE = 'tar-1.35.tar.gz'
CHECKSUM = '14d55e32063ea9526e057fbf35fcabd53378e769787eff7919c3755b02d2b57e'


def cache(*args):
    return Path(subprocess.check_output(['brew', '--cache', *args], text=True,
                                       env=dict(os.environ, HOMEBREW_NO_AUTO_UPDATE='1')).strip())


def main():
    downloads = cache() / 'downloads'
    target = cache('--build-from-source', 'gnu-tar')
    if target.parent != downloads or not target.name.endswith('--' + ARCHIVE):
        print('Homebrew selected a different archive. Using its normal download path.')
        return
    if target.is_symlink() or target.exists():
        return
    downloads.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=downloads) as temp:
        path = Path(temp) / ARCHIVE
        for base in ('https://mirrors.kernel.org/gnu/tar', 'https://ftpmirror.gnu.org/tar'):
            proc = subprocess.run(['curl', '--fail', '--location', '--silent', '--show-error',
                                   '--proto', '=https', '--proto-redir', '=https',
                                   '--connect-timeout', '10', '--max-time', '60',
                                   '-o', path, base + '/' + ARCHIVE])
            if not proc.returncode and hashlib.sha256(path.read_bytes()).hexdigest() == CHECKSUM:
                os.link(path, target)
                print('Verified and cached GNU tar for Intel bottling.')
                return
    print('::warning::No verified mirror download available. Homebrew will use its normal download path.')


if __name__ == '__main__':
    main()
