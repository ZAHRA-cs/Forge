from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from forge.lifecycle.errors import CommitOutcomeUnknown, InvalidTransition, PersistenceUnavailable
from forge.lifecycle.service import DeploymentLifecycleService


@pytest.mark.parametrize('at_commit', [False, True])
def test_connection_loss_during_commit_is_not_reported_as_rollback(at_commit):
    session = MagicMock()
    session.__enter__.return_value = session
    factory = MagicMock(return_value=session)
    error = DBAPIError('SYNTHETIC SQL', {}, Exception('SYNTHETIC sensitive data'), connection_invalidated=True)
    if at_commit:
        session.commit.side_effect = error
    else:
        session.execute.side_effect = error
    service = DeploymentLifecycleService(factory)
    expected = CommitOutcomeUnknown if at_commit else PersistenceUnavailable
    with pytest.raises(expected) as caught:
        service._run(lambda _: 'not returned')
    assert 'SYNTHETIC' not in str(caught.value)
    session.rollback.assert_called_once()
    session.__exit__.assert_called_once()


def test_domain_failure_rolls_back_without_commit():
    session = MagicMock()
    session.__enter__.return_value = session
    service = DeploymentLifecycleService(MagicMock(return_value=session))
    def fail(_):
        raise InvalidTransition()
    with pytest.raises(InvalidTransition):
        service._run(fail)
    session.rollback.assert_called_once()
    session.commit.assert_not_called()


@pytest.mark.parametrize('error', [RuntimeError('SYNTHETIC commit callback'), SQLAlchemyError('SYNTHETIC commit callback')])
def test_commit_callback_failure_is_also_unknown_and_rollback_failure_does_not_mask_it(error):
    session = MagicMock()
    session.__enter__.return_value = session
    session.commit.side_effect = error
    session.rollback.side_effect = SQLAlchemyError('SYNTHETIC rollback failure')
    service = DeploymentLifecycleService(MagicMock(return_value=session))
    with pytest.raises(CommitOutcomeUnknown) as caught:
        service._run(lambda _: 'not returned')
    assert 'SYNTHETIC' not in str(caught.value)
    session.__exit__.assert_called_once()


def test_admission_rejects_untyped_public_payload_before_opening_a_session():
    factory = MagicMock()
    service = DeploymentLifecycleService(factory)
    from forge.lifecycle.errors import InvalidDeploymentRequest
    with pytest.raises(InvalidDeploymentRequest):
        service.admit({'healthy': True})
    factory.assert_not_called()
