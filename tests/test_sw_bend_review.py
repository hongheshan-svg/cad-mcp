import copy
import json
import math
from types import SimpleNamespace as Obj

import pytest

pytest.importorskip("OCP")

from cadmcp.adapters.solidworks.bend_review import prepare_bend_review, verify_bend_review
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.adapters.solidworks.review_run import compile_stages
from cadmcp.bend_guide import trial_bend_guide
from test_bend_guide import scene


def test_write_does_not_contaminate_json_or_leave_log_levels_changed(capfd):
    from OCP.Message import Message
    from cadmcp.learn.step_pair import _write_step

    def levels():
        return [p.GetTraceLevel() for p in Message.DefaultMessenger_s().Printers()]
    original = levels()
    assert _write_step(scene()[0]).startswith(b"ISO-10303-21")
    assert "Statistics on Transfer" not in capfd.readouterr().out
    assert levels() == original
