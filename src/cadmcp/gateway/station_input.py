"""Resolve authorised local inputs without starting a CAD or Office process."""
import hashlib
import json
import math
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from pydantic import TypeAdapter

from ..changeset import _sha256
from ..errors import CadError, CHECKS_NOT_PASSED, DOC_NOT_FOUND, SPEC_INVALID
from ..station_input import compile_station_input, read_slides
from ..station_support import ExportedOccurrence, plan_supports
from .thread_review import _source_path


def _check(condition, reason):
    if not condition:
        raise CadError(CHECKS_NOT_PASSED, reason)


def _bytes(file, limit, digest):
    with file.open("rb") as stream:
        data = stream.read(limit + 1)
    _check(0 < len(data) <= limit, "empty or oversized source")
    _check(hashlib.sha256(data).hexdigest() == digest, "source digest changed")
    return data


def check_screw_motion(policy, request):
    from ..learn.screw_motion import check_motion
    from .step_change import _load

    moving = request.moving
    data = (_bytes(_source_path(policy, moving.file, (".sldprt",)), 128 << 20, moving.sha256)
            if request.configuration else _load(policy, moving))
    return check_motion(request, data, _load(policy, request.obstacle))


def _mate_capture(policy, capture, *, gauges=False):
    exports = {"plate": capture.plate, "ring": capture.ring}
    if gauges:
        exports.update(bolt=capture.bolt, nut=capture.nut)
    return _flat_capture(policy, capture, exports, None if gauges else 2)


def _flat_capture(policy, capture, exports, count):
    from ..learn.screw_routes import flat_parts
    from ..learn.step_scene import _StepSources

    record = _source_path(policy, capture.structure, (".json",))
    snapshot = json.loads(_bytes(record, 8 << 20, capture.structure_sha256))
    if not isinstance(snapshot, dict):
        raise ValueError("expected assembly snapshot")
    assembly, parts = flat_parts(snapshot, capture.configuration, capture.assembly_sha256)
    digests = snapshot["native_sha256"]
    identities = {(path, config, digests[path]) for path, config, _ in parts.values()}
    if ((count is not None and len(parts) != count) or len(digests) != len(exports)+1 or len(set(digests.values())) != len(digests)
            or identities != {(e.native, e.configuration, e.native_sha256) for e in exports.values()}):
        raise ValueError("expected distinct native components and matching exports")
    sources = _StepSources()
    solids = {key: sources[_source_path(policy, e.step, (".step", ".stp")), e.sha256]
              for key, e in exports.items()}
    for name, digest in digests.items():
        path = _source_path(policy, name, (".sldasm",) if name == assembly else (".sldprt",))
        _check(_sha256(path) == digest, "native file changed")
    return parts, solids


def _part_export(policy, source):
    part = _source_path(policy, source.native, (".sldprt",))
    _check(_sha256(part) == source.native_sha256, "native file changed")
    return _bytes(_source_path(policy, source.step, (".step", ".stp")), 32 << 20, source.sha256)


