"""Fixed MEN-v3 directory metadata only; preparation is offline, execution explicit.

Finite ZIP profile follows PKWARE APPNOTE 6.3.10; HTTP ranges follow RFC9110.
Only no-comment single-volume directories are supported. This never extracts
entries, verifies the whole archive MD5, or admits images/labels/models.
An execution flag/reference records caller intent, not proof of human consent.
"""
from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import re
import signal
import stat
import struct
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT/'Annotation_Projects/p5-preop-men-source-request-20261101'
SOURCE_INDEX = 'bf86aeeafc0c5d09dcb3a5bd4bba69c8cb844938885704be820d26e81da23008'
SOURCE_REQUEST = '89a92ea501d000532902653e11da41a4b02d05e677bc4e47f8bf837ca6f5baed'
TARGET = {'entity': 'syn51514055', 'version': 3, 'file_handle': '126637483',
    'bytes': 20178168566, 'md5': '96de39aceab975e36b245034dc7f5b25',
    'filename': 'ASNR-MICCAI-BraTS2023-MEN-Challenge-TrainingData.zip'}
LIMITS = {'http_requests': 6, 'body_bytes': 4194304, 'seconds': 120, 'retries': 0}
PROFILE = 'NO_COMMENT_SINGLE_VOLUME_UNENCRYPTED_ZIP_DIRECTORY_V1'
URL_POLICY = {'id': 'FIXED_SYNAPSE_PROD_CDN_LIMITED_S3_V1',
    'exact_cdn_host': 'data.prod.sagebase.org',
    'host_profiles': ['SYNAPSE_PROD_CDN', 'S3_GLOBAL_PATH', 'S3_REGIONAL_PATH', 'S3_VIRTUAL_HOSTED'],
    'https_only': True, 'port': 443, 'preserve_signed_url': True,
    'unknown_host_action': 'REJECT_BEFORE_OBJECT_REQUEST', 'diagnostics': 'ENUMS_AND_BOOLEANS_ONLY'}
API = 'https://repo-prod.prod.sagebase.org/file/v1/fileHandle/batch'
IMPL = ('experiments/p5_men_archive_directory_probe.py', 'tests/test_p5_men_archive_directory_probe.py')


class ProbeRejected(ValueError): pass


def need(ok, code):
    if not ok: raise ProbeRejected(code)


def sha(raw): return hashlib.sha256(raw).hexdigest()


def snapshot(path, expected, limit):
    need(re.fullmatch('[0-9a-f]{64}', expected or '') is not None and not path.is_symlink(), 'snapshot_pin_or_symlink')
    with path.open('rb') as stream: raw = stream.read(limit+1)
    need(len(raw) <= limit and sha(raw) == expected, 'snapshot_digest_or_limit')
    return raw


def write_json(path, value):
    raw = json.dumps(value, sort_keys=True, indent=2, allow_nan=False).encode()
    with path.open('xb') as stream: stream.write(raw)
    return sha(raw)


def source_contract():
    index = json.loads(snapshot(SOURCE/'evidence-index-v2.json', SOURCE_INDEX, 1024**2))
    for name, info in index['files'].items():
        path = SOURCE/name
        need(not Path(name).is_absolute() and '..' not in Path(name).parts
            and path.resolve().is_relative_to(SOURCE), 'source_member_path')
        raw = snapshot(path, info['sha256'], 8*1024**2); need(len(raw) == info['bytes'], 'source_member_length')
    request = json.loads(snapshot(SOURCE/'request.json', SOURCE_REQUEST, 65536))
    main = next(r for r in request['objects'] if r['role'] == 'FULL_TRAINING_V3')
    need(all(main[k] == TARGET[t] for k, t in (('entity', 'entity'), ('version', 'version'),
        ('file_handle', 'file_handle'), ('bytes', 'bytes'), ('publisher_md5', 'md5'), ('filename', 'filename'))), 'source_target')
    return {'index_sha256': SOURCE_INDEX, 'request_sha256': SOURCE_REQUEST}


def implementation(): return {name: sha((ROOT/name).read_bytes()) for name in IMPL}


