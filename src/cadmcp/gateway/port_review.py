"""Read the exact intersection and port faces against the same native inputs."""
from __future__ import annotations

from ..errors import CadError, CHECKS_NOT_PASSED, SPEC_INVALID
from ..port_joint import PortSite, review_ports


def check_ports(service, assembly, required):
    if not required:
        raise CadError(SPEC_INVALID, "provide the independent port schedule")
    try:
        sites = [PortSite.model_validate(item) for item in required]
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    session = service._session()
    target = service._target(session.target_id)
    with target.lock:
        model = service._get(assembly, session=session)
        if model.kind != "assembly" or model.edited_outside_spec:
            raise CadError(SPEC_INVALID, "require a current registered assembly")
        models = service.models[session.id]
        adapter = target.adapter
        service._require_review_model_inputs(adapter, assembly, models, {k: m.deps for k, m in models.items()})
        ids = {key for site in sites for key in (site.body, site.fitting)}
        targets = service._bore_targets(session, adapter, models, model.resolved, ids)
        try:
            parts, inputs = service._read_site_inputs(session, adapter, model.file, targets, kind="port")
            if set(parts) != ids:
                raise ValueError("expected exactly the requested port occurrences")
            occurrences = {}
            for key in sorted(ids):
                row = {k: parts[key][k] for k in ("instance", "configuration", "transform_mm")}
                if not isinstance(row["configuration"], str) or not row["configuration"].strip():
                    raise ValueError(f"missing configuration for {key}")
                occurrences[key] = row
            report = service._interference_existing(session, adapter, model.file,
                                                    required={t[0] for t in targets.values()}, inputs=inputs)
            result = review_ports(sites, parts, report)
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"cannot verify native port evidence: {exc}") from exc
        return dict(ok=True, assembly=assembly, **result, interference=report, occurrences=occurrences)
