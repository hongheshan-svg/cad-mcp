"""Read CATIA DMU contacts and clashes without modifying the saved product."""
from __future__ import annotations

import math
from pathlib import Path
from uuid import uuid4

from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from ...ir.assembly_resolve import same_frame
from .assembly import FRAME_TOLERANCE, _frame, _items, insert_occurrence, reference_document

BETWEEN_ALL = 0
CONTACT_AND_CLASH = 0
CLASH, CONTACT = 0, 1
DESIGN_MODE = 2


def _inventory(adapter, leaves):
    files = {Path(row["file"]) for row in leaves}
    loaded = adapter._loaded()
    by_number, placeholders = {}, set()
    for file in sorted(files):
        if file not in loaded:
            raise CadError(NATIVE_ERROR, f"CATIA clash source is not loaded from disk: {file}")
        product = loaded[file].Product
        number = str(product.PartNumber).strip().casefold()
        if other := by_number.get(number):
            raise CadError(CAPABILITY_UNSUPPORTED, f"CATIA clash cannot resolve distinct files sharing part number {number!r}: "
                                                   f"{other.name} and {file.name}")
        by_number[number] = file
        if file.stem.casefold() == f"ph_{number}" and str(product.Nomenclature).endswith("（占位）"):
            placeholders.add(file)
    return {row["instance"] for row in leaves if Path(row["file"]) in placeholders}


def _analysis_product(adapter, product, leaves):
    product.PartNumber = f"CADMCP_DMU_{uuid4().hex}"
    rows = {}
    for index, row in enumerate(leaves, start=1):
        # Each native alias identifies a single occurrence even when an entire subassembly is repeated.
        alias = f"CADMCP_Occurrence_{index}"
        rows[alias] = row
        insert_occurrence(product.Products, alias, Path(row["file"]), row["transform"])
    product.ApplyWorkMode(DESIGN_MODE)
    product.Update()
    actual = {str(item.Name): item for item in _items(product.Products)}
    if product.Products.Count != len(rows) or actual.keys() != rows.keys():
        raise CadError(NATIVE_ERROR, "CATIA clash analysis has a different occurrence set")
    for alias, row in rows.items():
        item = actual[alias]
        _, source = reference_document(item)
        if (source != Path(row["file"]) or not item.HasAMasterShapeRepresentation()
                or not same_frame(_frame(adapter, item), row["transform"], FRAME_TOLERANCE)):
            raise CadError(NATIVE_ERROR, f"CATIA clash analysis did not load the native shape and pose of {row['instance']}")
    return rows


def _instance_name(product, inventory):
    alias = str(product.Name)
    row = inventory.get(alias)
    if row is None or reference_document(product)[1] != Path(row["file"]):
        raise CadError(NATIVE_ERROR, f"CATIA clash returned an unidentified occurrence: {alias}")
    return row["instance"]


def _conflicts(product, inventory, placeholders):
    clashes = product.GetTechnologicalObject("Clashes")
    clash = clashes.Add()
    clash.ComputationType = BETWEEN_ALL
    clash.InterferenceType = CONTACT_AND_CLASH
    clash.Compute()
    rows = clash.Conflicts
    collisions, contacts, uncertain = {}, set(), set()
    for conflict in _items(rows):
        pair = tuple(sorted(_instance_name(item, inventory) for item in (conflict.FirstProduct, conflict.SecondProduct)))
        if pair[0] == pair[1]:
            raise CadError(NATIVE_ERROR, "CATIA clash returned a conflict of an occurrence with itself")
        kind = int(conflict.Type)
        if kind == CONTACT:
            contacts.add(pair)
        elif kind == CLASH:
            depth = abs(float(conflict.Value))
            if not math.isfinite(depth):
                raise CadError(NATIVE_ERROR, "CATIA clash returned a non-finite penetration length")
            if depth:
                collisions[pair] = max(depth, collisions.get(pair, 0))
            else:
                uncertain.add(pair)
        else:
            raise CadError(NATIVE_ERROR, f"CATIA returned unexpected clash result type {kind}")

    def result(pair):
        return {"components": list(pair), **({"placeholder": True} if placeholders.intersection(pair) else {})}

    return {"native_conflict_count": int(rows.Count),
            "interferences": [{**result(pair), "penetration_mm": collisions[pair]} for pair in sorted(collisions)],
            "contacts": [result(pair) for pair in sorted(contacts - collisions.keys() - uncertain)],
            "unconfirmed_interferences": [{**result(pair), "reason": "zero_native_penetration"}
                                          for pair in sorted(uncertain - collisions.keys())]}


def measure_clash(adapter, report):
    leaves = report["leaf_instances"]
    placeholders = _inventory(adapter, leaves)
    details = {"native_conflict_count": 0, "interferences": [], "contacts": [], "unconfirmed_interferences": []}
    if len(leaves) > 1:
        analysis = adapter.app.Documents.Add("Product")
        try:
            inventory = _analysis_product(adapter, analysis.Product, leaves)
            details = _conflicts(analysis.Product, inventory, placeholders)
        finally:
            analysis.Close()
    return {"method": "catia_dmu_clash", "precision": "tessellated", "checked_instances": len(leaves),
            "placeholder_instances": sorted(placeholders), **details}
