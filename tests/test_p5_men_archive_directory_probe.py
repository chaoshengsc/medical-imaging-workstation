"""Sparse protocol ZIP fixtures. No original archive, network, token or model."""
import contextlib
import copy
import http.client
import io
import json
import signal
import stat
import struct
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

from experiments import p5_men_archive_directory_probe as probe

TOKEN = 'PROTOCOL_BEARER_SECRET'
URL = 'https://s3.amazonaws.com/protocol/archive?X-Amz-Signature=PROTOCOL_SIGNATURE_SECRET'
SOURCE = {'index_sha256': probe.SOURCE_INDEX, 'request_sha256': probe.SOURCE_REQUEST}
AUTH = 'PROTOCOL_APPROVAL_NOT_REAL_123456'


def api_document():
    return {'requestedFiles': [{'fileHandleId': probe.TARGET['file_handle'],
        'fileHandle': {'id': probe.TARGET['file_handle'], 'contentSize': probe.TARGET['bytes'],
            'contentMd5': probe.TARGET['md5'], 'fileName': probe.TARGET['filename']},
        'preSignedURL': URL}]}


def entry(name, local=0, *, flags=0x800, mode=stat.S_IFREG, extra=b''):
    encoded = name.encode('utf-8')
    is64 = local > 0xffffffff
    if is64: extra = struct.pack('<HHQ', 1, 8, local)+extra
    return struct.pack('<4s6H3L5H2L', b'PK\x01\x02', (3 << 8)|45, 45 if is64 else 20,
        flags, 8, 0, 0, 0x1234, 4, 8, len(encoded), len(extra), 0, 0, 0,
        (mode|0o644) << 16, 0xffffffff if is64 else local)+encoded+extra


def sparse(zip64=True):
    """Only metadata ranges exist; no 20GB allocation or member byte data."""
    total = probe.TARGET['bytes'] if zip64 else 2048
    cd = entry('BraTS-MEN-01435-000/t1c.nii.gz', 5*1024**3 if zip64 else 0)
    cd += entry('BraTS-MEN-01435-000/seg.nii.gz', 6*1024**3 if zip64 else 100)
    eocd_at = total-22; records = {}
    if zip64:
        z_at = eocd_at-20-56; cd_at = z_at-len(cd)
        records[(eocd_at-20, 20)] = struct.pack('<4sLQL', b'PK\x06\x07', 0, z_at, 1)
        records[(z_at, 56)] = struct.pack('<4sQ2H2L4Q', b'PK\x06\x06', 44, 45, 45, 0, 0, 2, 2, len(cd), cd_at)
        offset = 0xffffffff
    else: cd_at = eocd_at-len(cd); offset = cd_at
    records[(eocd_at, 22)] = struct.pack('<4s4H2LH', b'PK\x05\x06', 0, 0, 2, 2, len(cd), offset, 0)
    records[(cd_at, len(cd))] = cd
    return total, records, cd


class Response:
    def __init__(self, status, headers, raw, *, chunk=65536, cancel=False):
        self.status, self.headers = status, headers
        self.stream = io.BytesIO(raw); self.reads = []; self.closed = False
        self.chunk, self.cancel = chunk, cancel

    def read(self, count):
        self.reads.append(count)
        if self.cancel: raise KeyboardInterrupt
        return self.stream.read(min(count, self.chunk))

    def close(self): self.closed = True


class Transport:
    """The object signature permits GET only: any HEAD is refused, not faked."""
    def __init__(self, records, mode=None, *, api_status=201, download_url=URL):
        self.records, self.mode = records, mode
        self.api_status, self.download_url = api_status, download_url
        self.calls = []; self.responses = []; self.gets = 0

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, dict(headers), body, timeout))
        if self.mode == 'transport_error': raise RuntimeError(URL+' '+TOKEN)
        if url == probe.API:
            assert method == 'POST' and headers['Authorization'] == 'Bearer '+TOKEN
            request = json.loads(body)
            assert request['requestedFiles'] == [{'fileHandleId': probe.TARGET['file_handle'],
                'associateObjectId': probe.TARGET['entity'], 'associateObjectType': 'FileEntity'}]
            document = api_document(); result = document['requestedFiles'][0]; file = result['fileHandle']
            if self.mode == 'wrong_handle': file['id'] = '125817507'
            address = 'https://attacker.invalid/archive?secret=PROTOCOL_SIGNATURE_SECRET' if self.mode == 'wrong_host' else self.download_url
            result['preSignedURL'] = address; raw = json.dumps(document).encode()
            response = Response(self.api_status, {'Content-Type': 'application/json'}, raw, chunk=3,
                                cancel=self.mode == 'cancel')
            if self.mode == 'api_huge': response.headers['Content-Length'] = str(20*1024**3)
        else:
            assert url == self.download_url and not any(k.lower() in ('authorization', 'cookie') for k in headers)
            if method != 'GET': return Response(403, {}, b'method-bound download URL')
            self.gets += 1
            assert ('If-Match' not in headers) if self.gets == 1 else (headers.get('If-Match') == '"'+'a'*32+'"')
            lo, hi = map(int, headers['Range'].removeprefix('bytes=').split('-')); length = hi-lo+1
            assert (lo, length) in self.records, 'attempt to read nonmetadata/member bytes'
            raw = self.records[(lo, length)]
            rh = {'Content-Range': f'bytes {lo}-{hi}/{probe.TARGET["bytes"]}',
                'ETag': '"'+'a'*32+'"', 'Content-Length': str(length)}
            status = 206
            if self.mode == '200': status = 200; rh['Content-Length'] = str(20*1024**3)
            elif self.mode == 'redirect': status = 307; rh['Location'] = URL
            elif self.mode == 'wrong_total': rh['Content-Range'] = f'bytes {lo}-{hi}/{probe.TARGET["bytes"]+1}'
            elif self.mode == 'wrong_range': rh['Content-Range'] = f'bytes {lo+1}-{hi}/{probe.TARGET["bytes"]}'
            elif self.mode == 'weak_etag': rh['ETag'] = 'W/'+rh['ETag']
            elif self.mode == 'changed_etag' and self.gets > 1: rh['ETag'] = '"'+'b'*32+'"'
            elif self.mode == 'encoding': rh['Content-Encoding'] = 'gzip'
            elif self.mode == 'short': raw = raw[:-1]
            elif self.mode == 'extra': raw += b'x'; rh.pop('Content-Length')
            response = Response(status, rh, raw, chunk=3)
        self.responses.append(response); return response


