"""Cold verification of one generated ArcMate plate in the caller's guarded SW session."""
import math
import re
from pathlib import PureWindowsPath

from ...changeset import _sha256
from .bend_readback import _isolated, _markers
from .executor import MM, SW_ZH_CN_MATERIALS, release_document_references
from .plate import _cylindrical_faces, _exact_box


def _properties(ops, path, part):
    props = {}
    for op in ops:
        if op.op == "set_custom_properties":
            props.update(op.args["properties"])
    if (not all(re.fullmatch("[0-9a-f]{64}", props.get(key, ""))
                for key in ("CADMCP_SOURCE_SHA256", "CADMCP_SPEC_SHA256"))
            or part.name != "ArcMateReview_"+props["CADMCP_SPEC_SHA256"][:16]
            or path.name != part.name+".SLDPRT" or path.is_symlink()
            or ops[0].op != "new_document" or ops[0].args["kind"] != "part"
            or [op.op for op in ops].count("save_as") != 1 or ops[-1].op != "save_as"
            or ops[-1].args != dict(name=part.name, ext=".SLDPRT")
            or props.get("DesignedBy") != "AI" or props.get("CADMCP_REVIEW") != "hold"
            or props.get("PartNo") != part.part_no or props.get("Description") != part.title
            or props.get("Material") != part.material):
        raise ValueError("ArcMate trial file or property binding mismatch")
    return props


def _expected(part):
    groups = {h.name: h for h in part.holes}
    if (part.base_type != "extrude" or not part.profile or part.profile.shape != "rect"
            or part.profile.data["corner_radius"] or part.bosses or part.pockets or part.finishes
            or len(part.holes) != 2 or set(groups) != {"Pass", "Fasten"}
            or not groups["Pass"].plain_through_hole or len(groups["Pass"].instances) != 1
            or groups["Pass"].instances[0].uv != (0., 0.) or groups["Fasten"].type != "tapped"
            or any(not h.through or not h.instances or h.face != "top" or h.at is not None
                   or h.csink or h.cbore or h.slot or h.drill_point_depth for h in part.holes)):
        raise ValueError("expected an ArcMate plate with a passage and through pilots")
    # The material removed is the tap drill, not the thread major diameter.
    b = part.bbox
    bounds = [b.xmin, b.ymin, b.zmin, b.xmax, b.ymax, b.zmax]
    width, height, thickness = b.size
    cuts = [(i.uv, math.pi*(h.drill/2)**2) for h in part.holes for i in h.instances]
    area = width*height - sum(a for _, a in cuts)
    volume = area*thickness
    if area <= 0 or not math.isclose(volume, part.volume_mm3, rel_tol=1e-8):
        raise ValueError("ArcMate plate volume inconsistent with pilot holes")
    center = [(width*height*(bounds[i]+bounds[i+3])/2-sum(p[i]*a for p, a in cuts))/area
              for i in range(2)] + [(b.zmin+b.zmax)/2]
    return groups, bounds, dict(volume_mm3=volume, center_mm=center)


def _holes(ex, body, groups, bounds):
    # Enumerate from the actual solid. Group by owning cut, not feature/face order.
    cylinders = 0
    planes = 0
    for raw in body.GetFaces() or ():
        face = ex._qi(raw, "Face2")
        surface = ex._qi(face.GetSurface(), "Surface")
        if surface.IsCylinder():
            cylinders += 1
        elif surface.IsPlane():
            planes += 1
        else:
            raise ValueError("unexpected ArcMate surface")
    measured = []
    depth = [bounds[2], bounds[5]]
    for name, group in groups.items():
        walls = list(_cylindrical_faces(ex, body, name))
        cylinders -= len(walls)
        for instance in group.instances:
            matches = [wall for wall in walls if math.dist(wall[0], instance.uv) <= 1e-5
                       and math.dist(wall[1], depth) <= 1e-5 and abs(wall[2]-group.drill) <= 1e-5]
            if not matches or not math.isclose(sum(w[3] for w in matches),
                    math.pi*group.drill*(depth[1]-depth[0]), rel_tol=1e-6, abs_tol=1e-5):
                raise ValueError(f"ArcMate {name} missing full through wall at {instance.uv}")
            # Some kernels split one full cylinder into two half faces.
            for wall in matches:
                walls.remove(wall)
            xy, span, diameter, _ = matches[0]
            measured.append(dict(name=name, center_mm=xy, depth_bounds_mm=span,
                                 diameter_mm=diameter, radius_mm=diameter/2))
        if walls:
            raise ValueError(f"unexpected ArcMate {name} walls")
    if cylinders or planes != 6:
        raise ValueError("unexpected ArcMate stock faces")
    return measured