def prepare_request(output, run_output):
    need(not output.exists() and not run_output.exists(), 'exclusive_output_required')
    source = source_contract()
    request = {'schema': 'MUI_FIXED_MEN_DIRECTORY_REQUEST_V2', 'target': TARGET, 'limits': LIMITS,
        'profile': PROFILE, 'download_url_policy': URL_POLICY, 'source': source, 'implementation': implementation(),
        'status': 'PREPARED_NOT_EXECUTED', 'human_authorization': 'SEPARATE_CONFIRMATION_REQUIRED',
        'network_requests': 0, 'credential_reads': 0, 'run_output': str(run_output.resolve()),
        'member_payload_allowed': False, 'full_archive_fallback': False, 'type_status': 'unknown'}
    output.mkdir(); pin = write_json(output/'request.json', request)
    command = [sys.executable, str(Path(__file__).resolve()), '--execute-directory-only',
        '--request', str((output/'request.json').resolve()), '--request-sha256', pin,
        '--authorization-reference', 'PENDING_HUMAN_CONFIRMATION', '--output', str(run_output.resolve())]
    write_json(output/'execution-argv.json', {'argv': command, 'executed': False,
        'authorization_reference_is_not_permission_proof': True})
    return pin


def load_request(path, pin, output, authorization_reference):
    need(isinstance(authorization_reference, str) and authorization_reference != 'PENDING_HUMAN_CONFIRMATION'
        and re.fullmatch(r'[A-Za-z0-9_:.\-]{12,160}', authorization_reference) is not None, 'human_authorization_reference_required')
    value = json.loads(snapshot(path, pin, 65536))
    need(value.get('schema') == 'MUI_FIXED_MEN_DIRECTORY_REQUEST_V2' and value.get('target') == TARGET
        and value.get('limits') == LIMITS and value.get('profile') == PROFILE
        and value.get('download_url_policy') == URL_POLICY
        and value.get('status') == 'PREPARED_NOT_EXECUTED'
        and value.get('human_authorization') == 'SEPARATE_CONFIRMATION_REQUIRED'
        and value.get('member_payload_allowed') is False and value.get('full_archive_fallback') is False
        and value.get('network_requests') == value.get('credential_reads') == 0
        and value.get('type_status') == 'unknown'
        and value.get('run_output') == str(output.resolve()), 'fixed_request_contract')
    need(value.get('source') == source_contract() and value.get('implementation') == implementation(), 'source_or_implementation_changed')
    need(not output.exists(), 'attempt_already_reserved')
    return value


@contextmanager
def deadline(seconds):
    need(seconds > 0 and threading.current_thread() is threading.main_thread()
        and hasattr(signal, 'setitimer'), 'main_thread_deadline_required')
    old = signal.getsignal(signal.SIGALRM)
    prior = signal.getitimer(signal.ITIMER_REAL)
    need(prior == (0., 0.), 'existing_alarm_not_overridden')
    def expired(*_): raise ProbeRejected('STOP_TIMEOUT')
    signal.signal(signal.SIGALRM, expired); signal.setitimer(signal.ITIMER_REAL, seconds)
    try: yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0); signal.signal(signal.SIGALRM, old)


class NativeTransport:
    def __init__(self):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *_args, **_kwargs): return None
        self.opener = urllib.request.build_opener(NoRedirect())

    def __call__(self, method, url, headers, body, timeout):
        try:
            return self.opener.open(urllib.request.Request(url, data=body, headers=headers, method=method), timeout=timeout)
        except urllib.error.HTTPError as response: return response
        except (ProbeRejected, KeyboardInterrupt): raise
        except Exception: raise ProbeRejected('HTTP_CONNECTION_FAILED') from None


def header(response, name):
    if hasattr(response.headers, 'get_all'): values = response.headers.get_all(name, [])
    else: values = [v for k, v in response.headers.items() if k.lower() == name.lower()]
    need(len(values) <= 1, 'ambiguous_http_header')
    return values[0] if values else None


