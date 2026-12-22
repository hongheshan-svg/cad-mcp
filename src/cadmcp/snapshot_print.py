"""Compare the inspected print with an independent cold read of the generated drawing."""
from .balloon_layout import _TIP_ERROR


def verify_print(proof, inspection):
    table, = inspection["bom_print_checks"]
    if table["page"] != 1 or table["status"] != "clear":
        raise ValueError("unconfirmed printed BOM table")
    rows = {str(row["item"]): row for row in proof["rows"]}
    fields = {"item", "part_no", "title", "qty", "material"}
    required = {(key, field) for key in rows for field in fields}
    for cell in table["content"]["cells"]:
        if cell["header"]:
            continue
        item, field = cell["item"], cell["field"]
        if (item, field) not in required:
            raise ValueError(f"unexpected or duplicate printed BOM field {item} {field}")
        expected = str(rows[item][field]).split()
        printed = cell.get("line_wrap", {}).get("text", cell.get("printed"))
        if (cell["status"] != "verified" or not isinstance(printed, str) or printed.split() != expected
                or not isinstance(cell["expected"], str) or cell["expected"].split() != expected):
            raise ValueError(f"printed BOM field differs after reopening: {item} {field}")
        required.remove((item, field))
    if required:
        raise ValueError(f"missing printed BOM fields {sorted(required)}")
    pins = inspection["pinned_bom_checks"]
    if pins.keys() != rows.keys():
        raise ValueError("printed balloon list differs after reopening")
    errors = []
    for item, row in rows.items():
        pin = pins[item]
        owner, = row["balloon_targets"]
        error = pin["printed_tip_error_mm"]
        bindings = sorted(zip(pin["instances"], pin["occurrences"], strict=True))
        if (bindings != sorted(zip(row["instances"], row["occurrences"], strict=True))
                or [pin["balloon_owner"]] != owner["occurrences"]
                or type(error) not in (float, int) or not 0 <= error <= _TIP_ERROR):
            raise ValueError(f"printed BOM balloon differs after reopening: {item}")
        errors.append(error)
    return dict(pdf_sha256=inspection["sha256"], configuration=inspection["assembly_configuration"],
                verified_cells=len(fields)*len(rows), max_tip_error_mm=max(errors))
