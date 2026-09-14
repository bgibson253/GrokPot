#!/usr/bin/env python3
"""Inspect and launch a native package using disposable data and a free port."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import socket
import subprocess
import sys
import time
from urllib import request

ROOT = Path(__file__).resolve().parents[1]


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def healthy(value, version):
    return (isinstance(value, dict) and value.get('status') == 'ok'
            and isinstance(value.get('schema'), dict) and value['schema'].get('ok') is True
            and value.get('version') == version)


def smoke_env(scratch):
    # Retain only OS/desktop essentials. Do not inherit provider tokens or Python overrides.
    keys = ('PATH', 'SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT', 'DISPLAY', 'WAYLAND_DISPLAY',
            'XAUTHORITY', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR')
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(HOME=str(scratch), USERPROFILE=str(scratch), APPDATA=str(scratch / 'appdata'),
               LOCALAPPDATA=str(scratch / 'localappdata'), XDG_CONFIG_HOME=str(scratch / 'config'),
               XDG_CACHE_HOME=str(scratch / 'cache'), XDG_DATA_HOME=str(scratch / 'share'),
               TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch),
               AGENTDESK_DATA_DIR=str(scratch / 'data'), AGENTDESK_RELEASE_SMOKE='1',
               PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1')
    return env


def inspect_app(app):
    resources = app / ('Contents/Resources' if app.suffix == '.app' else 'resources')
    for name in ['app.asar', 'backend/agentdesk/__main__.py', 'backend/requirements.txt',
                 'backend/requirements.lock', 'frontend/dist/index.html', 'release/clean-seed.zip',
                 'release/seed-verification.json', 'release/runtime-mode.json', 'scripts/adpkg.py',
                 'scripts/package_contract.py', 'scripts/tool_lint.py', 'schemas/tool-manifest.schema.json',
                 'schemas/skill-package.schema.json', 'schemas/package-preview.schema.json']:
        if not (resources / name).is_file():
            raise ValueError(f'packaged resource missing: {name}')
    subprocess.run(['node', '-e', "const a=require('@electron/asar');const e=a.listPackage(process.argv[1]).map(x=>x.replaceAll('\\\\','/'));if(e.some(x=>/^\\/(backend|frontend)\\//.test(x))||!e.includes('/electron/main.js'))process.exit(1)", str(resources / 'app.asar')],
                   cwd=ROOT, check=True, timeout=30)
    mode = json.loads((resources / 'release/runtime-mode.json').read_text())
    if mode.get('format') != 1 or mode.get('mode') not in {'bundled', 'external-python-required'}:
        raise ValueError('invalid runtime mode')
    if mode.get('platform') != sys.platform:
        raise ValueError('packaged smoke requires the native target OS')
    if app.suffix == '.app':
        info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
        name, version = info['CFBundleExecutable'], str(info['CFBundleShortVersionString'])
        executable = app / 'Contents/MacOS' / name
    else:
        name, version = mode['executable'], mode['version']
        executable = app / name
    if not isinstance(name, str) or not re.fullmatch(r'[\w .-]+', name) or name in {'.', '..'}:
        raise ValueError('invalid packaged executable name')
    if not executable.is_file() or not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('missing executable or invalid package version')
    if version != mode['version']:
        raise ValueError('runtime/package version mismatch')
    if mode['mode'] == 'bundled':
        python = resources / 'python' / ('python.exe' if sys.platform == 'win32' else 'bin/python3')
        if not python.is_file() or not (resources / 'python/RUNTIME.json').is_file():
            raise ValueError('bundled runtime missing')
    return resources, executable, version, mode['mode']


def check_signature(artifact, app):
    if sys.platform == 'darwin':
        subprocess.run(['codesign', '--verify', '--deep', '--strict', '--verbose=2', str(app)], check=True, timeout=90)
        subprocess.run(['spctl', '--assess', '--type', 'execute', '--verbose=2', str(app)], check=True, timeout=90)
        subprocess.run(['xcrun', 'stapler', 'validate', str(app)], check=True, timeout=90)
    elif sys.platform == 'win32':
        executable = inspect_app(app)[1]
        for target in {p for p in (artifact, executable) if p.is_file()}:
            # A literal argument is passed through the environment, not interpolated in PowerShell code.
            env = {**os.environ, 'GROKPOT_SIGNATURE_FILE': str(target)}
            subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command',
                            "if ((Get-AuthenticodeSignature -LiteralPath $env:GROKPOT_SIGNATURE_FILE).Status -ne 'Valid') { exit 1 }"],
                           env=env, check=True, timeout=90)


def stop_process_group(proc):
    if sys.platform == 'win32':
        # taskkill /T cleans up the backend and Chromium descendants on Windows.
        subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'], capture_output=True, timeout=20)
    else:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                pass
            if sig == signal.SIGTERM:
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    pass
    proc.wait(timeout=10)


def launch(app, scratch, python, timeout, *, signed=False, command=None):
    resources, executable, version, mode = inspect_app(app)
    if mode == 'external-python-required' and python is None:
        raise ValueError('developer build requires --python with backend dependencies')
    if python and (not python.is_absolute() or not python.is_file()):
        raise ValueError('--python must be an absolute executable path')
    if mode == 'bundled' and python:
        raise ValueError('bundled smoke must use the packaged Python, not an override')
    env = smoke_env(scratch)
    if mode == 'bundled':
        python_exe = resources / 'python' / ('python.exe' if sys.platform == 'win32' else 'bin/python3')
        if not signed:
            # Signing rewrites native binaries; RUNTIME.json records pre-sign source
            # hashes. Signed packages are instead verified by the OS signature above.
            from runtime_bundle import verify
            verify(resources / 'python', execute=True, target_platform=sys.platform)
    else:
        python_exe = python
        env['AGENTDESK_PYTHON'] = str(python)
    subprocess.run([str(python_exe), '-B', str(ROOT / 'scripts/release_seed.py'), 'verify',
                    '--input', str(resources / 'release'), '--backend-root', str(resources / 'backend')],
                   env=env, check=True, timeout=90, stdout=subprocess.DEVNULL)
    subprocess.run([str(python_exe), '-I', '-B', '-m', 'pip', 'check'], env=env, check=True, timeout=60)
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        port = reserve.getsockname()[1]
    env['AGENTDESK_PORT'] = str(port)
    data = scratch / 'data'
    data.mkdir()
    opener = request.build_opener(request.ProxyHandler({}))
    with (scratch / 'app.log').open('w', encoding='utf-8') as log:
        proc = subprocess.Popen([str(command or executable), '--disable-gpu'], env=env, cwd=scratch,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=sys.platform != 'win32')
        try:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if proc.poll() is not None:
                    raise ValueError(f'packaged app exited before health (exit {proc.returncode})')
                try:
                    with opener.open(f'http://127.0.0.1:{port}/api/health', timeout=1) as reply:
                        value = json.loads(reply.read(65536))
                except (OSError, ValueError):
                    time.sleep(.2)
                    continue
                if not healthy(value, version):
                    raise ValueError('unexpected backend health/version')
                if not (data / 'agentdesk.db').is_file() or Path(value.get('data_dir', '')).resolve() != data.resolve():
                    raise ValueError('backend did not use the isolated data directory')
                with opener.open(f'http://127.0.0.1:{port}/', timeout=3) as reply:
                    page = reply.read()
                if page != (resources / 'frontend/dist/index.html').read_bytes():
                    raise ValueError('served frontend differs from packaged frontend')
                if 'GROKPOT_RELEASE_UI_READY' not in (scratch / 'app.log').read_text(encoding='utf-8', errors='replace'):
                    time.sleep(.2)
                    continue
                return dict(ok=True, version=version, runtime_mode=mode, isolated_data=True,
                            frontend_verified=True, renderer_verified=True,
                            seed_sha256=sha256(resources / 'release/clean-seed.zip'))
            raise ValueError('packaged backend health timed out')
        finally:
            stop_process_group(proc)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifact', type=Path)
    parser.add_argument('--inspect-only', action='store_true')
    parser.add_argument('--python', type=Path)
    parser.add_argument('--signed', action='store_true', help='Require OS signing/notarization on macOS and Windows')
    parser.add_argument('--allow-installer', action='store_true', help='Allow NSIS installation; use only on a disposable Windows machine')
    parser.add_argument('--timeout', type=int, default=90)
    parser.add_argument('--evidence', type=Path, required=True)
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 180 or args.evidence.exists():
        parser.error('timeout must be 1..180 and evidence directory must be absent')
    scratch = args.evidence.absolute()
    scratch.mkdir(parents=True)
    mounted = None
    result = dict(ok=False, scope='inspect' if args.inspect_only else 'packaged launch', platform=sys.platform, signed=False)
    try:
        artifact = args.artifact.resolve(strict=True)
        result['artifact'] = artifact.name
        if artifact.is_file():
            result.update(sha256=sha256(artifact), size_bytes=artifact.stat().st_size)
        app, command = artifact, None
        if artifact.suffix == '.dmg' and sys.platform == 'darwin':
            mounted = scratch / 'mount'
            mounted.mkdir()
            subprocess.run(['hdiutil', 'attach', '-readonly', '-nobrowse', '-mountpoint', str(mounted), str(artifact)], check=True, timeout=60)
            apps = list(mounted.glob('*.app'))
            if len(apps) != 1:
                raise ValueError('DMG must contain exactly one app')
            app = apps[0]
        elif artifact.suffix == '.AppImage' and sys.platform == 'linux':
            subprocess.run([str(artifact), '--appimage-extract'], cwd=scratch, check=True, timeout=120, stdout=subprocess.DEVNULL)
            app = scratch / 'squashfs-root'
            command = app / 'AppRun'
        elif artifact.suffix == '.exe' and sys.platform == 'win32':
            if not args.allow_installer or args.inspect_only:
                raise ValueError('NSIS acceptance needs --allow-installer on a disposable Windows machine')
            app = scratch / 'installed'
            subprocess.run([str(artifact), '/S', f'/D={app}'], env=smoke_env(scratch), check=True, timeout=180)
        elif not artifact.is_dir():
            raise ValueError('expected a native installer or unpacked application directory')
        resources, _, version, mode = inspect_app(app)
        result.update(version=version, runtime_mode=mode, arch=json.loads((resources / 'release/runtime-mode.json').read_text())['arch'])
        if args.signed:
            if mode != 'bundled':
                raise ValueError('public release requires bundled Python')
            check_signature(artifact, app)
            result['signed'] = sys.platform in {'darwin', 'win32'}
        if args.inspect_only:
            result.update(ok=True, launched=False)
        else:
            result.update(launch(app, scratch, args.python, args.timeout, signed=args.signed, command=command), launched=True)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        result['error'] = str(exc)
    finally:
        if mounted:
            try:
                subprocess.run(['hdiutil', 'detach', str(mounted)], capture_output=True, check=True, timeout=60)
            except subprocess.SubprocessError:
                result.update(ok=False, detach_error='detach failed; mounted path retained for explicit cleanup')
        (scratch / 'result.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result, indent=2))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