class Budget:
    def __init__(self, transport, *, clock=time.monotonic):
        self.transport, self.clock = transport, clock
        self.start = clock(); self.requests = self.response_bytes = self.request_bytes_reserved = 0
        self.events = []

    def remaining(self):
        left = LIMITS['seconds']-(self.clock()-self.start)
        need(left > 0, 'STOP_TIMEOUT'); return left

    def call(self, method, url, headers, body=None):
        left = self.remaining(); need(self.requests < LIMITS['http_requests'], 'HTTP_REQUEST_BUDGET')
        charge = len(body or b''); need(self.charged()+charge <= LIMITS['body_bytes'], 'HTTP_BODY_BUDGET')
        self.requests += 1; self.request_bytes_reserved += charge
        event = {'method': method, 'stage': 'API' if url == API else 'OBJECT_METADATA', 'body_read': 0}
        if 'Range' in headers: event['range'] = headers['Range']
        self.events.append(event)
        response = None
        try:
            with deadline(min(left, 30)): response = self.transport(method, url, headers, body, min(left, 30))
            self.remaining(); event['http_status'] = response.status
            return response
        except BaseException as exc:
            if response is not None: response.close()
            if isinstance(exc, (ProbeRejected, KeyboardInterrupt)): raise
            raise ProbeRejected('HTTP_TRANSPORT_FAILED') from None

    def charged(self): return self.response_bytes+self.request_bytes_reserved

    def read(self, response, limit):
        need(self.charged()+limit+1 <= LIMITS['body_bytes'], 'HTTP_BODY_BUDGET')
        chunks = []; count = 0
        while count <= limit:
            amount = min(65536, limit+1-count)
            with deadline(min(self.remaining(), 30)): part = response.read(amount)
            self.response_bytes += len(part); self.events[-1]['body_read'] += len(part)
            self.remaining()
            need(len(part) <= amount and self.charged() <= LIMITS['body_bytes'], 'HTTP_STREAM_BUDGET')
            if not part: break
            chunks.append(part); count += len(part)
            need(count <= limit, 'HTTP_RESPONSE_TOO_LONG')
        return b''.join(chunks)

    def report(self):
        return {'requests_attempted': self.requests, 'response_body_bytes_read': self.response_bytes,
            'request_body_bytes_reserved': self.request_bytes_reserved, 'body_bytes_charged': self.charged(),
            'body_budget_excludes_tls_ip_and_unread_socket_buffers': True,
            'elapsed_seconds': self.clock()-self.start, 'events': self.events}


def object_url(value, diagnostics=None):
    # Never persist any URL component, including an untrusted hostname. Fixed
    # enums/booleans identify the failed check without disclosing signatures.
    details = {} if diagnostics is None else diagnostics
    details.clear(); details.update(policy=URL_POLICY['id'], stage='FORMAT', accepted=False)
    details['format_ok'] = isinstance(value, str) and value == value.strip() and all(32 < ord(c) < 127 for c in value)
    need(details['format_ok'], 'object_url_format')
    details['stage'] = 'PARSE'
    try:
        parsed = urllib.parse.urlsplit(value); host = parsed.hostname or ''
    except ValueError:
        details['parse_ok'] = False
        raise ProbeRejected('object_url_parse') from None
    details.update(parse_ok=True, stage='HTTPS', https=parsed.scheme == 'https')
    need(details['https'], 'object_url_requires_https')
    details['stage'] = 'PORT'
    try: port = parsed.port
    except ValueError:
        details['port_syntax_ok'] = False
        raise ProbeRejected('object_url_port_syntax') from None
    details.update(port_syntax_ok=True, port_ok=port in (None, 443))
    need(details['port_ok'], 'object_url_port')
    details.update(stage='USERINFO', userinfo_absent=parsed.username is None and parsed.password is None)
    need(details['userinfo_absent'], 'object_url_userinfo')
    details.update(stage='FRAGMENT', fragment_absent='#' not in value)
    need(details['fragment_absent'], 'object_url_fragment')
    details.update(stage='PATH', path_absolute=parsed.path.startswith('/'))
    need(details['path_absolute'], 'object_url_path')
    details.update(stage='HOST', host_profile='UNKNOWN', host_present=bool(host))
    dns_ok = len(host) <= 253 and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                                     for label in host.split('.'))
    if dns_ok:
        if host == URL_POLICY['exact_cdn_host']: details['host_profile'] = 'SYNAPSE_PROD_CDN'
        elif host == 's3.amazonaws.com': details['host_profile'] = 'S3_GLOBAL_PATH'
        elif re.fullmatch(r's3\.[a-z]{2}(?:-[a-z0-9]+)+-\d+\.amazonaws\.com', host):
            details['host_profile'] = 'S3_REGIONAL_PATH'
        elif re.fullmatch(r'[a-z0-9.-]+\.s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com', host):
            details['host_profile'] = 'S3_VIRTUAL_HOSTED'
    need(details['host_profile'] != 'UNKNOWN', 'unsupported_object_host')
    details.update(stage='ACCEPTED', accepted=True)
    return value


