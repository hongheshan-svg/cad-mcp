"""Stage a re-opened, geometry-checked gripper copy for a four-instance trial."""
from contextlib import ExitStack
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED
from ..jaw_contact import _difference, drive_differences
from ..jaw_fit import EPS, _expected_finger
from ..learn.step_leaf import _measure
from ..learn.step_pair import _read
from .station_input import _bytes, _check, parallel_jaws, translation_cycle
from .thread_review import _source_path


def prepare(service, request):
    return _prepare(service, request, pose=False)


def prepare_pose(service, request):
    return _prepare(service, request, pose=True)


def _prepare(service, request, *, pose):
    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    if not callable(getattr(adapter, "build_contact_drive", None)):
        raise CadError(CAPABILITY_UNSUPPORTED, "target cannot stage a translated gripper")
    if pose:
        spec = request.gripper_trial
        _check(spec is not None, "provide a gripper_trial")
        plan = translation_cycle(service.policy, request)["gripper_trial"]
        _check(not plan["pose_blockers"] and "assembly" in plan, "resolve gripper pose blockers before staging")
        refs = {(r.native_sha256, r.configuration): r for r in spec.exports}
        drive_key = (plan["drive_copy"]["source_sha256"], plan["drive_copy"]["configuration"])
        drive = refs[drive_key]
        originals = {session.work/Path(row["file"]).name: refs[row["sha256"], row["configuration"]]
                     for row in plan["sources"]}
        base, = [path for path, ref in originals.items() if ref == drive]
        inputs = {path: ref.native_sha256 for path, ref in originals.items()}
        log_name, log_args = "prepare_gripper_pose", {"stage": spec.stage, "drive": spec.drive}
    else:
        _check(request.contact and not request.contact.readback, "request one new contact trial without its readback")
        report = parallel_jaws(service.policy, request)
        _check("contact" in report and not report["issues"], "resolve pickup issues before staging contact")
        plan = report["contact"]
        product = request.pickup.products[request.contact.product].source
        drive = request.drive
        base = session.work/Path(drive.native).name
        work = session.work/Path(product.native).name
        pad = session.work/"StepJaw.SLDPRT"
        inputs = {base: drive.native_sha256, work: product.native_sha256, pad: None}
        log_name, log_args = "prepare_jaw_contact", {"product": plan["product"]}

    def data(ref):
        return _bytes(_source_path(service.policy, ref.step, (".step", ".stp")), 32 << 20, ref.sha256)

    try:
        original = []
        _measure(3, data(drive), _capture=original)
        with target.lock, TemporaryDirectory(dir=session.root, prefix=".contact-") as tmp:
            root = Path(tmp)
            _check(service._session() is session, "change session switched")
            dest = session.work/"ContactDrive.SLDPRT"
            _check(not dest.is_symlink() and not any(f.name.casefold() == dest.name.casefold()
                                                     for f in session.work.iterdir()), "contact drive exists")
            def check_inputs():
                for path, digest in inputs.items():
                    _check(path.is_file() and not path.is_symlink() and path.resolve().parent == session.work.resolve(),
                           "expected staged trial source: "+path.name)
                    current = _sha256(path)
                    _check(not digest or digest == current, "trial input changed: "+path.name)
                    inputs[path] = current

            check_inputs()
            source = root/base.name
            copy = root/dest.name
            shutil.copyfile(base, source)
            with adapter.single_project() as pid, adapter.project_memory(pid), ExitStack() as cleanup:
                cleanup.callback(adapter.release_project_references, pid)

                def export(path, config):
                    service.drawing_pool.require_document_headroom(adapter, operation="readback")
                    step = root/(path.name+".step")
                    adapter.export_contact_step(path, config, step)
                    return step.read_bytes()

                service.drawing_pool.require_document_headroom(adapter, operation="build")
                adapter.require_idle_readback("jaw contact trial")
                if pose:
                    geometry = {path.name: _difference(_read(export(path, ref.configuration)), _read(data(ref)))
                                for path, ref in originals.items() if path != base}
                    _check(max(geometry.values()) <= EPS, "unexpected installed finger or product geometry")
                    geometry = dict(installed=geometry)
                else:
                    info = adapter.read_component_source(pad, "file:"+pad.name)
                    _check(info.part_no == request.part_no, "finger part number mismatch")
                    geometry = dict(finger=_difference(_read(export(pad, info.native_configuration)),
                                                       _expected_finger(report["parameters"])),
                                    product=_difference(_read(export(work, product.configuration)), _read(data(product))))
                    _check(max(geometry.values()) <= EPS, "unexpected finger or product geometry")
                service.drawing_pool.require_document_headroom(adapter, operation="build")
                built = adapter.build_contact_drive(source, copy, plan["drive_copy"])
                moved = []
                _measure(3, export(copy, drive.configuration), _capture=moved)
                errors = drive_differences(original, moved, plan["drive_copy"])
                _check(max(errors) <= EPS and _sha256(copy) == built["sha256"], "drive translation mismatch")
                adapter.require_idle_readback("completed contact trial")
            check_inputs()
            result = dict(plan, ok=True, file=dest.name, native_sha256=built["sha256"],
                          volume_errors_mm3=dict(**geometry, drive=errors))
            result["staged_sha256" if pose else "sources"] = {k.name: v for k, v in inputs.items()}
            stream = dest.open("xb")
            try:
                with stream, copy.open("rb") as content:
                    shutil.copyfileobj(content, stream)
                _check(_sha256(dest) == built["sha256"], "published contact drive changed")
                session.log(log_name, log_args, result)
            except Exception:
                dest.unlink(missing_ok=True)
                raise
            return result
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, IndexError) as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
