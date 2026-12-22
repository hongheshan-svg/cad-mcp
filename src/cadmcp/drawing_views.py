"""Bind single-sheet view identities to the reviewed assembly and its placed models."""
from pathlib import Path

from .ir.assembly_resolve import same_frame
from .stepped_joint import _rigid_matrix


def view_plan(report, structure):
    if report["absent"] or any(r["status"] not in ("linked", "scope_review") for r in report["coverage"]):
        raise ValueError("resolve missing, unclassified or ambiguous sheets before checking views")
    unit = report["assembly"]
    rows = [(unit, unit["model"], structure["configuration"])]
    for r in report["coverage"]:
        if r["status"] == "linked":
            sheet, = r["matches"]
            rows.append((sheet, r["model"], r["configuration"]))
    files = {}
    plan = []

    def register(name, digest):
        if not name or name.casefold() in files:
            raise ValueError(f"ambiguous workspace filename: {name}")
        files[name.casefold()] = (name, digest)

    for path, digest in structure["native_sha256"].items():
        register(Path(path).name, digest)
    for sheet, model, config in rows:
        page, = sheet["sheet_names"]
        names = sheet["layout_views"]
        file = sheet["native_drawing"]
        if (not page or not names or not all(isinstance(n, str) and n.strip() for n in names)
                or len(names) != len(set(names)) or len(names) != sheet["printed_count"]):
            raise ValueError(f"{file}: incomplete native or printed views")
        if Path(sheet["model"]).name != Path(model).name:
            raise ValueError(f"{file}: model name differs from assembly")
        register(file, sheet["drawing_sha256"])
        plan.append(dict(drawing=file, model=Path(model).name, reviewed_model=sheet["model"],
                         configuration=config, sheet=page,
                         views=names, reviewed_pdf_sha256=sheet["pdf_sha256"], pending=sheet["pending"]))
    return dict(files.values()), plan


def compare_positions(saved, current, workspace):
    """Match occurrence paths, never the enumeration order of GetComponents."""
    def index(source, relocated):
        definitions = {tuple(row["path"]): row["definition"] for row in source["native"]}
        file, config = definitions.pop(()).rsplit("|", 1)
        root = Path(file)
        if (config != source["configuration"] or len(definitions) + 1 != len(source["native"]) or source["suppressed"]
                or (relocated and root != workspace / root.name)):
            raise ValueError("ambiguous or suppressed assembly structure")
        result = {}
        for row in source["locations"]:
            key = tuple(row["path"])
            if len(key) != 1 or definitions.pop(key) != row["definition"]:
                raise ValueError("pose differs from assembly occurrence")
            path, config = row["definition"].rsplit("|", 1)
            if relocated and Path(path) != workspace / Path(path).name:
                raise ValueError("loaded component is outside the workspace")
            result[key] = (Path(path).name, config, _rigid_matrix(row["matrix_mm"]))
        if not result or definitions:
            raise ValueError("missing occurrence poses")
        return root.name, source["configuration"], result

    name, config, expected = index(saved, False)
    actual_name, active, actual = index(current, True)
    if (name, config, expected.keys()) != (actual_name, active, actual.keys()):
        raise ValueError("loaded assembly or occurrence set changed")
    for key, item in expected.items():
        if item[:2] != actual[key][:2] or not same_frame(item[2], actual[key][2]):
            raise ValueError(f"{key}: component, configuration or placement changed")
    return len(actual)


def check_sheet(item, reading, workspace):
    file, views = item["drawing"], reading["views"]
    if (reading["sheet"] != item["sheet"] or len(views) != len(item["views"])
            or {v["name"] for v in views} != set(item["views"])):
        raise ValueError(f"{file}: view names or page changed")
    for view in views:
        if Path(view["model"]) != workspace / item["model"] or view["configuration"] != item["configuration"]:
            raise ValueError(f"{file} / {view['name']}: expected {item['model']} [{item['configuration']}], "
                             f"loaded {view['model']} [{view['configuration']}]")
    return dict(item, views=views)