def _file_state(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _installed_snapshot(policy, request, *, checked=None, max_files=512):
    record = _source_path(policy, request.structure, (".json",))
    snapshot = json.loads(_bytes(record, 32 << 20, request.structure_sha256))
    digests = snapshot["native_sha256"]
    if not isinstance(digests, dict) or not 1 <= len(digests) <= max_files:
        raise ValueError("invalid file inventory")
    for name, digest in digests.items():
        path = _source_path(policy, name, (".sldasm", ".sldprt"))
        if checked is None:
            actual = _sha256(path)
        else:
            if path not in checked:
                checked[path] = _file_state(path), _sha256(path)
            _, actual = checked[path]
        _check(actual == digest, "installed component changed")
    return snapshot


def file_learning(policy, request):
    from ..learn.file_learning import Findings, plan_files
    from ..learn.records import classify

    if sum(len(u.items) for u in request.candidates) > 4096:
        raise CadError(SPEC_INVALID, "split the batch at 4096 file observations")
    checked, paths, issues = {}, {}, {}
    remaining = 32 << 20

    def load(ref):
        nonlocal remaining
        path = _source_path(policy, ref.file, (".json",))
        data = _bytes(path, remaining, ref.sha256)
        remaining -= len(data)
        return Findings.model_validate_json(data)

    def observe(spec):
        raw = Path(spec.file)
        kind = classify(raw)
        if not kind or raw.name.startswith("~$"):
            raise ValueError("expected a supported CAD or drawing file")
        try:
            path = _source_path(policy, spec.file, (raw.suffix.lower(),))
        except CadError as exc:
            if exc.code != DOC_NOT_FOUND:
                raise
            issues[spec.file] = "missing"
            return
        if classify(path) != kind or path.name.startswith("~$"):
            raise ValueError("inconsistent file type")
        paths[spec.file] = path
        if path not in checked:
            state = _file_state(path)
            if not state[2]:
                issues[path] = "empty"
                return
            checked[path] = state, _sha256(path)

    def identify(spec):
        path = paths.get(spec.file)
        issue = issues.get(spec.file) or issues.get(path)
        kind = classify(Path(spec.file))
        if issue:
            return kind, None, issue
        digest = checked[path][1]
        if spec.sha256 and spec.sha256 != digest:
            return kind, None, "digest_mismatch"
        return kind, digest, None

    try:
        for unit in request.candidates:
            for spec in unit.items.values():
                if spec.file not in paths and spec.file not in issues:
                    try:
                        observe(spec)
                    except OSError:
                        issues[spec.file] = "unreadable"
        rehashed = 0
        for path, (state, digest) in checked.items():
            try:
                current = _file_state(path)
                if current == state:
                    continue
                # A network share may report different creation times for
                # the same file. Require a second stable matching read.
                if current[:-1] == state[:-1]:
                    rehashed += 1
                    if _sha256(path) == digest and _file_state(path) == current:
                        continue
                issues[path] = "changed_during_read"
            except OSError:
                issues[path] = "unreadable"
        result = plan_files(request, identify, load)
        return dict(result, files_checked=len(checked), files_rehashed=rehashed)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read learning source") from exc
    except (ValueError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def trial_axial_adjustment(policy, request):
    from ..learn.axial_trial import axial_trial

    checked = {}
    remaining = 64 << 20

    def load(ref):
        nonlocal remaining
        data = _part_export(policy, ref)
        remaining -= len(data)
        _check(remaining >= 0, "split STEP inputs at 64 MiB")
        return data

    try:
        snapshot = _installed_snapshot(policy, request, checked=checked, max_files=4096)
        result = axial_trial(request, snapshot, load)
        for path, (state, _) in checked.items():
            _check(_file_state(path) == state, "native reference changed during axial trial")
        return dict(result, native_files_checked=len(checked))
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read assembly or native reference") from exc
    except (ValueError, KeyError, AttributeError, IndexError, TypeError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def translation_cycle(policy, request, *, imprint=None):
    from ..translation_cycle import plan_translation_cycle

    checked = {}
    try:
        snapshot = _installed_snapshot(policy, request, checked=checked, max_files=4096)
        result = plan_translation_cycle(request, snapshot, load=lambda ref: _part_export(policy, ref), imprint=imprint)
        if imprint is not None:
            result = dict(assembly_sha256=request.assembly_sha256, structure_sha256=request.structure_sha256,
                          configuration=request.configuration, **result["gripper_trial"]["imprint"])
        for path, (state, _) in checked.items():
            _check(_file_state(path) == state, "native reference changed during motion screening")
        return dict(result, native_files_checked=len(checked))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP motion checks require offline geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read assembly or native reference") from exc
    except (ValueError, KeyError, AttributeError, IndexError, TypeError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def assembly_learning(policy, request):
    from ..learn.assembly_learning import plan_assembly_learning

    checked = {}

    def load(capture):
        return _installed_snapshot(policy, capture, checked=checked, max_files=4096)

    try:
        result = plan_assembly_learning(request, load, load_part=lambda ref: _part_export(policy, ref))
        for path, (state, _) in checked.items():
            _check(_file_state(path) == state, "native reference changed during layout comparison")
        return dict(result, native_files_checked=len(checked))
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read layout or native reference") from exc
    except (ValueError, KeyError, AttributeError, IndexError, TypeError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def damper_setting(policy, request):
    from ..damper_setting import plan_damper_setting
    from ..learn.step_leaf import _measure

    def load(source, count):
        bodies = []
        _measure(count, _part_export(policy, source), _capture=bodies)
        return bodies

    try:
        snapshot = _installed_snapshot(policy, request.evidence)
        pair = request.access and request.access.pair
        capture = pair and pair.trial and pair.trial.readback
        records = _guide_records(policy, capture, component_count=3) if capture else None
        return plan_damper_setting(request, snapshot=snapshot, load=load, records=records)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read assembly or damper export") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "damper evidence requires offline geometry support") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def rod_coupling(policy, request):
    from ..rod_coupling import check_rod_coupling

    return _installed_joint(policy, request, check_rod_coupling)


def hex_key(policy, request):
    from ..hex_key import plan_hex_key

    return _installed_joint(policy, request, plan_hex_key)


def inspect_saved_coupler(policy, file, digest, joint):
    from ..adapters.solidworks.saved_faces import saved_face_samples
    from ..learn.coupler_profile import coupler_profile

    if joint and joint.identity:
        _check(joint.identity.source_sha256 == digest, "coupler identity digest differs")
    try:
        raw = _bytes(_source_path(policy, file, (".sldprt",)), 16 << 20, digest)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read coupler source") from exc
    return {"source_sha256": digest, **coupler_profile(saved_face_samples(raw), joint)}


def channel_backing(policy, ref):
    try:
        return _bytes(_source_path(policy, ref.step, (".step", ".stp")), 8 << 20, ref.sha256)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read backing STEP") from exc


def channel_installation(policy, design, ref):
    from ..learn.channel_installation import prepare_fit

    def review(request, snapshot, load):
        return prepare_fit(design, request, snapshot, load)

    scene = _installed_joint(policy, ref, review)
    scene["registration"]["native_files_checked"] = scene.pop("native_files_checked")
    return scene


def blind_fastening(policy, request):
    from ..blind_fastening import plan_blind_fastening

    return _installed_joint(policy, request, plan_blind_fastening)


def _installed_joint(policy, request, review):
    checked = {}
    try:
        snapshot = _installed_snapshot(policy, request, checked=checked, max_files=4096)
        result = review(request, snapshot, lambda ref: _part_export(policy, ref))
        for path, (state, _) in checked.items():
            _check(_file_state(path) == state, "native reference changed during joint review")
        return dict(result, native_files_checked=len(checked))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP joint checks require offline geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read joint or assembly references") from exc
    except (ValueError, KeyError, AttributeError, IndexError, TypeError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def installed_tools(policy, request):
    from ..installed_tools import plan_installed
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read

    # Repeated instances share the single-solid import. Check the actual
    # files for each reference, and still place and test every occurrence.
    singles = {}

    def load(source, count):
        data = _part_export(policy, source)
        if count == 1:
            if source.sha256 not in singles:
                singles[source.sha256] = _read(data)
            return [singles[source.sha256]]
        bodies = []
        _measure(count, data, _capture=bodies)
        return bodies

    try:
        snapshot = _installed_snapshot(policy, request)
        trial = request.trial
        if trial and trial.readback:
            records = _guide_records(policy, trial.readback, component_count=5+len(trial.supports))
            return plan_installed(request, snapshot, load, records)
        return plan_installed(request, snapshot, load)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read installed assembly or gauge") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "installed tools require offline geometry support") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def port_transfer(policy, request):
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read
    from ..port_transfer import plan_port_transfer

    def load(member):
        solids = []
        _measure(member.body_count, _part_export(policy, member.source), _capture=solids)
        return solids

    neighbors = {k: _read(_part_export(policy, v.source)) for k, v in request.neighbors.items()}
    alt = request.substitute
    substitute = (_read(_bytes(_source_path(policy, alt.step, (".step", ".stp")), 32 << 20, alt.sha256))
                  if alt else None)
    return plan_port_transfer(request, load(request.reference), load(request.replacement),
                              _read(_part_export(policy, request.fitting)), neighbors=neighbors, substitute=substitute)


def coupled_axis(policy, request):
    from ..coupled_axis import plan_coupled_axis
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read

    solids = []
    _measure(request.cylinder.body_count, _part_export(policy, request.cylinder.source), _capture=solids)
    path = _source_path(policy, request.joint_step, (".stp", ".step"))
    return plan_coupled_axis(request, solids, _read(_bytes(path, 8 << 20, request.joint_sha256)))


def bank_transfer(policy, spec, registration, pickup, bodies):
    from ..learn.bank_transfer import check_transfer
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read

    setup = spec.drive
    solids = []
    _measure(setup.cylinder.body_count, _part_export(policy, setup.cylinder.source), _capture=solids)
    plate = _read(channel_backing(policy, setup.guide))
    fork = _read(channel_backing(policy, setup.fork))
    rail_sources = None
    if spec.rail_fit:
        g = setup.guide
        stops = []
        _measure(g.stop_body_count, _part_export(policy, g.stop), _capture=stops)
        rail_sources = (_read(_part_export(policy, g.rail)), _read(_part_export(policy, g.block)),
                        stops, _read(channel_backing(policy, g.stop_mount)))
    return check_transfer(spec, registration, pickup, bodies, plate, fork, solids,
                          lambda drive: fork_drive(policy, drive), rail_sources)


def fork_drive(policy, request, *, stop_study=None):
    from ..learn.fork_drive import check_drive
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read
    from ..twin_load import NativeUnit

    def load_mass(ref):
        if isinstance(ref, NativeUnit):
            unit = _source_path(policy, ref.native, (".sldprt", ".sldasm"))
            _check(_sha256(unit) == ref.native_sha256, "native accessory changed")
            return None
        return _part_export(policy, ref)

    if stop_study:
        request = stop_study.expanded(request)
    n = request.fork
    saved = None
    if n.saved_coupler:
        saved = inspect_saved_coupler(policy, n.saved_coupler, n.fork_joint.identity.source_sha256,
                                     n.fork_joint)
        _check(not saved["underestimated_risks"], "saved coupler exceeds the declared fork gauge")
    solids = []
    _measure(request.cylinder.body_count, _part_export(policy, request.cylinder.source), _capture=solids)
    step = _source_path(policy, request.joint_step, (".stp", ".step"))
    joint = _read(_bytes(step, 8 << 20, request.joint_sha256))
    fork = _read(channel_backing(policy, n))
    result = dict(check_drive(request, solids, fork, joint), saved_coupler=saved)
    if g := request.guide:
        from ..learn.fork_guide import check_fork_guide

        stops = []
        _measure(g.stop_body_count, _part_export(policy, g.stop), _capture=stops)
        bracket = _read(channel_backing(policy, g.stop_mount)) if g.stop_mount else None
        alternative = None
        if option := g.twin_refit:
            alternative = (_read(channel_backing(policy, option)), _read(_part_export(policy, option.block)),
                           _read(_part_export(policy, option.rail)))
        rail = _read(_part_export(policy, g.rail))
        block = _read(_part_export(policy, g.block))
        plate = _read(channel_backing(policy, g))

        def measure(current):
            return check_fork_guide(current, result, rail, block, stops, plate,
                                    bracket=bracket, alternative=alternative, load=load_mass)

        guide = measure(request)
        result["pending"].extend(["slide_profile_and_contact", "stop_load_and_overrun", "opposite_end_protection"])
        if stop_study:
            from .native_step import review_export
            from ..learn.installed_stop import study_stop

            bodies = {}
            scene = review_export(policy, stop_study.scene, capture=bodies)
            trial = study_stop(stop_study, request, result, guide, scene, bodies, measure,
                               plate, fork, stops, bracket, rail=rail, block=block, load=load_mass,
                               review=lambda q, **kw: review_export(policy, q, **kw))
            result["stop_study"] = trial
            result["issues"].extend(trial["issues"])
        result["guide"] = guide
        result["issues"].extend(guide["issues"])
    return result


def cylinder_tools(policy, request):
    from ..cylinder_tools import plan_family
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read

    def load(member):
        bodies = []
        _measure(member.body_count, _part_export(policy, member.source), _capture=bodies)
        return bodies

    try:
        q = request.access
        gauge = _read(_part_export(policy, q.saved)) if q.saved else None
        counter = _read(_part_export(policy, q.counterhold.saved)) if q.counterhold.saved else None
        return plan_family(request, load, gauge, counter, verify_alias=lambda source: _part_export(policy, source))
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read cylinder or gauge") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "cylinder comparison requires offline geometry support") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def traverse_mount(policy, request, comparison, mount, guide=None, motion=None, bridge=None):
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read
    from ..traverse_trial import plan_mount

    try:
        records = _guide_records(policy, mount.readback) if mount.readback else None
        plate = _read(_part_export(policy, mount.plate))
        seat = _read(_part_export(policy, mount.seat))
        bodies = []
        _measure(mount.drive_bodies, _part_export(policy, mount.drive), _capture=bodies)
        result = plan_mount(request, comparison, mount, plate, seat, bodies, records)
        if guide:
            from ..traverse_guide import plan_guide

            stock = _read(_part_export(policy, guide.stock))
            block = _read(_part_export(policy, guide.block))
            rail = _read(_part_export(policy, guide.rail)) if guide.rail else None
            capture = _guide_records(policy, guide.readback) if guide.readback else None
            result["guide"] = plan_guide(request, comparison, mount, result, guide, stock, rail, block,
                                         plate, seat, bodies, capture)
            if motion:
                from ..traverse_motion import plan_motion

                captures = {}
                for key in ("low", "high"):
                    end = getattr(motion, key)
                    if end:
                        posed = []
                        _measure(mount.drive_bodies, _part_export(policy, end.cylinder), _capture=posed)
                        records = _guide_records(policy, end.readback) if end.readback else None
                        captures[key] = (posed, records)
                trial = comparison["candidates"][mount.candidate]["trial"]
                local = _read(_part_export(policy, bridge.saved)) if bridge and bridge.saved else None
                checks = {k: _guide_records(policy, getattr(bridge, k), component_count=6) for k in ("low", "high")
                          if bridge and getattr(bridge, k)}
                probe = bridge.rod_probe if bridge else None
                control = _read(_part_export(policy, probe.saved)) if probe and probe.saved else None
                trials = {k: _guide_records(policy, getattr(probe, k), component_count=6) for k in ("low", "high")
                          if probe and getattr(probe, k)}
                caps = bridge.fastening if bridge else None
                cap = _read(_part_export(policy, caps.saved)) if caps and caps.saved else None
                records = {k: _guide_records(policy, getattr(caps, k), component_count=7) for k in ("low", "high")
                           if caps and getattr(caps, k)}
                setting = bridge.rod_engagement.setting if bridge and bridge.rod_engagement else None
                access = setting.locknut_access if setting else None
                gauge = _read(_part_export(policy, access.saved)) if access and access.saved else None
                gauge_records = {}
                holder = access.counterhold if access else None
                counter = _read(_part_export(policy, holder.saved)) if holder and holder.saved else None
                counter_records = {}
                if access:
                    for key in ("low", "high"):
                        placement = getattr(access, key)
                        if placement and placement.readback:
                            gauge_records[key] = _guide_records(policy, placement.readback, component_count=7)
                        pair = getattr(holder, key) if holder else None
                        if pair and pair.readback:
                            counter_records[key] = _guide_records(policy, pair.readback, component_count=8)
                adjusted = {}
                if setting:
                    for key in ("low", "high"):
                        end = getattr(setting, key)
                        if end:
                            posed = []
                            _measure(mount.drive_bodies, _part_export(policy, end.cylinder), _capture=posed)
                            check = _guide_records(policy, end.readback, component_count=6) if end.readback else None
                            adjusted[key] = (posed, check)
                result["motion"] = plan_motion(trial, result, motion, bodies, plate, seat, rail, block, captures,
                                               bridge, (local, checks), (cap, records), (control, trials),
                                               (request, mount, adjusted, gauge, gauge_records,
                                                counter, counter_records) if setting else None)
        return result
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read traverse mount components") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "mount check requires offline geometry support") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def jaw_changeover(policy, request):
    from ..jaw_changeover import check_changeover
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read

    def load(trial):
        solids = []
        _measure(3, _part_export(policy, trial.drive), _capture=solids)
        product, = trial.pickup.products.values()
        return (solids, _read(_part_export(policy, trial.readback.finger)),
                _read(_part_export(policy, product.source)), _guide_records(policy, trial.readback, component_count=2))

    try:
        return check_changeover(request, load)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP inspection requires Open CASCADE") from exc
    except (ValueError, RuntimeError, KeyError, TypeError, IndexError, ArithmeticError) as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc


def _jaw_scene(policy, route):
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read

    def route_part(item):
        data = _part_export(policy, item.source)
        if item.bodies == 1:
            return _read(data)
        bodies = []
        _measure(item.bodies, data, _capture=bodies)
        return bodies

    obstacles = {k: route_part(v) for k, v in route.obstacles.items()}
    members = ({k: route_part(v) for k, v in route.mechanism.members.items()} if route.mechanism else None)
    return obstacles, members


def _feed_proxy(policy, ref):
    from ..learn.step_pair import _read

    path = _source_path(policy, ref.file, (".step", ".stp"))
    return _read(_bytes(path, 32 << 20, ref.sha256))


def feed_seat(policy, request):
    from ..bend_guide import BendGuide, trial_bend_guide
    from ..feed_joint import FeedJoint, trial_feed_joint
    from ..feed_line import FeedLine, trial_feed_line
    from ..feed_seat import trial_feed_seat
    from ..learn.step_pair import _read

    try:
        if isinstance(request, BendGuide):
            return trial_bend_guide(request, _read(_part_export(policy, request.product)))
        if isinstance(request, FeedLine):
            work = _read(_part_export(policy, request.feed.product))
            return trial_feed_line(request, work, lambda ref: _feed_proxy(policy, ref))
        if isinstance(request, FeedJoint):
            work = _read(_part_export(policy, request.feed.product))
            return trial_feed_joint(request, work, lambda ref: _feed_proxy(policy, ref))
        work = _read(_part_export(policy, request.product))
        return trial_feed_seat(request, work, lambda ref: _feed_proxy(policy, ref))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP inspection requires Open CASCADE") from exc
    except (ValueError, RuntimeError, KeyError, TypeError, IndexError, ArithmeticError) as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc


def jaw_family(policy, request):
    from ..jaw_family import compare_jaws
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read

    try:
        base = request.common
        solids, shapes, products = [], {}, {}
        _measure(3, _part_export(policy, base.drive), _capture=solids)
        for key, item in base.pickup.products.items():
            source = item.source
            data = _part_export(policy, source)
            if source.sha256 not in shapes:
                shapes[source.sha256] = _read(data)
            products[key] = shapes[source.sha256]
        return compare_jaws(request, solids, products, load_scene=lambda route: _jaw_scene(policy, route),
                            load_proxy=lambda ref: _feed_proxy(policy, ref))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP inspection requires Open CASCADE") from exc
    except (ValueError, RuntimeError, KeyError, TypeError, IndexError, ArithmeticError) as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc


def parallel_jaws(policy, request):
    from ..jaw_fit import design_jaws, verify_jaws
    from ..learn.step_leaf import _measure
    from ..learn.step_pair import _read

    def read_export(source):
        return _part_export(policy, source)

    try:
        solids = []
        _measure(3, read_export(request.drive), _capture=solids)
        observed = _read(read_export(request.observation.finger)) if request.observation else None
        products = {k: _read(read_export(item.source)) for k, item in
                    (request.pickup.products.items() if request.pickup else ())}
        report = design_jaws(request, solids, observed, products=products)
        if capture := request.readback:
            verify_jaws(request, report, solids, _read(read_export(capture.finger)),
                        _guide_records(policy, capture), products=products)
        if request.contact and (capture := request.contact.readback):
            from ..jaw_contact import verify_contact
            moved = []
            _measure(3, read_export(capture.drive), _capture=moved)
            route = request.contact.route

            obstacles, members = _jaw_scene(policy, route) if route else (None, None)
            verify_contact(request, report, solids, moved, _read(read_export(capture.finger)),
                           _read(read_export(capture.product)), products[request.contact.product],
                           _guide_records(policy, capture), obstacles=obstacles, members=members)
        return report
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP inspection requires Open CASCADE") from exc
    except (ValueError, RuntimeError, KeyError, TypeError, IndexError) as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc


def spanner_sleeve(policy, request):
    from ..learn.fastener_step import measure_opposed
    from ..learn.step_shoulders import _LIMIT
    from ..ring_plate import RingFile
    from ..spanner_sleeve import plan_sleeve

    try:
        ref = request if isinstance(request, RingFile) else request.built
        data = _bytes(_source_path(policy, ref.file, (".step", ".stp")), _LIMIT, ref.sha256) if ref else None
        if isinstance(request, RingFile):
            return measure_opposed(data)
        return plan_sleeve(request, data)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read sleeve STEP") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "sleeve STEP requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def drill_backing(service, part, drawing, request):
    from ..drill_backing import plan_backing
    from ..learn.step_pair import _read
    from ..learn.step_shoulders import _LIMIT

    def load(ref):
        return _bytes(_source_path(service.policy, ref.file, (".step", ".stp")), _LIMIT, ref.sha256)

    try:
        if fit := request.assembly:
            session = service._session()
            for item in (fit.workpiece, fit.backing):
                path = service._work_file(item.file, session=session)
                _check(path.parent == session.work and _sha256(path) == item.sha256,
                       "drill setup native source changed")
        shape = _read(load(request.built)) if request.built else None
        data = load(request.workpiece) if request.workpiece else None
        return plan_backing(part, drawing, request, shape, data)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "drill backing requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read backing or workpiece STEP") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def mounting_seats(policy, source, access=None):
    from ..learn.mounting_seats import measure_mounting_seats
    from ..learn.step_shoulders import _LIMIT

    def load(item):
        return _bytes(_source_path(policy, item.file, (".step", ".stp")), _LIMIT, item.sha256)

    try:
        return measure_mounting_seats(load(source), access=access, load=load)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except (ValueError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def indexed_samples(policy, request):
    from ..indexed_samples import check_samples
    from ..learn.fastener_step import measure_fastener, measure_flat_washer
    from ..learn.mounting_seats import measure_device
    from ..learn.socket_cap import measure_socket_cap
    from ..learn.step_pair import _read
    from ..learn.step_shoulders import _LIMIT

    def load(item):
        return _bytes(_source_path(policy, item.file, (".step", ".stp")), _LIMIT, item.sha256)

    try:
        cap = measure_socket_cap(_read(load(request.cap)))
        cap["sha256"] = request.cap.sha256
        washer = measure_flat_washer(load(request.washer))
        nut = measure_fastener(load(request.nut))
        device, probe = measure_device(load(request.device)) if request.device else (None, None)
        return check_samples(request, cap, washer, nut, device=device, device_probe=probe)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except (ValueError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def adjustable_plate(policy, request, export_step, *, installation=None, access=None, fasteners=None, duty=None):
    from ..adjustable_plate import design_adjustable_plate

    try:
        result = design_adjustable_plate(request)
        if ref := request.reference:
            from ..learn.adjustable_plate import check_reference
            from ..learn.step_shoulders import _LIMIT

            data = _bytes(_source_path(policy, ref.file, (".step", ".stp")), _LIMIT, ref.sha256)
            result["reference"] = check_reference(request, data)
        if installation:
            from ..learn.plate_installation import review_installation
            from ..learn.step_shoulders import _LIMIT

            def load(ref):
                return _bytes(_source_path(policy, ref.file, (".step", ".stp")), _LIMIT, ref.sha256)

            return review_installation(request, result, installation, load, export_step,
                                       access=access, fasteners=fasteners, duty=duty)
        if export_step and result["trial_steps"]:
            from ..learn.adjustable_plate import export_plate

            result["trial_step"] = export_plate(request, result)
        return result
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read starting plate") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED

        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def slot_fixture(policy, request, fixture, export_step):
    from ..learn.fastener_step import measure_fastener
    from ..learn.step_shoulders import _LIMIT
    from ..slot_fixture import plan_fixture

    try:
        ref = fixture.sample
        data = _bytes(_source_path(policy, ref.file, (".step", ".stp")), _LIMIT, ref.sha256)
        result = plan_fixture(request, fixture, measure_fastener(data))
        if export_step and result["trial_steps"]:
            from ..learn.slot_fixture import export_fixture

            result["trial_step"] = export_fixture(request, fixture, result, data)
        return result
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read hex sample") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED

        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def ring_plate(policy, request, *, reopened=None):
    from ..catalogs.fastener import CatalogRequest, plan_catalog, read_catalog
    from ..mate_plate import MateRequest, plan_mate
    from ..through_fastening import FastenRequest, plan_fastening
    from ..ring_plate import plan_ring
    from ..ring_plate import RingFile
    from ..learn.step_shoulders import _LIMIT

    def load(item):
        if item:
            return _bytes(_source_path(policy, item.file, (".step", ".stp")), _LIMIT, item.sha256)

    try:
        if isinstance(request, RingFile):
            from ..learn.fastener_step import measure_fastener
            data = load(request)
            result = measure_fastener(data)
            if reopened:
                from ..hex_trial import review_hex_import
                from ..learn.step_pair import _read

                comparison = review_hex_import(_read(data), _read(load(reopened)))
                result["comparison"] = dict(comparison, reopened_sha256=reopened.sha256)
            return result
        if isinstance(request, (FastenRequest, CatalogRequest)):
            catalog = None
            if isinstance(request, CatalogRequest):
                catalog = read_catalog(request, lambda ref: _bytes(
                    _source_path(policy, ref.file, (".txt",)), 32 << 10, ref.sha256), load_step=load)
            for option in request.options.values():
                if sample := option.bolt_sample:
                    native = _source_path(policy, sample.native, (".sldprt",))
                    _check(_sha256(native) == sample.geometry.sha256.lower(), "bolt sample changed")
            observed = _mate_capture(policy, request.capture, gauges=True) if request.capture else None
            if catalog is not None:
                q = request.pair
                return plan_catalog(request, catalog, load(q.source), built=load(q.built),
                                    pair_observed=_mate_capture(policy, q.capture) if q.capture else None,
                                    observed=observed)
            return plan_fastening(request, ring_plate(policy, request.pair), observed)
        if isinstance(request, MateRequest):
            observed = _mate_capture(policy, request.capture) if request.capture else None
            return plan_mate(request, load(request.source), load(request.built), observed)
        return plan_ring(request, load(request.reference), load(request.built))
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read plate input") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "plate STEP verification requires offline geometry support") from exc
    except (ValueError, KeyError, IndexError, TypeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def check_drive_contact(policy, request, contact, result):
    from ..learn.step_scene import _StepSources
    from ..learn.slide_contact import assess_contact

    export = contact.export
    native = _source_path(policy, export.native, (".sldprt",))
    step = _source_path(policy, export.step, (".step", ".stp"))
    try:
        _check(_sha256(native) == export.native_sha256, "native drive contact part changed")
        solid = _StepSources()[step, export.sha256]
        result["contact"] = assess_contact(request, contact, result, solid)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read drive contact geometry") from exc
    except (ValueError, RuntimeError, OverflowError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def screw_routes(policy, study):
    from ..learn.screw_routes import check_routes

    return _screw_study(policy, study, check_routes)


def screw_substitution(policy, study, *, rework=None):
    from functools import partial
    from ..learn.screw_substitution import compare_replacement

    return _screw_study(policy, study, partial(compare_replacement, rework=rework), study.candidate)


def _screw_study(policy, study, evaluate, candidate=None, *, interference=None):
    from ..learn.screw_routes import registered_parts

    try:
        capture = _source_path(policy, study.structure, (".json",))
        snapshot = json.loads(_bytes(capture, 8 << 20, study.structure_sha256))
        assembly, parts = registered_parts(snapshot, study)
        files = {_source_path(policy, assembly, (".sldasm",)): study.assembly_sha256}
        paths = {}

        def pair(export):
            native = _source_path(policy, export.native, (".sldprt",))
            _check(files.setdefault(native, export.native_sha256) == export.native_sha256,
                   "conflicting native digests")
            step = _source_path(policy, export.step, (".step", ".stp"))
            return step, export.sha256

        for export in study.exports:
            paths[export.native, export.configuration] = pair(export)
        extra = [pair(candidate)] if candidate else []
        if interference:
            file = _source_path(policy, interference.file, (".json",))
            report = json.loads(_bytes(file, 32 << 20, interference.sha256))
            _check(report["file"] == assembly, "interference refers to another assembly")
            extra.append(report)
        _check(all(_sha256(f) == h for f, h in files.items()), "native screw study source changed")
        result = evaluate(study, parts, paths, *extra)
        _check(all(_sha256(f) == h for f, h in files.items()), "source changed during screw review")
        return result
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read screw study geometry") from exc
    except (ValueError, RuntimeError, TypeError, AttributeError, OverflowError, KeyError, IndexError) as exc:
        raise CadError(SPEC_INVALID, f"invalid screw study or assembly structure: {exc}") from exc


def service_routes(policy, request, report, study):
    """Read only the native parts and single-body exports for this captured pose."""
    from ..learn.service_routes import guide_routes

    expected = {(p.sha256, p.configuration) for p in request.observation.parts.values()}
    if expected != {(e.native_sha256, e.configuration) for e in study.exports}:
        raise CadError(CHECKS_NOT_PASSED, "STEP exports do not cover the observed native configurations")
    paths = {}
    try:
        for export in study.exports:
            native = _source_path(policy, export.native, (".sldprt",))
            step = _source_path(policy, export.step, (".step", ".stp"))
            _check(_sha256(native) == export.native_sha256, "native route part changed")
            paths[export.native_sha256, export.configuration] = step, export.sha256
        return guide_routes(request, report, study, paths)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read route geometry") from exc
    except (ValueError, RuntimeError, OverflowError, KeyError, IndexError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _product(policy, path, row, digest):
    if not isinstance(row, dict) or not isinstance(row.get("readback_snapshot"), dict):
        raise ValueError("expected a saved SolidWorks survey record")
    proof = row["readback_snapshot"]
    assembly = path.suffix.lower() == ".sldasm"
    _check(row.get("source") == "solidworks" and row.get("status") == "ok" and not row.get("errors")
           and row.get("kind") == ("assembly" if assembly else "part")
           and row.get("name") == path.stem and proof.get("source_sha256") == digest
           and row.get("size") == path.stat().st_size and _sha256(path) == digest,
           "product and saved readback disagree")
    sizes = row.get("bbox_mm")
    _check(isinstance(sizes, list) and len(sizes) == 3
           and all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in sizes),
           "missing product envelope")
    result = dict(model=path.stem, configuration=row.get("configuration"), saved_bbox_mm=sizes,
                  components=[], sha256=digest, configuration_verified=False)
    if not assembly:
        _check(proof.get("method") == "standalone_part", "requires standalone part readback")
        if not isinstance(result["configuration"], str) or not result["configuration"].strip():
            result["configuration"] = "未核实"
        return result
    loaded = proof.get("loaded_part_sha256")
    components = row.get("components")
    _check(proof.get("method") == "flat_assembly_mirror" and row.get("unresolved_references") == []
           and isinstance(loaded, dict) and isinstance(components, list) and 0 < len(components) <= 2048
           and isinstance(row.get("configuration"), str) and row["configuration"].strip(),
           "requires resolved flat assembly readback")
    used, names = set(), set()
    roots = [*policy.read_allow, policy.workspace_root, policy.release_root]
    for item in components:
        _check(isinstance(item, dict) and item.get("suppressed") is False
               and all(isinstance(item.get(k), str) and item[k].strip() for k in ("file", "name", "configuration"))
               and item["name"] not in names and item["file"] in loaded, "ambiguous or inactive component")
        file = item["file"]
        if file not in used:
            # A snapshot is data, not permission to probe arbitrary network shares.
            raw = Path(file)
            _check(raw.is_absolute() and ".." not in raw.parts
                   and any(raw == root or root in raw.parents for root in roots),
                   "component outside authorised source roots")
            child = _source_path(policy, file, (".sldprt",))
            _check(_sha256(child) == loaded[file], "product component changed")
            used.add(file)
        names.add(item["name"])
        result["components"].append(dict(occurrence=item["name"], model=Path(file).stem,
                                         configuration=item["configuration"], sha256=loaded[file]))
    _check(used == set(loaded) == set(row.get("references") or []), "unaccounted product references")
    return result


def _stack_capture(policy, capture, inputs):
    from ..learn.screw_routes import flat_parts
    from ..learn.step_scene import _StepSources

    record = _source_path(policy, capture.structure, (".json",))
    snapshot = json.loads(_bytes(record, 8 << 20, capture.structure_sha256))
    if not isinstance(snapshot, dict):
        raise ValueError("expected structure record")
    assembly, parts = flat_parts(snapshot, capture.configuration, capture.assembly_sha256)
    digests = snapshot["native_sha256"]
    expected = {capture.board_native_sha256, capture.riser_native_sha256, capture.assembly_sha256}
    gauge_step = None
    if gauge := capture.gauge:
        expected.add(gauge.native_sha256)
        path = _source_path(policy, gauge.step, (".step", ".stp"))
        inputs.append((path, gauge.step_sha256))
        gauge_step = _StepSources()[path, gauge.step_sha256]
    rest_step = None
    if rest := capture.rest:
        expected.add(rest.native_sha256)
        path = _source_path(policy, rest.step, (".step", ".stp"))
        inputs.append((path, rest.step_sha256))
        rest_step = _StepSources()[path, rest.step_sha256]
    if (len(expected) != 3 + int(bool(gauge)) + int(bool(rest))
            or len(digests) != len(expected) or set(digests.values()) != expected):
        raise ValueError("expected one assembly and one unique file per part")
    inputs.append((record, capture.structure_sha256))
    for path, digest in digests.items():
        inputs.append((_source_path(policy, path, (".sldasm",) if path == assembly else (".sldprt",)), digest))
    step = _source_path(policy, capture.riser_step, (".step", ".stp"))
    inputs.append((step, capture.riser_step_sha256))
    return _StepSources()[step, capture.riser_step_sha256], parts, digests, gauge_step, rest_step


def _axis_capture(policy, drive, inputs, adapter_export):
    from ..learn.screw_routes import flat_parts
    from ..learn.step_scene import _StepSources

    capture = drive.trial.capture
    record = _source_path(policy, capture.structure, (".json",))
    snapshot = json.loads(_bytes(record, 8 << 20, capture.structure_sha256))
    inputs.append((record, capture.structure_sha256))
    assembly, parts = flat_parts(snapshot, capture.configuration, capture.assembly_sha256)
    inputs.append((_source_path(policy, assembly, (".sldasm",)), capture.assembly_sha256))
    exports = {k: getattr(capture, k) for k in ("carriage", "adapter", "tool")}
    identities = {(path, config, snapshot["native_sha256"][path]) for path, config, _ in parts.values()}
    if (len(parts) != 3 or len({d for _, _, d in identities}) != 3 or
            identities != {(e.native, e.configuration, e.native_sha256) for e in exports.values()}):
        raise ValueError("expected all three distinct native interface components")
    solids = {}
    for key, item in exports.items():
        native = _source_path(policy, item.native, (".sldprt",))
        step = _source_path(policy, item.step, (".step", ".stp"))
        inputs.extend([(native, item.native_sha256), (step, item.sha256)])
        if key == "adapter":
            built = drive.adapter.built
            if item.sha256 != built.sha256 or step != _source_path(policy, built.file, (".step", ".stp")):
                raise ValueError("adapter export differs from assembly capture")
            solids[key] = adapter_export
        else:
            solids[key] = _StepSources()[step, item.sha256]
    return parts, solids


def _register_rows(policy, request, report, snapshot, model):
    from ..learn.step_scene import _StepSources
    from ..learn.step_shoulders import _LIMIT
    from ..line_plan import register_observation, registration_scope

    obs = request.service.observation
    study = obs.registration
    sources = [(_source_path(policy, obs.module_model, (".sldasm", ".sldprt")), study.module_sha256)]
    parts = [study.plate, study.support]
    if study.work_seat:
        parts.append(study.work_seat)
    if study.work_contact:
        parts.append(study.work_contact)
    for part in parts:
        sources.append((_source_path(policy, part.model, (".sldprt",)), part.native_sha256))
    if ref := study.contact_hardware:
        hardware_path = _source_path(policy, ref.model, (".sldprt",))
        sources.append((hardware_path, ref.native_sha256))
    _check(all(_sha256(path) == digest for path, digest in sources), "registered component digest changed")
    scope = registration_scope(request, report, snapshot)
    saved = None
    if study.saved_parent_sha256:
        from ..adapters.solidworks.saved_poses import cross_check

        index, modules, posts, base, seat, contacts, hardware = scope
        data = snapshot[obs.section] if obs.section else snapshot
        if not obs.parent or data.get("configurations") != [obs.configuration]:
            raise ValueError("saved pose comparison needs a parent and a single root configuration")
        parent = _source_path(policy, index[obs.parent]["loaded"], (".sldasm",))
        if parent == model or study.saved_parent_sha256 == obs.assembly_sha256:
            raise ValueError("expected separate parent and root assemblies")
        sources.append((parent, study.saved_parent_sha256))
        selected = [*modules, *posts, base, *contacts.values(), *hardware]
        if seat:
            selected.append(seat)
        saved = cross_check(model, parent, obs.parent, index, selected,
                            lambda path, digest: _bytes(path, 256 << 20, digest),
                            obs.assembly_sha256, study.saved_parent_sha256,
                            hardware=(hardware, hardware_path, study.contact_hardware.native_sha256)
                            if hardware else None)

    def step(item):
        path = _source_path(policy, item.file, (".step", ".stp"))
        sources.append((path, item.sha256))
        return _bytes(path, _LIMIT, item.sha256)

    def readback(spec):
        if not spec or not spec.built:
            return None
        export = spec.built
        key = _source_path(policy, export.file, (".step", ".stp")), export.sha256
        sources.append(key)
        return _StepSources()[key]

    seat_data = step(study.work_seat.step) if study.work_seat else None
    contact_data = step(study.work_contact.step) if study.work_contact else None
    register_observation(request, report, scope, step(study.plate.step), step(study.support.step),
                         readback(study.gauge), saved, seat_data, contact_data, readback(study.contact_panel),
                         step(study.contact_hardware.step) if study.contact_hardware else None)
    return sources


def process_line(policy, request):
    from ..line_plan import plan_process_line

    process = _source_path(policy, request.process, (".pptx",))
    try:
        rows, draft = read_slides(_bytes(process, 128 << 20, request.process_sha256),
                                  request.pages, request.flow_diagram)
        snapshot = None
        observation = request.service and request.service.observation
        if observation:
            model = _source_path(policy, observation.assembly, (".sldasm",))
            record = _source_path(policy, observation.snapshot, (".json",))
            _check(_sha256(model) == observation.assembly_sha256, "observed assembly digest changed")
            snapshot = json.loads(_bytes(record, 32 << 20, observation.snapshot_sha256))
        report = plan_process_line(request, rows, draft, snapshot=snapshot)
        if observation and observation.registration:
            registered = _register_rows(policy, request, report, snapshot, model)
        if request.board:
            from ..learn.step_scene import _StepSources
            from ..learn.step_shoulders import _LIMIT
            from ..module_board import measure_end, plan_board

            inputs = []
            ends = []
            adapter_export = None
            if drive := request.board.drive:
                from ..row_drive import choose_drive, finish_drive

                measured = {}
                mounts_by_hash = {}

                def measure_mount(face):
                    path = _source_path(policy, face.file, (".step", ".stp"))
                    key = (path, face.sha256, face.outward)
                    if key not in measured:
                        inputs.append((path, face.sha256))
                        raw = _bytes(path, _LIMIT, face.sha256)
                        measured[key] = measure_end(raw, face.outward)
                        if drive.transfer and face.sha256 not in mounts_by_hash:
                            from ..learn.step_pair import _read
                            mounts_by_hash[face.sha256] = _read(raw)
                    return measured[key]

                report["drive_interfaces"] = dict(
                    tool=measure_mount(drive.adapter.tool),
                    carriages={model: measure_mount(spec.carriage) for model, spec in drive.ratings.items()})
                if check := drive.adapter.built:
                    path = _source_path(policy, check.file, (".step", ".stp"))
                    adapter_export = _StepSources()[path, check.sha256]
                    inputs.append((path, check.sha256))
            if request.board.stack and len(request.board.interfaces) != 1:
                raise ValueError("select one complete riser reference per trial")
            for ref in request.board.interfaces:
                part = _source_path(policy, ref.file, (".step", ".stp"))
                data = _bytes(part, _LIMIT, ref.sha256)
                ends.append(measure_end(data, ref.outward))
                inputs.append((part, ref.sha256))
            solid = None
            if built := request.board.built:
                path = _source_path(policy, built.file, (".step", ".stp"))
                solid = _StepSources()[path, built.sha256]
                inputs.append((path, built.sha256))
            planned = request
            if row := request.board.product_row:
                from ..product_row import resolve_product_row

                sources = [(_source_path(policy, part.file, (".step", ".stp")), part.sha256)
                           for part in row.variants + row.shared]
                inputs.extend(sources)
                geometry = None
                if drive and drive.transfer:
                    from ..row_transfer import TransferGeometry

                    steps = [(_source_path(policy, item.file, (".step", ".stp")), item.sha256)
                             for item in drive.transfer.sources()]
                    inputs.extend(steps)
                    geometry = TransferGeometry(request.board, [path for path, _ in steps], mounts_by_hash)
                planned = resolve_product_row(request, report, ends, [path for path, _ in sources], geometry=geometry)
            if planned is not None:
                plan_board(planned, report, ends, solid)
                if drive and report["jobs"] and not row:
                    if not choose_drive(planned, report, [("fixed", report["board"]["pitch_mm"], planned.board.active)]):
                        report["jobs"] = []
                        report["board"]["issues"].append("drive_selection")
            stack = planned.board.stack if planned is not None else None
            retry_depth = (stack and stack.fastening and stack.fastening.alternative_thicknesses_mm
                           and report["board"]["issues"] == ["seat_depth"])
            if stack and (report["jobs"] or retry_depth):
                from ..riser_stack import plan_stack

                capture = request.board.stack.capture
                observed = _stack_capture(policy, capture, inputs) if capture else None
                sample = neighbors = None
                if stack.fastening and (cap := stack.fastening.sample):
                    path = _source_path(policy, cap.file, (".step", ".stp"))
                    sample = _StepSources()[path, cap.sha256]
                    inputs.append((path, cap.sha256))
                    if cap.tools and cap.tools.scene:
                        from ..learn.step_scene import _Placed

                        neighbors = _Placed(_StepSources())
                        for part in cap.tools.scene.neighbors:
                            key = (_source_path(policy, part.file, (".step", ".stp")), part.sha256)
                            inputs.append(key)
                            neighbors.sources[part.id] = (key, part.pose)
                plan_stack(planned, report, data, observed, built=solid, sample=sample, neighbors=neighbors)
                if row and row.probe and report["jobs"]:
                    from ..row_probe import plan_probe

                    exported = None
                    if check := row.probe.built:
                        path = _source_path(policy, check.file, (".step", ".stp"))
                        exported = _StepSources()[path, check.sha256]
                        inputs.append((path, check.sha256))
                    bridge = None
                    if row.probe.seating and (check := row.probe.seating.built):
                        path = _source_path(policy, check.file, (".step", ".stp"))
                        bridge = _StepSources()[path, check.sha256]
                        inputs.append((path, check.sha256))
                    plan_probe(planned, report, [path for path, _ in sources], exported,
                               rest_export=observed[4] if observed else None, bridge_export=bridge)
                    if row.probe.registration and report["probe"]["issues"]:
                        report["stack"]["issues"].append("registration_pair")
                        report["jobs"] = []
                        report.pop("assembly", None)
                        report.pop("assembly_drawing", None)
            if drive and report["jobs"]:
                mounts = None
                if adapter_export is not None or drive.trial:
                    selected = drive.ratings[report["drive"]["selected"]]
                    mounts = [_StepSources()[_source_path(policy, face.file, (".step", ".stp")), face.sha256]
                              for face in (drive.adapter.tool, selected.carriage)]
                finish_drive(planned, report, adapter_export, mounts)
                if drive.trial and not report["drive"]["issues"]:
                    from ..axis_trial import plan_trial

                    capture = _axis_capture(policy, drive, inputs, adapter_export) if drive.trial.capture else None
                    plan_trial(planned, report, mounts, capture)
            _check(all(_sha256(f) == digest for f, digest in inputs), "board source changed during planning")
        if observation:
            if observation.registration:
                _check(all(_sha256(path) == digest for path, digest in registered), "registered source changed")
            _check(_sha256(model) == observation.assembly_sha256 and _sha256(record) == observation.snapshot_sha256,
                   "module observation changed during planning")
        _check(_sha256(process) == request.process_sha256, "process changed during planning")
        return report
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read process or module interface") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "module board requires offline STEP geometry support") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError, ParseError, BadZipFile, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _registered_part(policy, ref):
    from ..learn.step_scene import _StepSources

    native = _source_path(policy, ref.native, (".sldprt",))
    _check(_sha256(native) == ref.native_sha256, "native component changed")
    return _StepSources()[_source_path(policy, ref.step, (".step", ".stp")), ref.sha256]


def _guide_records(policy, capture, *, component_count=None):
    guides = {}
    for field in ("structure", "interference"):
        path = _source_path(policy, getattr(capture, field), (".json",))
        item = json.loads(_bytes(path, 8 << 20, getattr(capture, field+"_sha256")))
        _check(isinstance(item, dict), "expected a guide assembly record")
        guides[field] = item
    hashes = guides["structure"].get("native_sha256")
    sizes = range(3, 7) if component_count is None else (1+component_count,)
    _check(isinstance(hashes, dict) and len(hashes) in sizes, "expected a guide assembly and its references")
    for name, digest in hashes.items():
        path = _source_path(policy, name, (".sldasm", ".sldprt"))
        _check(_sha256(path) == digest, "guide assembly file changed")
    return guides


def guide_travel(policy, request, substitution=None):
    from ..learn.guide_travel import check_guide_travel, diagnostic_trial, evaluate_correction, evaluate_profile

    try:
        pair = {k: _registered_part(policy, getattr(request, k)) for k in ("block", "rail")}
        if request.profile_check:
            from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy

            profile_pair = {k: BRepBuilderAPI_Copy(s).Shape() for k, s in pair.items()}
        result = check_guide_travel(**pair, start=request.start_mm, stop=request.stop_mm,
                                    reserve=request.end_reserve_mm)
        if request.correction:
            evaluate_correction(request, result, **pair)
        if request.profile_check:
            evaluate_profile(request, result, **profile_pair)
        if request.trial_no:
            records = _guide_records(policy, request.readback) if request.readback else {}
            diagnostic_trial(request, result, records)
        if substitution:
            from ..guide_substitution import substitute

            choices = {name: (_registered_part(policy, choice.block), _registered_part(policy, choice.rail))
                       for name, choice in substitution.choices.items()}
            fit = substitution.refit
            prior = _registered_part(policy, fit.prior) if fit else None
            local = _registered_part(policy, fit.saved) if fit and fit.saved else None
            checks = {k: _guide_records(policy, getattr(fit, k), component_count=3)
                      for k in ("start", "stop") if fit and getattr(fit, k)}
            result["substitution"] = substitute(request, substitution, pair, choices, prior, local, checks)
        return dict(result, basis=request.basis, sources={
            k: getattr(request, k).model_dump(exclude={"native", "step"}) for k in pair})
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read guide components") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "guide travel requires offline geometry support") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def buffer_rack(policy, line, study, rack):
    from ..buffer_rack import plan_rack
    from ..errors import CAPABILITY_UNSUPPORTED

    buffer = feed_buffer(policy, line, study)
    try:
        def read_components(cap):
            if cap:
                return _flat_capture(policy, cap, {"plate": cap.plate, "cup": cap.cup}, len(rack.stations)+1)

        def read_fingers(cap, count):
            if cap:
                return _flat_capture(policy, cap, {"plate": cap.plate, "cup": cap.cup, "finger": cap.finger},
                                     len(rack.stations)+1+count)

        bridge = guides = None
        if rack.grip and rack.grip.bridge_capture:
            bridge = _registered_part(policy, rack.grip.bridge_capture.export)
        if rack.grip and rack.grip.guide:
            guides = {key: _registered_part(policy, getattr(rack.grip.guide, key)) for key in ("block", "rail")}
            if capture := rack.grip.guide.readback:
                guides.update(_guide_records(policy, capture))
            if records := rack.grip.guide.contact_records:
                guides["contact_records"] = {k: _guide_records(policy, record) for k, record in records.items()}
        return plan_rack(line, study, rack, buffer, read_components(rack.capture),
                         read_components(rack.withdrawal_capture), read_fingers(rack.jaw_capture, 2),
                         read_fingers(rack.centering_capture, 4), bridge, guides)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "rack verification requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read rack geometry") from exc
    except (ValueError, KeyError, IndexError, TypeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def feed_buffer(policy, line, study):
    from ..feed_buffer import plan_buffer
    from ..errors import CAPABILITY_UNSUPPORTED

    report = process_line(policy, line)
    paths = [_source_path(policy, ref.file, (".step", ".stp")) for ref in study.products.values()]
    built = _source_path(policy, study.built.file, (".step", ".stp")) if study.built else None
    existing = _source_path(policy, study.existing.file, (".step", ".stp")) if study.existing else None
    try:
        result = plan_buffer(line, report, study, paths, built, existing)
        sources = [(path, item.sha256) for path, item in zip(paths, study.products.values(), strict=True)]
        if built:
            sources.append((built, study.built.sha256))
        if existing:
            sources.append((existing, study.existing.sha256))
        sources.append((_source_path(policy, line.process, (".pptx",)), line.process_sha256))
        _check(all(_sha256(path) == digest for path, digest in sources), "buffer input changed during planning")
        return result
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "buffer planning requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read buffer geometry") from exc
    except (ValueError, KeyError, IndexError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def product_family(policy, request):
    from ..model_payload import NativePayload
    from ..product_family import plan_family
    from ..errors import CAPABILITY_UNSUPPORTED

    process = _source_path(policy, request.process, (".pptx",))
    paths = [_source_path(policy, v.file, (".step", ".stp")) for v in request.variants]
    exports = {key: _source_path(policy, item.file, (".step", ".stp"))
               for key in ("built_guide", "built_base", "built_gauge", "built_end_plate", "built_pickup_plate")
               if (item := getattr(request, key))}
    try:
        duty = request.pickup_plate and request.pickup_plate.duty
        parts = duty.common_parts if duty else []
        common = [_source_path(policy, part.file, (".step", ".stp")) for part in parts]
        payloads = [*duty.payloads.values(), *(part.payload for part in parts)] if duty else []
        natives = [(_source_path(policy, src.native, (".sldprt",)), src.native_sha256)
                   for src in payloads if isinstance(src, NativePayload)]
        _check(all(_sha256(p) == digest for p, digest in natives), "native payload file changed")
        text, _ = read_slides(_bytes(process, 128 << 20, request.process_sha256), request.pages)
        report = plan_family(paths, text, request, exports=exports, common_paths=common)
        _check(_sha256(process) == request.process_sha256 and
               all(_sha256(p) == part.sha256 for p, part in zip(common, parts, strict=True)) and
               all(_sha256(p) == digest for p, digest in natives) and
               all(_sha256(path) == getattr(request, key).sha256 for key, path in exports.items()) and
               all(_sha256(p) == v.sha256 for p, v in zip(paths, request.variants, strict=True)),
               "product or process changed during planning")
        return report
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read product or process source") from exc
    except (ValueError, KeyError, IndexError, RuntimeError, ParseError, BadZipFile, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def intake(policy, product, process, snapshot, request):
    try:
        source = _source_path(policy, product, (".sldprt", ".sldasm"))
        slides = _source_path(policy, process, (".pptx",))
        record = _source_path(policy, snapshot, (".json",))
        row = json.loads(_bytes(record, 8 << 20, request.snapshot_sha256))
        info = _product(policy, source, row, request.product_sha256)
        paragraphs, draft = read_slides(_bytes(slides, 128 << 20, request.process_sha256),
                                        request.pages, request.flow_diagram)
        return compile_station_input(request, info, paragraphs, draft)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read station source") from exc
    except (ValueError, TypeError, RuntimeError, ParseError, BadZipFile, OverflowError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def station_supports(policy, product, process, snapshot, request, exports, batch, slide=None):
    report = intake(policy, product, process, snapshot, request)
    manifest = _source_path(policy, exports, (".json",))
    try:
        rows = TypeAdapter(list[ExportedOccurrence]).validate_json(
            _bytes(manifest, 4 << 20, batch.export_sha256))
        if len(rows) > 2048:
            raise ValueError("oversized export list")
        selected = {name for t in batch.tasks for name in t.alternatives}
        paths = {}
        for row in rows:
            if row.name not in selected:
                continue
            if any(ch in row.step for ch in ("/", "\\", ":")):
                raise ValueError("expected sibling STEP file name")
            path = _source_path(policy, str(manifest.parent / row.step), (".step", ".stp"))
            if path.parent != manifest.parent:
                raise ValueError("expected STEP in export folder")
            paths[row.name] = path
        result = plan_supports(request.project, report, rows, paths, batch)
        if slide:
            from ..learn.rest_slide import plan_slide
            from ..learn.step_scene import _StepSources

            sources, solids = _StepSources(), []
            for item in (slide.block, slide.rail):
                native = _source_path(policy, item.native, (".sldprt",))
                step = _source_path(policy, item.step, (".step", ".stp"))
                _check(_sha256(native) == item.native_sha256, "slide source digest changed")
                solids.append(sources[step, item.sha256])
            result["slide"] = plan_slide(request.project, result, slide, *solids)
            if slide.fixings and result["slide"]["assemblies"]:
                from ..learn.slide_service import assess_removal

                error = slide.refit.relative_x_error_mm if slide.refit else 0.
                result["slide"]["removal"] = assess_removal(result, paths, x_error=error)
                if slide.refit:
                    from ..learn.slide_refit import refit_seat

                    result["slide"]["refit"] = refit_seat(request.project, report, rows, paths, batch,
                                                         slide, solids, result)
        return dict(ok=True, **result)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read support geometry source") from exc
    except (ValueError, TypeError, RuntimeError, OverflowError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