def identity_encoding(response):
    need((header(response, 'Content-Encoding') or 'identity').lower() == 'identity', 'http_content_encoding')


def locate(client, token, url_diagnostics=None):
    body = json.dumps({'requestedFiles': [{'fileHandleId': TARGET['file_handle'],
        'associateObjectId': TARGET['entity'], 'associateObjectType': 'FileEntity'}],
        'includeFileHandles': True, 'includePreSignedURLs': True, 'includePreviewPreSignedURLs': False}).encode()
    response = client.call('POST', API, {'Authorization': 'Bearer '+token,
        'Content-Type': 'application/json', 'Accept-Encoding': 'identity'}, body)
    try:
        # Synapse UploadController.getFileHandleAndUrlBatch declares CREATED
        # (201). Keep 200 compatibility; other 2xx and object Range rules do
        # not inherit this exception. The full file identity is still checked.
        need(response.status in (200, 201), 'API_HTTP_STATUS'); identity_encoding(response)
        need((header(response, 'Content-Type') or '').split(';')[0].strip().lower() == 'application/json', 'api_content_type')
        declared = header(response, 'Content-Length')
        need(declared is None or (re.fullmatch(r'\d{1,10}', declared) is not None and int(declared) <= 65536),
             'api_declared_body_limit')
        raw = client.read(response, 65536)
        need(declared is None or len(raw) == int(declared), 'api_stream_length')
        value = json.loads(raw); results = value['requestedFiles']
        need(len(results) == 1, 'one_fixed_file_result'); result = results[0]
        need(result.get('failureCode') is None, 'API_FILE_ACCESS_REJECTED'); file = result['fileHandle']
        need(result['fileHandleId'] == file['id'] == TARGET['file_handle']
            and type(file['contentSize']) is int and file['contentSize'] == TARGET['bytes'] and file['contentMd5'] == TARGET['md5']
            and file['fileName'] == TARGET['filename'], 'api_fixed_file_identity')
        return object_url(result['preSignedURL'], url_diagnostics)
    finally: response.close()


def range_bytes(client, url, etag, lo, length):
    need(type(lo) is int and type(length) is int and 0 <= lo < TARGET['bytes']
        and 0 < length <= LIMITS['body_bytes'] and lo+length <= TARGET['bytes'], 'metadata_range_bounds')
    need(client.charged()+length+1 <= LIMITS['body_bytes'], 'HTTP_BODY_BUDGET')
    headers = {'Accept-Encoding': 'identity', 'Range': f'bytes={lo}-{lo+length-1}'}
    if etag is not None: headers['If-Match'] = etag
    response = client.call('GET', url, headers)
    try:
        # Check status/headers before permitting even one body byte. Never
        # follow an object redirect, read a 200 body, or forward API credentials.
        need(response.status == 206, 'range_requires_206'); identity_encoding(response)
        observed = header(response, 'ETag')
        need(isinstance(observed, str) and re.fullmatch(r'"[\x21\x23-\x7e]{1,160}"', observed) is not None,
             'strong_etag_required')
        need(header(response, 'Content-Range') == f'bytes {lo}-{lo+length-1}/{TARGET["bytes"]}'
            and (etag is None or observed == etag), 'range_identity_changed')
        size = header(response, 'Content-Length'); need(size in (None, str(length)), 'range_declared_length')
        raw = client.read(response, length); need(len(raw) == length, 'range_stream_length')
        return raw, observed
    finally: response.close()


