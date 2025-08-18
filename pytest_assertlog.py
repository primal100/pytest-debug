# pytest_assertlog.py
from __future__ import annotations
import pathlib, re, threading, typing as t, base64, dataclasses
import pytest

TL = threading.local()
_cached: dict[str, tuple[t.Any, t.Any, str]] = {}  # nodeid -> (left_obj, right_obj, op)
ASSERTS_DIR = pathlib.Path("asserts")

# Tuning knobs
MAX_DIFFS = 500
MAX_DEPTH = 20
TRUNC_SCALAR = 10_000  # repr truncation for individual scalar values in diff lines

# ---------------- core hooks ----------------

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item):
    TL.nodeid = item.nodeid
    try:
        yield
    finally:
        TL.nodeid = None

def pytest_assertrepr_compare(config: pytest.Config, op: str, left: t.Any, right: t.Any):
    # store RAW objects so we can render losslessly
    _cached[getattr(TL, "nodeid", "<unknown>")] = (left, right, op)
    return None

def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.when != "call" or not report.failed:
        return

    nodeid = report.nodeid
    left_obj, right_obj, op = _cached.get(nodeid, ("<left-unknown>", "<right-unknown>", "<op-unknown>"))

    lr = report.longrepr
    longtext = getattr(lr, "longreprtext", None)
    if not isinstance(longtext, str):
        longtext = str(lr)
    prefix = _prefix_until_gt(longtext)

    ASSERTS_DIR.mkdir(parents=True, exist_ok=True)
    filename = ASSERTS_DIR / _sanitize_filename(nodeid)

    # Build deep diff
    diffs: list[str] = []
    _deep_diff(left_obj, right_obj, "$", diffs, seen=set(), depth=0)

    with filename.open("w", encoding="utf-8") as f:
        f.write(f"NODEID: {nodeid}\n")
        f.write(f"OP: {op}\n")

        f.write("LEFT (full):\n")
        f.write(_format_full(left_obj))
        f.write("RIGHT (full):\n")
        f.write(_format_full(right_obj))

        f.write("==== DEEP DIFF ====\n")
        if diffs:
            for line in diffs[:MAX_DIFFS]:
                f.write(line + "\n")
            if len(diffs) > MAX_DIFFS:
                f.write(f"... ({len(diffs)-MAX_DIFFS} more differences omitted)\n")
        else:
            f.write("(no structural differences found or values equal)\n")

        f.write("==== longrepr (up to '>') ====\n")
        f.write(prefix)
        f.write("\n==== end ====\n")

    _cached.pop(nodeid, None)

# ---------------- helpers ----------------

def _prefix_until_gt(longreprtext: str) -> str:
    out = []
    for line in longreprtext.splitlines():
        out.append(line)
        if line.lstrip().startswith(">"):
            break
    return "\n".join(out)

def _sanitize_filename(nodeid: str) -> str:
    # make nodeid filesystem-safe
    return re.sub(r"[^A-Za-z0-9_.-]", "_", nodeid) + ".txt"

def _short_repr(v: t.Any) -> str:
    try:
        s = repr(v)
    except Exception as e:
        s = f"<unreprable {type(v).__name__}: {e}>"
    if len(s) > TRUNC_SCALAR:
        s = s[:TRUNC_SCALAR] + f"... <truncated {len(s)-TRUNC_SCALAR} chars>"
    return s

def _format_full(v: t.Any) -> str:
    # Full value dump: bytes get lossless forms, everything else repr()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return str(v) + "\n"
    return _short_repr(v) + "\n"

# ---- type helpers

def _is_mapping(x: t.Any) -> bool:
    try:
        from collections.abc import Mapping
        return isinstance(x, Mapping)
    except Exception:
        return False

def _is_sequence(x: t.Any) -> bool:
    try:
        from collections.abc import Sequence
        # strings/bytes are treated as scalars, not sequences
        return isinstance(x, Sequence) and not isinstance(x, (str, bytes, bytearray, memoryview))
    except Exception:
        return False

