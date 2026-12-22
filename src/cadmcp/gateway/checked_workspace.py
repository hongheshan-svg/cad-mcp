"""Preflight pinned workspace parts offline and compare cold CAD exports inside the batch."""
from pathlib import Path
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, SPEC_INVALID
from ..ir.assembly_resolve import SourceInfo
from ..ir.resolve import Box, ResolvedRef
from ..learn.step_change import _difference
from ..learn.step_pair import _bounds, _read
from .station_input import _check
from .step_change import _load


class WorkspaceParts:
    def __init__(self, svc, session, adapter):
        self.svc, self.session, self.adapter = svc, session, adapter
        self.parts = {}
        self.verified = {}

    def _path(self, source, expected):
        ref = Path(source.removeprefix("file:"))
        if ref.anchor or ".." in ref.parts or ref.suffix.casefold() != self.adapter.ext["part"].casefold():
            raise CadError(SPEC_INVALID, "checked workspace sources require relative native part paths")
        path = self.session.work/ref
        _check(path.is_file() and not path.is_symlink() and path.resolve() == path
               and _sha256(path) == expected.sha256, f"unavailable or changed workspace part {ref}")
        return path

    def plan(self, spec, refs):
        files = [c for c in spec.components if c.source.startswith("file:")]
        if not files and not refs:
            return {}, {}
        if set(refs) != {c.source for c in files} or not all(c.expected_native for c in files):
            raise CadError(SPEC_INVALID, "each file: part requires expected_native and a matching workspace_steps entry")
        if self.adapter.cad != "solidworks" or not callable(getattr(self.adapter, "export_contact_step", None)):
            raise CadError(CAPABILITY_UNSUPPORTED, "checked native part comparison requires SolidWorks")
        info, rows = {}, {}
        for component in files:
            source, expected = component.source, component.expected_native
            ref = refs[source]
            try:
                path = self._path(source, expected)
                if source not in self.parts:
                    shape = _read(_load(self.svc.policy, ref))
                    box = Box(*(x for pair in zip(*_bounds(shape)) for x in pair))
                    # This is only an offline layout estimate. BOM properties and
                    # the selected configuration are read again from the real part.
                    part = SourceInfo(source, "part", path.stem, path.stem, None, 0., box,
                                      {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0., 0., 0.))},
                                      native_configuration=expected.configuration)
                    self.parts[source] = (expected, ref, part)
                known, step, info[source] = self.parts[source]
                _check((expected, ref) == (known, step), f"conflicting versions for {source}")
                rows[source] = dict(sha256=expected.sha256, configuration=expected.configuration,
                                    step_sha256=ref.sha256, native_verified=False)
            except ImportError as exc:
                raise CadError(CAPABILITY_UNSUPPORTED, "offline STEP geometry required") from exc
            except (OSError, RuntimeError, ArithmeticError, ValueError) as exc:
                raise CadError(SPEC_INVALID, f"cannot preflight {source}: {exc}") from exc
        return info, rows

    def contacts(self, resolved, rows, warnings):
        from ..learn.assembly_contacts import inspect_contacts

        return inspect_contacts(resolved.instances, rows, warnings,
                                lambda key: _load(self.svc.policy, self.parts[key][1]))

    def prepare(self, rows):
        for source, row in rows.items():
            expected, ref, _ = self.parts[source]
            path = self._path(source, expected)
            if source not in self.verified:
                self.svc.drawing_pool.require_document_headroom(self.adapter)
                self.adapter.require_cold_external_references({path})
                _check(not self.adapter.saved_model_links(path), f"{source}: expected an independent native part")
                with TemporaryDirectory(dir=self.session.root, prefix=".compare-") as tmp:
                    back = Path(tmp)/"saved.step"
                    self.adapter.export_contact_step(path, expected.configuration, back)
                    self._path(source, expected)
                    _check(back.is_file() and not back.is_symlink() and 0 < back.stat().st_size <= 32 << 20,
                           f"{source}: missing or invalid native export")
                    before = _read(_load(self.svc.policy, ref))
                    after = _read(back.read_bytes())
                    delta = _difference(before, after)
                    if not delta["same_solid"]:
                        raise CadError(CHECKS_NOT_PASSED, f"{source}: native shape differs from planned STEP",
                                       details=dict(source=source, comparison=delta))
                    self.verified[source] = dict(reopened_step_sha256=_sha256(back), comparison=delta)
            row.update(self.verified[source])

    def saved(self, spec, rows, measured):
        proof = measured.get("saved_workspace_occurrences", {})
        names = proof.get("occurrences", {})
        versions = proof.get("verified_versions", {})
        fixed = proof.get("placements", {}).get("fixed", [])
        used = set()
        for item in self.svc._models()[spec.name].resolved.instances:
            source = item.source.source
            if source not in rows:
                continue
            row = rows[source]
            key, name = item.id, names.get(item.id)
            version = dict(sha256=row["sha256"], configuration=row["configuration"])
            _check(measured.get("source") == "cad" and name and name not in used and versions.get(key) == version
                   and (not item.expect_fixed or key in fixed), f"{key}: unconfirmed saved native occurrence")
            used.add(name)
            row.setdefault("occurrences", {})[key] = name
        for source, row in rows.items():
            _check(row.get("occurrences"), f"{source}: no saved native instance")
            row["native_verified"] = True

    def recheck(self, rows):
        for source in rows:
            expected, ref, _ = self.parts[source]
            self._path(source, expected)
            _load(self.svc.policy, ref)
