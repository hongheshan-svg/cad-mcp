"""Run the expensive geometry once per delivery condition, then compare the stage options locally."""
from hashlib import sha256
import json
from uuid import uuid4

from ..errors import CadError, SPEC_INVALID
from ..pin_stage import StageStudy, derive, evaluate, rank
from .clevis_design import _request, plan
from .pitch_design import _encoded
from .station_input import _bytes, _check
from .thread_review import _source_path
from .trunnion import _unique


def _put(path, value):
    raw = _encoded(value)
    digest = sha256(raw).hexdigest()
    with path.open("xb") as stream:
        stream.write(raw)
    return dict(file=str(path), sha256=digest)


def _load(policy, ref, size):
    return json.loads(_bytes(_source_path(policy, ref["file"], (".json",)), size, ref["sha256"]),
                      object_pairs_hook=_unique)


def _gauge(folder, option, row, cache):
    from ..learn.floating_head import witness

    head = option.coupling.head
    travel = row["coupling"]["travel_mm"]
    key = _encoded([head.model_dump(mode="json", exclude={"basis"}), travel])
    if key not in cache:
        raw, proof = witness(head, travel)
        path = folder/f"gauge-{len(cache)}.step"
        with path.open("xb") as stream:
            stream.write(raw)
        _bytes(path, 8 << 20, proof["sha256"])
        cache[key] = dict(file=str(path), **proof)
    return cache[key]


def compare(service, file, digest):
    policy = service.policy
    source = dict(file=file, sha256=digest)
    try:
        study = StageStudy.model_validate(_load(policy, source, 2 << 20))
        base, _ = _request(policy, study.reference.file, study.reference.sha256)
        folder = policy.workspace_root.resolve()/("pin-stages-"+uuid4().hex)
        specs = {key: derive(base, study.duty, condition) for key, condition in study.variants.items()}
        folder.mkdir(parents=True)
        variants = {}
        rows = {}
        gauges = {}
        for index, (key, condition) in enumerate(study.variants.items()):
            spec = specs[key]
            request = _put(folder/f"variant-{index}.json", spec.model_dump(mode="json"))
            review = plan(service, request["file"], request["sha256"])
            data = _load(policy, review, 16 << 20)
            _check(data["source_sha256"] == request["sha256"] and data["request"] == spec.model_dump(mode="json"),
                   "pin stage request changed")
            variants[key] = dict(request=request, review=review)
            for name, option in condition.options.items():
                if review.get("dwell_screened"):
                    row = evaluate(option, study.duty, spec, data["finger"])
                    if option.coupling:
                        row["gauge"] = _gauge(folder, option, row, gauges)
                else:
                    row = dict(screened=False, issues=["feed_not_screened", *review.get("dwell_issues", [])],
                               missing=[], purchase_authorized=False, production_release=False)
                rows[name] = dict(variant=key, **row)
        ranking = rank(study, rows)
        _load(policy, source, 2 << 20)
        _request(policy, study.reference.file, study.reference.sha256)
        for case in variants.values():
            _load(policy, case["request"], 2 << 20)
            _load(policy, case["review"], 16 << 20)
        for gauge in gauges.values():
            _bytes(_source_path(policy, gauge["file"], (".step",)), 8 << 20, gauge["sha256"])
        holds = sorted({i for case in variants.values() for i in case["review"]["issues"]})
        common = dict(status="hold", assembly_issues=holds, currency=study.currency, ranking=ranking,
                      pending=["supplier_data", "mounted_envelopes", "pressure_distribution", "guide_moments",
                               "loss_of_energy_test", "service_life", "native_validation"],
                      production_release=False, purchase_authorized=False, movement_authorized=False)
        ref = _put(folder/"comparison.json", dict(source=source, variants=variants, rows=rows, **common))
        _load(policy, ref, 16 << 20)
        problems = {k: v["issues"]+v["missing"] for k, v in rows.items() if not v["screened"]}
        return dict(**ref, **common, variants=len(variants), candidates=len(rows), rejected=problems,
                    screened=[k for k, v in rows.items() if v["screened"]])
    except (KeyError, TypeError, ValueError, RuntimeError, ArithmeticError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, f"invalid pin stage study: {str(exc)[:320]}") from exc


def detail(service, file, digest, option):
    policy = service.policy
    path = _source_path(policy, file, (".json",))
    _check(path.name == "comparison.json" and path.parent.name.startswith("pin-stages-")
           and path.parent.parent == policy.workspace_root.resolve(), "expected a stage comparison")
    try:
        data = _load(policy, dict(file=file, sha256=digest), 16 << 20)
        study = StageStudy.model_validate(_load(policy, data["source"], 2 << 20))
        row = data["rows"][option]
        key = row["variant"]
        case = data["variants"][key]
        base, _ = _request(policy, study.reference.file, study.reference.sha256)
        variant = study.variants[key]
        spec = derive(base, study.duty, variant)
        raw = _load(policy, case["request"], 2 << 20)
        report = _load(policy, case["review"], 16 << 20)
        _check(raw == spec.model_dump(mode="json") == report["request"]
               and report["source_sha256"] == case["request"]["sha256"], "pin stage request mismatch")
        if gauge := row.get("gauge"):
            step = _source_path(policy, gauge["file"], (".step",))
            _check(step.parent == path.parent, "gauge outside comparison")
            _bytes(step, 8 << 20, gauge["sha256"])
        if case["review"].get("dwell_screened"):
            expected = evaluate(variant.options[option], study.duty, spec, report["finger"])
            _check(bool(gauge) == bool(variant.options[option].coupling)
                   and _encoded({k: v for k, v in row.items() if k != "gauge"}) == _encoded(dict(variant=key, **expected)),
                   "pin stage evidence mismatch")
        else:
            _check(not row["screened"], "trial requires a screened dwell")
        review = case["review"]
        return dict(option=option, evidence=row, review={k: review[k] for k in ("file", "sha256", "issues")},
                    trial_request=case["request"] if row["screened"] else None, status="hold",
                    purchase_authorized=False, movement_authorized=False, production_release=False)
    except (KeyError, ValueError, TypeError, RecursionError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, "invalid pin stage option or evidence") from exc