def _as_mapping(x: t.Any) -> t.Mapping[t.Any, t.Any] | None:
    if _is_mapping(x):
        return t.cast(t.Mapping[t.Any, t.Any], x)
    if dataclasses.is_dataclass(x):
        try:
            return dataclasses.asdict(x)
        except Exception:
            pass
    d = getattr(x, "__dict__", None)
    if isinstance(d, dict):
        return d
    return None

# ---- bytes diff

def _bytes_first_diff(a: bytes, b: bytes) -> int | None:
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i
    if len(a) != len(b):
        return n  # diverge at end
    return None

def _hex_window(b: bytes, idx: int, radius: int = 8) -> str:
    start = max(0, idx - radius)
    end = min(len(b), idx + radius + 1)
    return " ".join(f"{x:02x}" for x in b[start:end])

# ---- deep diff

def _deep_diff(a: t.Any, b: t.Any, path: str, out: list[str], *, seen: set[tuple[int,int]], depth: int) -> None:
    if len(out) >= MAX_DIFFS:
        return
    if depth > MAX_DEPTH:
        out.append(f"{path}: <max depth {MAX_DEPTH} reached>")
        return

    # Fast equality check (handles many scalars/containers cheaply)
    try:
        if a == b:
            return
    except Exception:
        pass

    # Cycle guard
    key = (id(a), id(b))
    if key in seen:
        out.append(f"{path}: <cycle detected>")
        return
    seen.add(key)

    # Bytes-like
    if isinstance(a, (bytes, bytearray, memoryview)) and isinstance(b, (bytes, bytearray, memoryview)):
        A, B = bytes(a), bytes(b)
        idx = _bytes_first_diff(A, B)
        if idx is not None:
            out.append(f"{path}: bytes differ at offset {idx} (len {len(A)} vs {len(B)})")
            out.append(f"{path}: left  [{max(0, idx-8)}:{min(max(len(A), len(B)), idx+9)}] = {_hex_window(A, idx)}")
            out.append(f"{path}: right [{max(0, idx-8)}:{min(max(len(A), len(B)), idx+9)}] = {_hex_window(B, idx)}")
        else:
            # equal but previous equality compare failed (rare)
            return
        return

    # Mapping / object with fields
    ma = _as_mapping(a)
    mb = _as_mapping(b)
    if ma is not None and mb is not None:
        keys = set(ma.keys()) | set(mb.keys())
        for k in sorted(keys, key=lambda x: str(x)):
            if len(out) >= MAX_DIFFS:
                break
            in_a = k in ma
            in_b = k in mb
            child_path = (
                f"{path}.{k}" if isinstance(k, str) and k.isidentifier()
                else f"{path}[{_short_repr(k)}]"
            )
            if in_a and not in_b:
                out.append(f"{child_path}: key only on LEFT -> {_short_repr(ma[k])}")
            elif in_b and not in_a:
                out.append(f"{child_path}: key only on RIGHT -> {_short_repr(mb[k])}")
            else:
                _deep_diff(ma[k], mb[k], child_path, out, seen=seen, depth=depth+1)
        return

    # Sequences (list/tuple/range, but not str/bytes)
    if _is_sequence(a) and _is_sequence(b):
        len_a, len_b = len(a), len(b)
        min_len = min(len_a, len_b)
        for i in range(min_len):
            if len(out) >= MAX_DIFFS:
                break
            if a[i] != b[i]:
                _deep_diff(a[i], b[i], f"{path}[{i}]", out, seen=seen, depth=depth+1)
        if len_a != len_b and len(out) < MAX_DIFFS:
            out.append(f"{path}: length differ -> left {len_a}, right {len_b}")
        return

    # Sets
    if isinstance(a, set) and isinstance(b, set):
        only_left = sorted(a - b)
        only_right = sorted(b - a)
        if only_left:
            out.append(f"{path}: only in LEFT -> {_short_repr(only_left)}")
        if only_right:
            out.append(f"{path}: only in RIGHT -> {_short_repr(only_right)}")
        return

    # Fallback: show type/value difference
    if type(a) is not type(b):
        out.append(f"{path}: type differ -> {type(a).__name__} vs {type(b).__name__}")
    out.append(f"{path}: value differ -> LEFT={_short_repr(a)} | RIGHT={_short_repr(b)}")
