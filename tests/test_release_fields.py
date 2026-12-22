import pytest

from cadmcp.changeset import ChangeSession
from cadmcp.errors import CadError


@pytest.mark.parametrize("value", ["false", 1, ["passed"], {}])
def test_commit_requires_a_real_pass(svc, value):
    session = ChangeSession.begin(svc.policy, "Archive", svc._target().id)
    gates = dict.fromkeys(svc.policy.commit_requires, True)
    gates["regen_ok"] = value
    with pytest.raises(CadError, match="commit gates"):
        session.commit("A", gates, {})
    assert not session.committed


@pytest.mark.parametrize("key", ["project", "revision", "gates", "history", "base_revision", "source_hashes"])
def test_report_cannot_replace_session_fields(svc, key):
    session = ChangeSession.begin(svc.policy, "Archive", svc._target().id)
    with pytest.raises(CadError, match="reserved release fields"):
        session.commit("A", dict.fromkeys(svc.policy.commit_requires, True), {key: {}})
    assert not session.committed