def directory_location(fetch, total):
    eocd_at = total-22; raw = fetch(eocd_at, 22)
    sig, disk, startdisk, here, count, size, offset, comment = struct.unpack('<4s4H2LH', raw)
    need(sig == b'PK\x05\x06' and disk == startdisk == comment == 0 and here == count, 'unsupported_eocd_layout')
    zip64 = count == 0xffff or size == 0xffffffff or offset == 0xffffffff
    end = eocd_at
    if zip64:
        locator_at = eocd_at-20
        lsig, ldisk, location, disks = struct.unpack('<4sLQL', fetch(locator_at, 20))
        need(lsig == b'PK\x06\x07' and ldisk == 0 and disks == 1 and 0 <= location
            and location+56 == locator_at, 'unsupported_zip64_locator')
        values = struct.unpack('<4sQ2H2L4Q', fetch(location, 56))
        zsig, record_size, _made, needed, zdisk, zstart, zhere, zcount, zsize, zoffset = values
        need(zsig == b'PK\x06\x06' and record_size == 44 and needed >= 45
            and zdisk == zstart == 0 and zhere == zcount, 'unsupported_zip64_record')
        need(all(old == sentinel or old == new for old, sentinel, new in
            ((count, 0xffff, zcount), (size, 0xffffffff, zsize), (offset, 0xffffffff, zoffset))), 'zip64_eocd_disagrees')
        count, size, offset, end = zcount, zsize, zoffset, location
    need(0 < count <= 100000 and 46*count <= size <= LIMITS['body_bytes']
        and 0 <= offset < end and offset+size == end, 'central_directory_bounds_or_count')
    return {'offset': offset, 'bytes': size, 'entries': count, 'zip64': zip64}


def parse_directory(raw, count, offset):
    rows = []; names = set(); local_offsets = set(); cursor = 0
    for _ in range(count):
        need(cursor+46 <= len(raw), 'central_header_truncated')
        v = struct.unpack_from('<4s6H3L5H2L', raw, cursor)
        sig, made, needed, flags, method, _time, _date, crc, compressed, uncompressed, nl, el, cl, disk, _attr, external, local = v
        end = cursor+46+nl+el+cl
        need(sig == b'PK\x01\x02' and 0 < nl <= 1024 and end <= len(raw) and cl == 0
            and flags & ~0x080e == 0 and method in (0, 8) and needed in (10, 20, 45)
            and (method != 8 or needed >= 20), 'unsupported_central_header')
        name_raw = raw[cursor+46:cursor+46+nl]; extra = raw[cursor+46+nl:cursor+46+nl+el]
        name = name_raw.decode('utf-8' if flags & 0x800 else 'cp437')
        need(not name.startswith('/') and '\\' not in name and ':' not in name
            and not any(ord(c) < 32 or ord(c) == 127 for c in name), 'unsafe_member_name')
        parts = name.rstrip('/').split('/')
        need(len(parts) <= 32 and all(p not in ('', '.', '..') and len(p.encode('utf-8')) <= 255 for p in parts), 'unsafe_member_path')
        key = unicodedata.normalize('NFC', name.rstrip('/')).casefold()
        need(key not in names, 'duplicate_member_name'); names.add(key)
        pos = 0; fields = {}
        while pos < len(extra):
            need(pos+4 <= len(extra), 'extra_header_truncated')
            tag, length = struct.unpack_from('<HH', extra, pos); pos += 4
            need(pos+length <= len(extra) and tag not in fields and tag != 0x0017, 'unsupported_extra_field')
            fields[tag] = extra[pos:pos+length]; pos += length
        values = [uncompressed, compressed, local, disk]; payload = fields.get(1, b''); pos = 0
        for i, sentinel in enumerate((0xffffffff, 0xffffffff, 0xffffffff, 0xffff)):
            if values[i] == sentinel:
                width = 4 if i == 3 else 8
                need(pos+width <= len(payload), 'missing_zip64_extra')
                values[i] = int.from_bytes(payload[pos:pos+width], 'little'); pos += width
        need(pos == len(payload), 'unsupported_zip64_extra_layout')
        need(pos == 0 or needed >= 45, 'zip64_entry_version_required')
        uncompressed, compressed, local, disk = values
        need(method != 0 or compressed == uncompressed, 'stored_member_size_mismatch')
        mode = stat.S_IFMT(external >> 16)
        need(disk == 0 and mode in (0, stat.S_IFREG, stat.S_IFDIR)
            and local not in local_offsets and 0 <= local and local+30+compressed <= offset,
            'member_disk_mode_or_offset')
        need((mode != stat.S_IFDIR or name.endswith('/')) and (not name.endswith('/')
             or (mode in (0, stat.S_IFDIR) and compressed == uncompressed == 0)), 'directory_name_mode_or_payload')
        local_offsets.add(local)
        rows.append({'name': name, 'compressed_bytes': compressed, 'uncompressed_bytes': uncompressed,
            'crc32': crc, 'local_header_offset': local, 'method': method, 'flags': flags,
            'is_directory': name.endswith('/'), 'version_made_by': made, 'version_needed': needed})
        cursor = end
    need(cursor == len(raw), 'central_directory_trailing_or_wrong_count')
    ordered = sorted(rows, key=lambda r: r['local_header_offset'])
    need(all(a['local_header_offset']+30+a['compressed_bytes'] <= b['local_header_offset']
             for a, b in zip(ordered, ordered[1:], strict=False)), 'overlapping_minimum_local_ranges')
    file_keys = {unicodedata.normalize('NFC', r['name']).casefold() for r in rows if not r['is_directory']}
    need(not any('/'.join(unicodedata.normalize('NFC', r['name']).casefold().split('/')[:i]) in file_keys
        for r in rows for i in range(1, len(r['name'].rstrip('/').split('/')))), 'file_directory_path_collision')
    return rows


