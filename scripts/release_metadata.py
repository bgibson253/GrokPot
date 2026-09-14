#!/usr/bin/env python3
"""Assemble checked installer hashes and website metadata; never uploads files."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote
from release_smoke import sha256

TARGETS = {'macos': ('darwin', 'arm64', 'dmg', 'macOS 13+ · Apple silicon · DMG'),
           'linux': ('linux', 'x64', 'AppImage', 'Linux x64 · AppImage'),
           'windows': ('win32', 'x64', 'exe', 'Windows x64 · Installer')}


def assemble(directory, repository, version, public=False, prerelease_tag=None):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*', repository):
        raise ValueError('repository must be an owner/name pair')
    if not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('release version must be X.Y.Z')
    if prerelease_tag is not None and (public or not re.fullmatch(r'v' + re.escape(version) + r'-beta\.[1-9][0-9]*', prerelease_tag)):
        raise ValueError('unsigned public builds require an explicit vX.Y.Z-beta.N prerelease tag')
    available = public or prerelease_tag is not None
    tag = prerelease_tag or f'v{version}'
    manifest = {'schemaVersion': 1, 'platforms': {}}
    checksums, records = [], []
    for platform, (native, arch, extension, details) in TARGETS.items():
        file_arch = 'x86_64' if native == 'linux' and extension == 'AppImage' else arch
        name = f'GrokPot-{version}-{native}-{file_arch}.{extension}'
        # electron-builder uses "mac"/"win" for ${os}.
        name = name.replace('-darwin-', '-mac-').replace('-win32-', '-win-')
        artifact = directory / name
        evidence = json.loads((directory / f'smoke-{platform}.json').read_text(encoding='utf-8'))
        if artifact.is_symlink() or not artifact.is_file():
            raise ValueError(f'missing regular installer: {name}')
        digest, size = sha256(artifact), artifact.stat().st_size
        if size <= 0 or any(type(evidence.get(key)) is not type(expected) or evidence.get(key) != expected for key, expected in {
            'ok': True, 'launched': True, 'runtime_mode': 'bundled', 'isolated_data': True,
            'frontend_verified': True, 'renderer_verified': True, 'version': version, 'platform': native, 'arch': arch,
            'artifact': name, 'sha256': digest, 'size_bytes': size,
        }.items()):
            raise ValueError(f'installer does not match successful bundled smoke evidence: {name}')
        if public and native in {'darwin', 'win32'} and evidence.get('signed') is not True:
            raise ValueError(f'public release requires verified signing/notarization: {name}')
        checksums.append(f'{digest}  {name}\n')
        records.append({'platform': platform, 'file': name, 'sha256': digest, 'size_bytes': size,
                        'signed': evidence.get('signed') is True})
        if prerelease_tag:
            details += ' · Beta' if evidence.get('signed') is True or native == 'linux' else ' · Unsigned beta'
        manifest['platforms'][platform] = {'available': available, 'version': tag.removeprefix('v') if available else '',
            'url': f'https://github.com/{repository}/releases/download/{tag}/{quote(name)}' if available else '',
            'details': details if available else '', 'sha256': digest, 'size_bytes': size}
    return manifest, ''.join(checksums), records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifacts', required=True, type=Path)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--public', action='store_true', help='Require signed installer evidence and prepare live website links')
    parser.add_argument('--prerelease', help='Prepare public beta links after native acceptance, with unsigned status disclosed (vX.Y.Z-beta.N)')
    args = parser.parse_args()
    try:
        manifest, checksums, records = assemble(args.artifacts, args.repository, args.version, args.public, args.prerelease)
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / 'release.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        (args.output / 'SHA256SUMS.txt').write_text(checksums, encoding='utf-8')
        (args.output / 'release-evidence.json').write_text(json.dumps({'version': args.version, 'public': args.public or bool(args.prerelease), 'prerelease': args.prerelease, 'artifacts': records}, indent=2) + '\n', encoding='utf-8')
        print(f'Verified all three native artifacts. Publication metadata: {args.output}')
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f'Release metadata refused: {exc}\n')


if __name__ == '__main__':
    main()
