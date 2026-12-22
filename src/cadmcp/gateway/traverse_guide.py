"""Bind guide and actuator trials to authorised sources and an isolated SW change."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, SPEC_INVALID
from ..learn.step_pair import _read
from ..traverse_guide import crop_plan, verify_rail
from ..traverse_options import compare_layouts
from .station_input import _check, _part_export


def prepare_rail(service, request, options, guide):
    if guide.rail or guide.readback:
        raise CadError(SPEC_INVALID, "prepare a fresh trial without a cropped rail or readback")
    def build(adapter, source, copy, headroom, export):
        comparison = compare_layouts(request, options)
        stock = _read(_part_export(service.policy, guide.stock))
        plan, expected = crop_plan(request, comparison, guide, stock)
        source_check = verify_rail(stock, _read(export(source)))
        headroom("build")
        built = adapter.build_trial_rail(source, copy, plan)
        cut_check = verify_rail(expected, _read(export(copy)))
        return dict(native_sha256=built["sha256"], plan=plan, source_check=source_check, cut_check=cut_check)

    return _stage(service, guide.stock, "rail", "TrialRail.SLDPRT", "prepare_traverse_rail",
                  {"candidate": guide.candidate}, build)


def prepare_cylinder(service, trial):
    from ..cylinder_trial import cylinder_request, match_bodies, signature
    from ..learn.step_leaf import _measure

    def build(adapter, source, copy, headroom, export):
        solids, reopened, posed = [], [], []
        _measure(trial.body_count, _part_export(service.policy, trial.source), _capture=solids)
        _measure(trial.body_count, export(source), _capture=reopened)
        match_bodies(solids, [signature(s) for s in reopened])
        headroom("readback")
        native = adapter.cylinder_inventory(source, trial.source.configuration)
        request, group = cylinder_request(trial, solids, native)
        headroom("build")
        built = adapter.build_trial_cylinder(source, copy, request, trial.offset_mm)
        _measure(trial.body_count, export(copy), _capture=posed)
        from ..cylinder_poses import plan_cylinder_poses
        expected = next(p for p in plan_cylinder_poses(request)["poses"] if p["offset_mm"] == trial.offset_mm)
        _check(built["pose"] == expected, "unexpected cylinder translation")
        vector = expected["translation_mm"]
        order = match_bodies(solids, [signature(s) for s in posed], (group["rod"],), vector,
                             shifts={group["nut"]: expected.get("locknut_translation_mm", vector)})
        return dict(native_sha256=built["sha256"], request=request.model_dump(mode="json"),
                    group=group, reopened_body_order=order, inspection=built)

    return _stage(service, trial.source, "cylinder", "TrialCylinder.SLDPRT", "prepare_cylinder_pose",
                  trial.model_dump(include={"offset_mm", "trial_projection_mm"}, exclude_none=True), build)


@contextmanager
def _trial_directory(root, kind):
    """A Windows directory handle can outlive a successfully published native file."""
    published = None
    cleanup = {}
    try:
        with TemporaryDirectory(dir=root, prefix="."+kind+"-") as tmp:
            yield tmp, cleanup
            published = Path(tmp)
    except OSError as exc:
        if (published is None or getattr(exc, "winerror", None) != 32 or not exc.filename
                or Path(exc.filename) != published or published.is_symlink() or any(published.iterdir())):
            raise
        # Only the empty directory is still locked. Never retry the CAD operation.
        cleanup["cleanup_warning"] = dict(reason="empty_trial_directory_busy", directory=published.name)


def _stage(service, ref, kind, filename, operation, args, build):
    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    if not callable(getattr(adapter, "build_trial_"+kind, None)):
        raise CadError(CAPABILITY_UNSUPPORTED, "target cannot stage a trial "+kind)
    try:
        with target.lock, _trial_directory(session.root, kind) as (tmp, warnings):
            _check(service._session() is session, "change session switched")
            dest = session.work/filename
            base = session.work/Path(ref.native).name
            _check(not any(f.name.casefold() == dest.name.casefold() for f in session.work.iterdir()),
                   f"trial {kind} exists")
            _check(base.is_file() and not base.is_symlink() and base.resolve().parent == session.work.resolve()
                   and _sha256(base) == ref.native_sha256, "stage the registered stock in the active change")
            source, copy = Path(tmp)/base.name, Path(tmp)/dest.name
            shutil.copyfile(base, source)
            with adapter.single_project() as pid, adapter.project_memory(pid), ExitStack() as cleanup:
                cleanup.callback(adapter.release_project_references, pid)

                def headroom(action):
                    service.drawing_pool.require_document_headroom(adapter, operation=action)

                def export(path):
                    headroom("readback")
                    step = path.with_suffix(".step")
                    adapter.export_contact_step(path, ref.configuration, step)
                    return step.read_bytes()

                built = build(adapter, source, copy, headroom, export)
                _check(_sha256(copy) == built["native_sha256"], "copy changed during verification")
                adapter.require_idle_readback("completed "+kind+" trial")
            _check(service._session() is session and _sha256(base) == ref.native_sha256,
                   "stock or active change changed")
            result = dict(ok=True, file=dest.name, **built, configuration=ref.configuration,
                          motion_authorized=False, production_release=False, purchase_authorized=False)
            stream = dest.open("xb")
            try:
                with stream, copy.open("rb") as content:
                    shutil.copyfileobj(content, stream)
                _check(_sha256(dest) == built["native_sha256"], "trial changed during publication")
                session.log(operation, args, result)
            except Exception:
                dest.unlink(missing_ok=True)
                raise
        return {**result, **warnings}
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "trial requires offline geometry support") from exc
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, IndexError) as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
