"""Bounded JSON normalization and request-only, versioned fingerprints."""
import hashlib
import json
import re
from urllib.parse import urlsplit
from uuid import UUID

from forge.lifecycle.errors import InvalidDeploymentRequest


SENSITIVE = re.compile(r"password|passwd|secret(?!_ref$)|token|authorization|private.?key|credential(?!_ref$)", re.I)


def json_copy(value, limit=65536):
    """Accept only bounded JSON primitives; never stringify arbitrary objects."""
    def normalize(item, depth=0):
        if depth > 12:
            raise InvalidDeploymentRequest()
        if item is None or type(item) in (bool, int):
            return item
        if type(item) is str:
            if len(item) > 8192 or '\x00' in item:
                raise InvalidDeploymentRequest()
            if '-----BEGIN ' in item or re.search(r'\b(?:ghp_|github_pat_|AKIA|ASIA)[A-Za-z0-9_]{16,}', item):
                raise InvalidDeploymentRequest()
            if '://' in item:
                safe_url(item)
            return item
        if type(item) in (dict,) or hasattr(item, 'items'):
            result = {}
            for key, child in item.items():
                if type(key) is not str or len(key) > 128 or SENSITIVE.search(key):
                    raise InvalidDeploymentRequest()
                result[key] = normalize(child, depth + 1)
            return result
        if type(item) in (list, tuple):
            return [normalize(child, depth + 1) for child in item]
        raise InvalidDeploymentRequest()
    result = normalize(value)
    if len(encode(result).encode('utf-8')) > limit:
        raise InvalidDeploymentRequest()
    return result


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def safe_url(value):
    try:
        url = urlsplit(value)
        if url.username or url.password or url.query or url.fragment or not url.hostname:
            raise InvalidDeploymentRequest()
        if url.scheme not in ('https', 'ssh'):
            raise InvalidDeploymentRequest()
    except (ValueError, TypeError):
        raise InvalidDeploymentRequest() from None
    return value


def text_value(value, limit=255, optional=False):
    if optional and value is None:
        return None
    if type(value) is not str or not value.strip() or len(value) > limit or '\x00' in value:
        raise InvalidDeploymentRequest()
    json_copy(value)
    return value


def canonical_request(request):
    for value in (request.project_id, request.environment_id):
        if not isinstance(value, UUID):
            raise InvalidDeploymentRequest()
    for value in (request.release_id, request.rollback_of, request.rollback_target):
        if value is not None and not isinstance(value, UUID):
            raise InvalidDeploymentRequest()
    text_value(request.idempotency_key, 128, optional=True)
    text_value(request.source_ref, optional=True)
    text_value(request.requested_by, 128, optional=True)
    if request.operation not in ('deploy', 'rollback'):
        raise InvalidDeploymentRequest()
    if request.operation == 'deploy' and (request.rollback_of or request.rollback_target):
        raise InvalidDeploymentRequest()
    if request.operation == 'rollback' and (not request.rollback_of or not request.rollback_target or request.source_ref):
        raise InvalidDeploymentRequest()
    if request.source_ref is not None and request.release_id is not None:
        raise InvalidDeploymentRequest()
    runtime = json_copy(request.runtime_config, 8192)
    if request.operation == 'rollback' and runtime:
        raise InvalidDeploymentRequest()
    if not isinstance(runtime, dict) or set(runtime) - {'port', 'replicas'}:
        raise InvalidDeploymentRequest()
    for key, value in runtime.items():
        if type(value) is not int or (key == 'port' and not 1 <= value <= 65535) or (key == 'replicas' and value != 1):
            raise InvalidDeploymentRequest()
    # Omitted source ref remains null: mutable project defaults are NOT hashed.
    payload = dict(fingerprint_version=1, project_id=str(request.project_id),
                   environment_id=str(request.environment_id), operation=request.operation,
                   source_ref=request.source_ref, runtime_config=runtime,
                   release_id=str(request.release_id) if request.release_id else None,
                   rollback_of=str(request.rollback_of) if request.rollback_of else None,
                   rollback_target=str(request.rollback_target) if request.rollback_target else None)
    return payload


def fingerprint(payload):
    return hashlib.sha256(encode(payload).encode('utf-8')).hexdigest()
