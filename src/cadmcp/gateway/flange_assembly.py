"""Session-bound import of three verified, independently staged fixture bodies."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, SPEC_INVALID, CadError
from ..flange_assembly import plan_flange_assembly
from ..learn.step_pair import _read
from ..learn.stepped_flange import compare
from .station_input import _bytes, _check
from .thread_review import _source_path


def plan(service, request, *, imports=None):
    def load(item):
        path = _source_path(service.policy, item.file, (".step", ".stp"))
        return _bytes(path, 8 << 20, item.sha256)

    try:
        return dict(ok=True, **plan_flange_assembly(request, load, imports=imports))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def prepare(service, request):
    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    if not callable(getattr(adapter, "import_step_part", None)):
        raise CadError(CAPABILITY_UNSUPPORTED, "requires standalone STEP part import")
    imports = {}
    result = plan(service, request, imports=imports)
    _check(result["assembly"] is not None and set(imports) == {"Plate", "Insert", "Screw"},
           "no complete stationary trial to prepare")
    with target.lock, TemporaryDirectory(dir=session.root, prefix=".flange-") as tmp:
        _check(service._session() is session, "change session switched")
        paths = {role: session.work/item["file"] for role, item in result["sources"].items()}
        existing = {path.name.casefold() for path in session.work.iterdir()}
        _check(all(path.name.casefold() not in existing and not path.is_symlink() for path in paths.values()),
               "component name already in use")
        for role, path in paths.items():
            item = result["sources"][role]
            dest = Path(tmp)/path.name
            step = dest.with_suffix(".step")
            data = imports[role]
            _check(sha256(data).hexdigest() == item["step_sha256"], "trial STEP changed")
            step.write_bytes(data)
            props = dict(PartNo=item["part_no"], Description=item["title"], Material=item["material"],
                         CADMCP_BOM_KIND=item["kind"], CADMCP_SourceSHA256=item["source_sha256"],
                         CADMCP_REVIEW="hold", DrawnBy="AI", Designer="AI")
            headroom = service.drawing_pool.require_document_headroom
            _check(service._session() is session, "change session switched")
            headroom(adapter, operation="build")
            adapter.import_step_part(step, dest, props)
            digest = _sha256(dest)
            headroom(adapter)
            info = adapter.read_component_source(dest, "file:"+dest.name)
            _check((info.part_no, info.title, info.kind, info.material) ==
                   (item["part_no"], item["title"], item["kind"], item["material"])
                   and bool(info.native_configuration), "imported component metadata mismatch")
            reopened = dest.with_suffix(".reopened.step")
            headroom(adapter)
            adapter.export_contact_step(dest, info.native_configuration, reopened)
            try:
                proof = compare(_read(data), _read(reopened.read_bytes()))
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, "cannot compare reopened "+role) from exc
            _check(proof["matched"] and _sha256(dest) == digest, "changed imported solid: "+role)
            item.update(native_sha256=digest, configuration=info.native_configuration, reopened=proof)
        created = []
        try:
            _check(service._session() is session, "change session switched")
            for role, path in paths.items():
                with path.open("xb") as out:
                    created.append(path)
                    out.write((Path(tmp)/path.name).read_bytes())
                _check(_sha256(path) == result["sources"][role]["native_sha256"], "changed native copy")
            session.log("prepare_flange_assembly", {"assembly": request.name}, result["sources"])
        except Exception:
            for path in created:
                path.unlink(missing_ok=True)
            raise
    return dict(result, imported=True, assembly_built=False)
