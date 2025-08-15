# pytest_assertlog.py
from __future__ import annotations
import reprlib
import threading
import typing as t
import pytest
import pathlib
import re

TL = threading.local()
_cached_values: dict[str, tuple[str, str]] = {}  # nodeid -> (left_repr, right_repr)

ASSERTS_DIR = pathlib.Path("asserts")


def _format_value(v: t.Any) -> str:
    # bytes-like: dump full hex + a copy-paste Python expression
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        hx = b.hex()
        return (
            f"<bytes len={len(b)}> hex:\n{hx}\n"
            f"python:\nbytes.fromhex('{hx}')\n"
        )
    # everything else: full repr (no reprlib -> no truncation)
    try:
        return repr(v) + "\n"
    except Exception as e:
        return f"<unreprable {type(v).__name__}: {e}>\n"


def pytest_configure(config: pytest.Config) -> None:
    # repr limiter so huge values don't explode your files
    r = reprlib.Repr()
    r.maxstring = r.maxother = 200
    config._assertlog_repr = r  # type: ignore[attr-defined]

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item):
    TL.nodeid = item.nodeid
    try:
        yield
    finally:
        TL.nodeid = None

def pytest_assertrepr_compare(config: pytest.Config, op: str, left: t.Any, right: t.Any):
    """Cache the reprs of left/right on comparison assertion failures."""
    nodeid = getattr(TL, "nodeid", "<unknown>")
    r: reprlib.Repr = config._assertlog_repr  # type: ignore[attr-defined]
    _cached_values[nodeid] = (left, right)
    return None  # keep normal pytest assertion output

def _prefix_until_gt(longreprtext: str) -> str:
    """Return longreprtext up to (but not including) the first line starting with '>'."""
    lines = longreprtext.splitlines()
    out_lines = []
    for line in lines:
        out_lines.append(line)
        if line.lstrip().startswith(">"):
            break
    return "\n".join(out_lines)

def _sanitize_filename(nodeid: str) -> str:
    """
    Turn a nodeid like 'tests/test_codecs.py::TestETSI232Codec::test_02_encode_encrypt[1-ETSI232]'
    into a safe filename.
    """
    return re.sub(r"[^A-Za-z0-9_.-]", "_", nodeid) + ".txt"

def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.when != "call" or not report.failed:
        return

    nodeid = report.nodeid
    left_val, right_val = _cached_values.get(nodeid, ("<left-unknown>", "<right-unknown>"))

    # get full longreprtext
    lr = report.longrepr
    longtext = getattr(lr, "longreprtext", None)
    if not isinstance(longtext, str):
        longtext = str(lr)

    prefix = _prefix_until_gt(longtext)

    # make sure asserts directory exists
    ASSERTS_DIR.mkdir(parents=True, exist_ok=True)
    filename = ASSERTS_DIR / _sanitize_filename(nodeid)

    # write file
    with filename.open("w") as f:
        f.write(f"NODEID: {nodeid}\n")
        f.write(f"LEFT:\n")
        f.write(str(left_val))
        f.write("\n")
        f.write(f"RIGHT:\n")
        f.write(str(right_val))
        f.write("\n")
        f.write("==== longrepr (up to '>') ====\n")
        f.write(prefix)
        f.write("\n==== end ====\n")

    _cached_values.pop(nodeid, None)
