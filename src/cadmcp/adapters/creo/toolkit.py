"""cadmcp_tk（Creo TOOLKIT 异步程序）的 JSON-lines 客户端，协议见 docs/CREO_TOOLKIT.md §2。

每行一个 JSON；请求 {"id","cmd","args"}，应答 {"id","ok","result"|"error","code"}。
单线程同步调用：发一条、读到 id 相同的应答为止（丢弃 id 不符的残留应答）。
"""
from __future__ import annotations

import json
import math
import re
import socket
from typing import Any

from ... import platform_files
from ...errors import TARGET_UNAVAILABLE, CadError
from .edit import EQ_LINE, LENGTH_TO_MM, unit_factor
from .plate import POSITION_PREFIX, read_plate
from .shaft import RELATION_EPS, bind_shaft, read_shaft

START_HINT = ("先启动 Creo，再在同一台机器运行 `cadmcp_tk.exe --port 9057`（TOOLKIT 异步程序，"
              "编译与部署见 creo_toolkit/README.md、docs/CREO_TOOLKIT.md §5）；"
              "并确认 config.yaml 中 creo 目标的 toolkit.host/port 正确")


class ToolkitError(Exception):
    """服务端返回 ok=false。code 为 ProError 名或 BAD_ARGS / UNKNOWN_CMD / EXCEPTION。"""

    def __init__(self, code: str, message: str, cmd: str = ""):
        super().__init__(f"{cmd + ': ' if cmd else ''}{code}: {message}")
        self.code, self.message, self.cmd = code, message, cmd


class ToolkitClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 9057, timeout: float = 30):
        self.host, self.port, self.timeout = host, port, timeout
        self._sock: socket.socket | None = None
        self._buf = b""
        self._id = 0

    def connect(self) -> "ToolkitClient":
        if self._sock is not None:
            return self
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self._sock.settimeout(self.timeout)
        except OSError as e:
            self._sock = None
            raise CadError(TARGET_UNAVAILABLE, f"cannot reach cadmcp_tk at {self.host}:{self.port}: {e}",
                           hint=START_HINT) from None
        return self

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._buf = b""

    def __enter__(self) -> "ToolkitClient":
        return self.connect()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _readline(self) -> bytes:
        assert self._sock is not None
        while b"\n" not in self._buf:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("cadmcp_tk closed the connection")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line

    def call(self, cmd: str, **args: Any) -> dict[str, Any]:
        if self._sock is None:
            self.connect()
        self._id += 1
        rid = self._id
        line = json.dumps({"id": rid, "cmd": cmd, "args": args}, ensure_ascii=False, separators=(",", ":"))
        try:
            self._sock.sendall(line.encode("utf-8") + b"\n")  # type: ignore[union-attr]
            while True:
                resp = json.loads(self._readline().decode("utf-8"))
                if resp.get("id") == rid:
                    break
        except (OSError, ConnectionError) as e:
            self.close()
            raise CadError(TARGET_UNAVAILABLE, f"cadmcp_tk connection lost during {cmd}: {e}",
                           hint=START_HINT) from None
        if not resp.get("ok"):
            raise ToolkitError(str(resp.get("code", "EXCEPTION")), str(resp.get("error", "")), cmd)
        return resp.get("result") or {}


# 失败只记警告、不中断建模的命令（装饰螺纹首期服务端未实现；几何不受影响）
TK_NON_CRITICAL = {"feat.cosmetic_thread", "model.param_set"}


def _bind_thickness(creo, name: str, parameter: str, features: list[str], value_mm: float,
                    dimensions: dict[str, str]) -> dict[str, Any]:
    file = f"{name.lower()}.prt"
    symbols = [dimensions.get(feature, "") for feature in features]
    _bind_length_relations(creo, file, parameter, symbols, value_mm, "thickness")
    return {"parameter": parameter, "dimensions": dict(zip(features, symbols)), "value_mm": value_mm}


