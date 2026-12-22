"""Bring the saved model references of selected archives into one change workspace."""
from collections import deque
from hashlib import sha256
from pathlib import Path

from .adapters.base import CadAdapter
from .changeset import ChangeSession
from .errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, REF_NOT_FOUND, CadError
from .learn.records import solidworks_session_cache


def stage_saved_references(session: ChangeSession, adapter: CadAdapter, aliases: dict[Path, Path]
                           ) -> tuple[dict[str, str], dict[Path, set[Path]]]:
    by_source = {Path(source): relative for relative, source in session.source_paths.items()}
    pending = deque(by_source)
    imported: dict[str, str] = {}
    graph: dict[Path, set[Path]] = {}
    model_extensions = {adapter.ext[kind].casefold() for kind in ("part", "assembly")}
    while pending:
        owner = pending.popleft()
        relative = by_source[owner]
        if adapter.cad == "solidworks" and relative.lower().endswith(".sldprt") and hasattr(adapter, "saved_model_links"):
            links = adapter.saved_model_links(session.src / relative)
            if links:
                raise CadError(CAPABILITY_UNSUPPORTED, f"cannot verify external part links in {owner.name}",
                               details={"part": str(owner), "references": links},
                               hint="用 cad_inspect_sw_part_links 核对零件和装配。当前完整导入无法重绑并验证零件外部引用")
        saved = adapter.saved_reference_paths(session.src / relative, owner.parent)
        if saved is None:
            continue
        children = graph[session.work / relative] = set()
        for reference in sorted(saved):
            candidate = aliases.get(reference, reference)
            if candidate.suffix.casefold() not in model_extensions or solidworks_session_cache(str(candidate)):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{owner.name} references a model that cannot be imported: {reference}",
                               hint="用 reference_map 指向已核实的独立原生模型，再导入归档")
            session.policy.check_read(candidate)
            source = candidate.resolve()
            if not source.is_file():
                raise CadError(REF_NOT_FOUND, f"saved reference in {owner.name} could not be read: {reference}",
                               hint="用 reference_map 指向已核实的实际原件")
            if source != reference and reference not in aliases:
                aliases[reference] = source
            if source not in by_source:
                group = sha256(str(source.parent).encode("utf-8")).hexdigest()[:12]
                child = (Path("_references") / group / source.name).as_posix()
                session.add_source(source, child)
                by_source[source] = child
                imported[child] = str(source)
                pending.append(source)
            children.add(session.work / by_source[source])
    return imported, graph


def verify_saved_references(adapter: CadAdapter, graph: dict[Path, set[Path]]) -> None:
    for owner, expected in graph.items():
        current = adapter.saved_reference_paths(owner, owner.parent)
        if current is None or {path.resolve() for path in current} != expected:
            raise CadError(CHECKS_NOT_PASSED, f"{owner.name} did not save the verified work references",
                           details={"expected": sorted(map(str, expected)), "saved": sorted(map(str, current or ()))})