def _threads(ex, model, group):
    # Check native annotations separately. Never roll back a read-only part to
    # AccessSelections, so this does not certify each annotation's selected edge.
    threads = []
    for i in range(1, len(group.instances)+1):
        name = f"{group.name}_CT{i}"
        # IPartDoc.FeatureByName returns an untyped IDispatch in SW 2024.
        feature = ex._qi(model.FeatureByName(name), "Feature")
        if (feature is None or feature.Name != name
                or list(feature.IsSuppressed2(ex._k("swThisConfiguration", 1), None) or ()) != [False]):
            raise ValueError(f"missing ArcMate cosmetic thread {name}")
        error = feature.GetErrorCode2()
        if (error[0] if isinstance(error, tuple) else error) != 0:
            raise ValueError(f"ArcMate cosmetic thread feature error: {name}")
        data = ex._qi(feature.GetDefinition(), "CosmeticThreadFeatureData")
        if (not data or data.DiameterType != ex._k("swCosmeticThread_MajorDiameter", 2)
                or data.ThreadCallout != group.size_label+"-6H" or not math.isclose(
                    data.Diameter/MM, group.nominal, abs_tol=1e-5, rel_tol=0)):
            raise ValueError(f"wrong ArcMate cosmetic thread {name}")
        # InsertCosmeticThread3 uses swCosmeticEndConditions_e. A through
        # pilot can still have a blind cosmetic feature of the full thickness.
        end = data.EndCondition
        if end == ex._k("swEndConditionBlind", 0):
            depth = data.BlindDepth/MM
            depth_source = "BlindDepth"
        elif end == ex._k("swEndConditionThrough", 2):
            depth = group.depth
            depth_source = "through_pilot"
        else:
            raise ValueError(f"unexpected ArcMate thread end condition: {name}")
        if not math.isclose(depth, group.depth, rel_tol=0, abs_tol=1e-5):
            raise ValueError(f"incomplete ArcMate cosmetic thread depth: {name}")
        threads.append(dict(name=name, callout=data.ThreadCallout, diameter_mm=data.Diameter/MM,
                            end_condition=end, depth_mm=depth, depth_source=depth_source))
    return threads


def _material(ex, model, part, configuration, before, geometry):
    # A custom property and Body2.GetMassProperties(1.) cannot attest the
    # saved material. Compare the native assignment and mass to measure_mass.
    count = ex.model.GetConfigurationCount()
    if count < 1:
        raise ValueError("missing ArcMate material configuration")
    name, database = model.GetMaterialPropertyName2("" if count == 1 else configuration, "")
    _, mapped = ex.material_map.get(part.material, ("SOLIDWORKS Materials", part.material))
    aliases = (mapped, SW_ZH_CN_MATERIALS.get(mapped))
    catalog = PureWindowsPath(database or "").name
    previous = before.get("material_database") or ""
    if (not name or name not in aliases or not before.get("material") or before["material"] not in aliases
            or before.get("mapped_grade") != part.material or not catalog or not previous
            or catalog.casefold().removesuffix(".sldmat") != previous.casefold().removesuffix(".sldmat")):
        raise ValueError("ArcMate material or database changed")
    mass = ex._qi(ex.model.Extension.CreateMassProperty(), "MassProperty")
    if (not mass or not mass.UseSystemUnits or mass.OverrideMass or mass.OverrideCenterOfMass
            or before.get("override_mass") is not False):
        raise ValueError("ArcMate requires unmodified native mass properties in SI units")
    kg, volume = float(mass.Mass), float(mass.Volume)
    if not (math.isfinite(kg) and math.isfinite(volume) and kg > 0 and volume > 0):
        raise ValueError("invalid ArcMate native mass")
    actual = dict(mass_kg=kg, density_kg_m3=kg/volume, volume_mm3=volume*1e9)
    # Both sessions can be using the same incorrectly edited material library.
    if not math.isclose(actual["density_kg_m3"], part.density, rel_tol=1e-6):
        raise ValueError("ArcMate material density differs from the drawing specification")
    if (not math.isclose(actual["volume_mm3"], geometry["volume_mm3"], rel_tol=1e-6)
            or any(not math.isclose(value, before.get(key, math.nan), rel_tol=1e-6)
                   for key, value in actual.items())):
        raise ValueError("ArcMate native mass, density or volume changed")
    return dict(material=name, material_database=catalog, mapped_grade=part.material,
                override_mass=False, **actual)


