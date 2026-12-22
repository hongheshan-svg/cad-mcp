"""Exercise the real OpenDoc6 and cold-close path against an offline host double."""
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.adapters.solidworks.executor import SwExecutor
from cadmcp.errors import CadError


def _host(tmp_path):
    root, leaf = tmp_path/"Clamp.SLDASM", tmp_path/"Pin.SLDPRT"
    root.write_bytes(b"fixture")
    leaf.write_bytes(b"pin")
    pin = NS(GetPathName=lambda: str(leaf), GetTitle=lambda: leaf.name, GetSaveFlag=lambda: False,
             GetConfigurationNames=lambda: ["Short", "Long"], ConfigurationManager=NS(ActiveConfiguration=NS(Name="Long")))
    data = [0., 1., 0., -1., 0., 0., 0., 0., 1., .03, -.005, .025, 1., 0., 0., 0.]

    def member(i, state):
        def loaded():
            assert state in (2, 3), "must not try to resolve lightweight or suppressed references"
            return pin

        return NS(Name2=f"Pin-{i}", GetPathName=lambda: str(leaf), ReferencedConfiguration="Short",
                  GetSuppression2=lambda: state, GetModelDoc2=loaded, Transform2=NS(ArrayData=list(data)),
                  IsSuppressed=lambda: state in (0, 1, 4))

    parts = [member(1, 2), member(2, 3), member(3, 1), member(4, 4), member(5, 0)]
    parts[-1].Transform2 = None
    active = NS(Name="Default")
    state = NS(pid=123, fallback=False, opened=[], closed=[], live=[], passes=0, root=root, leaf=leaf, pin=pin,
               parts=parts, directory="old", active=active)

    def components(top):
        assert top is True
        state.passes += 1
        return list(reversed(parts)) if state.passes % 2 else parts

    state.model = NS(GetPathName=lambda: str(root), GetTitle=lambda: root.name, GetSaveFlag=lambda: False,
                     GetConfigurationNames=lambda: ["Default", "Service"], ConfigurationManager=NS(ActiveConfiguration=active),
                     GetComponents=components)

    def load(path, kind, options, configuration, *args):
        assert not state.live
        state.opened.append((path, kind, options, configuration))
        doc = state.model if path == str(root) else pin
        if configuration and not state.fallback:
            doc.ConfigurationManager.ActiveConfiguration.Name = configuration
        state.live.append(doc)
        return doc, 0, 0

    def close(title):
        assert title == state.live.pop().GetTitle()
        state.closed.append(title)

    sw = NS(_app=NS(GetProcessID=lambda: state.pid), OpenDoc6=load, CloseDoc=close,
            GetDocumentCount=lambda: len(state.live), GetDocuments=lambda: list(state.live),
            GetOpenDocumentByName=lambda path: next((d for d in state.live if d.GetPathName() == path), None),
            GetCurrentWorkingDirectory=lambda: state.directory,
            SetCurrentWorkingDirectory=lambda value: setattr(state, "directory", value) or True)
    ex = object.__new__(SwExecutor)
    ex.c = NS(swDocPART=1, swDocASSEMBLY=2, swDocDRAWING=3, swOpenDocOptions_ReadOnly=2,
              swOpenDocOptions_Silent=1, swOpenDocOptions_OverrideDefaultLoadLightweight=64)
    ex.sw, ex._qi = sw, lambda obj, interface: obj
    adapter = object.__new__(SolidWorksAdapter)
    adapter.sw = sw
    adapter._executor = lambda: ex
    adapter._memory_budget = None
    state.adapter = adapter
    return state


@pytest.mark.parametrize("requested", ["Service", None])
@pytest.mark.parametrize("pinned", [True, False])
def test_read_saved_top_level_without_resolving_or_showing_configuration(tmp_path, requested, pinned):
    s = _host(tmp_path)
    if pinned:
        s.adapter._project_pid = s.pid
    observed = s.adapter.read_saved_configuration(s.root, {s.leaf}, configuration=requested)
    assert observed["configuration"] == (requested or "Default")
    assert observed["configurations"] == ["Default", "Service"]
    assert s.opened == [(str(s.root), 2, 3, requested or "")]
    assert s.closed == [s.root.name] and not s.live and s.directory == "old"
    assert s.adapter._project_pid == (s.pid if pinned else None)
    assert s.passes == 2
    rows = observed["occurrences"]
    assert len(rows) == 5
    for i, (row, state) in enumerate(zip(rows, [2, 3, 1, 4, 0], strict=True), 1):
        assert row == dict(instance=f"Pin-{i}", file=str(s.leaf), configuration="Short", suppression=state,
                           resolved=state in (2, 3), suppressed=state == 0,
                           matrix_mm=([[0., -1., 0., 30.], [1., 0., 0., -5.], [0., 0., 1., 25.], [0., 0., 0., 1.]]
                                      if state else None))
    assert s.pin.ConfigurationManager.ActiveConfiguration.Name == "Long"