class DirectoryTests(unittest.TestCase):
    def request(self, root):
        out, run = root/'prepare', root/'run'
        with patch.object(probe, 'source_contract', return_value=SOURCE):
            pin = probe.prepare_request(out, run)
        return out/'request.json', pin, run

    def test_documented_cdn_and_regional_path_forms_are_not_rejected(self):
        for url in ('https://data.prod.sagebase.org/opaque?Signature=PROTOCOL_SIGNATURE_SECRET',
                    'https://s3.us-west-2.amazonaws.com/protocol/opaque?X-Amz-Signature=PROTOCOL_SIGNATURE_SECRET'):
            with self.subTest(profile=url.split('/')[2]):
                self.assertEqual(probe.object_url(url), url)

    def test_all_supported_host_profiles_through_native_execute_roundtrip(self):
        profiles = (
            ('SYNAPSE_PROD_CDN', 'https://data.prod.sagebase.org'),
            ('SYNAPSE_PROD_CDN', 'https://DATA.PROD.SAGEBASE.ORG:443'),
            ('S3_GLOBAL_PATH', 'https://s3.amazonaws.com'),
            ('S3_REGIONAL_PATH', 'https://s3.us-west-2.amazonaws.com'),
            ('S3_VIRTUAL_HOSTED', 'https://protocol.s3.amazonaws.com'),
            ('S3_VIRTUAL_HOSTED', 'https://protocol.s3.us-east-1.amazonaws.com'),
            ('S3_VIRTUAL_HOSTED', 'https://protocol.s3-us-west-2.amazonaws.com'))
        for profile, address in profiles:
            url = address+'/PROTOCOL_PATH_SECRET%2Fpart?Signature=PROTOCOL_SIGNATURE_SECRET&z=%2B&x=1&x=2'
            for zip64, status in ((False, 200), (False, 201), (True, 200), (True, 201)):
                total, records, cd = sparse(zip64)
                with self.subTest(profile=profile, address=address, zip64=zip64, status=status), \
                     tempfile.TemporaryDirectory() as tmp, patch.dict(probe.TARGET, bytes=total):
                    request, pin, run = self.request(Path(tmp))
                    transport = Transport(records, api_status=status, download_url=url)
                    native = probe.NativeTransport(); native.opener = Mock()
                    def route(req, timeout, target=transport):
                        spelling = {'authorization': 'Authorization', 'range': 'Range', 'if-match': 'If-Match'}
                        headers = {spelling.get(k.lower(), k): v for k, v in req.header_items()}
                        return target(req.get_method(), req.full_url, headers, req.data, timeout)
                    native.opener.open.side_effect = route
                    with patch.object(probe, 'source_contract', return_value=SOURCE):
                        self.assertEqual(probe.execute(request, pin, run, AUTH, transport=native, token_reader=lambda: TOKEN), 0)
                    text = (run/'report.json').read_text(); report = json.loads(text)
                    details = report['download_url_check']
                    self.assertEqual(details['host_profile'], profile)
                    self.assertTrue(details['accepted']); self.assertEqual(details['stage'], 'ACCEPTED')
                    self.assertTrue(report['safe_roundtrip']); self.assertEqual(report['origin'], 'PROTOCOL_FIXTURE')
                    self.assertEqual((run/'central-directory.bin').read_bytes(), cd)
                    self.assertEqual(len(report['members']), 2)
                    self.assertEqual(report['resources']['requests_attempted'], 5 if zip64 else 3)
                    self.assertTrue(all(call[1] == url for call in transport.calls[1:]))
                    self.assertTrue(all(r.closed for r in transport.responses))
                    self.assertEqual(native.opener.open.call_count, len(transport.calls))
                    self.assertEqual(report['encoder_forwards'], 0); self.assertEqual(report['fit_runs'], 0)
                    for secret in (TOKEN, 'PROTOCOL_SIGNATURE_SECRET', 'PROTOCOL_PATH_SECRET', address):
                        self.assertNotIn(secret, text)

    def test_url_rejections_have_secret_free_exact_failure_dimensions(self):
        cases = [
            ('https://data.prod.sagebase.org/\nPATH_SECRET', 'object_url_format', 'FORMAT'),
            ('https://[HOST_SECRET/path', 'object_url_parse', 'PARSE'),
            ('http://data.prod.sagebase.org/PATH_SECRET', 'object_url_requires_https', 'HTTPS'),
            ('https://data.prod.sagebase.org:444/PATH_SECRET', 'object_url_port', 'PORT'),
            ('https://data.prod.sagebase.org:PORT_SECRET/PATH_SECRET', 'object_url_port_syntax', 'PORT'),
            ('https://data.prod.sagebase.org:99999/PATH_SECRET', 'object_url_port_syntax', 'PORT'),
            ('https://USER_SECRET:PASS_SECRET@data.prod.sagebase.org/PATH_SECRET', 'object_url_userinfo', 'USERINFO'),
            ('https://data.prod.sagebase.org/PATH_SECRET#FRAGMENT_SECRET', 'object_url_fragment', 'FRAGMENT'),
            ('https://data.prod.sagebase.org/PATH_SECRET#', 'object_url_fragment', 'FRAGMENT'),
            ('https://data.prod.sagebase.org?Signature=PROTOCOL_SIGNATURE_SECRET', 'object_url_path', 'PATH'),
        ]
        for host in ('data.prod.sagebase.org.attacker.invalid', 'attacker.data.prod.sagebase.org',
                     'data.dev.sagebase.org', 'unknown.cloudfront.net', 's3.amazonaws.com.attacker.invalid',
                     's3.us-east-1.amazonaws.com.attacker.invalid', 's3.fake.amazonaws.com',
                     'protocol..s3.amazonaws.com', '127.0.0.1', '169.254.169.254', '[::1]',
                     'HOST_SECRET.invalid', 'data.prod.sagebase.org.'):
            cases.append(('https://'+host+'/PATH_SECRET?Signature=PROTOCOL_SIGNATURE_SECRET',
                          'unsupported_object_host', 'HOST'))
        for url, reason, stage in cases:
            document = api_document(); document['requestedFiles'][0]['preSignedURL'] = url
            raw = json.dumps(document).encode()
            response = Response(201, {'Content-Type': 'application/json'}, raw)
            native = probe.NativeTransport(); native.opener = Mock(); native.opener.open.return_value = response
            with self.subTest(reason=reason, case=cases.index((url, reason, stage))), tempfile.TemporaryDirectory() as tmp:
                request, pin, run = self.request(Path(tmp)); stdout = io.StringIO()
                with patch.object(probe, 'source_contract', return_value=SOURCE), contextlib.redirect_stdout(stdout):
                    self.assertEqual(probe.execute(request, pin, run, AUTH, transport=native, token_reader=lambda: TOKEN), 1)
                text = (run/'report.json').read_text(); report = json.loads(text); details = report['download_url_check']
                self.assertEqual(report['stop_code'], reason); self.assertEqual(details['stage'], stage)
                self.assertFalse(details['accepted']); self.assertTrue(response.closed)
                self.assertEqual(report['resources']['requests_attempted'], 1)
                self.assertEqual(report['resources']['response_body_bytes_read'], len(raw))
                self.assertFalse(report['metadata_directory_complete']); self.assertNotIn('members', report)
                self.assertFalse((run/'central-directory.bin').exists()); native.opener.open.assert_called_once()
                for secret in (TOKEN, 'HOST_SECRET', 'PATH_SECRET', 'USER_SECRET', 'PASS_SECRET',
                               'PORT_SECRET', 'FRAGMENT_SECRET', 'PROTOCOL_SIGNATURE_SECRET', url):
                    self.assertNotIn(secret, text+stdout.getvalue())
                allowed_enums = {probe.URL_POLICY['id'], 'FORMAT', 'PARSE', 'HTTPS', 'PORT', 'USERINFO',
                                 'FRAGMENT', 'PATH', 'HOST', 'UNKNOWN'}
                self.assertTrue(all(type(v) is bool or v in allowed_enums for v in details.values()))

    def test_official_created_response_through_native_transport_and_http_parser(self):
        """Parse a real HTTP/1.1 response; the opener is mocked, never connected."""
        raw = json.dumps(api_document()).encode()
        for status in (200, 201):
            wire = (f'HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\n'
                    f'Content-Length: {len(raw)}\r\n\r\n').encode()+raw
            response = http.client.HTTPResponse(Mock(makefile=Mock(return_value=io.BytesIO(wire))))
            response.begin()
            native = probe.NativeTransport(); native.opener = Mock()
            native.opener.open.return_value = response
            with self.subTest(status=status):
                client = probe.Budget(native)
                self.assertEqual(probe.locate(client, TOKEN), URL)
                self.assertEqual(client.requests, 1); self.assertEqual(client.response_bytes, len(raw))
                self.assertEqual(client.events[0]['http_status'], status)
                self.assertTrue(response.closed); native.opener.open.assert_called_once()
                request = native.opener.open.call_args.args[0]
                self.assertEqual(request.get_method(), 'POST'); self.assertEqual(request.full_url, probe.API)
                self.assertEqual(json.loads(request.data)['requestedFiles'][0]['fileHandleId'], probe.TARGET['file_handle'])

    def test_source_scale_zip64_and_ordinary_zip_transport_roundtrip(self):
        for zip64, api_status in ((False, 200), (False, 201), (True, 200), (True, 201)):
            total, records, cd = sparse(zip64)
            with self.subTest(zip64=zip64, api_status=api_status), tempfile.TemporaryDirectory() as tmp, patch.dict(probe.TARGET, bytes=total):
                root = Path(tmp); request, pin, run = self.request(root); transport = Transport(records, api_status=api_status)
                with patch.object(probe, 'source_contract', return_value=SOURCE):
                    code = probe.execute(request, pin, run, AUTH, transport=transport, token_reader=lambda: TOKEN)
                self.assertEqual(code, 0)
                report = json.loads((run/'report.json').read_text())
                self.assertEqual(report['origin'], 'PROTOCOL_FIXTURE'); self.assertEqual(report['stage'], 'COMPLETE')
                self.assertTrue(report['safe_roundtrip']); self.assertFalse(report['label_or_grid_admission'])
                self.assertEqual(len(report['members']), 2)
                self.assertEqual((run/'central-directory.bin').read_bytes(), cd)
                self.assertEqual(report['resources']['requests_attempted'], 5 if zip64 else 3)
                self.assertEqual(report['resources']['events'][0]['http_status'], api_status)
                self.assertLessEqual(report['resources']['body_bytes_charged'], probe.LIMITS['body_bytes'])
                self.assertTrue(all(r.closed for r in transport.responses))
                self.assertTrue(all(c[0] != 'HEAD' for c in transport.calls))
                text = (run/'report.json').read_text()
                self.assertNotIn('PROTOCOL_SIGNATURE_SECRET', text); self.assertNotIn(TOKEN, text)
                with patch.object(probe, 'source_contract', return_value=SOURCE), self.assertRaises(probe.ProbeRejected):
                    probe.execute(request, pin, run, AUTH, transport=transport, token_reader=self.fail)

    def test_api_other_statuses_reject_before_body_and_without_object_request(self):
        for status in (202, 204, 206, 299, 301, 307, 401, 403, 429, 500, 503):
            response = Response(status, {'Content-Type': 'application/json', 'Location': URL},
                                b'PROTOCOL_SIGNATURE_SECRET')
            native = probe.NativeTransport(); native.opener = Mock()
            native.opener.open.return_value = response
            with self.subTest(status=status):
                client = probe.Budget(native)
                with self.assertRaisesRegex(probe.ProbeRejected, 'API_HTTP_STATUS'): probe.locate(client, TOKEN)
                native.opener.open.assert_called_once(); self.assertEqual(response.reads, [])
                self.assertEqual(client.requests, 1); self.assertEqual(client.response_bytes, 0)
                self.assertTrue(response.closed)

    def test_created_response_still_rejects_bad_identity_json_access_and_headers(self):
        cases = []
        for field, bad in (('id', '125817507'), ('contentSize', probe.TARGET['bytes']+1),
                           ('contentSize', float(probe.TARGET['bytes'])), ('contentSize', True),
                           ('contentMd5', '0'*32), ('fileName', 'FIX.zip')):
            document = api_document(); document['requestedFiles'][0]['fileHandle'][field] = bad
            cases.append((field+str(type(bad)), document, {}, None, 'api_fixed_file_identity', False))
        for field, bad, reason in (('fileHandleId', '125817507', 'api_fixed_file_identity'),
                ('failureCode', 'UNAUTHORIZED', 'API_FILE_ACCESS_REJECTED'),
                ('preSignedURL', 'https://attacker.invalid/archive', 'unsupported_object_host'),
                ('preSignedURL', URL.replace('https:', 'http:'), 'object_url_requires_https')):
            document = api_document(); document['requestedFiles'][0][field] = bad
            cases.append((field+bad, document, {}, None, reason, False))
        cases.extend([
            ('empty_results', {'requestedFiles': []}, {}, None, 'one_fixed_file_result', False),
            ('multiple_results', {'requestedFiles': api_document()['requestedFiles']*2}, {}, None,
             'one_fixed_file_result', False),
            ('missing_schema', {}, {}, None, 'METADATA_PROBE_EXCEPTION', False),
            ('bad_json', None, {}, b'{', 'METADATA_PROBE_EXCEPTION', False),
            ('wrong_type', None, {'Content-Type': 'text/plain'}, b'not JSON', 'api_content_type', True),
            ('encoding', None, {'Content-Encoding': 'gzip'}, b'not JSON', 'http_content_encoding', True),
            ('huge_declared', None, {'Content-Length': '65537'}, b'x', 'api_declared_body_limit', True),
            ('huge_stream', None, {}, b'x'*65537, 'HTTP_RESPONSE_TOO_LONG', False),
            ('stream_length', None, {'Content-Length': '2'}, b'{', 'api_stream_length', False),
        ])
        for name, document, headers, raw, reason, before_read in cases:
            if raw is None: raw = json.dumps(document).encode()
            response = Response(201, {'Content-Type': 'application/json', **headers}, raw, chunk=3)
            native = probe.NativeTransport(); native.opener = Mock()
            native.opener.open.return_value = response
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                request, pin, run = self.request(Path(tmp))
                with patch.object(probe, 'source_contract', return_value=SOURCE):
                    self.assertEqual(probe.execute(request, pin, run, AUTH, transport=native, token_reader=lambda: TOKEN), 1)
                report_text = (run/'report.json').read_text(); report = json.loads(report_text)
                self.assertEqual(report['stop_code'], reason); self.assertEqual(report['failure_stage'], 'FIXED_FILE_METADATA')
                self.assertEqual(report['origin'], 'PROTOCOL_FIXTURE')
                self.assertEqual(report['resources']['requests_attempted'], 1)
                self.assertEqual(report['resources']['events'][0]['http_status'], 201)
                self.assertEqual(report['resources']['response_body_bytes_read'], 0 if before_read else len(raw))
                self.assertFalse(report['metadata_directory_complete']); self.assertNotIn('members', report)
                self.assertFalse((run/'central-directory.bin').exists()); self.assertTrue(response.closed)
                self.assertEqual(report['encoder_forwards'], 0); self.assertEqual(report['fit_runs'], 0)
                native.opener.open.assert_called_once()
                self.assertNotIn(TOKEN, report_text); self.assertNotIn('PROTOCOL_SIGNATURE_SECRET', report_text)
                if before_read: self.assertEqual(response.reads, [])

    def test_status_identity_and_stream_negatives_use_actual_reader_and_close(self):
        _, records, _ = sparse()
        for mode in ('200', 'redirect', 'wrong_handle', 'wrong_host', 'wrong_total', 'wrong_range',
                     'weak_etag', 'changed_etag', 'encoding', 'short', 'extra', 'transport_error', 'cancel', 'api_huge'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                request, pin, run = self.request(Path(tmp)); transport = Transport(records, mode)
                with patch.object(probe, 'source_contract', return_value=SOURCE):
                    self.assertEqual(probe.execute(request, pin, run, AUTH, transport=transport, token_reader=lambda: TOKEN), 1)
                report = json.loads((run/'report.json').read_text()); text = (run/'report.json').read_text()
                self.assertNotIn('members', report); self.assertFalse((run/'central-directory.bin').exists())
                self.assertNotIn('PROTOCOL_SIGNATURE_SECRET', text); self.assertNotIn(TOKEN, text)
                self.assertTrue(all(r.closed for r in transport.responses))
                self.assertEqual(report['encoder_forwards'], 0); self.assertEqual(report['fit_runs'], 0)
                if mode in ('200', 'redirect', 'wrong_total', 'wrong_range', 'weak_etag', 'encoding', 'api_huge'):
                    self.assertEqual(transport.responses[-1].reads, [])
                if mode == 'cancel': self.assertEqual(report['status'], 'STOP_CANCELLED')

    def test_fixed_request_guards_precede_credentials_and_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); path, pin, run = self.request(root); original = json.loads(path.read_text())
            for mode in ('pin', 'implementation', 'target', 'source', 'budget', 'authorization', 'url_policy', 'url_policy_missing'):
                doc = copy.deepcopy(original)
                if mode == 'implementation': doc['implementation'][probe.IMPL[0]] = 'f'*64
                elif mode == 'target': doc['target']['entity'] = 'syn51718026'
                elif mode == 'source': doc['source']['index_sha256'] = 'f'*64
                elif mode == 'budget': doc['limits']['body_bytes'] += 1
                elif mode == 'url_policy': doc['download_url_policy']['exact_cdn_host'] = 'attacker.invalid'
                elif mode == 'url_policy_missing': del doc['download_url_policy']
                changed = root/(mode+'.json'); raw = json.dumps(doc).encode(); changed.write_bytes(raw)
                expected = 'f'*64 if mode == 'pin' else probe.sha(raw)
                reader = Mock(); transport = Mock()
                with self.subTest(mode=mode), patch.object(probe, 'source_contract', return_value=SOURCE), self.assertRaises(probe.ProbeRejected):
                    probe.execute(changed, expected, run, None if mode == 'authorization' else AUTH,
                                  token_reader=reader, transport=transport)
                reader.assert_not_called(); transport.assert_not_called(); self.assertFalse(run.exists())

    def test_default_and_prepare_cli_have_zero_network_and_credentials(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(probe, 'source_contract', return_value=SOURCE), \
             patch.object(probe, 'read_token') as token, patch.object(probe, 'NativeTransport') as transport:
            root = Path(tmp)
            with patch.object(sys, 'argv', ['probe', '--output', str(root/'unused')]), \
                 contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit): probe.main()
            with patch.object(sys, 'argv', ['probe', '--prepare-request', '--output', str(root/'prepared'), '--run-output', str(root/'run')]):
                self.assertEqual(probe.main(), 0)
            token.assert_not_called(); transport.assert_not_called()
            r = json.loads((root/'prepared/request.json').read_text())
            self.assertEqual(r['credential_reads'], 0); self.assertEqual(r['network_requests'], 0)

    def test_budget_request_count_bytes_and_deadline_are_before_next_io(self):
        calls = []
        def transport(*args): calls.append(args); return Response(200, {}, b'')
        client = probe.Budget(transport)
        for _ in range(6): client.call('GET', URL, {}).close()
        with self.assertRaisesRegex(probe.ProbeRejected, 'REQUEST_BUDGET'): client.call('GET', URL, {})
        self.assertEqual(len(calls), 6)
        client = probe.Budget(transport); client.response_bytes = probe.LIMITS['body_bytes']-2
        before = len(calls)
        with self.assertRaisesRegex(probe.ProbeRejected, 'BODY_BUDGET'): probe.range_bytes(client, URL, None, 0, 22)
        self.assertEqual(len(calls), before)
        now = [0.]; response = Response(200, {}, b'')
        def slow(*args): now[0] = 121.; return response
        client = probe.Budget(slow, clock=lambda: now[0])
        with self.assertRaisesRegex(probe.ProbeRejected, 'TIMEOUT'): client.call('GET', URL, {})
        self.assertTrue(response.closed)
        stream = Response(200, {}, b'0123456789', chunk=2)
        client = probe.Budget(lambda *args: stream)
        stream = client.call('GET', URL, {})
        with self.assertRaisesRegex(probe.ProbeRejected, 'TOO_LONG'): client.read(stream, 7)
        self.assertEqual(client.response_bytes, 8)

    def test_real_signal_deadline_restores_process_handler(self):
        old = signal.getsignal(signal.SIGALRM)
        with self.assertRaisesRegex(probe.ProbeRejected, 'TIMEOUT'), probe.deadline(.01):
            signal.pause()
        self.assertEqual(signal.getsignal(signal.SIGALRM), old)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0., 0.))

    def test_eocd_zip64_layout_count_and_range_failures(self):
        total, records, _ = sparse()
        def fetch(lo, length): return records[(lo, length)]
        self.assertTrue(probe.directory_location(fetch, total)['zip64'])
        for mode in ('signature', 'comment', 'multidisk', 'locator', 'record', 'count', 'offset', 'extended'):
            bad = dict(records); end = total-22; loc = end-20; z_at = end-20-56
            if mode in ('signature', 'comment', 'multidisk'):
                values = list(struct.unpack('<4s4H2LH', bad[(end, 22)]))
                if mode == 'signature': values[0] = b'NOPE'
                elif mode == 'comment': values[-1] = 1
                else: values[1] = 1
                bad[(end, 22)] = struct.pack('<4s4H2LH', *values)
            elif mode == 'locator': bad[(loc, 20)] = struct.pack('<4sLQL', b'PK\x06\x07', 0, z_at+1, 1)
            else:
                values = list(struct.unpack('<4sQ2H2L4Q', bad[(z_at, 56)]))
                if mode == 'record': values[0] = b'NOPE'
                elif mode == 'count': values[7] = 1000000
                elif mode == 'offset': values[-1] += 1
                else: values[1] = 45
                bad[(z_at, 56)] = struct.pack('<4sQ2H2L4Q', *values)
            with self.subTest(mode=mode), self.assertRaises((probe.ProbeRejected, KeyError)):
                probe.directory_location(lambda lo, length, data=bad: data[(lo, length)], total)

    def test_directory_paths_extras_symlinks_offsets_and_counts(self):
        cases = {
            'absolute': entry('/root/a'), 'up': entry('../a'), 'backslash': entry('a\\b'),
            'duplicate': entry('a')+entry('A', 100), 'file_parent': entry('a')+entry('a/b', 100),
            'symlink': entry('a', mode=stat.S_IFLNK), 'encrypted': entry('a', flags=1),
            'directory_as_file': entry('a.nii.gz', mode=stat.S_IFDIR),
            'extra': entry('a', extra=b'\x01'), 'offset': entry('a', local=5000),
            'missing_zip64': entry('a', local=5*1024**3)[:-1], 'truncated': b'PK',
            'count': entry('a'), 'trailing': entry('a')+b'extra'}
        for mode, data in cases.items():
            count = 2 if mode in ('duplicate', 'file_parent', 'count') else 1
            with self.subTest(mode=mode), self.assertRaises((probe.ProbeRejected, UnicodeError)):
                probe.parse_directory(data, count, 2048)

    def test_no_whole_file_fallback_and_no_api_credentials_to_object(self):
        _, records, _ = sparse(); transport = Transport(records, '200'); state = {'origin': 'PROTOCOL_FIXTURE'}
        client = probe.Budget(transport)
        with self.assertRaisesRegex(probe.ProbeRejected, 'requires_206'): probe.probe(client, TOKEN, state)
        self.assertEqual(len(transport.calls), 2); self.assertEqual(transport.responses[-1].reads, [])
        self.assertEqual(transport.calls[1][2]['Range'], f'bytes={probe.TARGET["bytes"]-22}-{probe.TARGET["bytes"]-1}')
        self.assertNotIn('Authorization', transport.calls[1][2])

    def test_minimum_local_overlap_stored_mismatch_and_zip64_entry_version(self):
        def change(data, **values):
            fields = list(struct.unpack('<4s6H3L5H2L', data[:46]))
            for key, value in values.items(): fields[int(key)] = value
            return struct.pack('<4s6H3L5H2L', *fields)+data[46:]
        overlap = change(entry('PROTOCOL/a.nii.gz', 0), **{'8': 1000, '9': 1000})
        overlap += change(entry('PROTOCOL/b.nii.gz', 10), **{'8': 1000, '9': 1000})
        stored = change(entry('PROTOCOL/stored.nii.gz'), **{'4': 0, '8': 50, '9': 100})
        old_version = change(entry('PROTOCOL/zip64.nii.gz', 5*1024**3), **{'2': 20})
        # Bring the ZIP64 local offset back into a small known range without
        # changing its sentinel/extra field, reproducing the precise bad claim.
        old_version = old_version[:-8]+struct.pack('<Q', 100)
        for name, data, count, reason in (('overlap', overlap, 2, 'overlapping'),
                ('stored', stored, 1, 'stored_member_size'), ('zip64_version', old_version, 1, 'zip64_entry_version')):
            with self.subTest(name=name), self.assertRaisesRegex(probe.ProbeRejected, reason):
                probe.parse_directory(data, count, 5000)

    def test_native_transport_refuses_redirect_without_read_or_follow(self):
        error_body = Response(307, {}, b'PROTOCOL_SIGNATURE_SECRET')
        error = urllib.error.HTTPError(URL, 307, 'redirect', {'Location': URL}, error_body)
        native = probe.NativeTransport(); native.opener = Mock()
        native.opener.open.side_effect = error
        client = probe.Budget(native)
        with self.assertRaisesRegex(probe.ProbeRejected, 'API_HTTP_STATUS'): probe.locate(client, TOKEN)
        self.assertEqual(native.opener.open.call_count, 1); self.assertEqual(error_body.reads, [])
        self.assertTrue(error_body.closed)

    def test_source_index_bad_pin_stops_before_any_network_or_token(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(probe, 'SOURCE', Path(tmp)), \
             patch.object(probe, 'read_token') as token, patch.object(probe, 'NativeTransport') as transport:
            (Path(tmp)/'evidence-index-v2.json').write_text('{"files":{}}')
            with self.assertRaisesRegex(probe.ProbeRejected, 'snapshot_digest'): probe.source_contract()
            token.assert_not_called(); transport.assert_not_called()

    def test_saved_directory_damage_remains_failed_and_never_publishes_manifest(self):
        _, records, _ = sparse()
        with tempfile.TemporaryDirectory() as tmp:
            request, pin, run = self.request(Path(tmp)); transport = Transport(records)
            original = probe.snapshot
            def corrupt(path, expected, limit):
                if path.name == 'central-directory.bin':
                    with path.open('ab') as stream: stream.write(b'PROTOCOL_CORRUPTION')
                return original(path, expected, limit)
            with patch.object(probe, 'source_contract', return_value=SOURCE), patch.object(probe, 'snapshot', side_effect=corrupt):
                self.assertEqual(probe.execute(request, pin, run, AUTH, transport=transport, token_reader=lambda: TOKEN), 1)
            report = json.loads((run/'report.json').read_text())
            self.assertEqual(report['failure_stage'], 'DIRECTORY_SAVE_RELOAD')
            self.assertEqual(report['status'], 'NOT_READY'); self.assertNotIn('members', report)
            self.assertFalse(report['metadata_directory_complete'])

    def test_zip64_entry_sizes_and_extra_fields_are_actually_decoded(self):
        data = entry('PROTOCOL/z.nii.gz')
        values = list(struct.unpack('<4s6H3L5H2L', data[:46]))
        name = data[46:]; payload = struct.pack('<HHQQQ', 1, 24, 100, 50, 5*1024**3)
        values[2] = 45; values[8] = values[9] = values[16] = 0xffffffff; values[11] = len(payload)
        encoded = struct.pack('<4s6H3L5H2L', *values)+name+payload
        r = probe.parse_directory(encoded, 1, probe.TARGET['bytes']-1000)[0]
        self.assertEqual((r['uncompressed_bytes'], r['compressed_bytes'], r['local_header_offset']), (100, 50, 5*1024**3))
        for broken in (encoded[:-1], encoded+payload):
            with self.assertRaises(probe.ProbeRejected): probe.parse_directory(broken, 1, probe.TARGET['bytes']-1000)

    def test_main_report_write_failure_keeps_after_attempt_counters_and_reservation(self):
        """Protocol fault injection through actual CLI, not a mocked execute."""
        _, records, _ = sparse()
        with tempfile.TemporaryDirectory() as tmp:
            request, pin, run = self.request(Path(tmp)); transport = Transport(records)
            original = probe.write_json
            def publish(path, value):
                if path.name == 'report.json': raise OSError('PROTOCOL_PUBLICATION_FAILURE')
                return original(path, value)
            stdout = io.StringIO()
            argv = ['probe', '--execute-directory-only', '--request', str(request),
                    '--request-sha256', pin, '--authorization-reference', AUTH, '--output', str(run)]
            with patch.object(probe, 'source_contract', return_value=SOURCE), \
                 patch.object(probe, 'NativeTransport', return_value=transport), \
                 patch.object(probe, 'read_token', return_value=TOKEN), \
                 patch.object(probe, 'write_json', side_effect=publish), \
                 patch.object(sys, 'argv', argv), contextlib.redirect_stdout(stdout):
                self.assertEqual(probe.main(), 1)
            receipt = json.loads(stdout.getvalue())
            self.assertEqual(receipt['status'], 'STOP_AFTER_ATTEMPT_PUBLICATION_UNKNOWN')
            self.assertEqual(receipt['resources']['requests_attempted'], 5)
            self.assertTrue(receipt['download_url_check']['accepted'])
            self.assertEqual(receipt['download_url_check']['host_profile'], 'S3_GLOBAL_PATH')
            self.assertGreater(receipt['resources']['response_body_bytes_read'], 0)
            self.assertTrue(receipt['attempt_reserved']); self.assertFalse(receipt['automatic_retry'])
            self.assertTrue((run/'attempt-reservation.json').is_file())
            self.assertTrue((run/'central-directory.bin').is_file()); self.assertFalse((run/'report.json').exists())
            self.assertNotIn('REFUSED_BEFORE', stdout.getvalue())
            self.assertNotIn(TOKEN, stdout.getvalue()); self.assertNotIn('PROTOCOL_SIGNATURE_SECRET', stdout.getvalue())
            self.assertEqual(len(transport.calls), 5)

    def test_native_transport_preserves_real_timeout_instead_of_connection_error(self):
        native = probe.NativeTransport(); native.opener = Mock()
        native.opener.open.side_effect = lambda *args, **kwargs: signal.pause()
        old = signal.getsignal(signal.SIGALRM)
        with self.assertRaisesRegex(probe.ProbeRejected, 'STOP_TIMEOUT'), probe.deadline(.01):
            native('GET', URL, {}, None, 1)
        self.assertEqual(signal.getsignal(signal.SIGALRM), old)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0., 0.))

    def test_publication_uses_remaining_deadline_after_completed_fake_attempt(self):
        _, records, _ = sparse()
        with tempfile.TemporaryDirectory() as tmp:
            request, pin, run = self.request(Path(tmp)); transport = Transport(records)
            original = probe.write_json; stdout = io.StringIO()
            def slow_publication(path, value):
                if path.name == 'report.json': signal.pause()
                return original(path, value)
            # Bound only the real report publication to a tiny remaining
            # duration; preceding HTTP/parse is the actual fake protocol loop.
            original_remaining = probe.Budget.remaining
            def remaining(client):
                if (run/'central-directory.bin').is_file(): return .01
                return original_remaining(client)
            with patch.object(probe, 'source_contract', return_value=SOURCE), \
                 patch.object(probe, 'write_json', side_effect=slow_publication), \
                 patch.object(probe.Budget, 'remaining', remaining), contextlib.redirect_stdout(stdout):
                self.assertEqual(probe.execute(request, pin, run, AUTH, transport=transport, token_reader=lambda: TOKEN), 1)
            receipt = json.loads(stdout.getvalue())
            self.assertEqual(receipt['status'], 'STOP_AFTER_ATTEMPT_PUBLICATION_UNKNOWN')
            self.assertEqual(receipt['error_type'], 'ProbeRejected')
            self.assertEqual(receipt['resources']['requests_attempted'], 5)
            self.assertFalse((run/'report.json').exists())


if __name__ == '__main__': unittest.main()
