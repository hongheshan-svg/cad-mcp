"""Verify the generated bend part from disk, before its drawing can consume it."""
import math
import re
from pathlib import Path

from ...changeset import _sha256
from .bend_arc import measure_bend
from .executor import release_document_references


def check_binding(ops, fields, plan):
    props = ops[2].args["properties"]
    if ([op.op for op in ops] != ["new_document", "set_units", "set_custom_properties",
                                  "sketch_on_plane", "sketch_polyline_3d", "revolve", "rebuild",
                                  "collect_feature_errors", "verify_port_body", "save_as"]
            or ops[0].args["kind"] != "part" or ops[5].args.get("feature") != "BendArc"
            or ops[5].args.get("cut") is not False or not ops[5].args.get("bend")
            or any(not re.fullmatch("[0-9a-f]{64}", props.get("CADMCP_"+tag+"_SHA256", ""))
                   for tag in ("SPEC", "SOURCE", "ARC"))
            or props["CADMCP_SPEC_SHA256"] != plan["spec_sha256"]
            or ops[-1].args["name"] != "BendReview_"+plan["spec_sha256"][:24]
            or props.get("Designer") != "AI" or props.get("DesignedBy") != "AI"
            or props.get("CADMCP_REVIEW") != "hold"
            or any(fields.get(key) != value for key, value in props.items())):
        raise ValueError("bend review binding mismatch")


def check_target(ops, path, out, result):
    props = ops[2].args["properties"]
    # The CLI keeps the source digest separately from the two compiled stages.
    for key, tag in (("product", "SOURCE"), ("spec", "SPEC"), ("arc", "ARC")):
        if key+"_sha256" in result and result[key+"_sha256"] != props["CADMCP_"+tag+"_SHA256"]:
            raise ValueError(f"bend {key} digest differs from trial")
    if (not re.fullmatch(r"BendReview_[0-9a-f]{24}\.SLDPRT", path.name)
            or path.resolve() != out.resolve()/path.name or path.is_symlink()
            or ops[-1].args != dict(name=path.stem, ext=".SLDPRT")):
        raise ValueError("invalid generated bend target")


def check_digest(path, expected):
    if (path.is_symlink() or not path.is_file() or not path.stat().st_size
            or _sha256(path) != expected):
        raise ValueError("saved bend file changed")


def _isolated(adapter, ex, path, configuration=None):
    resident = adapter._open_documents()
    doc = ex.model
    name = doc.ConfigurationManager.ActiveConfiguration.Name
    if (set(resident) != {path.resolve()} or adapter.sw.GetDocumentCount() != 1
            or ex.saved_path != path or Path(doc.GetPathName()).resolve() != path.resolve()
            or not doc.GetTitle() or doc.GetTitle() != resident[path.resolve()].GetTitle()
            or doc.GetSaveFlag() or resident[path.resolve()].GetSaveFlag() or not name or not name.strip()
            or (configuration is not None and (configuration != name or not doc.IsOpenedReadOnly()))):
        raise ValueError("bend part path, configuration, read-only state or isolation changed")
    return name


def _markers(doc, properties):
    manager = doc.Extension.CustomPropertyManager("")
    for key, expected in properties.items():
        status, raw, resolved, evaluated, linked = manager.Get6(key, False)
        if status != 2 or not evaluated or linked or raw != expected or resolved != expected:
            raise ValueError(f"bend part property mismatch: {key}")


def _feature(ex, revolve):
    feat = ex._qi(ex.model, "PartDoc").FeatureByName(revolve["feature"])
    if (feat is None or feat.Name != "BendArc" or feat.GetTypeName2() != "Revolution"
            or list(feat.IsSuppressed2(ex._k("swThisConfiguration", 1), None) or ()) != [False]):
        raise ValueError("missing or suppressed bend revolution")
    error = feat.GetErrorCode2()
    if (error[0] if isinstance(error, tuple) else error) != 0:
        raise ValueError("bend revolution has a feature error")
    definition = ex._qi(feat.GetDefinition(), "RevolveFeatureData2")
    if not definition or not definition.IsBossFeature() or definition.IsThinFeature():
        raise ValueError("expected a solid bend revolution")
    angle = math.degrees(definition.GetRevolutionAngle(True))
    if not math.isclose(angle, revolve["angle"], rel_tol=0, abs_tol=1e-6):
        raise ValueError("bend revolution angle changed")
    return dict(name=feat.Name, type=feat.GetTypeName2(), angle_deg=angle)


def check_current(adapter, ex, path, proof):
    _isolated(adapter, ex, path, proof["configuration"])
    check_digest(path, proof["part_sha256"])


def reopen(adapter, ex, path, ops, guard):
    props = ops[2].args["properties"]
    revolve = ops[5].args
    guard()
    digest = _sha256(path)
    _markers(ex.model, props)
    check_digest(path, digest)
    guard()
    configuration = _isolated(adapter, ex, path)
    # No COM wrappers from the prior document may survive this boundary.
    release_document_references(ex)
    adapter.unload_generated([path])
    guard()
    if adapter.sw.GetDocumentCount() or adapter._open_documents():
        raise ValueError("bend part did not unload into an empty desktop")
    check_digest(path, digest)
    ex.op_open_document(str(path), readonly=True, configuration=configuration)
    guard()
    _isolated(adapter, ex, path, configuration)
    _markers(ex.model, props)
    feature = _feature(ex, revolve)
    measured = measure_bend(ex, revolve["bend"])
    mass = ex.op_verify_port_body(**ops[-2].args)
    bounds = measured["bounds_mm"]
    if (bounds[2] >= 0 or abs(bounds[5]) > 1e-5 or mass["center_mm"][2] >= 0
            or not math.isclose(mass["volume_mm3"], measured["volume_mm3"], rel_tol=1e-7)):
        raise ValueError("bend sweep direction or body measurements changed")
    proof = dict(status="verified", readonly=True, configuration=configuration,
                 part_sha256=digest, spec_sha256=props["CADMCP_SPEC_SHA256"],
                 arc_sha256=props["CADMCP_ARC_SHA256"], source_sha256=props["CADMCP_SOURCE_SHA256"],
                 feature=feature, direction="-Z", solid_count=1, bounds_mm=bounds, **mass)
    check_current(adapter, ex, path, proof)
    return proof
