"""Additive, review-first import using the existing skill/tool parsers and store.

No package code runs here. Legacy importer entry points remain unchanged.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import stat
import tempfile
import threading
import time
import unicodedata
import zipfile

import yaml
from pathlib import Path
from urllib.parse import quote, urlsplit

from .. import config, db, store
from . import custom_tools, skills

MAX_BYTES = 2 * 1024 * 1024
MAX_REQUEST = 3 * 1024 * 1024
MAX_FILES = 128
TTL = 600
LOCK = threading.RLock()
_PENDING = {}
MARKER = '.agentdesk-import-pending'


class ImportError(ValueError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.status = code, status

    def detail(self):
        return {'code': self.code, 'message': str(self), 'retryable': self.code in {'preview_expired', 'network_failed', 'storage_failed'}}


def fail(code, message, status=400):
    raise ImportError(code, message, status)


def safe_name(name):
    if (not isinstance(name, str) or not name or len(name) > 240 or
            name != unicodedata.normalize('NFC', name) or '\\' in name or
            any(ord(c) < 32 or ord(c) == 127 for c in name) or
            any(p in ('', '.', '..') or p.startswith('.') or ':' in p or p.endswith((' ', '.')) for p in name.split('/'))):
        fail('unsafe_path', 'Use relative paths without hidden, parent, empty, or platform-special components.')
    return name


def inventory(files):
    if not files or len(files) > MAX_FILES or sum(len(b) for b in files.values()) > MAX_BYTES:
        fail('too_large', 'Provide 1–128 files totaling at most 2 MiB.', 413)
    seen = set()
    for name, raw in files.items():
        safe_name(name)
        if name.casefold() in seen:
            fail('ambiguous_root', 'Remove duplicate or case-colliding archive paths.')
        seen.add(name.casefold())
        # Import only passive UTF-8 documentation/data; scripts use the existing reviewed editor.
        if Path(name).suffix.lower() not in {'.md', '.txt', '.json', '.yaml', '.yml', '.csv'}:
            fail('executable_content', 'Upload passive documentation/data only; executable assets require a reviewed runtime package.')
        try:
            text = raw.decode('utf-8')
        except UnicodeError:
            fail('invalid_encoding', 'All imported files must be UTF-8 text.')
        if '\x00' in text or text.lstrip().startswith('#!'):
            fail('executable_content', 'Remove executable or binary content from the upload.')
    for name in files:
        if any('/'.join(name.split('/')[:i]).casefold() in seen for i in range(1, len(name.split('/')))):
            fail('unsafe_path', 'A file cannot also be a parent directory.')
    return files


def unzip(raw):
    if len(raw) > MAX_BYTES:
        fail('too_large', 'The archive must be at most 2 MiB.', 413)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_FILES * 2 or sum(i.file_size for i in infos) > MAX_BYTES:
                fail('too_large', 'The expanded archive exceeds the file or byte limit.', 413)
            files, seen = {}, set()
            for info in infos:
                name = info.filename.rstrip('/') if info.is_dir() else info.filename
                safe_name(name)
                mode = info.external_attr >> 16
                kind = stat.S_IFMT(mode)
                if kind not in (0, stat.S_IFREG, stat.S_IFDIR) or (mode & 0o111 and not info.is_dir()):
                    fail('unsafe_archive', 'Remove symlinks, special files, and executable file modes.')
                if info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    fail('unsafe_archive', 'Use an unencrypted stored/deflated ZIP archive.')
                if name.casefold() in seen:
                    fail('ambiguous_root', 'Remove duplicate or case-colliding ZIP members.')
                seen.add(name.casefold())
                if not info.is_dir():
                    with archive.open(info) as f:
                        payload = f.read(MAX_BYTES + 1)
                    if len(payload) != info.file_size or len(payload) > MAX_BYTES:
                        fail('too_large', 'Archive member exceeds the declared size limit.', 413)
                    files[name] = payload
            return files
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError):
        fail('invalid_archive', 'Provide a valid, unencrypted ZIP archive.')


def root_files(files):
    roots = [name for name in files if Path(name).name in ('SKILL.md', 'TOOL.md')]
    if len(roots) != 1:
        fail('ambiguous_root', 'Include exactly one SKILL.md or TOOL.md descriptor.')
    descriptor = roots[0]
    prefix = descriptor[:-len(Path(descriptor).name)]
    if prefix.count('/') > 1 or any(not name.startswith(prefix) for name in files):
        fail('ambiguous_root', 'Place every file at the root or within one top-level folder.')
    return {name[len(prefix):]: raw for name, raw in files.items()}


def fetch(url):
    """Pin one globally routable DNS answer to the TLS connection; no proxy/redirect."""
    try:
        p = urlsplit(url)
        if (p.scheme != 'https' or not p.hostname or p.username or p.password or p.fragment or
                p.port not in (None, 443) or any(ord(c) < 33 for c in url)):
            fail('unsafe_url', 'Use a public HTTPS URL on port 443 without credentials or fragments.')
        addresses = {item[4][0] for item in socket.getaddrinfo(p.hostname, 443, type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
            fail('unsafe_url', 'Local, private, reserved, and mixed public/private DNS targets are not allowed.')
        address = sorted(addresses)[0]
        conn = http.client.HTTPSConnection(p.hostname, timeout=10, context=ssl.create_default_context())
        conn._create_connection = lambda *a, **kw: socket.create_connection((address, 443), timeout=10)
        try:
            conn.request('GET', p.path + ('?' + p.query if p.query else '') or '/', headers={'Accept-Encoding': 'identity', 'User-Agent': 'GrokPot-import/1'})
            response = conn.getresponse()
            if 300 <= response.status < 400:
                fail('redirect_rejected', 'Use the final HTTPS download URL; redirects are not followed.')
            if response.status != 200:
                fail('network_failed', 'The source did not return HTTP 200.', 502)
            if response.getheader('Content-Encoding', 'identity') != 'identity':
                fail('unsafe_response', 'The source must return an unencoded response.')
            length = response.getheader('Content-Length')
            if length is not None and int(length) > MAX_BYTES:
                fail('too_large', 'The remote response exceeds 2 MiB.', 413)
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                fail('too_large', 'The remote response exceeds 2 MiB.', 413)
            return raw
        finally:
            conn.close()
    except ImportError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        fail('network_failed', 'Could not securely download the source; retry or upload it directly.', 502)


def remote_files(url):
    folder = skills.github_folder(url)
    if folder is None:
        raw_url = skills._raw_github_url(url)
        raw = fetch(raw_url)
        name = Path(urlsplit(raw_url).path).name
        return raw, name, None
    p = urlsplit(url)
    if p.scheme != 'https' or p.username or p.password or p.query or p.fragment:
        fail('unsafe_url', 'Use a plain HTTPS GitHub folder URL.')
    owner, repo, path, ref = folder
    files = {}
    count = 0
    def walk(sub, prefix='', depth=0):
        nonlocal count
        count += 1
        if count > MAX_FILES or depth > 8:
            fail('too_large', 'The remote folder exceeds the traversal limit.', 413)
        endpoint = f'https://api.github.com/repos/{quote(owner, safe="")}/{quote(repo, safe="")}/contents/{quote(sub, safe="/")}'
        entries = json.loads(fetch(endpoint + ('?ref=' + quote(ref, safe='') if ref else '')))
        if not isinstance(entries, list) or len(entries) > MAX_FILES:
            fail('unsafe_response', 'The GitHub URL must identify a bounded folder.')
        for entry in entries:
            if not isinstance(entry, dict):
                fail('unsafe_response', 'Invalid folder entry.')
            name = safe_name(entry.get('name'))
            if '/' in name:
                fail('unsafe_path', 'Invalid remote folder component.')
            relative = prefix + name
            if entry.get('type') == 'dir':
                walk(sub + '/' + name, relative + '/', depth + 1)
            elif entry.get('type') == 'file' and not entry.get('submodule_git_url'):
                target = entry.get('download_url') or ''
                if urlsplit(target).hostname != 'raw.githubusercontent.com':
                    fail('unsafe_url', 'GitHub entries must use raw.githubusercontent.com download URLs.')
                files[relative] = fetch(target)
                if len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_BYTES:
                    fail('too_large', 'The remote folder exceeds 128 files or 2 MiB.', 413)
            else:
                fail('unsafe_archive', 'Remote symlinks, submodules, and special entries are not supported.')
    walk(path)
    return None, None, files


def collect(body=None, raw=None, filename=None):
    if raw is not None:
        if not filename:
            fail('invalid_request', 'Supply X-Import-Filename for binary uploads.')
        if filename.lower().endswith('.adpkg'):
            return signed_preview(raw)
        files = unzip(raw) if filename.lower().endswith('.zip') else {filename: raw}
    else:
        if not isinstance(body, dict) or len(set(body) & {'text', 'url', 'files'}) != 1:
            fail('invalid_request', 'Supply exactly one of text, url, or files.')
        if set(body) - {'text', 'url', 'files', 'filename'}:
            fail('invalid_request', 'Unknown preview request field.')
        if 'url' in body:
            if not isinstance(body['url'], str):
                fail('invalid_request', 'url must be a string.')
            downloaded, name, files = remote_files(body['url'])
            if files is None:
                return collect(raw=downloaded, filename=name)
        elif 'text' in body:
            if not isinstance(body['text'], str):
                fail('invalid_request', 'text must be a string.')
            files = {body.get('filename', 'SKILL.md'): body['text'].encode('utf-8')}
        else:
            entries = body['files']
            if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_FILES:
                fail('invalid_request', 'files must contain 1–128 path/content_base64 entries.')
            files = {}
            for entry in entries:
                if not isinstance(entry, dict) or set(entry) != {'path', 'content_base64'}:
                    fail('invalid_request', 'Each folder file requires path and content_base64.')
                name = safe_name(entry['path'])
                if name in files:
                    fail('ambiguous_root', 'Remove duplicate folder paths.')
                try:
                    files[name] = base64.b64decode(entry['content_base64'], validate=True)
                except (ValueError, TypeError):
                    fail('invalid_request', 'Invalid file content_base64.')
    return root_files(inventory(files))


def signed_preview(raw):
    # Tools owns the shared validator and its packaging; never import anything from the upload.
    unzip(raw)  # bounded container preflight before invoking the shared verifier
    try:
        from .extension_packages import verify_bytes, preview_result
        from .extension_packages import _validator
        _validator()
    except ModuleNotFoundError:
        fail('validator_unavailable', 'Signed-package validation is unavailable in this build; install the packaged validator through the application maintainer.', 503)
    trust = config.data_dir() / 'package-trust'
    _safe_root(trust)
    try:
        verified = verify_bytes(raw, trust_paths=[trust])
    except Exception:
        fail('invalid_signature_or_trust', 'Package validation failed. Check the manifest, signature, and administrator-managed trust store.')
    package = verified.manifest['package']
    # Compatibility is inspected without probing interpreters, bins, tools, or MCP servers.
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version
    import platform
    requirements = package['requires']
    if ((requirements['python'] and Version(platform.python_version()) not in SpecifierSet(requirements['python'])) or
            (requirements['os'] and platform.system().lower() not in requirements['os']) or
            any(requirements[key] for key in ('node', 'bins', 'tools', 'mcp'))):
        fail('incompatible_runtime', 'The package requires an incompatible or unverified runtime. No executables are probed during import.')
    # Existing skill calls do not carry package permission identity. Never silently drop it.
    return {'signed_blocked': True, 'package': package, 'signer': verified.signer,
            'package_preview': preview_result(verified)}


def _root(kind):
    return config.get_settings().resolved_skills_root() if kind == 'skill' else config.data_dir() / 'tools'


def _getter(kind):
    return store.get_skill if kind == 'skill' else store.get_custom_tool


def strict_frontmatter(text):
    match = custom_tools._FRONT_MATTER_RE.match(text.replace("\r\n", "\n"))
    if match is None:
        return
    block = match.group(1)
    if len(block.encode()) > 65536:
        fail('too_large', 'Descriptor front matter must be at most 64 KiB.', 413)
    class UniqueLoader(yaml.SafeLoader):
        pass
    def mapping(loader, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key.lower().strip() in result:
                fail('invalid_descriptor', 'Front matter requires unique string keys.')
            result[key.lower().strip()] = loader.construct_object(value_node, deep=deep)
        return result
    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        depth = 0
        for event in yaml.parse(block):
            if isinstance(event, yaml.AliasEvent):
                fail('invalid_descriptor', 'YAML aliases are not supported in uploaded descriptors.')
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
                if depth > 16:
                    fail('invalid_descriptor', 'Descriptor nesting must be at most 16 levels.')
            if isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
        yaml.load(block, Loader=UniqueLoader)
    except yaml.YAMLError:
        fail('invalid_descriptor', 'Provide valid YAML front matter.')


def _parse(files):
    kind = 'skill' if 'SKILL.md' in files else 'tool'
    text = files['SKILL.md' if kind == 'skill' else 'TOOL.md'].decode('utf-8')
    if not text.strip():
        fail('invalid_descriptor', 'The descriptor must not be empty.')
    strict_frontmatter(text)
    # Strict YAML guard before invoking the established parser; reject unknown capability declarations.
    meta, _ = custom_tools.parse_tool_md(text)
    allowed = ({'name', 'slug', 'description', 'tags', 'version', 'license'} if kind == 'skill' else
               set(custom_tools.FILE_FIELDS) | {'label', 'schema'})
    if set(meta) - allowed:
        fail('unsupported_metadata', 'Remove unsupported front-matter fields; runtime permissions, requirements, and hooks cannot be silently ignored.')
    if kind == 'skill':
        record = skills.skill_from_text(text)
        if 'license' in meta:
            if not isinstance(meta['license'], str) or not meta['license'].strip():
                fail('invalid_descriptor', 'The skill license must be non-empty text.')
            # Keep the upstream license declaration through scanner/editor rewrites,
            # which only retain GrokPot's canonical front-matter fields.
            record['body'] = record['body'].rstrip() + '\n\n## Source license\n\n' + meta['license'].strip() + '\n'
        record.update(enabled=False, scope='assigned')
        # Canonical descriptor keeps the existing scanner and DB parser in agreement.
        files['SKILL.md'] = skills.render_skill_md(record, record['body']).encode()
    else:
        record = custom_tools.validate_md(text, str(meta.get('name') or ''))
        if record['kind'] != 'http':
            fail('executable_content', 'Script tools require manual code review in the existing tool editor; uploads never install commands.')
        cfg = record['config']
        if not cfg.get('url') or set(cfg) - {'url', 'method', 'headers', 'query', 'body', 'response', 'max_chars'}:
            fail('unsupported_metadata', 'HTTP tools require config.url and supported HTTP configuration fields only.')
        if str(cfg.get('method', 'GET')).upper() not in custom_tools.HTTP_METHODS:
            fail('invalid_descriptor', 'Use a supported HTTP method.')
        if urlsplit(str(cfg['url'])).scheme != 'https':
            fail('unsafe_url', 'Imported HTTP tools must declare an HTTPS URL.')
        if '$ENV:' in text or '$SETTING:' in text:
            fail('unsupported_permissions', 'Remove secret/environment references; configure credentials after import in the existing editor.')
        record.update(enabled=False, requires_approval=True, scope='assigned')
        files['TOOL.md'] = custom_tools.render_tool_md(custom_tools.meta_for(record), record['body']).encode()
        # Persist the exact normalized descriptor defaults (including the icon),
        # so interruption recovery compares the same record the scanner will read.
        record = custom_tools.validate_md(files['TOOL.md'].decode(), record['slug'])
    return kind, record


def _digest(files):
    return hashlib.sha256(json.dumps({k: hashlib.sha256(v).hexdigest() for k, v in sorted(files.items())}, sort_keys=True).encode()).hexdigest()


def _expire():
    now = time.monotonic()
    for token in list(_PENDING):
        if _PENDING[token]['expires'] < now:
            del _PENDING[token]


def preview(body=None, raw=None, filename=None):
    try:
        files = collect(body, raw, filename)
        if files.get('signed_blocked') is True:
            return {'contract_version': 1, 'can_import': False, 'kind': files['package']['kind'],
                    'package': files['package'], 'signer': files['signer'], 'signature_verified': True,
                    'package_preview': files['package_preview'],
                    'errors': [{'code': 'unsupported_permissions', 'message': 'This runtime cannot enforce signed package permissions. No materialization is permitted.', 'retryable': False}]}
        kind, record = _parse(files)
    except ImportError:
        raise
    except (ValueError, TypeError, KeyError, RecursionError):
        fail('invalid_descriptor', 'Check the descriptor front matter and required fields.')
    with LOCK:
        _expire()
        if len(_PENDING) >= 16:
            fail('preview_capacity', 'Too many pending previews; commit or wait ten minutes and retry.', 429)
        slug = record['slug']
        existing = db.with_session(_getter(kind), slug, write=False)
        conflict = existing is not None or (_root(kind) / slug).exists() or (_root(kind) / slug).is_symlink()
        if kind == 'tool' and custom_tools.collides_with_builtin(slug):
            conflict = True
        result = {'contract_version': 1, 'kind': kind, 'slug': slug, 'name': record['name'],
                  'description': record['description'], 'files': [{'path': k, 'bytes': len(v), 'sha256': hashlib.sha256(v).hexdigest()} for k,v in sorted(files.items())],
                  'sha256': _digest(files), 'can_import': not conflict, 'policy': 'create_only',
                  'enabled': False, 'requires_approval': True, 'warnings': ['Review all instructions and HTTP configuration before enabling. Imported content is untrusted.'],
                  'errors': [], 'preview_token': None, 'expires_in_seconds': TTL,
                  'descriptor': files['SKILL.md' if kind == 'skill' else 'TOOL.md'].decode()}
        if conflict:
            result['errors'] = [{'code': 'duplicate', 'message': 'This name already exists. Rename the upload or use the existing editor; imports never overwrite.', 'retryable': False}]
        else:
            token = secrets.token_urlsafe(32)
            _PENDING[token] = {'expires': time.monotonic() + TTL, 'files': files, 'kind': kind, 'record': record, 'root': str(_root(kind)), 'data_dir': str(config.data_dir())}
            result['preview_token'] = token
        return result


def _safe_root(root):
    for part in [root, *root.parents]:
        if part.is_symlink():
            fail('unsafe_path', 'The install root and its ancestors must not be symlinks.')


def recover(kind):
    """A crash before DB commit discards the pending directory; after commit exposes it.

    Marker is a reserved name that inputs cannot contain. Never scan a pending folder.
    """
    with LOCK:
        root = _root(kind)
        if not root.is_dir():
            return
        _safe_root(root)
        for directory in root.iterdir():
            marker = directory / MARKER
            if directory.is_symlink() or not directory.is_dir() or not marker.is_file() or marker.is_symlink():
                continue
            try:
                if marker.stat().st_size > 4096:
                    continue
                expected = json.loads(marker.read_text())
                files = {}
                # Recovery treats local interruption residue as untrusted too. Never
                # follow links, read special files, or allocate unbounded payloads.
                entries = 0
                for parent, dirs, names in os.walk(directory, followlinks=False):
                    for name in dirs + names:
                        path = Path(parent) / name
                        entries += 1
                        mode = path.lstat().st_mode
                        if entries > MAX_FILES * 2 or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                            fail('unsafe_path', 'Pending import contains unsafe recovery state.')
                        if stat.S_ISREG(mode) and path != marker:
                            with path.open('rb') as stream:
                                files[path.relative_to(directory).as_posix()] = stream.read(MAX_BYTES + 1)
                            if sum(map(len, files.values())) > MAX_BYTES:
                                fail('too_large', 'Pending import exceeds recovery limits.')
                inventory(files)
                if expected != {'kind': kind, 'slug': directory.name, 'sha256': _digest(files)}:
                    continue  # unknown/tampered state remains quarantined for administrator review
                record = db.with_session(_getter(kind), directory.name, write=False)
                if record is None:
                    shutil.rmtree(directory)
                elif record.get('enabled') is False:
                    parsed_kind, parsed = _parse(dict(files))
                    if kind == 'tool':
                        record = {**record, 'icon': custom_tools.icon_value(directory.name, record.get('icon'))}
                    if parsed_kind == kind and all(record.get(key) == value for key, value in parsed.items()):
                        marker.unlink()
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                continue


def commit(token, approved):
    if approved is not True:
        fail('approval_required', 'Review the preview and explicitly approve this installation.', 403)
    with LOCK:
        _expire()
        item = _PENDING.get(token) if isinstance(token, str) else None
        if item is None:
            fail('preview_expired', 'Preview again; the token expired, was consumed, or belongs to another process.', 409)
        kind, record, files = item['kind'], item['record'], item['files']
        root = _root(kind)
        if str(root) != item['root'] or str(config.data_dir()) != item['data_dir']:
            fail('preview_expired', 'The install destination changed. Preview again.', 409)
        _safe_root(root)
        recover(kind)
        destination = root / record['slug']
        stage = None
        published = False
        try:
            root.mkdir(parents=True, exist_ok=True)
            # Staging is outside scanned roots; no descriptor is visible before rename.
            stage = Path(tempfile.mkdtemp(prefix='.extension-', dir=root.parent))
            for relative, content in files.items():
                target = stage / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            (stage / MARKER).write_text(json.dumps({'kind': kind, 'slug': record['slug'], 'sha256': _digest(files)}))
            with db.session_scope() as session:
                if (_getter(kind)(session, record['slug']) is not None or destination.exists() or destination.is_symlink() or
                        (kind == 'tool' and custom_tools.collides_with_builtin(record['slug']))):
                    fail('duplicate', 'The name was installed after preview. Rename or preview again.', 409)
                _safe_root(root)
                os.rename(stage, destination)
                published = True
                if kind == 'skill':
                    outcome = store.upsert_skill(session, **record, source='import', path=str(destination))
                else:
                    outcome = store.upsert_custom_tool(session, **record)
            # DB commit succeeded. Marker cleanup is recoverable and never rolls DB back.
        except Exception as exc:
            if published:
                shutil.rmtree(destination, ignore_errors=True)
            if stage is not None:
                shutil.rmtree(stage, ignore_errors=True)
            if isinstance(exc, ImportError):
                raise
            fail('storage_failed', 'Installation rolled back. Check available storage and preview again.', 503)
        del _PENDING[token]
        try:
            (destination / MARKER).unlink()
        except OSError:
            pass  # recover() completes this on the next scan
        # Imported tools are disabled, so registry reload is unnecessary and cannot
        # turn a durable successful installation into an apparent failure.
        return {'contract_version': 1, 'kind': kind, 'record': outcome, 'enabled': False, 'status': 'installed'}