def _bind_length_relations(creo, file: str, parameter: str, symbols: list[str], value_mm: float, purpose: str) -> None:
    keys = {symbol.casefold() for symbol in symbols}
    if len(keys) != len(symbols) or parameter.casefold() in keys or any(
        not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", symbol) for symbol in symbols
    ):
        raise ValueError(f"Creo did not identify distinct native {purpose} dimensions: {symbols}")
    factor = unit_factor(creo.file_get_length_units(file_=file), LENGTH_TO_MM)
    units = {1.0: "mm", 10.0: "cm", 1000.0: "m", 25.4: "inch", 304.8: "foot"}.get(factor)
    if not units:
        raise ValueError(f"unknown Creo model length unit for {file}")
    # The parameter stores millimetres. Use a coefficient in model units so templates
    # with unit-insensitive relations also evaluate the same numeric dimension.
    expression = f"{parameter}[{units}]" if factor == 1 else f"{parameter}[{units}] / {factor:g}"
    existing = list(creo.file_relations_get(file_=file) or ())
    assigned = {match[1].casefold() for line in existing if (match := EQ_LINE.match(line))}
    if assigned & (keys | {parameter.casefold()}):
        raise ValueError(f"existing Creo relations already drive {parameter} or one of {symbols}")
    added = [f"{symbol} = {expression}" for symbol in symbols]
    creo.file_relations_set(file_=file, relations=[*existing, *added])
    saved = {"".join(line.split()).casefold() for line in creo.file_relations_get(file_=file) or ()}
    if any("".join(line.split()).casefold() not in saved for line in added):
        raise ValueError(f"Creo did not retain the {purpose} relations for {file}")
    creo.file_regenerate(file_=file)
    values = {row["name"].casefold(): float(row["value"]) * factor for row in creo.dimension_list_detail(file_=file) or ()
              if row.get("name", "").casefold() in keys}
    if any(not math.isclose(values.get(symbol.casefold(), math.inf), value_mm, rel_tol=0, abs_tol=1e-5) for symbol in symbols):
        raise ValueError(f"Creo {purpose} relations did not produce {value_mm:g} mm: {values}")


def _bind_hole_diameter(creo, name: str, parameter: str, feature: str, count: int, value_mm: float,
                        hole_dimensions: dict[str, list[str]], positioned=False, locations=None) -> dict[str, Any]:
    symbols = hole_dimensions.get(feature)
    if not isinstance(symbols, list) or len(symbols) != count or any(not isinstance(symbol, str) for symbol in symbols):
        raise ValueError(f"Creo returned {symbols!r} for the {count} hole diameters of {feature}")
    file = f"{name.lower()}.prt"
    existing = {row["name"].casefold() for row in creo.parameter_list(file_=file) or ()}
    if parameter.casefold() in existing:
        raise ValueError(f"The start part already defines {parameter}")
    creo.parameter_set(name=parameter, value=value_mm, type_="DOUBLE", file_=file)
    _bind_length_relations(creo, file, parameter, symbols, value_mm, "hole diameter")
    actual = [row for row in creo.parameter_list(file_=file) or () if row["name"].casefold() == parameter.casefold()]
    if len(actual) != 1 or actual[0]["type"].upper() != "DOUBLE" or not math.isclose(
        float(actual[0]["value"]), value_mm, rel_tol=0, abs_tol=1e-5
    ):
        raise ValueError(f"Creo did not retain the editable hole parameter {parameter}: {actual}")
    if positioned:
        rows = locations.get(feature)
        if (not isinstance(rows, list) or len(rows) != count or any(not isinstance(pair, list) or len(pair) != 2
                or any(not isinstance(key, str) or not re.fullmatch(r"[Dd][0-9]+", key) for key in pair) for pair in rows)):
            raise ValueError(f"Creo did not return two driving location dimensions per hole in {feature}")
        used = {s.upper() for s in symbols}
        for index, pair in enumerate(rows, 1):
            if len({*used, *(s.upper() for s in pair)}) != len(used) + 2:
                raise ValueError(f"Creo reused a driving dimension in {feature}")
            used.update(s.upper() for s in pair)
            key = POSITION_PREFIX + pair[0].upper()
            if key.casefold() in existing:
                raise ValueError(f"The start part already defines {key}")
            value = json.dumps([feature, index, pair], ensure_ascii=False, separators=(",", ":"))
            creo.parameter_set(name=key, value=value, type_="STRING", file_=file)
    return {"parameter": parameter, "dimensions": symbols, "value_mm": value_mm}


