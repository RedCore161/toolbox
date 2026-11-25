import ctypes
import os
from ctypes import wintypes

import pytest

from diskagent.jobs import PREFLIGHT, PreflightError, Problem, preflight_common, preflight_recycle
from diskagent.recyclebin import BinStatus, RecycleBinError

CHANGED = "changed since the last scan, rescan first"
NOT_FOUND = "not found, rescan first"
IN_USE = "in use by another program; close it (e.g. Outlook) and try again"
SCANNING = "a scan is running, wait for it to finish"


def problems(excinfo) -> set[tuple[str, str]]:
    return {(p.path, p.reason) for p in excinfo.value.problems}


def test_overlapping_selection_once(tree):
    folder = str(tree.root / "proj")
    inner = tree.write("proj/a.bin", 1000)
    tree.write("proj/sub/b.bin", 2000)
    tree.scan()
    assert preflight_common(tree.ctx, [folder, inner, folder.upper(), folder]) == [folder]
    assert preflight_common(tree.ctx, [inner, folder]) == [folder]


def test_changed_since_scan(tree):
    grown = tree.write("a.bin", 1000)
    gone = tree.write("b.bin", 1000)
    touched = tree.write("c.bin", 1000)
    slack = tree.write("d.bin", 1000)
    tree.scan()
    with open(grown, "ab") as f:
        f.write(b"more")
    os.remove(gone)
    st = os.stat(touched)
    os.utime(touched, (st.st_atime, st.st_mtime + 10))
    st = os.stat(slack)
    os.utime(slack, (st.st_atime, st.st_mtime + 1))  # within the 2 s timestamp slack
    new_folder = tree.root / "new"
    new_folder.mkdir()
    with pytest.raises(PreflightError) as exc:
        preflight_common(tree.ctx, [grown, gone, touched, slack, str(new_folder)])
    assert problems(exc) == {(grown, CHANGED), (gone, NOT_FOUND), (touched, CHANGED),
                             (str(new_folder), CHANGED)}
    assert preflight_common(tree.ctx, [slack]) == [slack]


def test_keep_refused(tree):
    vhdx = tree.write("AppData/Local/Docker/disk.vhdx", 1000)
    tree.write("AppData/other.bin", 1000)
    tree.scan()
    folder = str(tree.root / "AppData")
    with pytest.raises(PreflightError) as exc:
        preflight_common(tree.ctx, [folder])
    assert problems(exc) == {(folder, "protected: Contains system or unreadable items")}

    # The rules refuse it even if the stored tag were wrong.
    store = tree.ctx.store()
    try:
        store.set_safety(vhdx, "check", "")
    finally:
        store.close()
    with pytest.raises(PreflightError) as exc:
        preflight_common(tree.ctx, [vhdx])
    assert problems(exc) == {(vhdx, "protected: Docker / WSL disk (see quick wins)")}


def _open_exclusive(path: str):
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.CreateFileW(path, 0x80000000, 0, None, 3, 0, None)  # GENERIC_READ, no sharing
    assert handle not in (None, ctypes.c_void_p(-1).value)
    return lambda: k32.CloseHandle(handle)


def test_locked_file_refused(tree):
    locked = tree.write("mail/outlook.pst", 1000)
    tree.write("mail/other.bin", 1000)
    tree.scan()
    folder = str(tree.root / "mail")
    close = _open_exclusive(locked)
    try:
        with pytest.raises(PreflightError) as exc:
            preflight_common(tree.ctx, [locked])
        assert problems(exc) == {(locked, IN_USE)}
        with pytest.raises(PreflightError) as exc:
            preflight_common(tree.ctx, [folder])
        assert problems(exc) == {(folder, IN_USE)}
    finally:
        close()
    assert preflight_common(tree.ctx, [folder]) == [folder]


def test_recycle_bigger_than_bin(tree):
    big = tree.write("big.bin", 2000)
    small = tree.write("small.bin", 500)
    tree.scan()
    tree.services.bin.bin_status = BinStatus(0, 0, 1000, False)
    with pytest.raises(PreflightError) as exc:
        preflight_recycle(tree.ctx, [big, small])
    assert problems(exc) == {
        (big, "bigger than the whole Recycle Bin (0.0 GB); use Zip & replace or Move instead")}
    preflight_recycle(tree.ctx, [small])


def test_recycle_batch_overflow(tree):
    a = tree.write("a.bin", 2000)
    b = tree.write("b.bin", 2000)
    tree.scan()
    tree.services.bin.bin_status = BinStatus(2000, 1, 5000, False)  # 3000 free
    with pytest.raises(PreflightError) as exc:
        preflight_recycle(tree.ctx, [a, b])
    assert problems(exc) == {("", "doesn't fit in the Recycle Bin: 0.0 GB free of 0.0 GB; empty it first")}
    preflight_recycle(tree.ctx, [a])
    drive = os.path.splitdrive(a)[0] + "\\"
    assert ("status", drive) in tree.services.bin.calls


def test_recycle_nuke_on_delete(tree):
    a = tree.write("a.bin", 100)
    tree.scan()
    tree.services.bin.bin_status = BinStatus(0, 0, 10 ** 9, True)
    with pytest.raises(PreflightError) as exc:
        preflight_recycle(tree.ctx, [a])
    assert problems(exc) == {(a, "the Recycle Bin is set to delete files immediately")}


def test_recycle_bin_unavailable_refuses(tree):
    a = tree.write("a.bin", 100)
    tree.scan()
    tree.services.bin.status_error = RecycleBinError("shell said no")
    with pytest.raises(PreflightError) as exc:
        preflight_recycle(tree.ctx, [a])
    assert problems(exc) == {("", "the Recycle Bin can't be checked right now: shell said no")}


def test_recycle_preflight_collects_every_problem(tree):
    a = tree.write("a.bin", 2000)
    gone = tree.write("gone.bin", 10)
    tree.scan()
    os.remove(gone)
    tree.services.bin.bin_status = BinStatus(0, 0, 1000, False)
    with pytest.raises(PreflightError) as exc:
        PREFLIGHT["recycle"](tree.ctx, [a, gone, a], None)
    assert problems(exc) == {
        (gone, NOT_FOUND),
        (a, "bigger than the whole Recycle Bin (0.0 GB); use Zip & replace or Move instead")}


@pytest.mark.parametrize("state", ["scanning", "hashing"])
def test_refused_while_scanning(tree, state):
    a = tree.write("a.bin", 100)
    tree.scan()
    tree.services.scan_state.state = state
    with pytest.raises(PreflightError) as exc:
        preflight_common(tree.ctx, [a])
    assert exc.value.problems == [Problem("", SCANNING)]
    with pytest.raises(PreflightError) as exc:
        PREFLIGHT["recycle"](tree.ctx, [a], None)
    assert exc.value.problems == [Problem("", SCANNING)]


def test_no_scan_means_not_found(tree):
    a = tree.write("a.bin", 100)
    with pytest.raises(PreflightError) as exc:
        preflight_common(tree.ctx, [a])
    assert problems(exc) == {(a, NOT_FOUND)}
