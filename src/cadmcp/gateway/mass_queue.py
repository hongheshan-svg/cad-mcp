"""Serial, resumable measurement of saved part configurations in the active workspace."""
from pydantic import Field

from ..changeset import _sha256
from ..errors import CHECKS_NOT_PASSED, TARGET_BUSY, CadError
from ..ir.common import Strict
from ..moving_mass import MovingMass, prepare_moving_mass
from ..part_comparison import MassFrame


class MassQueue(Strict):
    scope: MovingMass
    files: dict[str, str] = Field(min_length=1, max_length=2000, description="引用文件 SHA-256 到工作区零件文件名")
    limit: int = Field(default=8, strict=True, ge=1, le=64)


def collect(service, request: MassQueue):
    scope = request.scope
    session = service._session()
    target = service._target(session.target_id)
    with target.lock:
        initial = prepare_moving_mass(scope)
        if request.files.keys() - {leaf.referenced_sha256 for leaf in scope.occurrences}:
            raise ValueError("unreferenced file in measurement queue")
        paths = {}
        for digest, file in request.files.items():
            path = service._work_file(file, session=session)
            if path.suffix.lower() != ".sldprt" or _sha256(path) != digest:
                raise CadError(CHECKS_NOT_PASSED, "expected the referenced workspace part: " + file)
            paths[digest] = path
        queue = [r for r in initial["missing"] if not r.get("physical_required")]
        pending = {(r["sha256"], r["configuration"]) for r in queue}
        found = {}
        last_failure = {}
        for index, event in enumerate(session.history()):
            if event.get("op") == "moving_mass_rejected":
                args = event["args"]
                last_failure[args["sha256"], args["configuration"]] = index
                continue
            if event.get("op") != "measure_moving_mass":
                continue
            args = event["args"]
            key = args["sha256"], args["configuration"]
            if key not in pending or key[0] not in paths:
                continue
            frame = MassFrame.model_validate(event["result"]["mass_frame"])
            if (frame.sha256, frame.configuration) != key or found.setdefault(key, frame) != frame:
                raise CadError(CHECKS_NOT_PASSED, "conflicting measurement history")
        reused = len(found)
        failures = []
        paused = None
        attempts = 0
        # One rejected multi-body part must not starve the rest of a bounded batch.
        for row in sorted(queue, key=lambda r: last_failure.get((r["sha256"], r["configuration"]), -1)):
            digest, config = row["sha256"], row["configuration"]
            if (digest, config) in found or digest not in paths:
                continue
            if attempts >= request.limit:
                break
            path = paths[digest]
            if service._session() is not session or _sha256(path) != digest:
                raise CadError(CHECKS_NOT_PASSED, "session or part changed during measurement")
            attempts += 1
            try:
                result = service.measure_mass_frame(str(path), config)
            except CadError as exc:
                issue = dict(**row, error=exc.to_dict()["error"])
                if exc.code == TARGET_BUSY:
                    paused = issue
                    break
                if exc.code != CHECKS_NOT_PASSED:
                    raise
                session.log("moving_mass_rejected", dict(sha256=digest, configuration=config), issue)
                failures.append(issue)
                continue
            frame = MassFrame.model_validate(result["mass_frame"])
            if frame.sha256 != digest or frame.configuration != config:
                raise CadError(CHECKS_NOT_PASSED, "measurement identity changed")
            session.log("measure_moving_mass", dict(sha256=digest, configuration=config), result)
            found[digest, config] = frame
        if service._session() is not session or any(_sha256(p) != key for key, p in paths.items()):
            raise CadError(CHECKS_NOT_PASSED, "measurement inputs changed")
        combined = scope.model_copy(update={"frames": [*scope.frames, *found.values()]})
        review = prepare_moving_mass(combined)
        return dict(status="paused" if paused else review["status"], production_release=False,
                    measured=len(found)-reused, reused=reused, failures=failures, paused=paused,
                    collected=[f.model_dump(mode="json") for f in found.values()], review=review)
