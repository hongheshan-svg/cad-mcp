"""Cross-check ordered assembly measurements against their requested interfaces."""


def site_mismatch(kind, sites, proof):
    """Return the first inconsistent measurement, including its one-based site number."""
    rows = proof.get("sites")
    if not isinstance(rows, list) or len(rows) != len(sites):
        return {"reason": "site_count"}
    used = set()

    def claim(part, family, hits):
        if not isinstance(hits, list) or len(hits) != 1 or type(hits[0]) is not int or hits[0] < 0:
            return False
        key = (part, family, hits[0])
        if key in used:
            return False
        used.add(key)
        return True

    for number, (site, row) in enumerate(zip(sites, rows), 1):
        def issue(reason):
            return {"site": number, "entry_mm": list(site.entry_mm), "reason": reason}

        if not isinstance(row, dict) or row.get("issues") != []:
            return issue("site_issues")
        if row.get("entry_mm") != list(site.entry_mm):
            return issue("entry_mm")
        matches = row.get("matches")
        if not isinstance(matches, dict):
            return issue("matches")
        if kind == "insert":
            if (row.get("seat") != site.seat or row.get("insert") != site.insert
                    or row.get("inward") != list(site.inward) or row.get("status") != "matched"):
                return issue("insert_identity")
            gap = row.get("gap_mm")
            if type(gap) not in (int, float) or not abs(gap) <= 1e-5:
                return issue("gap_mm")
            required = {"bore": (site.seat, "bore"), "body": (site.insert, "body"),
                        "bottom": (site.seat, "disk"), "contact": (site.insert, "disk"),
                        "outer": (site.insert, "disk")}
        else:
            if row.get("tap") != site.tap or row.get("plate") != site.plate:
                return issue("mounting_identity")
            required = {"drill": (site.tap, "wall"), "clearance": (site.plate, "wall")}
            if site.hole_type == "counterbore":
                required["seat"] = (site.plate, "wall")
            groove = row.get("clearance_groove")
            if site.clearance_groove:
                if (not isinstance(groove, dict) or groove.get("basis") != site.clearance_groove.basis
                        or groove.get("rejected") != [] or not claim(site.plate, "annulus", groove.get("shoulders"))):
                    return issue("clearance_groove")
            elif groove is not None:
                return issue("unexpected_groove")
            profile = row.get("drill_profile")
            if site.drill_profile:
                if (not isinstance(profile, dict) or profile.get("issues") != []
                        or not isinstance(profile.get("matches"), dict)):
                    return issue("drill_profile")
                for label in ("entrance", "end_cone", "bottom_disk"):
                    family = "disk" if label == "bottom_disk" else "cone"
                    if not claim(site.tap, family, profile["matches"].get(label)):
                        return issue(label)
            elif profile is not None:
                return issue("unexpected_profile")
        for label, (part, family) in required.items():
            if not claim(part, family, matches.get(label)):
                return issue(label)
        if matches.keys() != required.keys():
            return issue("unexpected_faces")
    return None