def test_inactive_missing_file_is_unknown_and_active_members_are_still_bound(tmp_path):
    s = _host(tmp_path)
    s.parts[-1].GetPathName = lambda: str(tmp_path / "Missing.SLDPRT")
    del s.parts[-1].ReferencedConfiguration
    rows = s.adapter.read_saved_configuration(s.root, {s.leaf})["occurrences"]
    assert rows[-1] == dict(instance="Pin-5", suppression=0, suppressed=True, resolved=False,
                            file=None, configuration=None, matrix_mm=None)


@pytest.mark.parametrize("fault", [
    "busy", "already_pinned_elsewhere", "blank", "fallback", "missing_configuration", "wrong_file", "unknown_file",
    "unresolved", "duplicate", "wrong_state", "dirty", "dirty_child", "lost_child_config", "invalid_ref", "scale",
    "mirror", "nan", "lost_matrix", "drift", "suppression_changed", "configuration_changed", "host_changed",
])
def test_configuration_capture_rejects_ambiguous_evidence(tmp_path, fault):
    s = _host(tmp_path)
    first = s.parts[0]
    requested = "Service"
    if fault == "busy":
        s.live.append(s.pin)
    elif fault == "already_pinned_elsewhere":
        s.adapter._project_pid = 500
    elif fault == "blank":
        requested = " "
    elif fault == "fallback":
        s.fallback = True
    elif fault == "missing_configuration":
        s.model.GetConfigurationNames = lambda: ["Default"]
    elif fault == "wrong_file":
        s.pin.GetPathName = lambda: str(tmp_path/"Another.SLDPRT")
    elif fault == "unknown_file":
        s.parts[2].GetPathName = lambda: str(tmp_path/"Unregistered.SLDPRT")
    elif fault == "unresolved":
        first.GetModelDoc2 = lambda: None
    elif fault == "duplicate":
        first.Name2 = s.parts[1].Name2.upper()
    elif fault == "wrong_state":
        first.GetSuppression2 = lambda: 5
    elif fault == "dirty":
        s.model.GetSaveFlag = lambda: True
    elif fault == "dirty_child":
        s.pin.GetSaveFlag = lambda: True
    elif fault == "lost_child_config":
        s.pin.GetConfigurationNames = lambda: ["Long"]
    elif fault == "invalid_ref":
        first.ReferencedConfiguration = ""
    elif fault == "scale":
        first.Transform2.ArrayData[12] = .99
    elif fault == "mirror":
        first.Transform2.ArrayData[8] = -1
    elif fault == "nan":
        first.Transform2.ArrayData[9] = float("nan")
    elif fault == "lost_matrix":
        s.parts[2].Transform2 = None
    else:
        get = s.model.GetComponents

        def changed(top):
            result = get(top)
            if s.passes == 2:
                if fault == "drift":
                    first.Transform2.ArrayData[9] += .01
                elif fault == "suppression_changed":
                    first.GetSuppression2 = lambda: 1
                elif fault == "configuration_changed":
                    s.active.Name = "Default"
                elif fault == "host_changed":
                    s.pid += 1
            return result

        s.model.GetComponents = changed
    with pytest.raises(CadError):
        s.adapter.read_saved_configuration(s.root, {s.leaf}, configuration=requested)
    if fault in ("busy", "already_pinned_elsewhere", "blank"):
        assert not s.opened and not s.closed
    else:
        assert s.closed == [s.root.name] and not s.live
    assert s.directory == "old"


@pytest.mark.parametrize("fault", ["same", "fallback", "configuration_changed", "dirty"])
def test_contact_step_uses_the_requested_part_configuration(tmp_path, fault):
    s = _host(tmp_path)
    s.fallback = fault == "fallback"
    exports = []

    def export(path, kind, out, *, opened):
        assert opened.model is s.pin and s.pin.ConfigurationManager.ActiveConfiguration.Name == "Short"
        exports.append((path, kind, out))
        if fault == "configuration_changed":
            s.pin.ConfigurationManager.ActiveConfiguration.Name = "Long"
        if fault == "dirty":
            s.pin.GetSaveFlag = lambda: True

    s.adapter._export_document = export
    out = tmp_path/"saved.step"
    with s.adapter.single_project():
        if fault == "same":
            s.adapter.export_contact_step(s.leaf, "Short", out)
        else:
            with pytest.raises(CadError):
                s.adapter.export_contact_step(s.leaf, "Short", out)
    assert exports == ([] if fault == "fallback" else [(s.leaf, "step", out)])
    assert s.opened == [(str(s.leaf), 1, 3, "Short")]
    assert s.closed == [s.leaf.name] and not s.live