def check_digest(path, expected):
    if path.is_symlink() or not path.is_file() or not path.stat().st_size or _sha256(path) != expected:
        raise ValueError("saved ArcMate part changed")


def _document(adapter, ex, path, configuration=None, properties=None):
    try:
        if properties is not None:
            _markers(ex.model, properties)
        return _isolated(adapter, ex, path, configuration)
    except ValueError as exc:
        raise ValueError(f"ArcMate document verification failed: {exc}") from exc


def check_current(adapter, ex, path, proof):
    _document(adapter, ex, path, proof["configuration"])
    check_digest(path, proof["part_sha256"])


def reopen(adapter, ex, path, ops, guard, *, part):
    """guard() must check the original unlocked, exclusive, idle host and memory."""
    guard()
    props = _properties(ops, path, part)
    groups, expected, mass = _expected(part)
    if path.resolve() != ex.out_dir.resolve()/path.name:
        raise ValueError("ArcMate output outside this run")
    if (ex.readback.get("cosmetic_thread_errors")
            or ex.readback.get("cosmetic_threads") != len(groups["Fasten"].instances)):
        raise ValueError("incomplete ArcMate cosmetic threads before save")
    before = dict(ex.readback)
    digest = _sha256(path)
    configuration = _document(adapter, ex, path, properties=props)
    check_digest(path, digest)
    guard()
    if _document(adapter, ex, path) != configuration:
        raise ValueError("ArcMate configuration changed before unload")
    release_document_references(ex)
    adapter.unload_generated([path])
    guard()
    if adapter.sw.GetDocumentCount() or adapter._open_documents():
        raise ValueError("ArcMate unload requires an empty desktop")
    check_digest(path, digest)
    ex.op_open_document(str(path), readonly=True, configuration=configuration)
    guard()
    _document(adapter, ex, path, configuration, props)
    model = ex._qi(ex.model, "PartDoc")
    bodies = model.GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise ValueError("expected one ArcMate solid")
    body = ex._qi(bodies[0], "Body2")
    bounds = [v/MM for v in _exact_box(ex, body)]
    if not math.dist(bounds, expected) <= 1e-5:
        raise ValueError("ArcMate stock bounds changed")
    holes = _holes(ex, body, groups, expected)
    threads = _threads(ex, model, groups["Fasten"])
    measured = ex.op_verify_port_body(**mass)
    material = _material(ex, model, part, configuration, before, measured)
    proof = dict(status="verified", readonly=True, configuration=configuration,
                 part_sha256=digest, spec_sha256=props["CADMCP_SPEC_SHA256"],
                 source_sha256=props["CADMCP_SOURCE_SHA256"], solid_count=1, bounds_mm=bounds,
                 holes=holes, cosmetic_threads=threads, thread_edges_verified=False,
                 native_material=material, **measured)
    guard()
    check_current(adapter, ex, path, proof)
    return proof
