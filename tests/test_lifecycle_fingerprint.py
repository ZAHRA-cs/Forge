from dataclasses import replace
from uuid import uuid4

import pytest

from forge.lifecycle.errors import InvalidDeploymentRequest
from forge.lifecycle.fingerprint import canonical_request, fingerprint, json_copy
from forge.lifecycle.types import DeploymentRequest


def request(**kwargs):
    return DeploymentRequest(uuid4(), uuid4(), **kwargs)


def test_fingerprint_uses_request_not_actor_or_key():
    first = request(idempotency_key='one', requested_by='actor-one', runtime_config={'port': 5000, 'replicas': 1})
    second = replace(first, idempotency_key='two', requested_by='actor-two', runtime_config={'replicas': 1, 'port': 5000})
    assert fingerprint(canonical_request(first)) == fingerprint(canonical_request(second))
    assert fingerprint(canonical_request(first)) != fingerprint(canonical_request(replace(first, source_ref='main')))


def test_copy_is_detached_and_bounded():
    value = {'nested': ['value']}
    copied = json_copy(value)
    value['nested'].append('later')
    assert copied == {'nested': ['value']}
    with pytest.raises(InvalidDeploymentRequest):
        json_copy({'large': 'x' * 100}, limit=20)


@pytest.mark.parametrize('value', [
    {'password': 'synthetic'}, {'access_token': 'synthetic'},
    {'url': 'https://user:synthetic@example.invalid/repo'},
    {'url': 'https://example.invalid/repo?signature=synthetic'},
    {'pem': '-----BEGIN PRIVATE KEY-----synthetic'},
    {'value': float('nan')}, {'value': object()}, {'value': '\x00'},
])
def test_sensitive_or_non_json_data_is_rejected(value):
    with pytest.raises(InvalidDeploymentRequest):
        json_copy(value)


@pytest.mark.parametrize('kwargs', [
    {'idempotency_key': ''}, {'runtime_config': {'privileged': True}},
    {'runtime_config': {'replicas': 2}}, {'runtime_config': {'port': True}},
    {'operation': 'destroy'}, {'operation': 'rollback'},
    {'source_ref': 'main', 'release_id': uuid4()},
])
def test_request_whitelist(kwargs):
    with pytest.raises(InvalidDeploymentRequest):
        canonical_request(request(**kwargs))


def test_rollback_runtime_overrides_are_rejected_not_silently_ignored():
    value = request(operation='rollback', rollback_of=uuid4(), rollback_target=uuid4(), runtime_config={'port': 8000})
    with pytest.raises(InvalidDeploymentRequest):
        canonical_request(value)
