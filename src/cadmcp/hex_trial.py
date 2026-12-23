"""Turn verified external hex placements into a distinct trial assembly, retaining the plate jobs."""


def compare_import(source, reopened):
    """Reject order-dependent intersections, including coincident faces with incompatible trims."""
    from .learn.step_pair import _common, _volume
    from .learn.step_sections import _compare_solid

    try:
        forward = _compare_solid(source, reopened)
        reverse = _compare_solid(reopened, source)
    except ValueError as exc:
        return dict(matched=False, reason=str(exc), source_mm3=_volume(source), rebuilt_mm3=_volume(reopened),
                    common_mm3=_common(source, reopened), reverse_common_mm3=_common(reopened, source))
    delta = abs(forward["common_mm3"]-reverse["common_mm3"])
    if delta > forward["numerical_epsilon_mm3"] or forward["matched"] != reverse["matched"]:
        forward.update(matched=False, reason="inconsistent reverse STEP comparison")
    elif not forward["matched"]:
        forward.update(reason="solid difference exceeds numerical tolerance")
    return dict(forward, reverse_common_mm3=reverse["common_mm3"])


def review_hex_import(source, reopened, requirement=None):
    """Do not use matching flat dimensions or small residuals to override a solid mismatch."""
    from .learn.fastener_step import _features
    from .learn.step_trims import sample_trims

    report = compare_import(source, reopened)
    if not report["matched"]:
        report["trim_samples"] = {}
        for key, body in (("source", source), ("reopened", reopened)):
            try:
                report["trim_samples"][key] = sample_trims(body)
            except (ValueError, RuntimeError, ArithmeticError) as exc:
                report["trim_samples"][key] = dict(unavailable=str(exc))
    if requirement or not report["matched"]:
        try:
            bands = _features(reopened)[-1]
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            report.update(matched=False, flat_bands_unavailable=str(exc))
        else:
            report["reopened_flat_bands"] = bands
            if requirement:
                margin = bands["longest_mm"]-requirement["minimum_mm"]
                report["flat_screen"] = dict(**requirement, margin_mm=margin, tool_fit_verified=False)
                if margin < 0:
                    report.update(matched=False, flat_short=True)
    return report
