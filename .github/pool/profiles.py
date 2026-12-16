"""Provider-specific images live here. Private jobs request a capability only."""
import json
import os
import re

PROFILES = {}
for series in ('22','24','26'):
    for arch in ('x64','arm64'):
        suffix = '-arm' if arch == 'arm64' else ''
        platform = f'ubuntu-{series}.04'
        github = platform + suffix
        blacksmith = f'blacksmith-4vcpu-ubuntu-{series}04{suffix}'
        images = [blacksmith, github]
        if series == '24':
            cpu = 'arm64' if suffix else 'amd64'
            images.append(f'nscloud-ubuntu-24.04-{cpu}-8x16')
        # Native service tests require systemd and the distro libraries.
        for lane, choices in (('',images), ('-native',[github] if suffix else [github,blacksmith])):
            PROFILES[f'ubuntu-{series}{suffix}{lane}-sf'] = platform,arch,choices
for major, name in (('15','sequoia'),('26','tahoe'),('27','goldengate')):
    platform = 'macos-' + major
    choices = [f'nscloud-macos-{name}-stable-arm64-4x7',f'blacksmith-6vcpu-macos-{major}']
    if major != '27':
        choices.append(platform)
        PROFILES[platform+'-intel-sf'] = platform,'x64',[platform+'-intel']
    PROFILES[platform+'-arm64-sf'] = platform,'arm64',choices
PROFILES['windows-2022-sf'] = 'windows-2022','x64',['nscloud-windows-2022-amd64-8x16','windows-2022']


def labels(label):
    platform, arch, _ = PROFILES[label]
    system = {'ubuntu':'Linux','windows':'Windows','macos':'macOS'}[platform.split('-')[0]]
    return ['self-hosted',system,arch.upper(),label]


def plan(pool, label, image, count):
    if not re.fullmatch(r'runner-pool-[0-9]+-[0-9a-f]{16}',pool):
        raise ValueError('Invalid one-job environment')
    platform, arch, choices = PROFILES[label]
    if image not in choices or not 1 <= int(count) <= 30:
        raise ValueError('Invalid host request')
    return {'include':[dict(os=image,platform=platform,arch=arch,slot=str(i),secret=f'JIT_{i}')
                       for i in range(1,int(count)+1)]}


if __name__=='__main__':
    matrix = plan(*(os.environ[n] for n in ('POOL','LABEL','IMAGE','COUNT')))
    with open(os.environ['GITHUB_OUTPUT'],'a') as out:
        print('matrix='+json.dumps(matrix,separators=(',',':')),file=out)
