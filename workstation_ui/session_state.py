"""Qt-free validation of schema-1 recent-session hints."""

import json
import os

from constants import AXIAL, CORONAL, SAGITTAL

_MAX_RECENT_SESSION_BYTES = 64 * 1024


def _parse_recent_session_hint(raw):
    """解析并校验 QSettings 中的 recent_session JSON 提示（纯函数，无 Qt）。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('No recent session hint is stored')
    encoded = raw.encode('utf-8')
    if len(encoded) > _MAX_RECENT_SESSION_BYTES:
        raise ValueError('Recent session hint exceeds the 64 KiB limit')

    def pairs_hook(pairs):
        keys = [key for key, _ in pairs]
        if len(keys) != len(set(keys)):
            raise ValueError('Duplicate JSON keys in recent session hint')
        return dict(pairs)

    def bad_const(token):
        raise ValueError(f'Non-finite JSON constant in recent session hint: {token}')

    data = json.loads(raw, object_pairs_hook=pairs_hook, parse_constant=bad_const)
    if not isinstance(data, dict) or type(data.get('schema')) is not int or data.get('schema') != 1:
        raise ValueError('Unsupported recent session schema')
    project_path = data.get('project_path')
    if (not isinstance(project_path, str) or not os.path.isabs(project_path)
            or not project_path.endswith('.miwproj')):
        raise ValueError('Recent session project_path must be an absolute .miwproj path')
    study_uid = data.get('study_uid')
    document_id = data.get('document_id')
    if not isinstance(study_uid, str) or not study_uid or not isinstance(document_id, str) or not document_id:
        raise ValueError('Recent session study_uid and document_id are required')
    saved_revision = data.get('saved_revision')
    if type(saved_revision) is not int or saved_revision < 0:
        raise ValueError('Recent session saved_revision must be a non-negative integer')
    saved_at = data.get('saved_at', '')
    if not isinstance(saved_at, str):
        raise ValueError('Recent session saved_at must be a string')
    source_dirs = data.get('source_dirs', [])
    if (not isinstance(source_dirs, list) or len(source_dirs) > 64
            or not all(isinstance(item, str) and os.path.isabs(item) for item in source_dirs)):
        raise ValueError('Recent session source_dirs must be a bounded list of absolute paths')
    dedup_dirs = []
    for item in source_dirs:
        norm = os.path.abspath(item)
        if norm not in dedup_dirs:
            dedup_dirs.append(norm)
    active_series_uid = data.get('active_series_uid')
    if active_series_uid is not None and (not isinstance(active_series_uid, str) or not active_series_uid):
        raise ValueError('Recent session active_series_uid must be a non-empty string or null')
    raw_states = data.get('series_states', {})
    if not isinstance(raw_states, dict) or len(raw_states) > 256:
        raise ValueError('Recent session series_states must be a bounded object')
    series_states = {}
    for sid, state in raw_states.items():
        if not isinstance(sid, str) or not sid or not isinstance(state, dict):
            raise ValueError('Invalid series_states entry in recent session hint')
        cursor = state.get('cursor')
        if cursor is not None:
            if (not isinstance(cursor, list) or len(cursor) != 3
                    or not all(type(c) is int and c >= 0 for c in cursor)):
                raise ValueError('Recent session cursor must be 3 non-negative integers')
        layer_id = state.get('active_layer_id')
        if layer_id is not None and (not isinstance(layer_id, str) or not layer_id):
            raise ValueError('Recent session active_layer_id must be a non-empty string')
        series_states[sid] = {'cursor': cursor, 'active_layer_id': layer_id}
    layout = data.get('layout', 0)
    if type(layout) is not int or layout not in (0, 1, 2):
        layout = 0
    mpr = data.get('mpr', False)
    if not isinstance(mpr, bool):
        mpr = False
    raw_planes = data.get('view_planes', {})
    view_planes = {}
    if isinstance(raw_planes, dict):
        for k, v in raw_planes.items():
            if k in ('1', '2', '3', '4') and type(v) is int and v in (AXIAL, CORONAL, SAGITTAL):
                view_planes[int(k)] = v
    return {
        'schema': 1,
        'project_path': os.path.abspath(project_path),
        'study_uid': study_uid,
        'document_id': document_id,
        'saved_revision': saved_revision,
        'saved_at': saved_at,
        'source_dirs': dedup_dirs,
        'active_series_uid': active_series_uid,
        'series_states': series_states,
        'layout': layout,
        'mpr': mpr,
        'view_planes': view_planes,
    }