def run_tk_ops(tk: "ToolkitClient", ops: list, out_dir, name: str, *, creo=None) -> dict[str, Any]:
    """逐条执行 `tk.<cmd>` 计划（compile_part_tk 的输出）；oplog 格式与其他执行器一致 {i, op, args, ok, error, ms}。
    返回 {"status": ok|warnings|errors, "log", "warnings", "readback": {regen, features, path}}。"""
    import time
    import traceback
    from pathlib import Path

    out_dir = Path(out_dir)
    log: list[dict[str, Any]] = []
    warnings: list[str] = []
    readback: dict[str, Any] = {}
    dimensions: dict[str, str] = {}
    hole_dimensions: dict[str, list[str]] = {}
    hole_locations = {}
    status = "ok"

    def sub(v: Any) -> Any:
        if v == "$out_dir":
            return str(out_dir)
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        return v

    for i, op in enumerate(ops):
        t0 = time.perf_counter()
        rec: dict[str, Any] = {"i": i, "op": op.op, "args": op.args}
        cmd = op.op.removeprefix("tk.")
        try:
            if op.op == "creoson.bind_thickness" and creo is not None:
                res = _bind_thickness(creo, dimensions=dimensions, **op.args)
                readback["thickness_relation"] = res
            elif op.op == "creoson.bind_hole_diameter" and creo is not None:
                res = _bind_hole_diameter(creo, hole_dimensions=hole_dimensions, locations=hole_locations, **op.args)
                readback.setdefault("hole_diameter_relations", {})[op.args["feature"]] = res
            elif op.op == "creoson.bind_shaft" and creo is not None:
                res = bind_shaft(creo, dimensions=dimensions, diameters=hole_dimensions, **op.args)
                readback["shaft_relations"] = res
            elif op.op == "creoson.verify_shaft" and creo is not None:
                res = read_shaft(creo, tk, f"{op.args['name'].lower()}.prt")
                if res is None:
                    raise ValueError("Creo did not retain the native shaft controls")
                expected = readback["shaft_relations"]["parameters_mm"]
                if any(not math.isclose(res["parameters_mm"].get(key, math.inf), value, rel_tol=0, abs_tol=RELATION_EPS)
                       for key, value in expected.items()):
                    raise ValueError("Creo shaft controls did not retain the specified values")
                readback["shaft"] = res
            elif op.op == "creoson.verify_plate" and creo is not None:
                res = read_plate(creo, tk, f"{op.args['name'].lower()}.prt", design=op.args["design"])
                readback["plate"] = res
            elif op.op.startswith("tk."):
                res = tk.call(cmd, **{k: sub(v) for k, v in op.args.items()})
                if op.args.get("report_dimension"):
                    dimensions[op.args["feature"]] = res.get("dimension") or ""
                if op.args.get("report_diameters"):
                    hole_dimensions[op.args["feature"]] = res.get("diameters")
                if op.args.get("position_datums"):
                    hole_locations[op.args["feature"]] = res.get("positions")
            else:
                raise RuntimeError(f"unknown op {op.op!r}")
            rec.update(ok=True, result=res)
            if cmd == "model.regenerate":
                readback["regen"] = res
                if res.get("status") == "errors":
                    raise ValueError(f"Creo regeneration failed: {res.get('failed', [])}")
            elif cmd == "model.feature_status":
                readback["features"] = res.get("features", [])
            elif cmd == "model.save":
                readback["path"] = res.get("path")
            elif cmd == "asm.interference":  # 与 SW 执行器回读同形：{components, volume_mm3}
                readback["interferences"] = [{"components": list(p.get("components", [])),
                                              "volume_mm3": round(float(p.get("volume_mm3", 0)), 1)}
                                             for p in res.get("pairs", [])]
        except Exception as e:  # noqa: BLE001
            rec.update(ok=False, error=f"{type(e).__name__}: {e}", trace=traceback.format_exc(limit=3))
            if cmd in TK_NON_CRITICAL:
                warnings.append(f"{op.op} 失败（不影响几何）：{e}")
                status = "warnings" if status == "ok" else status
            else:
                status = "errors"
                rec["ms"] = round((time.perf_counter() - t0) * 1000)
                log.append(rec)
                break
        rec["ms"] = round((time.perf_counter() - t0) * 1000)
        log.append(rec)
    regen = readback.get("regen") or {}
    if status != "errors" and regen.get("status") == "errors":
        status = "errors"
    if status == "ok" and warnings:
        status = "warnings"
    (out_dir / f"{name}.oplog.json").write_text(json.dumps(log, ensure_ascii=False, indent=1, default=str),
                                                encoding="utf-8")
    platform_files.record(out_dir / f"{name}.oplog.json")
    return {"status": status, "log": log, "warnings": warnings, "readback": readback}