def read_token():
    config = configparser.ConfigParser(); config.read(Path.home()/'.synapseConfig')
    values = {config.get(s, k).strip() for s in config.sections() for k in ('authtoken', 'auth_token')
              if config.has_option(s, k) and config.get(s, k).strip()}
    need(len(values) == 1, 'existing_token_missing_or_ambiguous'); return next(iter(values))


def probe(client, token, state):
    state['stage'] = 'FIXED_FILE_METADATA'; state['download_url_check'] = {}
    url = locate(client, token, state['download_url_check'])
    # A download URL is GET-signed; it must not be reused for HEAD. The first
    # exact EOCD GET establishes the strong identity used by later If-Match.
    identity = {'etag': None}
    def fetch(lo, length):
        raw, identity['etag'] = range_bytes(client, url, identity['etag'], lo, length)
        return raw
    state['stage'] = 'DIRECTORY_LOCATION'
    location = directory_location(fetch, TARGET['bytes']); state['directory_location'] = location
    state['stage'] = 'DIRECTORY_READ'; raw = fetch(location['offset'], location['bytes'])
    state['stage'] = 'DIRECTORY_PARSE'
    with deadline(client.remaining()): rows = parse_directory(raw, location['entries'], location['offset'])
    state.update(directory_sha256=sha(raw), members=rows, etag_sha256=sha(identity['etag'].encode()))
    return raw


