#!/usr/bin/env python3
"""Export a reviewable source archive without using or changing an ancestor Git repo."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = ['package.json', 'package-lock.json', '.gitignore', '.nvmrc', '.python-version', 'README.md',
         'setup-mac.sh', 'update-mac.sh', 'skills-lock.json', '.gitattributes',
         'SPEC-INDEX.md', 'SPEC.md', 'SPEC-v2.md', 'SPEC-v3.md']
DIRECTORIES = ['electron', 'backend', 'frontend', 'scripts', 'schemas', 'examples', 'docs', 'packaging',
               '.github', 'native/speech', 'release-input', 'website']
EXCLUDED = {'node_modules', '.venv', '__pycache__', '.pytest_cache', 'dist', '.DS_Store', 'evidence',
            '.mypy_cache', '.ruff_cache', 'test-results', 'playwright-report'}


def source_files(root=ROOT):
    files = [root / name for name in FILES]
    for name in DIRECTORIES:
        files.extend(p for p in (root / name).rglob('*') if p.is_file())
    for file in sorted(set(files)):
        relative = file.relative_to(root)
        if any(part in EXCLUDED or part.startswith('.env') for part in relative.parts) or file.suffix in {'.pyc', '.pyo', '.log', '.db', '.p12', '.pfx', '.pem', '.key', '.tsbuildinfo'}:
            continue
        if not file.is_file() or file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
            raise ValueError(f'source is absent or not a regular internal file: {relative}')
        yield relative, file


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    version = json.loads((ROOT / 'package.json').read_text())['version']
    if args.output.exists() or args.output.is_symlink():
        parser.error('source archive output must be absent')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.source-archive-', dir=args.output.parent) as temporary:
        pending = Path(temporary) / 'source.zip'
        with zipfile.ZipFile(pending, 'x', compression=zipfile.ZIP_DEFLATED) as archive:
            files = []
            for relative, file in source_files():
                archive.write(file, f'GrokPot-{version}/{relative.as_posix()}')
                files.append(relative.as_posix())
        os.link(pending, args.output)
    digest = hashlib.sha256(args.output.read_bytes()).hexdigest()
    args.output.with_suffix('.zip.sha256').write_text(f'{digest}  {args.output.name}\n')
    print(json.dumps({'archive': str(args.output), 'sha256': digest, 'source_files': len(files)}))


if __name__ == '__main__':
    main()