def execute(request, pin, output, authorization_reference, *, transport=None, token_reader=None):
    # Orchestration must have separately checked the actual human permission.
    # Artifacts/flags do not mint it; all integrity checks precede credentials.
    started = time.monotonic()
    with deadline(LIMITS['seconds']): load_request(request, pin, output, authorization_reference)
    output.mkdir(); write_json(output/'attempt-reservation.json', {'request_sha256': pin, 'retry_cap': 0})
    state = {'schema': 'MUI_MEN_DIRECTORY_METADATA_V1', 'target': TARGET, 'profile': PROFILE,
        'request_sha256': pin, 'implementation': implementation(), 'status': 'NOT_RUN', 'stage': 'CREDENTIALS',
        'origin': 'PROTOCOL_FIXTURE' if transport is not None else 'REAL_ARCHIVE_DIRECTORY_METADATA',
        'authorization_reference_sha256': sha(authorization_reference.encode()),
        'member_payload_ranges_requested': 0, 'imaging_members_decoded': 0, 'encoder_forwards': 0, 'fit_runs': 0,
        'metadata_directory_complete': False, 'whole_archive_md5_recomputed': False,
        'label_or_grid_admission': False, 'type_status': 'unknown'}
    client = Budget(transport or NativeTransport())
    client.start = started
    try:
        with deadline(client.remaining()): token = (token_reader or read_token)()
        data = probe(client, token, state); token = None
        state['stage'] = 'DIRECTORY_SAVE_RELOAD'; path = output/'central-directory.bin'
        with deadline(client.remaining()):
            with path.open('xb') as stream: stream.write(data)
            loaded = snapshot(path, state['directory_sha256'], LIMITS['body_bytes'])
            need(parse_directory(loaded, state['directory_location']['entries'], state['directory_location']['offset']) == state['members'],
                 'directory_save_reload_changed')
        client.remaining(); state.update(stage='COMPLETE', status='DIRECTORY_METADATA_ONLY_PASS',
            metadata_directory_complete=True, safe_roundtrip=True)
    except (KeyboardInterrupt, Exception) as exc:
        state.update(status='STOP_CANCELLED' if isinstance(exc, KeyboardInterrupt) else 'NOT_READY',
            failure_stage=state['stage'], stop_code=('CANCELLED' if isinstance(exc, KeyboardInterrupt) else
                str(exc) if isinstance(exc, ProbeRejected) else 'METADATA_PROBE_EXCEPTION'),
            error_type=type(exc).__name__, metadata_directory_complete=False)
        state.pop('members', None)
    state['resources'] = client.report()
    try:
        with deadline(client.remaining()): write_json(output/'report.json', state)
    except (KeyboardInterrupt, Exception) as exc:
        # A failed publication does not undo HTTP attempts or the reservation.
        # Preserve a bounded, secret-free receipt even if this path cannot be
        # written. Never retry or describe it as a pre-execution refusal.
        print(json.dumps({'status': 'STOP_AFTER_ATTEMPT_PUBLICATION_UNKNOWN',
            'stage': 'FINAL_PUBLICATION', 'previous_stage': state['stage'],
            'probe_status': state['status'], 'probe_stop_code': state.get('stop_code'),
            'attempt_reserved': True, 'resources': client.report(),
            'download_url_check': state.get('download_url_check'),
            'metadata_directory_published': False, 'report_persistence': 'UNKNOWN',
            'automatic_retry': False, 'error_type': type(exc).__name__}))
        return 1
    print(json.dumps({k: state.get(k) for k in ('status', 'failure_stage', 'stop_code')}))
    return 0 if state['status'] == 'DIRECTORY_METADATA_ONLY_PASS' else 1


def main():
    p = argparse.ArgumentParser(description=__doc__); group = p.add_mutually_exclusive_group(required=True)
    group.add_argument('--prepare-request', action='store_true'); group.add_argument('--execute-directory-only', action='store_true')
    p.add_argument('--output', type=Path, required=True); p.add_argument('--run-output', type=Path)
    p.add_argument('--request', type=Path); p.add_argument('--request-sha256'); p.add_argument('--authorization-reference')
    args = p.parse_args()
    try:
        if args.prepare_request:
            need(args.run_output is not None and args.request is None and args.request_sha256 is None
                and args.authorization_reference is None, 'prepare_arguments')
            print(json.dumps({'request_sha256': prepare_request(args.output, args.run_output), 'network_requests': 0})); return 0
        need(args.request is not None and args.request_sha256 is not None and args.run_output is None, 'execution_arguments')
        return execute(args.request, args.request_sha256, args.output, args.authorization_reference)
    except (KeyboardInterrupt, Exception) as exc:
        print(json.dumps({'status': 'REFUSED_BEFORE_EXECUTION',
            'code': str(exc) if isinstance(exc, ProbeRejected) else 'request_exception', 'error_type': type(exc).__name__}))
        return 1


if __name__ == '__main__': raise SystemExit(main())
